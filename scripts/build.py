#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把原始 m3u 节目源加工成带 EPG / 台标 / 分组的订阅文件。

用法：
    python scripts/build.py

可通过环境变量覆盖默认配置：
    IPTV_SOURCE_URL  节目源地址
    IPTV_EPG_URL     EPG 地址
    IPTV_TITLE       订阅页标题
"""

import html
import ipaddress
import json
import os
import re
import sys
import unicodedata
import urllib.request
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
SITE = ROOT / "site"

SOURCE_URL = os.environ.get("IPTV_SOURCE_URL") or (
    "https://sxdlg.app.workbuddy.host/live.m3u?sharecode=DH573EX7MY"
)
EPG_URL = os.environ.get("IPTV_EPG_URL") or "https://live.fanmingming.com/e.xml"
LOGO_BASE = "https://live.fanmingming.com/tv/"
TITLE = os.environ.get("IPTV_TITLE") or "我的 IPTV 订阅"
CACHE_FILE = SCRIPTS / "source_cache.m3u"
LOGO_FILE = SCRIPTS / "logos.json"
ORDER_FILE = SCRIPTS / "channel_order.json"
FILTER_FILE = SCRIPTS / "channel_filter.json"
ALIASES_FILE = SCRIPTS / "channel_aliases.json"
SOURCES_FILE = SCRIPTS / "sources.json"
DEAD_FILE = SCRIPTS / "dead_urls.json"
RULES_FILE = SCRIPTS / "group_rules.json"
PERMANENT_FILE = SCRIPTS / "permanent.m3u"
PERMANENT_HOSTS_FILE = SCRIPTS / "permanent_hosts.json"
SPEED_FILE = SCRIPTS / "speed_scores.json"  # 线路首字节响应时间（秒），越小越快
PID_NAMES_FILE = SCRIPTS / "pid_names.json"  # PID -> 权威频道名，冲突线路按此剔除
PERMANENT_GROUP = "陕西频道"  # 该组永久保底：不受黑名单影响，上游新增自动并入，上游丢失不减
MIGU_BASE_NAMES = {"咪咕直播", "咪咕视频"}  # 陕西 IPTV 中每个节目 ID 是独立频道，需按序号区分

GROUP_ORDER = [
    "央视频道", "卫视频道", "陕西频道", "港澳台", "4K/8K超高清", "体育", "央视精选",
    "咪咕频道", "少儿动漫", "纪录科教", "音乐戏曲", "影视剧场", "网络直播",
    "春晚专题", "其他频道",
]

# 陕西省地级市（含杨凌示范区），用于陕西频道的市级识别
SHAANXI_CITIES = [
    "西安", "铜川", "宝鸡", "咸阳", "渭南", "延安", "汉中", "榆林", "安康", "商洛", "杨凌",
]
CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# 前缀匹配容易误判的频道，显式指定台标
LOGO_ALIASES = {
    "cctv4中文国际欧洲": "CCTV4欧洲.png",
    "cctv4中文国际美洲": "CCTV4美洲.png",
    "cctv4欧洲": "CCTV4欧洲.png",
    "cctv4美洲": "CCTV4美洲.png",
    "cctv5+体育赛事": "CCTV5+.png",
    "cctv5体育赛事": "CCTV5+.png",
    "cctv1综合": "CCTV1.png",
    "cctv2财经": "CCTV2.png",
    "cctv3综艺": "CCTV3.png",
    "cctv4中文国际": "CCTV4.png",
    "cctv5体育": "CCTV5.png",
    "cctv6电影": "CCTV6.png",
    "cctv7国防军事": "CCTV7.png",
    "cctv8电视剧": "CCTV8.png",
    "cctv9纪录": "CCTV9.png",
    "cctv10科教": "CCTV10.png",
    "cctv11戏曲": "CCTV11.png",
    "cctv12社会与法": "CCTV12.png",
    "cctv13新闻": "CCTV13.png",
    "cctv14少儿": "CCTV14.png",
    "cctv15音乐": "CCTV15.png",
    "cctv16奥林匹克": "CCTV16.png",
    "cctv17农业农村": "CCTV17.png",
    "凤凰卫视": "凤凰卫视中文台.png",
    "凤凰香港": "凤凰卫视香港台.png",
    "凤凰香港台": "凤凰卫视香港台.png",
    "tvb翡翠": "TVB翡翠台.png",
    "无线新闻": "无线新闻台.png",
    "香港卫视": "香港卫视.png",
    "中央新影发现之旅": "发现之旅.png",
    "中央新影老故事": "老故事.png",
}

# CCTV 数字频道标准中文名（与 LOGO_ALIASES 一致）：把 CCTV-15 / CCTV15 / CCTV-15_音乐 等
# 英文或下划线变体统一归一，避免无中文名被过滤屏蔽、同一频道分裂成多条。
CCTV_STANDARD_NAMES = {
    "1": "CCTV-1 综合",
    "2": "CCTV-2 财经",
    "3": "CCTV-3 综艺",
    "4": "CCTV-4 中文国际",
    "5": "CCTV-5 体育",
    "5+": "CCTV-5+ 体育赛事",
    "6": "CCTV-6 电影",
    "7": "CCTV-7 国防军事",
    "8": "CCTV-8 电视剧",
    "9": "CCTV-9 纪录",
    "10": "CCTV-10 科教",
    "11": "CCTV-11 戏曲",
    "12": "CCTV-12 社会与法",
    "13": "CCTV-13 新闻",
    "14": "CCTV-14 少儿",
    "15": "CCTV-15 音乐",
    "16": "CCTV-16 奥林匹克",
    "17": "CCTV-17 农业农村",
}


def log(msg):
    print(f"[build] {msg}", flush=True)


def load_source_urls():
    """读取源地址列表：优先 sources.json，不存在则回退到单源 SOURCE_URL。"""
    if SOURCES_FILE.exists():
        try:
            data = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
            urls = data.get("sources", []) if isinstance(data, dict) else data
            urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
            if urls:
                return urls
        except Exception as exc:  # noqa: BLE001
            log(f"sources.json 读取失败，回退到默认源：{exc}")
    return [SOURCE_URL]


def fetch_source():
    """拉取全部节目源并合并；单个源失败不影响其他源，全部失败才用缓存。"""
    urls = load_source_urls()
    parts = []
    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; IPTVBuilder/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read()
            text = raw.decode("utf-8-sig", errors="replace")
            if "#EXTM3U" not in text[:200]:
                raise ValueError("源内容不是有效的 m3u")
            # 去掉后续的 #EXTM3U 头行，避免合并后混在中间
            lines = [ln for ln in text.splitlines() if not ln.startswith("#EXTM3U")]
            parts.append("\n".join(lines))
            log(f"源拉取成功：{url}（{len(text)} 字符）")
        except Exception as exc:  # noqa: BLE001
            log(f"源拉取失败：{url} - {exc}")
    if parts:
        merged = "\n".join(parts)
        CACHE_FILE.write_text(merged, encoding="utf-8")
        log(f"合并 {len(parts)}/{len(urls)} 个源，共 {len(merged)} 字符")
        return merged
    if CACHE_FILE.exists():
        log("全部源拉取失败，使用本地缓存 source_cache.m3u 继续构建")
        return CACHE_FILE.read_text(encoding="utf-8")
    raise SystemExit("没有可用源或缓存，构建终止")


def clean_url(raw):
    """去掉源里的备注和空白，只保留可用的 http(s) 地址。"""
    url = raw.strip().split()[0] if raw.strip() else ""
    url = html.unescape(url)  # 还原源站里的 &amp; 等 HTML 实体
    url = url.split("$")[0].strip()  # 形如 xxx.m3u8$可回放
    if url.endswith("?"):
        url = url[:-1]
    if not re.match(r"^https?://", url, re.I):
        return ""
    return url


def parse_extinf(line):
    def attr(key):
        m = re.search(rf'{key}="([^"]*)"', line, re.I)
        return m.group(1).strip() if m else ""

    name = attr("tvg-name")
    group = attr("group-title") or "未分组"
    display = line.rsplit(",", 1)[-1].strip()
    if not name:
        name = display
    return {
        "name": name,
        "display": display or name,
        "group": group,
        "ua": attr("http-user-agent"),
    }


TIER_SUFFIX_RE = re.compile(r"\s*#\s*Tier:\s*[A-Za-z]\s*Score:\s*\d+\s*$")


def strip_tier_suffix(name):
    """去掉上游质量评分注释后缀，如「浙江卫视 # Tier:A Score:10」。"""
    return TIER_SUFFIX_RE.sub("", name).strip()


def parse_m3u(text):
    entries = []
    pending = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            pending = parse_extinf(line)
            pending["name"] = standardize_channel_name(strip_tier_suffix(pending["name"]))
            pending["display"] = standardize_channel_name(strip_tier_suffix(pending["display"]))
        elif line.startswith("#"):
            continue
        elif pending:
            url = clean_url(line)
            if url and pending["name"]:
                entries.append({**pending, "url": url})
            pending = None
    return entries


def norm(text):
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\-_.·,，。()（）\[\]【】「」:：/\\]", "", text)


_CHANNEL_ALIASES = None


def load_channel_aliases():
    """读取频道名统一映射表（按 norm 归一化后精确匹配）。"""
    global _CHANNEL_ALIASES
    if _CHANNEL_ALIASES is not None:
        return _CHANNEL_ALIASES
    try:
        data = json.loads(ALIASES_FILE.read_text(encoding="utf-8"))
        _CHANNEL_ALIASES = {
            norm(k): v
            for k, v in (data.get("aliases") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
    except Exception as exc:  # noqa: BLE001
        log(f"频道名统一映射读取失败，忽略：{exc}")
        _CHANNEL_ALIASES = {}
    return _CHANNEL_ALIASES


def standardize_channel_name(name):
    """按统一别名表与 CCTV 标准名规则归一频道名，其余保持原样。"""
    key = norm(name)
    aliases = load_channel_aliases()
    if key in aliases:
        return aliases[key]
    if not key.startswith("cctv"):
        return name
    suffixes = "高清|超清|超高清|标清|" + "|".join(v.split(" ", 1)[1] for v in CCTV_STANDARD_NAMES.values())
    m = re.fullmatch(rf"cctv(\d{{1,2}}\+?)(?:{suffixes})?", key)
    if not m:
        return name
    return CCTV_STANDARD_NAMES.get(m.group(1), name)


def load_logo_index():
    names = json.loads(LOGO_FILE.read_text(encoding="utf-8"))
    pairs = sorted(
        ((norm(Path(n).stem), n) for n in names),
        key=lambda x: -len(x[0]),
    )
    return pairs


def match_logo(name, logo_index):
    key = norm(name)
    if not key:
        return ""
    if key in LOGO_ALIASES:
        return LOGO_BASE + LOGO_ALIASES[key]
    for logo_key, filename in logo_index:
        if key == logo_key:
            return LOGO_BASE + filename
    for logo_key, filename in logo_index:
        if key.startswith(logo_key) and len(logo_key) >= 3:
            rest = key[len(logo_key):]
            if not rest:
                return LOGO_BASE + filename
            if re.fullmatch(r"(4k|8k|高清|超清)", rest):
                return LOGO_BASE + filename
            if len(rest) <= 10 and not re.match(r"[0-9a-z]", rest):
                return LOGO_BASE + filename
    return ""


def url_score(url):
    """给同一频道的多个线路打分，用于生成精简版。"""
    score = 0
    if url.startswith("https://"):
        score += 100
    if "expire=" in url or "sign=" in url:
        score -= 60
    if re.match(r"^http://\[", url):
        score -= 30
    if re.search(r"^\w+://[^/]+:\d{2,5}/", url):
        score -= 5
    return score


def group_rank(group):
    try:
        return GROUP_ORDER.index(group)
    except ValueError:
        return len(GROUP_ORDER) - 1


def load_group_rules():
    """读取分组规则配置，返回规整后的字典。"""
    default = {
        "keyword_move": [], "merge": {}, "hide": [], "hide_channels": [],
        "rescue_from_hidden": {}, "rename": {}, "order": list(GROUP_ORDER),
        "group_keep_only": {},
    }
    if not RULES_FILE.exists():
        return default
    try:
        data = json.loads(RULES_FILE.read_text(encoding="utf-8"))
        out = dict(default)
        for key in ("keyword_move", "merge", "hide", "hide_channels", "rescue_from_hidden", "rename", "order", "url_group_move", "group_keep_only"):
            val = data.get(key)
            if val is not None:
                out[key] = val
        return out
    except Exception as exc:  # noqa: BLE001
        log(f"分组规则读取失败，用默认：{exc}")
        return default


def load_hidden_channels(rules=None):
    """读取按频道名隐藏的名单，返回归一化后的名称集合。"""
    if rules is None:
        rules = load_group_rules()
    return {norm(n) for n in (rules.get("hide_channels") or []) if isinstance(n, str)}


def load_pid_names():
    """读取 PID -> 权威频道名映射（标准名），用于剔除同 PID 标成其它名字的冲突线路。"""
    if not PID_NAMES_FILE.exists():
        return {}
    try:
        data = json.loads(PID_NAMES_FILE.read_text(encoding="utf-8"))
        raw = data.get("pids", {}) if isinstance(data, dict) else data
        return {
            str(pid): standardize_channel_name(name)
            for pid, name in raw.items()
            if str(pid).isdigit() and isinstance(name, str) and name.strip()
        }
    except Exception as exc:  # noqa: BLE001
        log(f"PID 权威名表读取失败，忽略：{exc}")
        return {}


def filter_url_conflicts(entries, pid_names):
    """同一 URL 被多个频道名共用时只保留权威名下的线路，其余频道名的该条剔除。

    PID 编号只在本平台内有效（同一 PID 在 88888888 / 88888890 / 其它省份平台上
    可能是不同频道），所以冲突按「完全相同的 URL」判定，不跨平台按 PID 全局匹配。
    权威名优先取 pid_names.json 的 PID -> 频道名，未收录时退回该 URL 上出现
    次数最多的名字（并列取首次出现）。
    """
    by_url = {}
    for e in entries:
        by_url.setdefault(e["url"], []).append(e)
    dropped = []
    drop_keys = set()
    for url, items in by_url.items():
        names = list(dict.fromkeys(e["name"] for e in items))
        if len(names) < 2:
            continue
        m = re.search(r"/224/(\d+)/", url)
        auth = pid_names.get(m.group(1)) if m else None
        if auth not in names:
            counts = Counter(e["name"] for e in entries)
            auth = max(names, key=lambda n: counts[n])
            log(f"URL 冲突未收录权威名，暂留出现最多的：{auth}（{url.split('/224/')[-1][:14]}）")
        for e in items:
            if e["name"] != auth:
                dropped.append((e["name"], auth, url))
                drop_keys.add(id(e))
    if not dropped:
        return entries, []
    return [e for e in entries if id(e) not in drop_keys], dropped


def apply_group_rules(entries, rules):
    """按固定顺序处理分组：关键词归类 → 合并 → 隐藏 → 改名 → URL 来源归组。

    隐藏分组（其他频道/网络直播）里的条目不会被关键词规则移出去，
    避免原本要隐藏的内容仅因名称含关键词而重新露出。
    """
    global GROUP_ORDER

    hide = set(rules.get("hide") or [])

    # 0) 按频道名精确隐藏单个频道（非本组属性、测试信号、点播/串烧等）
    hidden_names = load_hidden_channels(rules)
    if hidden_names:
        entries = [e for e in entries if norm(e["name"]) not in hidden_names]

    # 0.5) 按名单从隐藏组定向放行（归一化精确匹配，避免关键词误收）
    rescue = rules.get("rescue_from_hidden") or {}
    if rescue:
        for src_group, targets in rescue.items():
            for dst_group, wanted_names in targets.items():
                wanted = {norm(x) for x in wanted_names}
                for e in entries:
                    if e["group"] == src_group and norm(e["name"]) in wanted:
                        e["group"] = dst_group

    # 1) 按频道名关键词归类（跳过隐藏组）
    moves = rules.get("keyword_move") or []
    if moves:
        for e in entries:
            in_hide = e["group"] in hide
            for rule in moves:
                match = rule.get("match", "")
                to = rule.get("to", "")
                src = rule.get("from")
                if not match or not to:
                    continue
                from_explicit = bool(src) and (e["group"] == src or (isinstance(src, list) and e["group"] in src))
                # 隐藏组默认跳过；仅 from 显式指向该隐藏组的规则可定向放行
                if in_hide and not from_explicit:
                    continue
                if not src or from_explicit:
                    if match in e["name"]:
                        e["group"] = to
                        break

    # 2) 合并分组（不把隐藏组条目并入其它组）
    for src, dst in (rules.get("merge") or {}).items():
        if src in hide:
            continue
        for e in entries:
            if e["group"] == src:
                e["group"] = dst

    # 3) 隐藏分组（删除该组所有频道）
    if hide:
        entries = [e for e in entries if e["group"] not in hide]

    # 4) 分组改名
    for old, new in (rules.get("rename") or {}).items():
        for e in entries:
            if e["group"] == old:
                e["group"] = new

    # 4.5) 按线路地址来源定向归组（仅作用于 from 指定的组，保护影视点播/官方号）
    url_moves = rules.get("url_group_move") or []
    if url_moves:
        for rule in url_moves:
            src = rule.get("from")
            to = rule.get("to", "")
            patterns = [re.compile(p, re.I) for p in (rule.get("url_patterns") or [])]
            except_names = set(rule.get("except_names") or [])
            if not to or not patterns:
                continue
            for e in entries:
                if e["name"] in except_names:
                    continue
                if src and not (e["group"] == src or (isinstance(src, list) and e["group"] in src)):
                    continue
                if any(p.search(e["url"]) for p in patterns):
                    e["group"] = to

    # 4.6) 再次清理隐藏组（含 4.5 定向迁入隐藏组的条目）
    if hide:
        entries = [e for e in entries if e["group"] not in hide]

    # 4.7) 分组白名单：指定分组仅保留名称命中关键字的频道
    for grp, keywords in (rules.get("group_keep_only") or {}).items():
        if not keywords:
            continue
        entries = [
            e for e in entries
            if e["group"] != grp or any(k in e["name"] for k in keywords)
        ]

    # 5) 用配置里的 order 覆盖排序顺序
    if rules.get("order"):
        GROUP_ORDER = list(rules["order"])

    return entries


def load_channel_filter():
    """读取英文频道白名单。无中文的频道名只有在此名单里才保留。"""
    if not FILTER_FILE.exists():
        return set()
    try:
        data = json.loads(FILTER_FILE.read_text(encoding="utf-8"))
        names = data.get("keep", []) if isinstance(data, dict) else data
        return {n for n in names if isinstance(n, str)}
    except Exception as exc:  # noqa: BLE001
        log(f"过滤白名单读取失败，忽略：{exc}")
        return set()


def load_permanent_hosts():
    """读取与陕西频道同 IP 段/域名的保底规则。"""
    empty = ([], [], set(), [])
    if not PERMANENT_HOSTS_FILE.exists():
        return empty
    try:
        data = json.loads(PERMANENT_HOSTS_FILE.read_text(encoding="utf-8"))
        v4 = [ipaddress.ip_network(c, strict=False) for c in data.get("ipv4_cidrs", [])]
        v4_pltv = [ipaddress.ip_network(c, strict=False) for c in data.get("ipv4_cidrs_pltv_only", [])]
        v6 = [ipaddress.ip_network(c, strict=False) for c in data.get("ipv6_cidrs", [])]
        domains = {d.lower().strip() for d in data.get("domains", [])}
        return v4, v6, domains, v4_pltv
    except Exception as exc:  # noqa: BLE001
        log(f"保底网段配置读取失败，忽略：{exc}")
        return empty


def match_permanent_host(url, hosts):
    """判断线路是否命中陕西 IPTV 同 IP 段/域名。"""
    v4, v6, domains, v4_pltv = hosts
    hostname = (urlparse(url).hostname or "").lower()
    if not hostname:
        return False
    if hostname in domains:
        return True
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.version == 4:
            return any(ip in net for net in v4) or (
                "/PLTV/" in url and any(ip in net for net in v4_pltv)
            )
        return any(ip in net for net in v6)
    except ValueError:
        return False


def disambiguate_migu_channels(items):
    """咪咕直播/视频的不同节目 ID 是不同频道，按节目 ID 升序标两位序号。"""
    ids_by_name = defaultdict(set)
    for e in items:
        if e["name"] in MIGU_BASE_NAMES:
            m = re.search(r"/PLTV/\d+/224/(\d+)/", e["url"])
            if m:
                ids_by_name[e["name"]].add(m.group(1))
    label = {}
    for name, pids in ids_by_name.items():
        for idx, pid in enumerate(sorted(pids), 1):
            label[(name, pid)] = f"{name} {idx:02d}"
    for e in items:
        if e["name"] in MIGU_BASE_NAMES:
            m = re.search(r"/PLTV/\d+/224/(\d+)/", e["url"])
            if m:
                new_name = label.get((e["name"], m.group(1)))
                if new_name:
                    e["name"] = new_name
                    e["display"] = new_name
    return items


def load_permanent():
    """读取永久保底清单（陕西频道及同 IP 段/域名），保留原分组，只增不减。"""
    if not PERMANENT_FILE.exists():
        return []
    items = parse_m3u(PERMANENT_FILE.read_text(encoding="utf-8"))
    for e in items:
        if not e.get("group") or e["group"] == "未分组":
            e["group"] = PERMANENT_GROUP
    return items


def save_permanent(items):
    """把永久保底清单写回文件，按 (name, url) 去重，保留各自原分组。"""
    by_key = {}
    for e in items:
        key = (e["name"], e["url"])
        prev = by_key.get(key)
        if prev is None:
            if not e.get("group") or e["group"] == "未分组":
                e["group"] = PERMANENT_GROUP
            by_key[key] = e
        elif not prev.get("ua") and e.get("ua"):
            prev["ua"] = e["ua"]  # 重复条目里优先保留带 UA 的版本
    unique = list(by_key.values())
    PERMANENT_FILE.write_text(render_m3u(unique), encoding="utf-8", newline="\n")
    return unique


def load_dead_urls():
    """读取失效线路黑名单，_keep 里的 URL 视为救回、不剔除。"""
    if not DEAD_FILE.exists():
        return set()
    try:
        data = json.loads(DEAD_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            dead = {u for u in data.get("dead", []) if isinstance(u, str)}
            keep = {u for u in data.get("_keep", []) if isinstance(u, str)}
            return dead - keep
        return {u for u in data if isinstance(u, str)}
    except Exception as exc:  # noqa: BLE001
        log(f"失效黑名单读取失败，忽略：{exc}")
        return set()


def load_playable_urls():
    """读取测活验证可播的线路集合（由 check_streams.py 写入 dead_urls.json 的 _playable；HLS 含首分片实测）。"""
    if not DEAD_FILE.exists():
        return set()
    try:
        data = json.loads(DEAD_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {u for u in data.get("_playable", []) if isinstance(u, str)}
    except Exception as exc:  # noqa: BLE001
        log(f"可播线路清单读取失败，忽略：{exc}")
    return set()


def is_garbled(name, display, keep):
    """判断是否屏蔽：显示名无中文且不在白名单的英文/外语/乱码频道。"""
    if re.search(r"[\u4e00-\u9fff]", display):  # 显示名含中文 → 保留
        return False
    return name not in keep and display not in keep


def load_channel_order():
    """读取置顶频道清单，返回 {频道名: 序号}。文件不存在或格式错误时返回空。"""
    if not ORDER_FILE.exists():
        return {}
    try:
        data = json.loads(ORDER_FILE.read_text(encoding="utf-8"))
        names = data.get("top", []) if isinstance(data, dict) else data
        if not isinstance(names, list):
            return {}
        return {n: i for i, n in enumerate(names) if isinstance(n, str)}
    except Exception as exc:  # noqa: BLE001
        log(f"置顶清单读取失败，忽略：{exc}")
        return {}


def load_channel_sequence():
    """读取频道固定顺序表 {分组: {频道名: 序号}}，用于保持命名统一前的排列。"""
    try:
        data = json.loads(ORDER_FILE.read_text(encoding="utf-8"))
        raw = data.get("sequence", {}) if isinstance(data, dict) else {}
        if not isinstance(raw, dict):
            return {}
        return {
            group: {n: i for i, n in enumerate(names) if isinstance(n, str)}
            for group, names in raw.items()
            if isinstance(names, list)
        }
    except Exception as exc:  # noqa: BLE001
        log(f"频道顺序表读取失败，忽略：{exc}")
        return {}


def load_resolutions():
    """读取线路分辨率表 {url: 视频高度}，由 resolution_scan.py 采集；无记录视为 0。"""
    res_file = SCRIPTS / "resolutions.json"
    if not res_file.exists():
        return {}
    try:
        data = json.loads(res_file.read_text(encoding="utf-8"))
        items = data.get("urls", data) if isinstance(data, dict) else {}
        out = {}
        for u, v in items.items():
            h = v.get("h") if isinstance(v, dict) else v
            if isinstance(h, (int, float)) and 180 <= h <= 4320:
                out[u] = int(h)
        return out
    except Exception as exc:  # noqa: BLE001
        log(f"分辨率表读取失败，忽略：{exc}")
        return {}


URL_RES_TAGS = [
    (re.compile(r"(?<![a-z0-9])(?:4k|2160p|uhd)(?![a-z0-9])", re.I), 2160),
    (re.compile(r"(?<![a-z0-9])(?:1080p|1080i|fhd)(?![a-z0-9])", re.I), 1080),
    (re.compile(r"(?<![a-z0-9])(?:720p|720i)(?![a-z0-9])", re.I), 720),
    (re.compile(r"(?<![a-z0-9])hd(?![a-z0-9])", re.I), 720),
    (re.compile(r"(?<![a-z0-9])sd(?![a-z0-9])", re.I), 480),
]
URL_WH_RE = re.compile(r"(?<![0-9])(\d{3,4})\s*[x*X×]\s*(\d{3,4})(?![0-9])")


def res_height(url, res_map):
    """线路高度：优先实测分辨率表，其次 URL 中的分辨率标识，未知返回 0。"""
    h = res_map.get(url)
    if h:
        return h
    for m in URL_WH_RE.finditer(url):
        w, hh = int(m.group(1)), int(m.group(2))
        if 320 <= w <= 7680 and 180 <= hh <= 4320 and w >= hh:
            return hh
    for pat, hh in URL_RES_TAGS:
        if pat.search(url):
            return hh
    return 0


def res_penalty(url, res_map):
    """分辨率折算成速度加权（秒）：速度优先，只在速度接近时让高分辨率胜出。
    4K 0.00 / 1080p 0.10 / 720p 0.25 / 480p 0.45 / 更低 0.60 / 未知 0.30。
    即 1080p 最多抵消约 0.15 秒的速度差，4K 相对标清最多约 0.60 秒。
    """
    h = res_height(url, res_map)
    if h >= 2160:
        return 0.00
    if h >= 1080:
        return 0.10
    if h >= 720:
        return 0.25
    if h >= 480:
        return 0.45
    if h > 0:
        return 0.60
    return 0.30  # 未采集到分辨率时不强压，避免系统性埋没潜在高清线路


def load_speed_scores():
    """读取线路综合测速分数 {url: 分数}，兼容旧版纯 TTFB 数值与新版 {ttfb,bps,score}；越小越快，无记录视为 999。"""
    if not SPEED_FILE.exists():
        return {}
    try:
        data = json.loads(SPEED_FILE.read_text(encoding="utf-8"))
        out = {}
        for k, v in data.items():
            if isinstance(v, (int, float)):
                out[k] = float(v)
            elif isinstance(v, dict):
                out[k] = float(v.get("score", v.get("ttfb", 999.0)))
        return out
    except Exception as exc:  # noqa: BLE001
        log(f"测速分数读取失败，忽略：{exc}")
        return {}


def natural_key(name):
    """数字按数值排序：CCTV-1 < CCTV-2 < ... < CCTV-10，CCTV-5+ 紧跟 CCTV-5。"""
    parts = re.findall(r"\d+\.?\d*|\D+", name)
    key = []
    for p in parts:
        if re.fullmatch(r"\d+\.?\d*", p):
            key.append((0, float(p), ""))  # 数字段
        else:
            key.append((1, 0, p))  # 文本段
    return key


def cn_digit_normalize(name):
    """把中文数字替换为阿拉伯数字，仅用于陕西频道内部排序。"""
    return "".join(str(CN_DIGITS[ch]) if ch in CN_DIGITS else ch for ch in name)


def shaanxi_tier(name):
    """陕西频道分级：省级(0) → 市级(1) → 县级(2)。"""
    # 省级：以"陕西"开头（陕西一套、陕西新闻资讯频道、陕西FGTV 1 等）
    if name.startswith("陕西"):
        return 0
    # 市级：西安、咸阳、宝鸡等地级市开头
    for city in SHAANXI_CITIES:
        if name.startswith(city):
            return 1
    # 其余为县级（佛坪、千阳、吴起、神木等）
    return 2


def channel_sort_key(entry, pin_map, seq_map=None):
    name = entry["name"]
    # 置顶频道优先 → 固定顺序表 → 陕西分级与自然排序兜底
    pin = pin_map.get(name, len(pin_map))
    seq = (seq_map or {}).get(entry["group"], {}).get(name, 10**6)
    is_shaanxi = entry["group"] == "陕西频道"
    tier = shaanxi_tier(name) if is_shaanxi else 0
    sort_name = cn_digit_normalize(name) if is_shaanxi else name
    return (group_rank(entry["group"]), pin, seq, tier, natural_key(sort_name))


def esc(value):
    return value.replace('"', "'")


def render_m3u(entries, with_logo=True):
    lines = [f'#EXTM3U x-tvg-url="{esc(EPG_URL)}"']
    for e in entries:
        attrs = f'-1 tvg-name="{esc(e["name"])}"'
        if with_logo and e.get("logo"):
            attrs += f' tvg-logo="{esc(e["logo"])}"'
        attrs += f' group-title="{esc(e["group"])}"'
        if e.get("ua"):
            attrs += f' http-user-agent="{esc(e["ua"])}"'
        lines.append(f"#EXTINF:{attrs},{esc(e['display'])}")
        lines.append(e["url"])
    return "\n".join(lines) + "\n"


def render_txt(entries):
    """生成 TVBox/FongMi 等播放器通用的 #genre# 分组 txt 订阅，UA 以 |User-Agent= 附在线路后。"""
    lines = []
    current_group = None
    for e in entries:
        group = e["group"]
        if group != current_group:
            lines.append(f"{group},#genre#")
            current_group = group
        url = e["url"] + (f"|User-Agent={e['ua']}" if e.get("ua") else "")
        lines.append(f"{e['display']},{url}")
    return "\n".join(lines) + "\n"


def render_index(stats, groups):
    now = stats["generated_at"]
    bars = "".join(
        f'<div class="bar-row"><span class="bar-name">{g}</span>'
        f'<div class="bar-track"><div class="bar-fill" style="width:{max(2, c / stats["streams"] * 100):.1f}%"></div></div>'
        f'<span class="bar-num">{c}</span></div>'
        for g, c in groups
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{TITLE}</title>
<style>
:root{{--bg:#0f1420;--card:#1a2130;--line:#2b3446;--text:#e8edf5;--muted:#9aa7bb;--accent:#5b9dff;--accent2:#38d6a0}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:920px;margin:0 auto;padding:48px 20px 72px}}
h1{{font-size:32px;margin:0 0 8px}}
.sub{{color:var(--muted);margin:0 0 36px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px 24px;margin-bottom:18px}}
.card h2{{font-size:17px;margin:0 0 14px;font-weight:600}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:18px}}
.stat{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px}}
.stat b{{display:block;font-size:28px;color:var(--accent)}}
.stat span{{color:var(--muted);font-size:13px}}
.link{{display:flex;align-items:center;justify-content:space-between;gap:14px;background:#131a28;border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:10px}}
.link code{{color:var(--accent2);font-size:13px;word-break:break-all}}
button{{background:var(--accent);color:#fff;border:0;border-radius:7px;padding:7px 14px;cursor:pointer;font-size:13px;flex:none}}
button:hover{{filter:brightness(1.12)}}
.bar-row{{display:flex;align-items:center;gap:12px;margin:7px 0;font-size:13px}}
.bar-name{{width:100px;color:var(--muted);flex:none;text-align:right}}
.bar-track{{flex:1;height:8px;background:#101725;border-radius:9px;overflow:hidden}}
.bar-fill{{height:100%;background:linear-gradient(90deg,var(--accent),var(--accent2));border-radius:9px}}
.bar-num{{width:48px;color:var(--muted);flex:none}}
ol{{padding-left:22px;color:var(--muted)}}
ol li{{margin:7px 0}}
.foot{{color:#6f7d92;font-size:12px;margin-top:28px}}
</style>
</head>
<body>
<div class="wrap">
  <h1>{TITLE}</h1>
  <p class="sub">自动生成于 {now} · 每天自动更新 · 按 fanmingming 工作流加工（EPG + 台标 + 分组）</p>

  <div class="grid">
    <div class="stat"><b>{stats["streams"]}</b><span>可用线路</span></div>
    <div class="stat"><b>{stats["channels"]}</b><span>频道数量</span></div>
    <div class="stat"><b>{stats["groups"]}</b><span>频道分组</span></div>
    <div class="stat"><b>{stats["logo_coverage"]}%</b><span>台标覆盖率</span></div>
  </div>

  <div class="card">
    <h2>订阅地址</h2>
    <div class="link"><code id="u1">live.m3u</code><button onclick="copy('u1')">复制完整版</button></div>
    <div class="link"><code id="u2">lite.m3u</code><button onclick="copy('u2')">复制精简版</button></div>
    <div class="link"><code id="u4">permanent.m3u</code><button onclick="copy('u4')">复制保底版</button></div>
    <div class="link"><code id="u9">live.txt</code><button onclick="copy('u9')">复制完整版 TXT</button></div>
    <div class="link"><code id="u10">lite.txt</code><button onclick="copy('u10')">复制精简版 TXT</button></div>
    <div class="link"><code id="u11">permanent.txt</code><button onclick="copy('u11')">复制保底版 TXT</button></div>
    <div class="link"><code id="u7">my-iptv.zip 项目打包</code><button onclick="location.href='my-iptv.zip'">下载打包</button></div>
    <div class="link"><code id="u3">{EPG_URL}</code><button onclick="copy('u3')">复制 EPG</button></div>
  </div>

  <div class="card">
    <h2>分组分布</h2>
    {bars}
  </div>

  <div class="card">
    <h2>使用方法</h2>
    <ol>
      <li>复制上面的订阅地址，粘贴到播放器：m3u 用于 VLC、PotPlayer、IPTV Pro、Tivimate；txt（#genre# 格式）用于 TVBox、FongMi、APTV 等。</li>
      <li>同时填入 EPG 地址即可显示节目单；台标已写入 m3u，无需额外配置；需要 User-Agent 的线路已在 m3u 的 http-user-agent 属性与 txt 的 |User-Agent= 中保留。</li>
      <li>完整版每个频道的线路按「测活通过 → 永久保底 → 失活/未知」三档排列，档内以测速从快到慢为主，分辨率（ffmpeg 实测 / HLS 主播放列表 / URL 标识）仅作为速度接近时的加权，优先高清；精简版每频道保留 2 条：第 1 条为测活通过中最优的线路（优先公网），第 2 条为永久保底中最优的线路，缺失时按顺序补齐；保底版只包含陕西 IPTV 及同 IP 段的永久保留线路。</li>
      <li>订阅链接是静态文件，源站更新后由定时任务自动重新生成。</li>
    </ol>
  </div>

  <p class="foot">本项目仅整理公开可访问的地址，不存储任何流媒体内容，不保证每条线路长期有效，请自行判断使用。</p>
</div>
<script>
function abs(name){{return new URL(name,location.href).href}}
document.getElementById('u1').textContent=abs('live.m3u');
document.getElementById('u2').textContent=abs('lite.m3u');
document.getElementById('u4').textContent=abs('permanent.m3u');
document.getElementById('u9').textContent=abs('live.txt');
document.getElementById('u10').textContent=abs('lite.txt');
document.getElementById('u11').textContent=abs('permanent.txt');
function copy(id){{
  const t=document.getElementById(id).textContent;
  navigator.clipboard.writeText(t).then(()=>alert('已复制：'+t));
}}
</script>
</body>
</html>
"""


def main():
    SITE.mkdir(parents=True, exist_ok=True)
    raw_text = fetch_source()
    extra_file = SCRIPTS / "extra_sources.m3u"
    if extra_file.exists():
        raw_text += "\n" + extra_file.read_text(encoding="utf-8")
        log(f"已并入同频段补充源：{extra_file.name}")
    logo_index = load_logo_index()

    entries = parse_m3u(raw_text)
    entries = disambiguate_migu_channels(entries)
    log(f"解析出 {len(entries)} 条线路")

    # 同一 URL 冲突：只保留权威名下的线路，标成其它频道名的同 URL 条目剔除
    pid_names = load_pid_names()
    entries, pid_dropped = filter_url_conflicts(entries, pid_names)
    for name, auth, url in pid_dropped:
        log(f"  URL 冲突剔除：{name} -> 保留 {auth}（{url.split('/224/')[-1][:14]}）")
    log(f"URL 权威名去冲突：移除 {len(pid_dropped)} 条")

    # 应用分组规则（关键词归类 → 合并 → 隐藏 → 改名）
    rules = load_group_rules()
    entries = apply_group_rules(entries, rules)
    log("分组规则已应用")

    # 陕西频道及同 IP 段/域名线路永久保底：并入 permanent.m3u（只增不减）
    hosts = load_permanent_hosts()
    keep = load_channel_filter()
    hidden_names = load_hidden_channels(rules)
    upstream_perm = [
        e for e in entries
        if (e["group"] == PERMANENT_GROUP or match_permanent_host(e["url"], hosts))
        and not is_garbled(e["name"], e["display"], keep)
        and norm(e["name"]) not in hidden_names
    ]
    kept_perm = [e for e in load_permanent() if norm(e["name"]) not in hidden_names]
    dropped_perm = len(load_permanent()) - len(kept_perm)
    if dropped_perm:
        log(f"保底表隐藏频道：移除 {dropped_perm} 条")
    kept_perm, perm_pid_dropped = filter_url_conflicts(kept_perm, pid_names)
    if perm_pid_dropped:
        for name, auth, url in perm_pid_dropped:
            log(f"  保底表 URL 冲突剔除：{name} -> 保留 {auth}（{url.split('/224/')[-1][:14]}）")
        log(f"保底表 URL 权威名去冲突：移除 {len(perm_pid_dropped)} 条")
    permanent = save_permanent(disambiguate_migu_channels(kept_perm + upstream_perm))
    perm_urls = {e["url"] for e in permanent}
    log(f"永久保底（陕西频道 + 同 IP 段/域名）：{len(permanent)} 条（本次上游命中 {len(upstream_perm)} 条）")

    # 屏蔽英文/乱码频道（无中文且不在白名单）；永久保底豁免
    before = len(entries)
    entries = [
        e for e in entries
        if e["url"] in perm_urls or not is_garbled(e["name"], e["display"], keep)
    ]
    log(f"屏蔽英文/乱码频道：移除 {before - len(entries)} 条线路")

    # 剔除测活失败的线路；永久保底豁免
    dead = load_dead_urls()
    if dead:
        before = len(entries)
        entries = [e for e in entries if e["url"] in perm_urls or e["url"] not in dead]
        log(f"剔除失效线路：移除 {before - len(entries)} 条")

    # 合并永久保底条目：上游丢失也不减
    entries = entries + permanent

    # 去重：同一频道 + 同一线路只保留第一条；重复条目只补充缺失的 UA
    by_key = {}
    for e in entries:
        key = (e["name"], e["url"])
        prev = by_key.get(key)
        if prev is None:
            e["logo"] = match_logo(e["name"], logo_index)
            by_key[key] = e
        elif not prev.get("ua") and e.get("ua"):
            prev["ua"] = e["ua"]
    unique = list(by_key.values())

    # 排序：分组顺序 → 置顶清单 → 自然排序（数字按数值）→ 同频道内可播优先、再由快到慢
    pin_map = load_channel_order()
    seq_map = load_channel_sequence()
    speeds = load_speed_scores()
    playable = load_playable_urls()

    # 完整版：同频道内严格按三档排列，档内以综合测速分为主、分辨率作为加权（速度接近时高清优先）
    #   1) 测活通过（_playable，HLS 首分片+第二分片+媒体合法性校验）
    #   2) 永久保底（陕西 IPTV / 同 IP 段域名）
    #   3) 其余（测活未通过 / 降权 / 未测速）
    order = {name: i for i, name in enumerate(dict.fromkeys(e["name"] for e in unique))}
    resolutions = load_resolutions()

    def line_tier(url):
        if url in playable:
            return 0  # 测活通过
        if url in perm_urls:
            return 1  # 永久保底
        return 2      # 失活 / 降权 / 未知

    def line_rank(url):
        """测速分 + 分辨率加权：速度优先，只在接近速度时挑高分辨率。"""
        return speeds.get(url, 999.0) + res_penalty(url, resolutions)

    def full_sort_key(e):
        is_shaanxi = e["group"] == "陕西频道"
        sort_name = cn_digit_normalize(e["name"]) if is_shaanxi else e["name"]
        return (group_rank(e["group"]), pin_map.get(e["name"], len(pin_map)),
                seq_map.get(e["group"], {}).get(e["name"], 10**6),
                shaanxi_tier(e["name"]) if is_shaanxi else 0,
                natural_key(sort_name), line_tier(e["url"]),
                line_rank(e["url"]), speeds.get(e["url"], 999.0),
                -res_height(e["url"], resolutions), order[e["name"]])

    full = sorted(unique, key=full_sort_key)

    # 精简版：每频道 2 条线路 = 测活通过中最优第 1 条（优先公网）+ 永久保底最优 1 条，
    # 某一侧缺失时按完整版顺序补齐到最多 2 条（full 已按速度与分辨率加权排好，下列选择自动沿用）
    by_name_full = defaultdict(list)
    for e in full:
        by_name_full[e["name"]].append(e)
    lite = []
    best = {}
    for name, items in by_name_full.items():
        chosen = []
        seen = set()
        live_ok = [e for e in items if e["url"] in playable]
        first = next((e for e in live_ok if e["url"] not in perm_urls), None)
        if first is None and live_ok:
            first = live_ok[0]
        if first is None:
            first = next((e for e in items if e["url"] not in perm_urls), None)
        if first is None and items:
            first = items[0]
        if first is not None:
            chosen.append(first)
            seen.add(first["url"])
        perm_pick = next((e for e in items if e["url"] in perm_urls and e["url"] not in seen), None)
        if perm_pick is not None:
            chosen.append(perm_pick)
            seen.add(perm_pick["url"])
        for e in items:
            if len(chosen) >= 2:
                break
            if e["url"] not in seen:
                chosen.append(e)
                seen.add(e["url"])
        best[name] = chosen[0] if chosen else None
        lite.extend(chosen)

    # 保底版：只包含永久保底线路（陕西频道及同 IP 段/域名），可单独访问
    logo_by_url = {e["url"]: e["logo"] for e in unique}
    for e in permanent:
        e["logo"] = logo_by_url.get(e["url"], match_logo(e["name"], logo_index))
    permanent_full = sorted(permanent, key=full_sort_key)

    (SITE / "live.m3u").write_text(render_m3u(full), encoding="utf-8", newline="\n")
    (SITE / "lite.m3u").write_text(render_m3u(lite), encoding="utf-8", newline="\n")
    (SITE / "permanent.m3u").write_text(render_m3u(permanent_full), encoding="utf-8", newline="\n")
    (SITE / "live.txt").write_text(render_txt(full), encoding="utf-8", newline="\n")
    (SITE / "lite.txt").write_text(render_txt(lite), encoding="utf-8", newline="\n")
    (SITE / "permanent.txt").write_text(render_txt(permanent_full), encoding="utf-8", newline="\n")

    groups = Counter(e["group"] for e in full)
    groups = sorted(groups.items(), key=lambda x: (group_rank(x[0]), -x[1]))
    stats = OrderedDict(
        generated_at=datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        source=" | ".join(load_source_urls()),
        streams=len(full),
        channels=len(best),
        groups=len(groups),
        logo_coverage=round(sum(1 for e in full if e["logo"]) / max(1, len(full)) * 100),
        permanent_streams=len(permanent_full),
    )
    (SITE / "stats.json").write_text(
        json.dumps({"stats": stats, "groups": groups}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (SITE / "index.html").write_text(render_index(stats, groups), encoding="utf-8", newline="\n")

    log(f"完成：{stats['streams']} 条线路 / {stats['channels']} 个频道 / 台标覆盖 {stats['logo_coverage']}%")
    log(f"输出目录：{SITE}")


if __name__ == "__main__":
    main()
