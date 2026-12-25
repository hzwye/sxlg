#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时抓取公开清单，按永久保底网段规则自动补充 scripts/extra_sources.m3u。

用法：
    python scripts/update_extra.py            # 抓取并只增不减地合并
    python scripts/update_extra.py --dry-run  # 只统计，不写文件
    python scripts/update_extra.py --max-new 200

设计原则：
    - 只增不减：不删除现有任何线路，避免误伤保底频道。
    - 严格筛选：只接受命中 permanent_hosts.json 同 IP 段/域名的线路。
    - 名称对齐：优先复用现有补充源/保底表/缓存中的标准频道名与分组；
      未识别节目 ID 的新线路要求中文频道名，归入「陕西IPTV专区」并受单次上限约束。
    - 单点容错：单个清单失败不影响其他清单，成功数过少时放弃本次更新。
"""

import argparse
import concurrent.futures
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build as B  # noqa: E402

SCRIPTS = B.SCRIPTS
EXTRA_FILE = SCRIPTS / "extra_sources.m3u"
PUBLIC_FILE = SCRIPTS / "public_sources.json"
MIN_OK_SOURCES = 3
TIMEOUT = 25
UA = "Mozilla/5.0 (compatible; IPTVBuilder/1.0)"
UNKNOWN_GROUP = "陕西IPTV专区"


def log(msg):
    print(f"[update_extra] {msg}", flush=True)


def set_output(changed):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


def fetch_one(url):
    try:
        safe_url = urllib.parse.quote(url, safe=":/?&=%#@+~[]")
        req = urllib.request.Request(safe_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
        for enc in ("utf-8-sig", "gb18030"):
            try:
                return url, raw.decode(enc), None
            except UnicodeDecodeError:
                continue
        return url, None, "解码失败"
    except Exception as exc:  # noqa: BLE001
        return url, None, str(exc)[:120]


def clean_entry_url(url):
    """公开清单常用 url1#url2#url3 表示主备线路；只取第一段，避免把多地址拼成一条无效 URL。"""
    return B.clean_url(url.split("#", 1)[0])


def parse_txt(text):
    """解析 #genre# 分组格式的 TXT 订阅。"""
    entries = []
    group = "未分组"
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#genre#"):
            group = line.split("#genre#", 1)[1].strip() or "未分组"
            continue
        if line.startswith("#EXTM3U") or line.startswith("#EXTINF"):
            continue
        if "," not in line:
            continue
        name, url_part = line.rsplit(",", 1)
        ua = ""
        url = url_part.strip()
        if "|User-Agent=" in url:
            url, ua = url.split("|User-Agent=", 1)
        url = clean_entry_url(url)
        if not url:
            continue
        name = name.strip()
        entries.append({"name": name, "display": name, "group": group, "ua": ua.strip(), "url": url})
    return entries


def parse_any(text):
    if "#EXTINF" in text:
        return B.parse_m3u(text)
    return parse_txt(text)


def program_id(url):
    m = re.search(r"/PLTV/\d+/224/(\d+)/", url)
    return m.group(1) if m else ""


def load_refs():
    """从现有补充源、保底表与本地缓存建立 URL/节目ID -> 标准(频道名, 分组, UA) 映射。"""
    by_url = {}
    by_pid = {}
    for path in (EXTRA_FILE, B.PERMANENT_FILE, B.CACHE_FILE):
        if not path.exists():
            continue
        for e in B.parse_m3u(path.read_text(encoding="utf-8")):
            ref = (e["name"], e["group"], e.get("ua", ""))
            by_url[e["url"]] = ref
            pid = program_id(e["url"])
            if pid:
                by_pid[pid] = ref
    return by_url, by_pid


def format_lines(entries):
    lines = []
    for e in entries:
        attrs = f'-1 tvg-name="{B.esc(e["name"])}"'
        if e.get("logo"):
            attrs += f' tvg-logo="{B.esc(e["logo"])}"'
        attrs += f' group-title="{B.esc(e["group"])}"'
        if e.get("ua"):
            attrs += f' http-user-agent="{B.esc(e["ua"])}"'
        lines.append(f"#EXTINF:{attrs},{B.esc(e['display'])}")
        lines.append(e["url"])
    return lines


def main():
    ap = argparse.ArgumentParser(description="抓取公开清单并只增不减地补充 extra_sources.m3u")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    ap.add_argument("--max-new", type=int, default=300, help="单次最多新增条数，防止异常清单灌入")
    args = ap.parse_args()

    data = json.loads(PUBLIC_FILE.read_text(encoding="utf-8"))
    urls = [u for u in data.get("urls", []) if isinstance(u, str) and u.startswith("http")]
    if not urls:
        log("public_sources.json 中没有配置公开清单 URL")
        return 1
    log(f"开始抓取 {len(urls)} 个公开清单")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch_one, urls))
    ok = [(u, t) for u, t, err in results if t]
    for u, t, err in results:
        if err:
            log(f"抓取失败：{u} ({err})")
    log(f"抓取成功 {len(ok)}/{len(urls)} 个清单")
    if len(ok) < MIN_OK_SOURCES:
        log(f"成功清单少于 {MIN_OK_SOURCES} 个，放弃本次更新")
        return 1

    hosts = B.load_permanent_hosts()
    keep = B.load_channel_filter()
    rules = B.load_group_rules()
    hidden = B.load_hidden_channels(rules)
    by_url, by_pid = load_refs()

    existing = B.parse_m3u(EXTRA_FILE.read_text(encoding="utf-8")) if EXTRA_FILE.exists() else []
    known_keys = {(e["name"], e["url"]) for e in existing}
    known_urls = {e["url"] for e in existing}
    if B.PERMANENT_FILE.exists():
        for e in B.parse_m3u(B.PERMANENT_FILE.read_text(encoding="utf-8")):
            known_urls.add(e["url"])

    hits = 0
    seen = set()
    added = []
    for url, text in ok:
        for e in parse_any(text):
            e["url"] = clean_entry_url(e["url"])
            if not e["url"]:
                continue
            if B.norm(e["name"]) in hidden:
                continue
            if not B.match_permanent_host(e["url"], hosts):
                continue
            if B.is_garbled(e["name"], e["display"], keep):
                continue
            hits += 1
            pid = program_id(e["url"])
            ref = by_url.get(e["url"]) or (by_pid.get(pid) if pid else None)
            if ref:
                name, group, ua = ref
                display = name
                if not e.get("ua"):
                    e["ua"] = ua
            else:
                if not re.search(r"[\u4e00-\u9fff]", e["display"]):
                    continue
                name = e["name"]
                display = e["display"]
                normalized = B.apply_group_rules(
                    [{"name": name, "display": display, "group": UNKNOWN_GROUP,
                      "ua": e.get("ua", ""), "url": e["url"]}],
                    rules,
                )
                if not normalized:
                    continue
                name = normalized[0]["name"]
                display = normalized[0]["display"]
                group = normalized[0]["group"]
            e["name"] = name
            e["display"] = display
            e["group"] = group
            if B.norm(name) in hidden:
                continue
            key = (name, e["url"])
            if e["url"] in known_urls or key in known_keys or key in seen:
                continue
            seen.add(key)
            added.append(e)
            if len(added) >= args.max_new:
                break
        if len(added) >= args.max_new:
            break
    log(f"命中保底网段且非乱码：{hits} 条（去重后候选 {len(seen)} 条）")

    log(f"新增 {len(added)} 条；补充源现有 {len(existing)} 条 -> {len(existing) + len(added)} 条")
    if not added:
        set_output(False)
        return 0
    if args.dry_run:
        log("dry-run，未写文件")
        set_output(False)
        return 0

    lines = [ln for ln in EXTRA_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()] if EXTRA_FILE.exists() else []
    if not lines or not lines[0].startswith("#EXTM3U"):
        lines.insert(0, "#EXTM3U")
    lines.extend(format_lines(added))
    EXTRA_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    log(f"已写入 {EXTRA_FILE.name}")
    set_output(True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
