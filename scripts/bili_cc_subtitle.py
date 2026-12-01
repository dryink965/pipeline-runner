"""Bilibili CC subtitle intake (block 7).

Only api.bilibili.com is contacted. Header discipline matches the existing
course-notes-bilibili.yml download step: UA + Referer + buvid3 (SESSDATA is
appended when supplied by the workflow, for block 8 reuse). No web-page scraping.

Exit codes: 0 = CC subtitle written, 2 = no usable subtitle (caller falls back
to the existing Groq ASR path). Never prints subtitle content into logs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
             33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
             61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
             36, 20, 34, 44, 52]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def get_json(url: str, headers: dict[str, str], timeout: int = 40) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wbi_mixin_key(nav: dict[str, Any]) -> str:
    w = (nav.get("data") or {}).get("wbi_img") or {}
    lookup = "".join(u.rsplit("/", 1)[1].split(".")[0]
                     for u in (w.get("img_url", "a/x.1"), w.get("sub_url", "b/y.1")))
    return "".join(lookup[i] for i in MIXIN_TAB)[:32]


def wbi_sign(params: dict[str, Any], mixin_key: str) -> str:
    clean = {k: "".join(c for c in str(v) if c not in "!'()*")
             for k, v in sorted(params.items())}
    query = urllib.parse.urlencode(clean)
    return f"{query}&w_rid={hashlib.md5((query + mixin_key).encode()).hexdigest()}"


def choose_subtitle(subtitles: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Prefer human zh-Hans/zh-CN, then ai-zh; ignore other languages."""
    if not isinstance(subtitles, list):
        return None
    def rank(s: dict[str, Any]) -> tuple[int, str]:
        lang = str(s.get("lan") or "")
        if lang in ("zh-Hans", "zh-CN"):
            return (0, lang)
        if lang == "ai-zh":
            return (1, lang)
        return (2, lang)
    candidates = [s for s in subtitles if isinstance(s, dict)
                  and str(s.get("lan") or "") in ("zh-Hans", "zh-CN", "ai-zh")
                  and s.get("subtitle_url")]
    if not candidates:
        return None
    return sorted(candidates, key=rank)[0]


def _ts(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def json_subtitle_to_srt(payload: dict[str, Any]) -> str:
    """Convert Bilibili subtitle JSON (body array) to SRT, preserving the timeline."""
    body = payload.get("body")
    if not isinstance(body, list):
        raise ValueError("subtitle JSON has no body array")
    out: list[str] = []
    for index, cue in enumerate(body, 1):
        if not isinstance(cue, dict):
            continue
        start, duration = cue.get("from"), cue.get("to")
        if not isinstance(start, (int, float)) or not isinstance(duration, (int, float)):
            continue
        if duration < start:
            continue
        text = str(cue.get("content") or "").strip()
        if not text:
            continue
        out.extend([str(index), f"{_ts(float(start))} --> {_ts(float(duration))}", text, ""])
    if not out:
        raise ValueError("subtitle JSON produced no cues")
    return "\n".join(out) + "\n"


def fetch_cc_srt(bvid: str, cid: int | str, *, buvid3: str = "", sessdata: str = "") -> str:
    cookie = f"buvid3={buvid3}" if buvid3 else ""
    if sessdata:
        cookie = (cookie + "; " if cookie else "") + f"SESSDATA={sessdata}"
    headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    if cookie:
        headers["Cookie"] = cookie
    nav = get_json("https://api.bilibili.com/x/web-interface/nav", headers)
    key = wbi_mixin_key(nav)
    params = {"bvid": bvid, "cid": str(cid), "wts": str(round(time.time()))}
    query = wbi_sign(params, key)
    player = get_json(f"https://api.bilibili.com/x/player/wbi/v2?{query}", headers)
    subtitles = ((player.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
    chosen = choose_subtitle(subtitles)
    if not chosen:
        raise LookupError("no zh CC subtitle available")
    url = str(chosen["subtitle_url"])
    if url.startswith("//"):
        url = "https:" + url
    payload = get_json(url, headers)
    return json_subtitle_to_srt(payload)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bvid", required=True)
    ap.add_argument("--cid", required=True)
    ap.add_argument("--output", required=True, help="path of transcript_p1.srt to write")
    ap.add_argument("--buvid3", default="")
    ap.add_argument("--sessdata", default="")
    args = ap.parse_args(argv)
    try:
        srt = fetch_cc_srt(args.bvid, args.cid,
                           buvid3=args.buvid3, sessdata=args.sessdata)
    except (LookupError, ValueError, urllib.error.URLError, KeyError, TypeError) as exc:
        print(f"CC subtitle unavailable: {type(exc).__name__}", flush=True)
        return 2
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(srt, encoding="utf-8")
    # Only report the source and cue count; never print subtitle content.
    print(f"subtitle source: cc; cues={len(srt.splitlines()) // 4}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
