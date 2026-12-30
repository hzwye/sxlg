#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测活：检测 source_cache.m3u 里的线路，把打不开的写入 dead_urls.json 黑名单。

用法：
    python scripts/check_streams.py                       # 测全部（直接判定，兼容旧用法）
    python scripts/check_streams.py --confirm --retries 2 # 定时全测：连续两轮 + 连续两周期失败才拉黑
    python scripts/check_streams.py --confirm --dry-run   # 只统计，不写文件
    python scripts/check_streams.py --workers 60 --timeout 10

说明：
  - 只发 Range 请求取前 512 字节，不下载完整流，省流量。
  - 部分源有防盗链/仅内网可用，从测活机失败不代表真失效，因此 --confirm 模式默认
    只放行恢复、不自动剔除：测活成功的线路立即从 dead 移出，使恢复的频道尽快回到订阅；
    首次失败的线路只记入 _candidates 供人工核对，不自动拉黑线上线路。
    如需自动剔除，可额外传 --auto-remove（连续两个周期均失败才正式拉黑）。
  - _keep（救回白名单）、manual_dead（手动永久屏蔽）、permanent.m3u（保底线路）始终受保护。
  - 黑名单生成后，build.py 会自动跳过其中的线路。
"""

import argparse
import html
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
M3U_FILE = SCRIPTS / "source_cache.m3u"  # 用本地缓存作为检测源，避免重复联网
BLACKLIST = SCRIPTS / "dead_urls.json"
PERMANENT = SCRIPTS / "permanent.m3u"  # 永久保底线路（陕西频道），不参与测活/黑名单

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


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


def check(url, timeout, ua=None):
    """返回 (url, ok, reason)。用 curl 探测（比 urllib 更少被网络策略拦截）。"""
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-L", "--max-redirs", "3", "-o", os.devnull, "-w", "%{http_code}", "-k",
             "--max-time", str(timeout), "-r", "0-511",
             "-A", ua or UA, url],
            capture_output=True, text=True, timeout=timeout + 4,
        )
        code = proc.stdout.strip()
        if code in ("200", "206", "416"):  # 416=资源存在但不支持 Range
            return url, True, f"HTTP {code}"
        return url, False, f"HTTP {code or 'ERR'}"
    except Exception as e:  # noqa: BLE001
        return url, False, type(e).__name__


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=40, help="并发数，默认 40")
    ap.add_argument("--timeout", type=int, default=8, help="单条超时秒数，默认 8")
    ap.add_argument("--source", default="cache", help="检测源：cache=source_cache.m3u，site=site/live.m3u")
    ap.add_argument("--retries", type=int, default=1, help="检测轮数，只有每一轮都失败才计为失败，默认 1")
    ap.add_argument("--confirm", action="store_true", help="保守模式：自动放行恢复，首次失败只记候选")
    ap.add_argument("--auto-remove", action="store_true", help="配合 --confirm 使用：连续两周期失败才正式拉黑")
    ap.add_argument("--dry-run", action="store_true", help="只输出统计，不写回 dead_urls.json")
    args = ap.parse_args()

    src = SCRIPTS / "source_cache.m3u" if args.source == "cache" else ROOT / "site" / "live.m3u"
    urls, ua_map = collect_urls(src)
    perm = set(collect_urls(PERMANENT)[0]) if PERMANENT.exists() else set()
    if perm:
        urls = [u for u in urls if u not in perm]
    print(f"[check] 待检测 {len(urls)} 条线路（源 {src.name}，跳过永久保底 {len(perm)} 条），并发 {args.workers}，超时 {args.timeout}s，重试 {args.retries} 轮", flush=True)

    dead = set(urls)
    for rnd in range(1, args.retries + 1):
        todo = sorted(dead)
        dead = []
        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(check, u, args.timeout, ua_map.get(u)): u for u in todo}
            for fut in as_completed(futures):
                url, ok, reason = fut.result()
                done += 1
                if not ok:
                    dead.append(url)
                if done % 200 == 0:
                    print(f"[check] 第 {rnd} 轮 进度 {done}/{len(todo)}，仍失效 {len(dead)}", flush=True)
        print(f"[check] 第 {rnd} 轮结束：剩余失效 {len(dead)} / {len(todo)}", flush=True)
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
        "_说明": "测活失败的线路黑名单，build.py 自动跳过。误杀的移到 _keep 救回；手动要屏蔽的放进 manual_dead，测活不会冲掉。",
        "_keep": sorted(keep),
        "manual_dead": sorted(manual_dead),
        "dead": dead,
    }
    if args.confirm:
        data["_candidates"] = sorted(next_candidates)
        data["_说明"] += (" _candidates 为测活失败的待人工核对线路，不自动拉黑；测活成功的立即移出 dead。"
                          if not args.auto_remove else
                          " _candidates 为首次测活失败的待确认线路，连续两个周期均失败才正式拉黑；测活成功的立即移出 dead。")
    BLACKLIST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[check] 完成：失效 {len(dead)} / {len(urls)}，已写入 {BLACKLIST.name}", flush=True)
    print(f"[check] 下一步：运行 python scripts/build.py 重新生成订阅", flush=True)


if __name__ == "__main__":
    main()
