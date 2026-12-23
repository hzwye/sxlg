#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测速：用 curl Range 请求测 site/live.m3u 每条线路的首字节响应时间（TTFB），
结果写入 speed_scores.json，build.py 按分数把同频道最快的线路排在第 1 个。

用法：
    python scripts/speed_test.py                      # 默认并发 25、超时 10s
    python scripts/speed_test.py --workers 30 --timeout 8
"""

import argparse
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
M3U_FILE = ROOT / "site" / "live.m3u"
SCORES_FILE = SCRIPTS / "speed_scores.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
FAIL = 999.0


def collect_urls():
    if not M3U_FILE.exists():
        raise SystemExit("找不到 site/live.m3u，请先运行 build.py")
    urls = []
    for line in M3U_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and re.match(r"^https?://", line):
            urls.append(line)
    return list(dict.fromkeys(urls))


def probe(url, timeout):
    """返回 (url, ttfb秒, http_code)。只取前 512 字节，TTFB 反映起播速度。"""
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-o", os.devnull, "-k",
             "-w", "%{http_code}\t%{time_starttransfer}\t%{time_total}",
             "--max-time", str(timeout), "-r", "0-511", "-A", UA, url],
            capture_output=True, text=True, timeout=timeout + 4,
        )
        parts = proc.stdout.strip().split("\t")
        code = parts[0] if parts else "ERR"
        ttfb = float(parts[1]) if len(parts) > 1 else FAIL
        if code in ("200", "206", "416") and 0 <= ttfb < FAIL:
            return url, round(ttfb, 3), code
        return url, FAIL, code or "ERR"
    except Exception:  # noqa: BLE001
        return url, FAIL, "ERR"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=25, help="并发数，默认 25")
    ap.add_argument("--timeout", type=int, default=10, help="单条超时秒数，默认 10")
    args = ap.parse_args()

    urls = collect_urls()
    print(f"[speed] 待测速 {len(urls)} 条线路，并发 {args.workers}，超时 {args.timeout}s", flush=True)

    scores = {}
    if SCORES_FILE.exists():
        try:
            scores = json.loads(SCORES_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            scores = {}
    ok_count = 0
    done = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(probe, u, args.timeout): u for u in urls}
        for fut in as_completed(futures):
            url, ttfb, code = fut.result()
            done += 1
            scores[url] = ttfb
            if ttfb < FAIL:
                ok_count += 1
            if done % 150 == 0:
                print(f"[speed] 进度 {done}/{len(urls)}，成功 {ok_count}", flush=True)

    SCORES_FILE.write_text(json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8")
    fast = sorted(v for v in scores.values() if v < FAIL)
    avg = round(sum(fast) / len(fast), 3) if fast else 0
    print(
        f"[speed] 完成：成功 {ok_count}/{len(urls)}，失败 {len(urls) - ok_count}，"
        f"平均首字节 {avg}s，耗时 {round(time.time() - t0, 1)}s",
        flush=True,
    )
    print(f"[speed] 已写入 {SCORES_FILE.name}，下一步：python scripts/build.py", flush=True)


if __name__ == "__main__":
    main()
