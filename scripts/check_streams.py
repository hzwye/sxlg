#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测活：检测 source_cache.m3u 里的线路，把打不开的写入 dead_urls.json 黑名单。

用法：
    python scripts/check_streams.py                       # 测全部（直接判定，兼容旧用法）
    python scripts/check_streams.py --confirm --retries 2 # 定时全测：连续两轮 + 连续两周期失败才拉黑
    python scripts/check_streams.py --confirm --dry-run   # 只统计，不写文件
    python scripts/check_streams.py --workers 60 --timeout 10

说明：
  - 先取前 4096 字节做首包探测（记录 TTFB 首字节时间），HTTP 200/206/416 算通；
    对 HLS(.m3u8) 进一步解析出首个分片地址并实际下载一次，分片失效也判为不可用，
    避免「首包快但播不了」的线路被误判为可用并排到最前。
  - 测活同时刷新 speed_scores.json（{url: TTFB秒}），随黑名单一起提交，
    使 build.py 的线路排序与 lite 选线基于最新探测结果。
  - 部分源有防盗链/仅内网可用，从测活机失败不代表真失效，因此 --confirm 模式默认
    只放行恢复、不自动剔除：测活成功的线路立即从 dead 移出，使恢复的频道尽快回到订阅；
    首次失败的线路只记入 _candidates 供人工核对，不自动拉黑线上线路。
    如需自动剔除，可额外传 --auto-remove（连续两个周期均失败才正式拉黑）。
  - _keep（救回白名单）、manual_dead（手动永久屏蔽）、permanent.m3u（保底线路）始终受保护。
  - 黑名单生成后，build.py 会自动跳过其中的线路。
"""

import argparse
import collections
import html
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
M3U_FILE = SCRIPTS / "source_cache.m3u"  # 用本地缓存作为检测源，避免重复联网
BLACKLIST = SCRIPTS / "dead_urls.json"
SPEED_FILE = SCRIPTS / "speed_scores.json"  # 线路首字节响应时间（秒），越小越快
PERMANENT = SCRIPTS / "permanent.m3u"  # 永久保底线路（陕西频道），不参与测活/黑名单

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
FAIL = 999.0
META_MARK = b"\n__META__"


def collect_urls(src):
    if not src.exists():
        raise SystemExit(f"找不到 {src.name}，请先运行 build.py")
    urls = []
    ua_map = {}
    pending_ua = ""
    for line in src.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            m = re.search(r'http-user-agent="([^"]*)"', line)
            pending_ua = m.group(1) if m else ""
        elif line and not line.startswith("#") and re.match(r"^https?://", line):
            urls.append(line)
            if pending_ua:
                ua_map[line] = html.unescape(pending_ua)
            pending_ua = ""
    return list(dict.fromkeys(urls)), ua_map


def curl_fetch(url, timeout, ua=None):
    """取前 4096 字节，返回 (http_code, body_bytes, ttfb秒, 最终URL)；失败返回 None。"""
    cmd = [
        "curl", "-sS", "-L", "--max-redirs", "3", "-k",
        "--max-time", str(timeout), "-r", "0-4095",
        "-A", ua or UA,
        "-w", "\n__META__%{http_code}__%{time_starttransfer}__%{url_effective}__END__",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 4)
    except Exception:  # noqa: BLE001
        return None
    raw = proc.stdout
    idx = raw.rfind(META_MARK)
    if idx < 0:
        return None
    body = raw[:idx]
    meta = raw[idx + len(META_MARK):].decode("utf-8", "replace")
    m = re.match(r"(\d+)__([\d.]+)__(.*)__END__\s*$", meta, re.S)
    if not m:
        return None
    try:
        ttfb = float(m.group(2))
    except ValueError:
        ttfb = FAIL
    return m.group(1), body, ttfb, m.group(3).strip()


def is_html_error(body):
    head = body[:300].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<script")) or b"<html" in head[:200]


def first_playlist_url(body, base_url):
    """返回 (下一个媒体URL, 是否主播放列表)。"""
    lines = body.decode("utf-8", "replace").splitlines()
    variant = any(line.strip().startswith("#EXT-X-STREAM-INF") for line in lines)
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        return urljoin(base_url, s), variant
    return None, variant


def check(url, timeout, ua=None):
    """返回 (url, ok, reason, ttfb秒)。HLS 额外验证首个分片是否可下载。"""
    res = curl_fetch(url, timeout, ua)
    if not res:
        return url, False, "ERR", FAIL
    code, body, ttfb, final_url = res
    if code not in ("200", "206", "416"):  # 416=资源存在但不支持 Range
        return url, False, f"HTTP {code or 'ERR'}", FAIL
    if is_html_error(body):
        return url, False, "HTML error", FAIL
    if code != "416" and not body.strip():
        return url, False, "empty body", FAIL

    is_hls = ".m3u8" in url.lower() or body.lstrip().startswith(b"#EXTM3U")
    if not is_hls:
        return url, True, f"HTTP {code} TTFB {ttfb:.3f}s", ttfb

    # HLS：若为主播放列表，先向下解析到媒体播放列表，再实测第 1 个分片
    cur_url, cur_body, seg = final_url, body, None
    for _ in range(3):
        seg, variant = first_playlist_url(cur_body, cur_url)
        if not seg:
            return url, False, "empty playlist", FAIL
        if not variant:
            break
        sub = curl_fetch(seg, timeout, ua)
        if not sub or sub[0] not in ("200", "206", "416") or is_html_error(sub[1]):
            return url, False, f"variant HTTP {sub[0] if sub else 'ERR'}", FAIL
        cur_url, cur_body = sub[3], sub[1]
    seg = urljoin(cur_url, seg)
    sres = curl_fetch(seg, timeout, ua)
    if not sres:
        return url, False, "segment ERR", FAIL
    scode, sbody = sres[0], sres[1]
    if scode not in ("200", "206", "416"):
        return url, False, f"segment HTTP {scode}", FAIL
    if scode != "416" and (not sbody or is_html_error(sbody)):
        return url, False, "segment empty/HTML", FAIL
    return url, True, f"HTTP {code} TTFB {ttfb:.3f}s segment OK", ttfb


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=40, help="并发数，默认 40")
    ap.add_argument("--timeout", type=int, default=8, help="单条超时秒数，默认 8")
    ap.add_argument("--source", default="cache", help="检测源：cache=source_cache.m3u，site=site/live.m3u")
    ap.add_argument("--retries", type=int, default=1, help="检测轮数，只有每一轮都失败才计为失败，默认 1")
    ap.add_argument("--confirm", action="store_true", help="保守模式：自动放行恢复，首次失败只记候选")
    ap.add_argument("--auto-remove", action="store_true", help="配合 --confirm 使用：连续两周期失败才正式拉黑")
    ap.add_argument("--dry-run", action="store_true", help="只输出统计，不写回文件")
    args = ap.parse_args()

    src = SCRIPTS / "source_cache.m3u" if args.source == "cache" else ROOT / "site" / "live.m3u"
    urls, ua_map = collect_urls(src)
    # 补充源同样参与测活与测速（首次失败只进候选，连续两周期失败才拉黑）
    extra_file = SCRIPTS / "extra_sources.m3u"
    if args.source == "cache" and extra_file.exists():
        extra_urls, extra_ua = collect_urls(extra_file)
        seen = set(urls)
        added = 0
        for u in extra_urls:
            if u not in seen:
                seen.add(u)
                urls.append(u)
                added += 1
        for u, v in extra_ua.items():
            if u not in ua_map:
                ua_map[u] = v
        print(f"[check] 并入补充源 {added} 条线路（{extra_file.name}）", flush=True)
    perm = set(collect_urls(PERMANENT)[0]) if PERMANENT.exists() else set()
    if perm:
        urls = [u for u in urls if u not in perm]
    print(f"[check] 待检测 {len(urls)} 条线路（源 {src.name}，跳过永久保底 {len(perm)} 条），"
          f"并发 {args.workers}，超时 {args.timeout}s，重试 {args.retries} 轮，HLS 首分片实测开启", flush=True)

    speed_map = {}
    playable_urls = set()
    dead = set(urls)
    for rnd in range(1, args.retries + 1):
        todo = sorted(dead)
        dead = []
        done = 0
        reasons = collections.Counter()
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(check, u, args.timeout, ua_map.get(u)): u for u in todo}
            for fut in as_completed(futures):
                url, ok, reason, ttfb = fut.result()
                done += 1
                speed_map[url] = ttfb if ok else FAIL
                if ok:
                    playable_urls.add(url)
                else:
                    playable_urls.discard(url)
                    dead.append(url)
                    reasons[reason.split(" ")[0]] += 1
                if done % 200 == 0:
                    print(f"[check] 第 {rnd} 轮 进度 {done}/{len(todo)}，仍失效 {len(dead)}", flush=True)
        print(f"[check] 第 {rnd} 轮结束：剩余失效 {len(dead)} / {len(todo)}；"
              f"原因 {dict(reasons.most_common(6))}", flush=True)
        if not dead:
            break

    # 读取旧配置：_keep 救回、manual_dead 用户手动永久屏蔽、_candidates 上周期待确认失效
    keep = set()
    manual_dead = set()
    candidates = set()
    old_dead = set()
    if BLACKLIST.exists():
        try:
            old = json.loads(BLACKLIST.read_text(encoding="utf-8"))
            keep = set(old.get("_keep", []))
            manual_dead = set(old.get("manual_dead", []))
            candidates = set(old.get("_candidates", []))
            old_dead = set(old.get("dead", []))
        except Exception:  # noqa: BLE001
            pass

    failed = set(dead) - keep - perm
    if args.confirm:
        # 默认只放行恢复、不自动拉黑新增失败；--auto-remove 才启用两周期确认剔除
        base = (failed & candidates) if args.auto_remove else set()
        confirmed = ((failed & old_dead) | base | manual_dead) - keep - perm
        next_candidates = (failed - confirmed) & set(urls)
        dead = sorted(confirmed)
    else:
        dead = sorted((failed | manual_dead) - keep - perm)
        next_candidates = set()

    recovered = len(old_dead - set(dead))
    print(f"[check] 本轮失败 {len(failed)} / {len(urls)}；待确认候选 {len(next_candidates)}；"
          f"正式失效 {len(dead)}（较上版 {len(dead) - len(old_dead):+d}，恢复 {recovered}）", flush=True)

    if args.dry_run:
        print("[check] dry-run 模式，未写回文件", flush=True)
        return

    data = {
        "_说明": "测活失败的线路黑名单，build.py 自动跳过。误杀的移到 _keep 救回；手动要屏蔽的放进 manual_dead，测活不会冲掉。_playable 为本轮测活验证可播的线路（HLS 含首分片实测），build.py 完整版排序时优先置前。",
        "_keep": sorted(keep),
        "manual_dead": sorted(manual_dead),
        "dead": dead,
        "_playable": sorted(playable_urls),
    }
    if args.confirm:
        data["_candidates"] = sorted(next_candidates)
        data["_说明"] += (" _candidates 为测活失败的待人工核对线路，不自动拉黑；测活成功的立即移出 dead。"
                          if not args.auto_remove else
                          " _candidates 为首次测活失败的待确认线路，连续两个周期均失败才正式拉黑；测活成功的立即移出 dead。")
    BLACKLIST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 刷新测速分数（保留未参与测活的 permanent 历史记录）
    scores = {}
    if SPEED_FILE.exists():
        try:
            scores = json.loads(SPEED_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    scores.update(speed_map)
    SPEED_FILE.write_text(json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(v < FAIL for v in speed_map.values())
    print(f"[check] 完成：失效 {len(dead)} / {len(urls)}，测速可用 {ok} 条，"
          f"已写入 {BLACKLIST.name} 与 {SPEED_FILE.name}", flush=True)
    print(f"[check] 下一步：运行 python scripts/build.py 重新生成订阅", flush=True)


if __name__ == "__main__":
    main()
