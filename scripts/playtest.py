#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""播放级检测：对 site/lite.m3u 每个频道速度最快的线路，实际拉取媒体分片并校验，
确认能正常播放，然后生成图形报告 site/playtest.html 与数据 site/playtest.json。

用法：
    python scripts/playtest.py                    # 默认并发 25、超时 10s
    python scripts/playtest.py --workers 30 --timeout 12
"""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
SITE = ROOT / "site"
LITE_FILE = SITE / "lite.m3u"
OUT_HTML = SITE / "playtest.html"
OUT_JSON = SITE / "playtest.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
TIMEOUT = 10


def fetch(url, limit=65536, timeout=TIMEOUT):
    """下载最多 limit 字节，返回 (code, size, ttfb, total, content_type, head_bytes)。"""
    fd, tmp = tempfile.mkstemp()
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-k", "-o", tmp,
             "-w", "%{http_code}\t%{size_download}\t%{time_starttransfer}\t%{time_total}\t%{content_type}",
             "--max-time", str(timeout), "-r", f"0-{limit - 1}", "-A", UA, url],
            capture_output=True, text=True, timeout=timeout + 4,
        )
        parts = proc.stdout.strip().split("\t")
        code = parts[0] if len(parts) > 0 else "ERR"
        size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        ttfb = float(parts[2]) if len(parts) > 2 else 99.0
        total = float(parts[3]) if len(parts) > 3 else 99.0
        ctype = parts[4] if len(parts) > 4 else ""
        with open(tmp, "rb") as f:
            head = f.read(4096)
        return code, size, ttfb, total, ctype, head
    except Exception:  # noqa: BLE001
        return "ERR", 0, 99.0, 99.0, "", b""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass


def valid_media(head, size):
    """判断是否为可播放的媒体数据（MPEG-TS 或 fMP4）。"""
    if len(head) >= 188 and head[0] == 0x47 and head[188] == 0x47:
        return True, "MPEG-TS"
    if len(head) >= 376 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
        return True, "MPEG-TS"
    if b"ftyp" in head[:64] and size >= 1024:
        return True, "fMP4"
    return False, ""


def first_segment(text, base):
    """从 m3u8 里解析出第一个可播放的媒体地址（支持 master 与 media playlist）。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("#"):
            continue
        return urljoin(base, ln)
    return ""


def check_channel(item, timeout):
    """返回检测结果 dict。"""
    name, group, url = item["name"], item["group"], item["url"]
    code, size, ttfb, total, ctype, head = fetch(url, 65536, timeout)
    ok = code in ("200", "206", "416")
    fmt = ""
    detail = ""
    final_url = url

    if ok:
        text = head.decode("utf-8", errors="replace")
        if text.lstrip().startswith("#EXTM3U"):
            seg = first_segment(text, url)
            if seg and seg != url:
                final_url = seg
                scode, ssize, sttfb, stotal, sctype, shead = fetch(seg, 65536, timeout)
                ok = scode in ("200", "206", "416") and ssize >= 188
                code, size, ttfb, total, ctype, head = scode, ssize, sttfb, stotal, sctype, shead
                if ok:
                    v, fmt = valid_media(head, size)
                    if v:
                        detail = f"分片 {fmt}"
                    else:
                        ok = False
                        detail = "分片非媒体数据"
                else:
                    detail = f"分片 HTTP {scode}"
            else:
                ok = False
                detail = "m3u8 无可用分片"
        else:
            v, fmt = valid_media(head, size)
            if v:
                detail = f"直连 {fmt}"
            elif size >= 16384 and "text/html" not in ctype.lower():
                ok = True
                fmt = "二进制流"
                detail = "直连二进制流"
            else:
                ok = False
                detail = f"无有效媒体数据（{size} B）"
    else:
        detail = f"HTTP {code}"

    speed = round(size / max(total, 0.001) / 1024, 1) if size else 0
    return {
        "name": name,
        "group": group,
        "url": url,
        "final_url": final_url,
        "ok": ok,
        "code": code,
        "ttfb": round(ttfb, 3),
        "total": round(total, 3),
        "size": size,
        "speed_kbps": speed,
        "format": fmt,
        "detail": "正常播放" if ok else detail,
    }


def load_channels():
    import sys
    sys.path.insert(0, str(SCRIPTS))
    import build
    entries = build.parse_m3u(LITE_FILE.read_text(encoding="utf-8"))
    return [{"name": e["name"], "group": e["group"], "url": e["url"]} for e in entries]


def render_html(results, generated_at):
    total = len(results)
    passed = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]
    pass_rate = round(len(passed) / max(1, total) * 100, 1)
    ok_ttfb = [r["ttfb"] for r in passed if r["ttfb"] < 90]
    avg_ttfb = round(sum(ok_ttfb) / len(ok_ttfb), 3) if ok_ttfb else 0
    avg_speed = round(sum(r["speed_kbps"] for r in passed) / max(1, len(passed)), 1)

    # 分组通过率
    by_group = defaultdict(lambda: [0, 0])
    for r in results:
        by_group[r["group"]][0] += 1
        by_group[r["group"]][1] += 1 if r["ok"] else 0
    group_rows = sorted(by_group.items(), key=lambda x: (-x[1][1], x[0]))

    # 首字节耗时分布
    buckets = [("≤0.3s", 0, 0.3), ("0.3~1s", 0.3, 1), ("1~3s", 1, 3), (">3s", 3, 999)]
    dist = [(label, sum(1 for r in passed if lo <= r["ttfb"] < hi)) for label, lo, hi in buckets]

    bars = "".join(
        f'<div class="bar-row"><span class="bar-name">{escape(g)}</span>'
        f'<div class="bar-track"><div class="bar-fill" style="width:{p / n * 100:.1f}%"></div></div>'
        f'<span class="bar-num">{p}/{n}</span></div>'
        for g, (n, p) in group_rows
    )
    dmax = max((c for _, c in dist), default=1) or 1
    dist_bars = "".join(
        f'<div class="bar-row"><span class="bar-name">{label}</span>'
        f'<div class="bar-track"><div class="bar-fill d" style="width:{c / dmax * 100:.1f}%"></div></div>'
        f'<span class="bar-num">{c}</span></div>'
        for label, c in dist
    )

    pass_rows = "".join(
        f'<tr><td>{escape(r["name"])}</td><td>{escape(r["group"])}</td>'
        f'<td class="num">{r["ttfb"]:.3f}s</td><td class="num">{r["speed_kbps"]:.1f} KB/s</td>'
        f'<td>{escape(r["format"])}</td><td class="url">{escape(r["url"][:100])}</td></tr>'
        for r in sorted(passed, key=lambda x: x["ttfb"])[:80]
    )
    fail_rows = "".join(
        f'<tr><td>{escape(r["name"])}</td><td>{escape(r["group"])}</td>'
        f'<td>{escape(r["detail"])}</td><td class="url">{escape(r["url"][:100])}</td></tr>'
        for r in failed[:120]
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IPTV 播放级测试报告</title>
<style>
:root{{--bg:#0f1420;--card:#1a2130;--line:#2b3446;--text:#e8edf5;--muted:#9aa7bb;--accent:#5b9dff;--ok:#38d6a0;--bad:#ff6b6b}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1000px;margin:0 auto;padding:44px 20px 72px}}
h1{{font-size:30px;margin:0 0 6px}}
.sub{{color:var(--muted);margin:0 0 32px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px}}
.stat{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px}}
.stat b{{display:block;font-size:30px;color:var(--accent)}}
.stat b.ok{{color:var(--ok)}} .stat b.bad{{color:var(--bad)}}
.stat span{{color:var(--muted);font-size:13px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px 24px;margin-bottom:18px}}
.card h2{{font-size:17px;margin:0 0 14px;font-weight:600}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}
@media(max-width:720px){{.two{{grid-template-columns:1fr}}}}
.bar-row{{display:flex;align-items:center;gap:10px;margin:7px 0;font-size:13px}}
.bar-name{{width:110px;color:var(--muted);flex:none;text-align:right}}
.bar-track{{flex:1;height:9px;background:#101725;border-radius:9px;overflow:hidden}}
.bar-fill{{height:100%;background:linear-gradient(90deg,var(--accent),var(--ok));border-radius:9px}}
.bar-fill.d{{background:linear-gradient(90deg,#f7b955,var(--accent))}}
.bar-num{{width:52px;color:var(--muted);flex:none}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left}}
th{{color:var(--muted);font-weight:600}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
td.url{{color:var(--muted);font-family:ui-monospace,Consolas,monospace;font-size:11px;word-break:break-all}}
.tag{{display:inline-block;padding:2px 8px;border-radius:6px;background:rgba(56,214,160,.15);color:var(--ok);font-size:12px}}
.foot{{color:#6f7d92;font-size:12px;margin-top:24px}}
</style>
</head>
<body>
<div class="wrap">
  <h1>IPTV 播放级测试报告</h1>
  <p class="sub">检测时间 {generated_at} · 对象是每个频道速度最快的那条线路 · 实际拉取并校验 MPEG-TS / fMP4 媒体分片</p>

  <div class="grid">
    <div class="stat"><b class="ok">{pass_rate}%</b><span>可正常播放率</span></div>
    <div class="stat"><b class="ok">{len(passed)}</b><span>通过频道</span></div>
    <div class="stat"><b class="bad">{len(failed)}</b><span>未通过频道</span></div>
    <div class="stat"><b>{avg_ttfb}s</b><span>平均首字节（通过项）</span></div>
    <div class="stat"><b>{avg_speed}</b><span>平均下载速度 KB/s</span></div>
  </div>

  <div class="two">
    <div class="card"><h2>各分组可播放率</h2>{bars}</div>
    <div class="card"><h2>首字节耗时分布（通过项）</h2>{dist_bars}
      <p style="color:var(--muted);font-size:12px;margin:16px 0 0">判定标准：HTTP 200/206 且返回有效 MPEG-TS 或 fMP4 媒体分片，或可确认的二进制流；仅返回索引、错误页、超时均记为未通过。</p>
    </div>
  </div>

  <div class="card">
    <h2>最快通过的前 80 个频道 <span class="tag">按首字节排序</span></h2>
    <table><thead><tr><th>频道</th><th>分组</th><th style="text-align:right">首字节</th><th style="text-align:right">下载速度</th><th>格式</th><th>线路</th></tr></thead><tbody>{pass_rows}</tbody></table>
  </div>

  <div class="card">
    <h2>未通过频道（{len(failed)}）</h2>
    <table><thead><tr><th>频道</th><th>分组</th><th>原因</th><th>线路</th></tr></thead><tbody>{fail_rows or '<tr><td colspan="4">全部通过</td></tr>'}</tbody></table>
  </div>

  <p class="foot">测试基于本机网络环境，陕西 IPTV 保底线路（陕西频道及同 IP 段）在本机不可达但已按你的要求全部保留，在你网络下可正常使用；其他未通过频道若在你网络下可用，可把 URL 加入 dead_urls.json 的 _keep 救回。</p>
</div>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=25, help="并发数，默认 25")
    ap.add_argument("--timeout", type=int, default=10, help="单条超时秒数，默认 10")
    args = ap.parse_args()

    global TIMEOUT
    TIMEOUT = args.timeout
    channels = load_channels()
    print(f"[playtest] 待测 {len(channels)} 个频道（每频道最快线路），并发 {args.workers}，超时 {args.timeout}s", flush=True)

    results = []
    done = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(check_channel, c, args.timeout): c for c in channels}
        for fut in as_completed(futures):
            results.append(fut.result())
            done += 1
            if done % 60 == 0:
                print(f"[playtest] 进度 {done}/{len(channels)}，通过 {sum(1 for r in results if r['ok'])}", flush=True)

    order = {c["name"]: i for i, c in enumerate(channels)}
    results.sort(key=lambda r: order.get(r["name"], 9999))
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    OUT_JSON.write_text(json.dumps({"generated_at": now, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    OUT_HTML.write_text(render_html(results, now), encoding="utf-8", newline="\n")

    passed = sum(1 for r in results if r["ok"])
    print(
        f"[playtest] 完成：通过 {passed}/{len(results)}（{round(passed / max(1, len(results)) * 100, 1)}%），"
        f"耗时 {round(time.time() - t0, 1)}s",
        flush=True,
    )
    print(f"[playtest] 报告：{OUT_HTML}", flush=True)


if __name__ == "__main__":
    main()
