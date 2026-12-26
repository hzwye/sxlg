#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读测活报告：探测 site/live.m3u 全部线路，输出 JSON 报告，不修改任何订阅或黑名单文件。"""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import build as B
import check_streams as C


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="probe_report.json")
    ap.add_argument("--workers", type=int, default=40)
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--retries", type=int, default=1)
    args = ap.parse_args()

    entries = B.parse_m3u((ROOT / "site" / "live.m3u").read_text(encoding="utf-8"))
    seen = set()
    items = []
    for e in entries:
        u = e["url"]
        if not u or u in seen:
            continue
        seen.add(u)
        items.append({"name": e["name"], "group": e["group"], "url": u, "ua": e.get("ua") or ""})

    results = {it["url"]: {"ok": False, "reason": "INIT"} for it in items}
    ua_map = {it["url"]: it["ua"] or None for it in items}
    todo = [it["url"] for it in items]
    for rnd in range(1, args.retries + 2):
        if not todo:
            break
        next_todo = []
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(C.check, u, args.timeout, ua_map[u]): u for u in todo}
            for fut in as_completed(futs):
                u, ok, reason = fut.result()
                results[u] = {"ok": ok, "reason": reason}
                if not ok:
                    next_todo.append(u)
        todo = next_todo
        print(f"[probe] 第 {rnd} 轮：待检 {len(futs)}，仍失效 {len(todo)}", flush=True)

    for it in items:
        it["ok"] = results[it["url"]]["ok"]
        it["reason"] = results[it["url"]]["reason"]

    ok = sum(1 for it in items if it["ok"])
    data = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "workers": args.workers,
        "timeout": args.timeout,
        "total": len(items),
        "ok": ok,
        "fail": len(items) - ok,
        "items": items,
    }
    out = Path(args.out)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[probe] 完成：{ok}/{len(items)} 可播（{ok * 100 / max(len(items), 1):.1f}%），报告 {out}", flush=True)


if __name__ == "__main__":
    main()
