#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集线路视频分辨率，生成 scripts/resolutions.json 供 build.py 排序与 lite 选线使用。

三路信号融合（优先级从高到低）：
  1) ffmpeg 实测：直接读直播流头部，解析 Video 流宽高（覆盖 TS / FLV / MP4 / HLS 分片）
  2) HLS 主播放列表：#EXT-X-STREAM-INF 的 RESOLUTION 字段（取最高变体）
  3) URL 中的分辨率标识：4K / 1080p / 720p / HD / 1920x1080 等

已采集结果会保留；本轮未解析到时沿用旧值，避免网络抖动导致排序跳变。
若运行环境没有 ffmpeg，自动降级为 (2)+(3)，不会使工作流失败。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
DEAD_FILE = SCRIPTS / "dead_urls.json"
PERM_FILE = SCRIPTS / "permanent.m3u"
RES_FILE = SCRIPTS / "resolutions.json"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
SRC_RANK = {"tag": 1, "master": 2, "ffmpeg": 3}
WH_RE = re.compile(r"(?<![0-9])(\d{3,4})\s*[x*X×]\s*(\d{3,4})(?![0-9])")
FFMPEG_WH_RE = re.compile(r"Video:[^\n]*?(\d{3,4})x(\d{3,4})")
MASTER_RES_RE = re.compile(r"RESOLUTION=(\d{3,4})x(\d{3,4})", re.I)

TAG_RULES = [
    (re.compile(r"(?<![a-z0-9])(?:8k|4320p|uhd8k)(?![a-z0-9])", re.I), 2160),
    (re.compile(r"(?<![a-z0-9])(?:4k|2160p|uhd)(?![a-z0-9])", re.I), 2160),
    (re.compile(r"(?<![a-z0-9])(?:1080p|1080i|fhd|全高清)(?![a-z0-9])", re.I), 1080),
    (re.compile(r"(?<![a-z0-9])(?:720p|720i|高清)(?![a-z0-9])", re.I), 720),
    (re.compile(r"(?<![a-z0-9])576[pi]?(?![a-z0-9])", re.I), 576),
    (re.compile(r"(?<![a-z0-9])480[pi]?(?![a-z0-9])", re.I), 480),
    (re.compile(r"(?<![a-z0-9])360p(?![a-z0-9])", re.I), 360),
    (re.compile(r"(?<![a-z0-9])hd(?![a-z0-9])", re.I), 720),
    (re.compile(r"(?<![a-z0-9])sd(?![a-z0-9])", re.I), 480),
]


def norm_res(w, h):
    """规整常见编码对齐尺寸，例如 1920x1088 -> 1920x1080。"""
    w, h = int(w), int(h)
    if not (320 <= w <= 7680 and 180 <= h <= 4320 and w >= h):
        return None
    if w == 1920 and 1080 <= h <= 1090:
        h = 1080
    elif w == 1280 and 720 <= h <= 736:
        h = 720
    elif w == 3840 and 2160 <= h <= 2200:
        h = 2160
    return w, h


def tag_resolution(url):
    """从 URL 中识别分辨率标识，返回 (w, h) 或 None。"""
    for m in WH_RE.finditer(url):
        r = norm_res(m.group(1), m.group(2))
        if r:
            return r
    for pat, h in TAG_RULES:
        if pat.search(url):
            w = round(h * 16 / 9)
            return w, h
    return None


def curl_head(url, timeout=7):
    cmd = ["curl", "-sS", "-L", "--max-redirs", "3", "-k",
           "--max-time", str(timeout), "-A", UA, "-r", "0-4095", url]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout + 3).stdout
    except Exception:  # noqa: BLE001
        return b""


def master_resolution(url):
    """HLS 主播放列表取最高分辨率变体；媒体播放列表返回 None。"""
    body = curl_head(url)
    if not body or b"#EXT-X-STREAM-INF" not in body:
        return None
    txt = body.decode("utf-8", "replace")
    best = None
    lines = txt.splitlines()
    for i, line in enumerate(lines):
        if not line.strip().startswith("#EXT-X-STREAM-INF"):
            continue
        m = MASTER_RES_RE.search(line)
        if not m:
            continue
        r = norm_res(m.group(1), m.group(2))
        if not r:
            continue
        if best is None or r[1] > best[1]:
            best = r
    return best


def find_ffmpeg():
    env = os.environ.get("FFMPEG_BIN")
    if env and Path(env).is_file():
        return env
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg  # noqa: PLC0415
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def ffmpeg_resolution(exe, url, timeout=7):
    """用 ffmpeg 只读探测流头部，返回 (w, h) 或 None。"""
    cmd = [exe, "-hide_banner", "-rw_timeout", str(timeout * 1000 * 1000),
           "-probesize", "800000", "-analyzeduration", "3000000", "-i", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout + 3)
    except Exception:  # noqa: BLE001
        return None
    best = None
    for m in FFMPEG_WH_RE.finditer(proc.stderr):
        r = norm_res(m.group(1), m.group(2))
        if r and (best is None or r[1] > best[1]):
            best = r
    return best


def collect_urls():
    urls, ua_map = [], {}
    if DEAD_FILE.exists():
        try:
            data = json.loads(DEAD_FILE.read_text(encoding="utf-8"))
            for u in data.get("_playable", []):
                if isinstance(u, str) and u.startswith("http"):
                    urls.append(u)
        except Exception:  # noqa: BLE001
            pass
    if PERM_FILE.exists():
        pending_ua = ""
        for line in PERM_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("#EXTINF"):
                pending_ua = ""
                m = re.search(r'http-user-agent="([^"]*)"', line)
                if m:
                    pending_ua = m.group(1).replace("&amp;", "&")
            elif line.startswith("http"):
                u = line.strip()
                if u not in urls:
                    urls.append(u)
                if pending_ua:
                    ua_map[u] = pending_ua
    return list(dict.fromkeys(urls)), ua_map


def load_old():
    if not RES_FILE.exists():
        return {}
    try:
        data = json.loads(RES_FILE.read_text(encoding="utf-8"))
        items = data.get("urls", data) if isinstance(data, dict) else {}
        out = {}
        for u, v in items.items():
            if not isinstance(v, dict):
                continue
            r = norm_res(v.get("w", 0), v.get("h", 0))
            if r:
                out[u] = {"w": r[0], "h": r[1], "src": v.get("src", "old")}
        return out
    except Exception:  # noqa: BLE001
        return {}


def probe_one(url, exe, timeout):
    """返回 (url, (w,h), src) 或 (url, None, '')。"""
    if exe:
        r = ffmpeg_resolution(exe, url, timeout)
        if r:
            return url, r, "ffmpeg"
    r = master_resolution(url)
    if r:
        return url, r, "master"
    r = tag_resolution(url)
    if r:
        return url, r, "tag"
    return url, None, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=60)
    ap.add_argument("--timeout", type=int, default=7)
    ap.add_argument("--limit", type=int, default=0, help="仅扫描前 N 条，用于本地抽样")
    args = ap.parse_args()

    urls, _ = collect_urls()
    if args.limit:
        urls = urls[:args.limit]
    exe = find_ffmpeg()
    old = load_old()
    print(f"[res] 待探测 {len(urls)} 条线路，ffmpeg={'启用 ' + Path(exe).name if exe else '未找到（降级 master+URL标签）'}，"
          f"并发 {args.workers}，超时 {args.timeout}s", flush=True)

    result = dict(old)
    stats = {"ffmpeg": 0, "master": 0, "tag": 0, "old": 0, "miss": 0}
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(probe_one, u, exe, args.timeout): u for u in urls}
        for fut in as_completed(futs):
            url, res, src = fut.result()
            done += 1
            prev = result.get(url)
            if res:
                rank = SRC_RANK[src]
                if prev is None or rank >= SRC_RANK.get(prev.get("src", ""), 0):
                    result[url] = {"w": res[0], "h": res[1], "src": src}
                    stats[src] += 1
                else:
                    stats["old"] += 1
            else:
                if prev:
                    stats["old"] += 1
                else:
                    stats["miss"] += 1
            if done % 300 == 0:
                print(f"[res] 进度 {done}/{len(urls)}，已识别 {sum(stats[k] for k in ('ffmpeg','master','tag'))} 条",
                      flush=True)
    # 清理旧值中已不在可播/保底范围内的 URL，避免文件无限膨胀
    keep_set = set(urls)
    result = {u: v for u, v in result.items() if u in keep_set}

    out = {
        "_说明": "线路视频分辨率（w/h/src），由 resolution_scan.py 每日全量测活后采集；"
                 "src=ffmpeg 为直接读流头部实测，master 为 HLS 主播放列表 RESOLUTION，tag 为 URL 分辨率标识。"
                 "build.py 在同档内按高度从高到低排序，lite 选线优先取高分辨率线路；未识别的按测速排序。",
        "urls": dict(sorted(result.items())),
    }
    RES_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    dist = {}
    for v in result.values():
        key = f"{v['w']}x{v['h']}"
        dist[key] = dist.get(key, 0) + 1
    print(f"[res] 完成 {done} 条，耗时 {time.time() - t0:.1f}s，识别 {len(result)} 条；"
          f"来源 { {k: stats[k] for k in ('ffmpeg','master','tag','old','miss')} }", flush=True)
    print(f"[res] 分辨率分布 {dict(sorted(dist.items(), key=lambda x: -int(x[0].split('x')[1])))}", flush=True)


if __name__ == "__main__":
    main()
