#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测活：检测 source_cache.m3u 与补充源的线路，把打不开的写入 dead_urls.json 黑名单。

用法：
    python scripts/check_streams.py                       # 测全部（直接判定，兼容旧用法）
    python scripts/check_streams.py --confirm --retries 2 # 定时全测：连续两轮 + 连续两周期失败才拉黑
    python scripts/check_streams.py --confirm --dry-run   # 只统计，不写文件
    python scripts/check_streams.py --workers 60 --timeout 10

说明：
  - 首包取前 4096 字节并排除 HTML 错误页；HLS 解析播放列表后实测首个分片，
    并抽检下一分片，同时校验媒体合法性（MPEG-TS / fMP4，排除纯音频 ADTS）。
  - 测速分数同时记录 TTFB 与分片吞吐（speed_scores.json 每条含 ttfb/bps/score），
    score = TTFB + 慢速惩罚，供 build.py 排同频道线路与挑 lite 线路。
  - 媒体/吞吐异常、403 鉴权类失败只降权（不进 _playable），不直接拉黑，
    避免因测活机出口差异误杀仅特定网络可用的线路。
  - --confirm 默认只放行恢复、不自动剔除；--auto-remove 启用连续两周期确认剔除。
  - _keep、manual_dead、permanent.m3u 始终受保护。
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
M3U_FILE = SCRIPTS / "source_cache.m3u"
BLACKLIST = SCRIPTS / "dead_urls.json"
SPEED_FILE = SCRIPTS / "speed_scores.json"
PERMANENT = SCRIPTS / "permanent.m3u"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
FAIL = 999.0
META_MARK = b"\n__META__"
SLOW_BPS = 100_000  # 分片吞吐低于约 0.8 Mbps 开始加排序惩罚
HTTP_OK = ("200", "206", "416")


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


def curl_fetch(url, timeout, ua=None, rng="0-4095"):
    """按 Range 取字节，返回 (code, body, ttfb, bps, final_url, err)；err 非空表示 curl 失败。"""
    cmd = [
        "curl", "-sS", "-L", "--max-redirs", "3", "-k",
        "--max-time", str(timeout), "-A", ua or UA,
    ]
    if rng:
        cmd += ["-r", rng]
    cmd += [
        "-w", "\n__META__%{http_code}__%{time_starttransfer}__%{speed_download}__%{url_effective}__END__",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 4)
    except subprocess.TimeoutExpired:
        return ("000", b"", FAIL, 0.0, "", "TIMEOUT")
    except Exception:  # noqa: BLE001
        return ("000", b"", FAIL, 0.0, "", "CURLERR")

    raw = proc.stdout
    idx = raw.rfind(META_MARK)
    if idx < 0:
        err = proc.stderr.decode("utf-8", "replace").lower()
        if proc.returncode == 28 or "timed out" in err:
            tag = "TIMEOUT"
        elif "could not resolve host" in err:
            tag = "DNS"
        elif "refused" in err:
            tag = "CONNREFUSED"
        elif "ssl" in err or "certificate" in err:
            tag = "SSL"
        else:
            tag = "CURLERR"
        return ("000", b"", FAIL, 0.0, "", tag)
    body = raw[:idx]
    meta = raw[idx + len(META_MARK):].decode("utf-8", "replace")
    m = re.match(r"(\d+)__([\d.]+)__([\d.]+)__(.*)__END__\s*$", meta, re.S)
    if not m:
        return ("000", b"", FAIL, 0.0, "", "METAERR")
    try:
        ttfb = float(m.group(2))
        bps = float(m.group(3))
    except ValueError:
        ttfb, bps = FAIL, 0.0
    return m.group(1), body, ttfb, bps, m.group(4).strip(), None


def is_html_error(body):
    head = body[:300].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<script")) or b"<html" in head[:200]


def is_json_error(body):
    head = body[:120].lstrip().lower()
    return head.startswith((b"{", b"[")) and any(
        k in head for k in (b"error", b"code", b"message", b"status")
    )


def check_media(body, strict=True):
    """校验媒体合法性，返回 (ok, tag)。strict=True 用于 HLS 分片，未知字节判失败。"""
    b = body.lstrip()
    if not b:
        return False, "media-empty"
    if b[:1] == b"\x47":
        if len(b) < 188 or b[188:189] == b"\x47":
            return True, "TS"
        return False, "TS-sync"
    if b[4:8] in (b"ftyp", b"moof", b"styp"):
        return True, "fMP4"
    if b[:3] == b"ID3" or b[:4] == b"FLV":
        return True, "ID3/FLV"
    if b[:1] == b"\xff" and len(b) > 1 and (b[1] & 0xF0) == 0xF0:
        return False, "audio-only"
    if is_json_error(b):
        return False, "json-error"
    return (False, "unknown-media") if strict else (True, "raw")


def score_of(ttfb, bps, media_ok, apply_bps=True):
    """综合分 = TTFB + 慢速惩罚；越低越好，失败统一 999。"""
    if ttfb >= FAIL or not media_ok:
        return FAIL
    penalty = 0.0
    if apply_bps and bps and 0 < bps < SLOW_BPS:
        penalty = min(1.5, 0.4 * (SLOW_BPS / bps - 1.0))
    return round(ttfb + penalty, 4)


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


def second_segment_check(playlist_url, first_seg, timeout, ua):
    """抽检下一分片；重拉列表失败或单分片列表时跳过（不惩罚）。"""
    ref = curl_fetch(playlist_url, timeout, ua)
    if ref[5] or ref[0] not in HTTP_OK or is_html_error(ref[1]):
        return True, "seg2-skip"
    lines = [s.strip() for s in ref[1].decode("utf-8", "replace").splitlines()
             if s.strip() and not s.startswith("#")]
    if not lines:
        return True, "seg2-skip"
    cand = None
    u0 = urljoin(ref[4], lines[0])
    if u0 != first_seg:
        cand = u0
    elif len(lines) > 1:
        cand = urljoin(ref[4], lines[1])
    if not cand:
        return True, "seg2-skip"
    r = curl_fetch(cand, timeout, ua, rng="0-65535")
    if r[5] or r[0] not in HTTP_OK:
        return False, f"seg2 {r[0] or r[5]}"
    if r[0] != "416" and (not r[1] or is_html_error(r[1])):
        return False, "seg2 empty/HTML"
    ok, tag = check_media(r[1], strict=True)
    return ok, f"seg2 {tag}"


def check(url, timeout, ua=None):
    """返回 (url, ok, playable, reason, score_dict)。ok=网络通，playable=可播且媒体合法。"""
    res = curl_fetch(url, timeout, ua)
    if res[5] or res[0] == "000":
        return url, False, False, res[5] or "ERR", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    code, body, ttfb, bps, final_url, _ = res
    if code not in HTTP_OK:
        return url, False, False, f"HTTP {code}", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    if is_html_error(body) or is_json_error(body):
        return url, False, False, "HTML error", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    if code != "416" and not body.strip():
        return url, False, False, "empty body", {"ttfb": FAIL, "bps": 0, "score": FAIL}

    is_hls = ".m3u8" in url.lower() or body.lstrip().startswith(b"#EXTM3U")
    if not is_hls:
        mok, mtag = check_media(body, strict=False)
        sc = score_of(ttfb, bps, mok, apply_bps=False)
        return url, True, mok, f"HTTP {code} {mtag}", {
            "ttfb": round(ttfb, 4), "bps": int(bps), "score": sc,
        }

    cur_url, cur_body, seg = final_url, body, None
    for _ in range(3):
        seg, variant = first_playlist_url(cur_body, cur_url)
        if not seg:
            return url, False, False, "empty playlist", {"ttfb": FAIL, "bps": 0, "score": FAIL}
        if not variant:
            break
        sub = curl_fetch(seg, timeout, ua)
        if sub[5] or sub[0] not in HTTP_OK or is_html_error(sub[1]):
            return url, False, False, f"variant HTTP {sub[0] or sub[5]}", {
                "ttfb": FAIL, "bps": 0, "score": FAIL,
            }
        cur_url, cur_body = sub[4], sub[1]
    seg = urljoin(cur_url, seg)
    sres = curl_fetch(seg, timeout, ua, rng="0-65535")
    if sres[5] or sres[0] == "000":
        return url, False, False, f"segment {sres[5] or 'ERR'}", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    scode, sbody, sbps = sres[0], sres[1], sres[3]
    if scode not in HTTP_OK:
        return url, False, False, f"segment HTTP {scode}", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    if scode != "416" and (not sbody or is_html_error(sbody)):
        return url, False, False, "segment empty/HTML", {"ttfb": FAIL, "bps": 0, "score": FAIL}
    mok, mtag = check_media(sbody, strict=True)
    seg_bps = sbps if mok else 0.0
    if not mok:
        return url, True, False, f"segment {mtag}", {
            "ttfb": round(ttfb, 4), "bps": int(seg_bps), "score": FAIL,
        }
    s2ok, s2tag = second_segment_check(cur_url, seg, timeout, ua)
    reason = f"HTTP {code} TTFB {ttfb:.3f}s {mtag} {s2tag}"
    if not s2ok:
        # 第二分片偶发失败：不进 _playable、轻度加罚，但不按 999 沉到底，避免网络抖动误降权
        return url, True, False, reason, {
            "ttfb": round(ttfb, 4), "bps": int(seg_bps), "score": round(ttfb + 0.6, 4),
        }
    sc = score_of(ttfb, seg_bps, True)
    return url, True, True, reason, {
        "ttfb": round(ttfb, 4), "bps": int(seg_bps), "score": sc,
    }


def reason_bucket(reason):
    """失败分类：auth 类只降权、不拉黑，避免海外出口地域误判。"""
    r = reason.lower()
    if any(k in r for k in ("http 401", "http 403", "http 407")):
        return "auth"
    if "timeout" in r:
        return "timeout"
    if "404" in r:
        return "404"
    if any(k in r for k in ("audio-only", "media", "ts-sync")):
        return "media"
    if any(k in r for k in ("html", "empty")):
        return "empty"
    return "other"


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
          f"并发 {args.workers}，超时 {args.timeout}s，重试 {args.retries} 轮，"
          f"HLS 分片+媒体校验+吞吐评分开启", flush=True)

    speed_map = {}
    playable_urls = set()
    downgraded = set()
    soft_auth = set()
    dead = set(urls)
    for rnd in range(1, args.retries + 1):
        todo = sorted(dead)
        dead = []
        done = 0
        reasons = collections.Counter()
        buckets = collections.Counter()
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(check, u, args.timeout, ua_map.get(u)): u for u in todo}
            for fut in as_completed(futures):
                url, ok, playable, reason, score = fut.result()
                done += 1
                speed_map[url] = score
                reasons[reason.split(" ")[0]] += 1
                if not ok:
                    buckets[reason_bucket(reason)] += 1
                    dead.append(url)
                    if reason_bucket(reason) == "auth":
                        soft_auth.add(url)
                    playable_urls.discard(url)
                    downgraded.discard(url)
                elif playable:
                    playable_urls.add(url)
                    downgraded.discard(url)
                else:
                    playable_urls.discard(url)
                    downgraded.add(url)
                if done % 200 == 0:
                    print(f"[check] 第 {rnd} 轮 进度 {done}/{len(todo)}，仍失效 {len(dead)}", flush=True)
        print(f"[check] 第 {rnd} 轮结束：剩余失效 {len(dead)} / {len(todo)}；"
              f"原因 {dict(reasons.most_common(6))}；分类 {dict(buckets)}", flush=True)
        print(f"[check] 第 {rnd} 轮媒体/吞吐降权 {len(downgraded)} 条（不拉黑）", flush=True)
        if not dead:
            break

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
    hard_failed = failed - soft_auth
    if args.confirm:
        base = (hard_failed & candidates) if args.auto_remove else set()
        confirmed = ((hard_failed & old_dead) | base | manual_dead) - keep - perm
        confirmed |= (soft_auth & old_dead)  # 原已拉黑的鉴权类不自动放行，但也不新增拉黑
        next_candidates = (hard_failed - confirmed) & set(urls)
        dead = sorted(confirmed)
    else:
        dead = sorted((hard_failed | manual_dead) - keep - perm)
        next_candidates = set()

    recovered = len(old_dead - set(dead))
    print(f"[check] 本轮网络失败 {len(failed)}（其中鉴权软失败 {len(soft_auth)}）；"
          f"待确认候选 {len(next_candidates)}；正式失效 {len(dead)}"
          f"（较上版 {len(dead) - len(old_dead):+d}，恢复 {recovered}）", flush=True)

    if args.dry_run:
        print("[check] dry-run 模式，未写回文件", flush=True)
        return

    data = {
        "_说明": "测活失败的线路黑名单，build.py 自动跳过。误杀的移到 _keep 救回；手动要屏蔽的放进 manual_dead，测活不会冲掉。"
                 "_playable 为本轮 HLS 首分片+下一分片抽检与媒体合法性校验均通过的线路；_downgraded 为网络通但媒体/吞吐异常、"
                 "仅排序降权的线路；两者都不直接拉黑。",
        "_keep": sorted(keep),
        "manual_dead": sorted(manual_dead),
        "dead": dead,
        "_playable": sorted(playable_urls),
        "_downgraded": sorted(downgraded - set(dead)),
    }
    if args.confirm:
        data["_candidates"] = sorted(next_candidates)
        data["_说明"] += (" _candidates 为测活失败的待人工核对线路，不自动拉黑；测活成功的立即移出 dead。"
                          if not args.auto_remove else
                          " _candidates 为首次测活失败的待确认线路，连续两个周期均失败才正式拉黑；测活成功的立即移出 dead。")
    BLACKLIST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    scores = {}
    if SPEED_FILE.exists():
        try:
            scores = json.loads(SPEED_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    scores.update(speed_map)
    SPEED_FILE.write_text(json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for v in speed_map.values() if (v.get("score", FAIL) if isinstance(v, dict) else v) < FAIL)
    print(f"[check] 完成：失效 {len(dead)} / {len(urls)}，可播 {len(playable_urls)}，"
          f"降权 {len(downgraded)}，测速可用 {ok} 条，已写入 {BLACKLIST.name} 与 {SPEED_FILE.name}", flush=True)
    print(f"[check] 下一步：运行 python scripts/build.py 重新生成订阅", flush=True)


if __name__ == "__main__":
    main()
