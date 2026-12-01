#!/usr/bin/env python3
"""Lecture-video key-frame extraction and VLM curation (block 9).

This script turns the Bilibili video that block 8 downloaded into a small set of
semantically named stills aligned to the lecture transcript:

1. parse the transcript SRT (CC or ASR) into time intervals;
2. densely sample several frames per interval with ffmpeg;
3. tile the samples into contact sheets for batch VLM judgement;
4. keep only frames the VLM marks as real, final-state and readable;
5. crop player chrome, re-encode to JPEG within a byte budget, name each frame
   after its VLM caption and write ``frames/manifest.json``.

Privacy / safety rules:

* every intermediate artefact stays under ``--work-dir`` (``$RUNNER_TEMP``);
* only counts, timings and failure reasons are printed, never captions,
  transcript text or the VLM key;
* a missing video, SRT, VLM key or unusable VLM response is reported as
  ``skipped`` and exits 0 so the surrounding workflow does not fail.

The module is import-safe: importing it never touches the network or ffmpeg.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------

SRT_TIME = r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
SRT_RANGE_RE = re.compile(SRT_TIME + r"\s*-->\s*" + SRT_TIME)
CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")
FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)

DEFAULT_VLM_BASE = "https://open.bigmodel.cn/api/paas/v4"
DEFAULT_VLM_MODEL = "glm-4v-flash"
# 取 key 的回退链末位是聊天模型的 key（本项目是 DeepSeek）。它跟智谱端点
# 不匹配，硬打过去必然 401，而 VLM 失败又是「跳过不报错」，于是静默无图。
DEFAULT_CHAT_BASE = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_VLM_MODEL = "deepseek-flash"
CHAT_KEY_ENVS = ("LLM_API_KEY", "OPENAI_API_KEY")
DEFAULT_MAX_FRAMES = 30
DEFAULT_MAX_BYTES = 300 * 1024
DEFAULT_PER_INTERVAL = 3
DEFAULT_MERGE_GAP = 1.0
DEFAULT_MAX_SEGMENT = 30.0
DEFAULT_MAX_RAW = 240
SHEET_COLS = 4
SHEET_ROWS = 3


def log(message: str) -> None:
    """Print a privacy-safe progress line (no transcript or captions)."""
    print(message, flush=True)


def _run(cmd: Sequence[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def format_hhmmss(seconds: float) -> str:
    """Format non-negative seconds as ``HH:MM:SS`` (floored)."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_srt_timestamp(hours: str, minutes: str, seconds: str, fraction: str) -> float:
    millis = int((fraction + "000")[:3])
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + millis / 1000.0


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


def parse_srt(text: str) -> List[Cue]:
    """Parse an SRT document into time-ordered cues.

    Tolerates BOM, ``.`` or ``,`` millisecond separators, CRLF and multi-line
    caption bodies. Cues with an invalid or reversed range are dropped.
    """
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    cues: List[Cue] = []
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks:
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        range_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if range_idx is None:
            continue
        match = SRT_RANGE_RE.search(lines[range_idx])
        if not match:
            continue
        start = parse_srt_timestamp(*match.groups()[:4])
        end = parse_srt_timestamp(*match.groups()[4:8])
        if end <= start:
            continue
        body = " ".join(ln.strip() for ln in lines[range_idx + 1 :]).strip()
        cues.append(Cue(start=start, end=end, text=body))
    cues.sort(key=lambda c: (c.start, c.end))
    return cues


def merge_cues(
    cues: Iterable[Cue],
    merge_gap: float = DEFAULT_MERGE_GAP,
    max_segment: float = DEFAULT_MAX_SEGMENT,
) -> List[Tuple[float, float]]:
    """Group adjacent cues into sampling intervals.

    A new interval starts when the silence before the next cue exceeds
    ``merge_gap`` or when adding the cue would exceed ``max_segment``. This
    keeps frame counts linear in lecture length instead of subtitle count.
    """
    segments: List[Tuple[float, float]] = []
    cur_start: Optional[float] = None
    cur_end = 0.0
    for cue in cues:
        if cur_start is None:
            cur_start, cur_end = cue.start, cue.end
            continue
        if cue.start - cur_end > merge_gap or cue.end - cur_start > max_segment:
            segments.append((cur_start, cur_end))
            cur_start, cur_end = cue.start, cue.end
        else:
            cur_end = max(cur_end, cue.end)
    if cur_start is not None:
        segments.append((cur_start, cur_end))
    return segments


def sample_points(start: float, end: float, count: int) -> List[float]:
    """Return ``count`` interior sample times for ``[start, end]``.

    Points sit at the centre of ``count`` equal slices, so a 3-sample interval
    lands at 1/6, 3/6 and 5/6 of its duration and never on the boundary (where
    a slide transition is most likely to be half-drawn).
    """
    if count <= 0:
        return []
    duration = max(0.0, end - start)
    if duration <= 0:
        return [start] * count
    return [start + duration * (i + 0.5) / count for i in range(count)]


def sanitize_slug(caption: str, fallback: str = "frame", limit: int = 32) -> str:
    """Turn a VLM caption into a filesystem-safe slug.

    CJK characters and word characters are kept; everything else collapses to a
    single dash. The result never contains a path separator or ``..``.
    """
    cleaned = []
    for ch in unicodedata.normalize("NFKC", caption or ""):
        if ch.isalnum() or ch in ("-", "_"):
            cleaned.append(ch)
        elif "\u4e00" <= ch <= "\u9fff":
            cleaned.append(ch)
        else:
            cleaned.append("-")
    slug = re.sub(r"-{2,}", "-", "".join(cleaned)).strip("-._")
    if not slug or slug in {".", ".."}:
        slug = fallback
    return slug[:limit].strip("-._") or fallback


def frame_filename(index: int, caption: str) -> str:
    return f"fig-{index:02d}-{sanitize_slug(caption, fallback='frame')}.jpg"


# ---------------------------------------------------------------------------
# ffmpeg helpers
# ---------------------------------------------------------------------------

def find_font() -> Optional[str]:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def parse_cropdetect(stderr: str) -> Optional[Tuple[int, int, int, int]]:
    """Extract the last ``crop=W:H:X:Y`` tuple from ffmpeg cropdetect output."""
    matches = CROP_RE.findall(stderr or "")
    if not matches:
        return None
    width, height, x, y = (int(v) for v in matches[-1])
    if width <= 0 or height <= 0:
        return None
    return width, height, x, y


def detect_crop_box(video: Path, at_seconds: float) -> Optional[Tuple[int, int, int, int]]:
    """Detect a static crop box that removes letterbox/player chrome.

    Returns ``None`` when ffmpeg cannot detect a plausible box or when the box
    would discard more than half of the frame (a common false positive on
    dark slides).
    """
    try:
        proc = _run(
            [
                "ffmpeg", "-hide_banner", "-ss", f"{max(0.0, at_seconds):.3f}",
                "-i", str(video), "-frames:v", "3",
                "-vf", "cropdetect=24:2:0", "-f", "null", "-",
            ],
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    box = parse_cropdetect(proc.stderr)
    if box is None:
        return None
    width, height, _, _ = box
    probe = _run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(video)],
        timeout=60,
    )
    try:
        full_w, full_h = (int(v) for v in probe.stdout.strip().split("x")[:2])
    except ValueError:
        return None
    if full_w <= 0 or full_h <= 0:
        return None
    if width * height < 0.5 * full_w * full_h:
        return None
    return box


def _drawtext_filter(index: int, font: Optional[str]) -> str:
    if not font:
        return ""
    escaped = font.replace("\\", "/").replace(":", "\\:")
    return (
        ",drawtext=fontfile='%s':text='%d':x=8:y=8:fontsize=26:"
        "fontcolor=yellow:box=1:boxcolor=black@0.55:boxborderw=4" % (escaped, index)
    )


def extract_thumbnail(
    video: Path,
    at_seconds: float,
    index: int,
    out: Path,
    font: Optional[str] = None,
) -> bool:
    """Write a small labelled thumbnail used only for VLM contact sheets."""
    width, height = 480, 270
    base = (
        "scale=%d:%d:force_original_aspect_ratio=decrease,"
        "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black" % (width, height, width, height)
    )
    attempts = [base + _drawtext_filter(index, font), base]
    for vf in attempts:
        if not vf:
            continue
        try:
            proc = _run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{max(0.0, at_seconds):.3f}", "-i", str(video),
                    "-frames:v", "1", "-vf", vf, "-q:v", "4", str(out),
                ],
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return True
    return False


def _black_tile(out: Path, width: int = 480, height: int = 270) -> bool:
    try:
        proc = _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=black:s={width}x{height}",
                "-frames:v", "1", "-q:v", "4", str(out),
            ],
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and out.is_file()


def build_contact_sheet(
    images: Sequence[Path],
    out: Path,
    work: Path,
    cols: int = SHEET_COLS,
    rows: int = SHEET_ROWS,
) -> bool:
    """Tile up to ``cols*rows`` thumbnails into one contact sheet.

    Missing cells are padded with black tiles and reported through the sheet
    size, so the caller can tell the VLM how many cells are real.
    """
    capacity = cols * rows
    if not images:
        return False
    padded: List[Path] = list(images[:capacity])
    if len(padded) < capacity:
        blank = work / "blank.jpg"
        if not blank.is_file() and not _black_tile(blank):
            return False
        padded.extend([blank] * (capacity - len(padded)))
    listing = work / "sheet-input.txt"
    # concat demuxer treats each image as one frame at the default frame rate.
    lines = "".join("file '%s'\n" % str(p.resolve()).replace("'", "'\\''") for p in padded)
    listing.write_text(lines, encoding="utf-8")
    try:
        proc = _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(listing),
                "-vf", "tile=%dx%d:padding=6:margin=6:color=black" % (cols, rows),
                "-frames:v", "1", "-q:v", "3", str(out),
            ],
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and out.is_file() and out.stat().st_size > 0


def extract_clean_frame(
    video: Path,
    at_seconds: float,
    out: Path,
    crop: Optional[Tuple[int, int, int, int]] = None,
) -> bool:
    """Extract one full-resolution frame, optionally cropped."""
    filters = []
    if crop:
        filters.append("crop=%d:%d:%d:%d" % crop)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, at_seconds):.3f}", "-i", str(video),
        "-frames:v", "1",
    ]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += ["-q:v", "2", str(out)]
    try:
        proc = _run(cmd, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and out.is_file() and out.stat().st_size > 0


def compress_to_budget(
    src: Path,
    dst: Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    widths: Sequence[Optional[int]] = (None, 1280, 1024, 854, 640),
    qualities: Sequence[int] = (3, 5, 7, 9, 12, 15),
) -> Tuple[int, bool]:
    """Re-encode ``src`` to JPEG no larger than ``max_bytes``.

    Tries decreasing quality first at the source width, then scales down. The
    smallest attempt is kept even if it still exceeds the budget, so the caller
    can log a warning instead of losing the frame. Returns ``(size, ok)``.
    """
    smallest: Optional[int] = None
    for width in widths:
        for quality in qualities:
            vf = [] if width is None else ["-vf", "scale=%d:-2" % width]
            try:
                proc = _run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                     "-i", str(src), *vf, "-q:v", str(quality), str(dst)],
                    timeout=120,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode != 0 or not dst.is_file():
                continue
            size = dst.stat().st_size
            smallest = size if smallest is None else min(smallest, size)
            if size <= max_bytes:
                return size, True
    return (smallest or 0), False


# ---------------------------------------------------------------------------
# optional video cover
# ---------------------------------------------------------------------------

def extract_cover_frame(video: Optional[Path], work_dir: Path) -> Optional[Path]:
    """Extract the video's first frame as a cover source image.

    Best-effort: a missing video, missing ffmpeg or a failed extraction returns
    ``None`` so the frames bundle is still produced without a cover. The cover
    is never described in the manifest and its pixels are never logged.
    """
    if video is None or not video.is_file():
        return None
    if not shutil.which("ffmpeg"):
        return None
    destination = work_dir / "cover-source.jpg"
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        proc = _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(video), "-frames:v", "1", "-q:v", "2", str(destination),
            ],
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not destination.is_file():
        return None
    return destination if destination.stat().st_size > 0 else None


# ---------------------------------------------------------------------------
# VLM client
# ---------------------------------------------------------------------------

class VlmUnavailable(RuntimeError):
    """Raised when no API key is configured (the run should skip, not fail)."""


class VlmError(RuntimeError):
    """Raised when the VLM endpoint keeps failing."""


@dataclass
class VlmClient:
    api_key: str = field(repr=False)
    base_url: str = DEFAULT_VLM_BASE
    model: str = DEFAULT_VLM_MODEL
    timeout: int = 180
    attempts: int = 3
    image_mode: str = "data_uri"  # "data_uri" or "raw_base64"
    transport: Optional[Callable[[str, dict, dict, int], dict]] = field(default=None, repr=False)

    def _post(self, payload: dict) -> dict:
        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        driver = self.transport or _http_post_json
        last: Optional[Exception] = None
        for attempt in range(1, self.attempts + 1):
            try:
                return driver(url, headers, payload, self.timeout)
            except Exception as exc:  # noqa: BLE001 - retried below
                last = exc
                if attempt < self.attempts:
                    time.sleep(min(2 * attempt, 6))
        raise VlmError(type(last).__name__ if last else "unknown error")

    def judge_sheet(self, image_path: Path, context: str) -> List[dict]:
        encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
        # Zhipu accepts a data URI in OpenAI-compatible mode but some model
        # revisions only take the bare base64 payload; fall back once.
        modes = [self.image_mode]
        fallback = "raw_base64" if self.image_mode != "raw_base64" else "data_uri"
        modes.append(fallback)
        last: Optional[VlmError] = None
        for mode in modes:
            url = (
                "data:image/jpeg;base64," + encoded if mode == "data_uri" else encoded
            )
            payload = {
                "model": self.model,
                "temperature": 0.1,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": url}},
                            {"type": "text", "text": context},
                        ],
                    }
                ],
            }
            try:
                response = self._post(payload)
            except VlmError as exc:
                last = exc
                continue
            return parse_vlm_items(_extract_message_text(response))
        raise last or VlmError("no response")


def _http_post_json(url: str, headers: dict, payload: dict, timeout: int) -> dict:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(300).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise VlmError(f"HTTP {exc.code}: {body[:120]}") from None


def _extract_message_text(response: dict) -> str:
    choices = response.get("choices") or []
    if not choices:
        raise VlmError("empty choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if isinstance(content, str):
        return content
    raise VlmError("no text content")


def parse_vlm_items(text: str) -> List[dict]:
    """Parse the VLM reply into a list of per-cell judgements.

    The model is asked for a bare JSON array, but it sometimes wraps it in a
    fenced block or returns an object with an ``items``/``frames`` key.
    """
    raw = (text or "").strip()
    match = FENCE_RE.search(raw)
    if match:
        raw = match.group(1).strip()
    data = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        for opener, closer in (("[", "]"), ("{", "}")):
            start = raw.find(opener)
            end = raw.rfind(closer)
            if start != -1 and end > start:
                try:
                    data = json.loads(raw[start : end + 1])
                    break
                except json.JSONDecodeError:
                    continue
    if isinstance(data, dict):
        for key in ("items", "frames", "results", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise VlmError("reply is not a JSON array")
    items = [item for item in data if isinstance(item, dict)]
    items.sort(key=lambda item: _as_int(item.get("id"), 0))
    return items


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_sheet_prompt(cells: Sequence[dict], cols: int, rows: int) -> str:
    lines = [
        "这是一张课堂视频抽帧拼图，格子从左到右、从上到下编号 1 到 %d，按 %d 列 × %d 行排列。"
        % (cols * rows, cols, rows),
        "每个有效格对应的视频时间区间：",
    ]
    for cell in cells:
        lines.append("%d: %s-%s" % (cell["id"], cell["t_start"], cell["t_end"]))
    if len(cells) < cols * rows:
        lines.append("第 %d 格之后为黑色填充格，请忽略。" % len(cells))
    lines.extend(
        [
            "逐格判断：",
            "1) content：是否有有效教学内容（板书、PPT、公式、图表），空镜/人头特写/纯桌面为 false；",
            "2) final：画面是否为该内容的最终完整态（正在书写、动画过渡、滚动中为 false）；",
            "3) readable：文字是否清晰可读；",
            "4) kind：板书 / PPT / 图表 / 其他；",
            "5) caption：只看画面实际内容写一个不超过 18 字的中文名词性短语，不要复述字幕，无内容时留空。",
            "只输出 JSON 数组，不要解释。每项形如：",
            '{"id": 1, "content": true, "final": true, "readable": true, "kind": "板书", "caption": "曲率定义的完整板书"}',
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------

def is_selected(item: dict) -> bool:
    content = item.get("content", item.get("has_content"))
    final = item.get("final", item.get("final_state"))
    readable = item.get("readable")
    if content is not True or readable is not True:
        return False
    # ``final`` may be absent; treat missing as acceptable rather than dropping.
    return final is not False


def select_frames(candidates: Sequence[dict], max_count: int = DEFAULT_MAX_FRAMES) -> List[dict]:
    """Pick at most one frame per interval, then evenly cap to ``max_count``.

    ``candidates`` are dicts carrying ``interval``, ``score`` and frame fields;
    the returned list is chronological and never contains two frames from the
    same interval (which is how consecutive near-duplicate stills are dropped).
    """
    best_by_interval: dict = {}
    for item in candidates:
        key = item.get("interval")
        current = best_by_interval.get(key)
        if current is None or item.get("score", 0) > current.get("score", 0):
            best_by_interval[key] = item
    ordered = sorted(best_by_interval.values(), key=lambda item: item["t_start"])
    if len(ordered) <= max_count:
        return ordered
    if max_count <= 1:
        return ordered[: max(0, max_count)]
    step = (len(ordered) - 1) / (max_count - 1)
    return [ordered[round(i * step)] for i in range(max_count)]


def build_manifest(entries: Sequence[dict], version: int = 1) -> dict:
    frames = []
    for entry in sorted(entries, key=lambda item: item["t_start"]):
        frames.append(
            {
                "file": entry["file"],
                "t_start": format_hhmmss(entry["t_start"]),
                "t_end": format_hhmmss(entry["t_end"]),
                "caption": entry["caption"],
            }
        )
    return {"version": version, "frames": frames}


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

@dataclass
class PipelineResult:
    status: str  # "ok" | "skipped"
    reason: str = ""
    selected: int = 0
    raw_frames: int = 0
    sheets: int = 0
    elapsed_s: float = 0.0

    def emit(self) -> None:
        if self.status == "ok":
            log(
                "frames: ok selected=%d raw=%d sheets=%d elapsed=%.1fs"
                % (self.selected, self.raw_frames, self.sheets, self.elapsed_s)
            )
        else:
            log("frames: skipped reason=%s elapsed=%.1fs" % (self.reason, self.elapsed_s))


def load_part_offset(srt_path: Path) -> float:
    """Return the part's global start offset in seconds.

    Stage-0 writes one ``transcript_pN.srt`` per ASR part and a sibling
    ``transcript_pN.json`` carrying ``audio_offset_ms``. SRT timestamps are
    part-local, so frames would land on the wrong place without this shift.
    """
    metadata = srt_path.with_suffix(".json")
    try:
        document = json.loads(metadata.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return 0.0
    try:
        return max(0.0, float(document.get("audio_offset_ms") or 0) / 1000.0)
    except (TypeError, ValueError):
        return 0.0


def collect_srt_cues(srt_dir: Path) -> List[Cue]:
    cues: List[Cue] = []
    for path in sorted(srt_dir.glob("*.srt")):
        try:
            part_cues = parse_srt(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        offset = load_part_offset(path)
        if offset:
            part_cues = [Cue(cue.start + offset, cue.end + offset, cue.text) for cue in part_cues]
        cues.extend(part_cues)
    cues.sort(key=lambda cue: (cue.start, cue.end))
    return cues


def run_pipeline(
    video: Optional[Path],
    srt_dir: Path,
    out_dir: Path,
    work_dir: Path,
    client: Optional[VlmClient],
    max_count: int = DEFAULT_MAX_FRAMES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    per_interval: int = DEFAULT_PER_INTERVAL,
    max_raw: int = DEFAULT_MAX_RAW,
    cols: int = SHEET_COLS,
    rows: int = SHEET_ROWS,
    cover_file: Optional[Path] = None,
) -> PipelineResult:
    started = time.time()

    def done(status: str, reason: str = "", **kwargs) -> PipelineResult:
        result = PipelineResult(status=status, reason=reason, **kwargs)
        result.elapsed_s = time.time() - started
        return result

    if video is None or not video.is_file():
        return done("skipped", "video_missing")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return done("skipped", "ffmpeg_missing")
    if client is None:
        log(
            "frames: WARN vlm unavailable — 未配置 VLM_API_KEY/ZHIPU_API_KEY/LLM_API_KEY；"
            "本次不抽图，讲义将不含插图"
        )
        return done("skipped", "vlm_key_missing")
    log("frames: vlm model=%s base=%s" % (client.model, client.base_url))

    cues = collect_srt_cues(srt_dir)
    if not cues:
        return done("skipped", "srt_missing")

    segments = merge_cues(cues)
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = work_dir / "raw"
    sheets_dir = work_dir / "sheets"
    raw_dir.mkdir(exist_ok=True)
    sheets_dir.mkdir(exist_ok=True)

    font = find_font()
    raw_frames: List[dict] = []
    index = 0
    for interval_id, (start, end) in enumerate(segments):
        for at in sample_points(start, end, per_interval):
            index += 1
            thumb = raw_dir / ("raw-%03d.jpg" % index)
            if not extract_thumbnail(video, at, index, thumb, font):
                continue
            raw_frames.append(
                {
                    "id": index,
                    "interval": interval_id,
                    "at": at,
                    "t_start": start,
                    "t_end": end,
                    "thumb": thumb,
                }
            )
    if not raw_frames:
        return done("skipped", "extract_failed")

    # Bound ffmpeg/VLM cost on very long lectures by thinning uniformly.
    if len(raw_frames) > max_raw:
        step = len(raw_frames) / float(max_raw)
        raw_frames = [raw_frames[int(i * step)] for i in range(max_raw)]
        for new_id, item in enumerate(raw_frames, 1):
            item["id"] = new_id

    # Detect player chrome once on the middle of the video.
    probe = _run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nk=1:nw=1", str(video)],
        timeout=60,
    )
    try:
        duration = float(probe.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        duration = 0.0
    crop = detect_crop_box(video, duration / 2) if duration > 0 else None

    # --- VLM batch judgement ------------------------------------------------
    capacity = cols * rows
    selected: List[dict] = []
    sheets = 0
    vlm_failures = 0
    last_vlm_error = ""
    for offset in range(0, len(raw_frames), capacity):
        batch = raw_frames[offset : offset + capacity]
        sheet_path = sheets_dir / ("sheet-%03d.jpg" % (offset // capacity + 1))
        if not build_contact_sheet([item["thumb"] for item in batch], sheet_path, work_dir, cols, rows):
            vlm_failures += 1
            continue
        sheets += 1
        cells = [
            {
                "id": position + 1,
                "t_start": format_hhmmss(item["t_start"]),
                "t_end": format_hhmmss(item["t_end"]),
            }
            for position, item in enumerate(batch)
        ]
        try:
            items = client.judge_sheet(sheet_path, build_sheet_prompt(cells, cols, rows))
        except VlmError as exc:
            vlm_failures += 1
            last_vlm_error = str(exc)[:200]
            continue
        for position, item in enumerate(batch):
            verdict = next((v for v in items if _as_int(v.get("id"), -1) == position + 1), None)
            if verdict is None or not is_selected(verdict):
                continue
            caption = str(verdict.get("caption") or "").strip()
            if not caption:
                continue
            score = 2 + (1 if verdict.get("final", verdict.get("final_state")) is True else 0)
            selected.append(
                {
                    "interval": item["interval"],
                    "at": item["at"],
                    "t_start": item["t_start"],
                    "t_end": item["t_end"],
                    "caption": caption,
                    "score": score,
                }
            )

    if sheets and vlm_failures >= sheets:
        log(
            "frames: WARN every VLM sheet failed (%d/%d) — last error: %s"
            % (vlm_failures, sheets, last_vlm_error or "unknown")
        )
        return done("skipped", "vlm_failed", raw_frames=len(raw_frames), sheets=sheets)
    if vlm_failures:
        log(
            "frames: WARN %d/%d VLM sheets failed; keeping the rest (last error: %s)"
            % (vlm_failures, sheets, last_vlm_error or "unknown")
        )
    if not selected:
        return done("skipped", "no_selected_frames", raw_frames=len(raw_frames), sheets=sheets)

    chosen = select_frames(selected, max_count=max_count)

    # --- final export -------------------------------------------------------
    frames_dir = out_dir
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    entries: List[dict] = []
    seq = 0
    for item in chosen:
        seq += 1
        raw_path = work_dir / ("final-raw-%02d.jpg" % seq)
        if not extract_clean_frame(video, item["at"], raw_path, crop):
            seq -= 1
            continue
        filename = frame_filename(seq, item["caption"])
        destination = frames_dir / filename
        size, ok = compress_to_budget(raw_path, destination, max_bytes)
        if not destination.is_file() or destination.stat().st_size == 0:
            seq -= 1
            continue
        if not ok:
            log("frames: warn frame=%d exceeds budget (bytes=%d)" % (seq, size))
        entries.append(
            {
                "file": filename,
                "t_start": item["t_start"],
                "t_end": item["t_end"],
                "caption": item["caption"],
            }
        )

    if not entries:
        shutil.rmtree(frames_dir, ignore_errors=True)
        return done("skipped", "export_failed", raw_frames=len(raw_frames), sheets=sheets)

    cover_name: Optional[str] = None
    if cover_file is not None and cover_file.is_file():
        cover_destination = frames_dir / "cover.jpg"
        size, ok = compress_to_budget(
            cover_file, cover_destination, max_bytes,
            widths=(None, 854, 640),
        )
        if cover_destination.is_file() and cover_destination.stat().st_size > 0:
            cover_name = "cover.jpg"
            if not ok:
                log("frames: warn cover above budget (bytes=%d)" % size)

    manifest = build_manifest(entries)
    (frames_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    log("frames: cover=%s" % ("yes" if cover_name else "no"))
    return done(
        "ok",
        selected=len(entries),
        raw_frames=len(raw_frames),
        sheets=sheets,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _resolve_vlm_credentials() -> Tuple[Optional[str], str]:
    """(key, 来源环境变量名)。来源决定这个 key 该配哪家的 base。"""
    for name in ("VLM_API_KEY", "ZHIPU_API_KEY") + CHAT_KEY_ENVS:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value, name
    return None, ""


def _resolve_vlm_key() -> Optional[str]:
    return _resolve_vlm_credentials()[0]


def resolve_vlm_config() -> Tuple[Optional[str], str, str]:
    """(key, base_url, model)：显式配置优先，否则跟着 key 的来源走。

    2026-12-01：原实现只回退 key、不回退 base。回退链末位是 LLM_API_KEY
    （本项目的 DeepSeek 聊天 key），base 却写死智谱 open.bigmodel.cn —— 拿
    DeepSeek 的 key 去打智谱端点必然 401，而 VLM 失败在流水线里是「跳过且
    不报错」，结果是一张图都不产、日志里也看不出来。现在 key 来自聊天模型
    时，base 跟随 LLM_API_BASE_URL、模型默认 deepseek-flash（DeepSeek 的
    视觉档，单图最多 384 tokens，比再申请一个账号便宜）。
    """
    key, source = _resolve_vlm_credentials()
    base = (os.environ.get("VLM_API_BASE_URL") or "").strip()
    model = (os.environ.get("VLM_MODEL") or "").strip()
    if not base:
        if source in CHAT_KEY_ENVS:
            base = (os.environ.get("LLM_API_BASE_URL") or DEFAULT_CHAT_BASE).strip()
            model = model or DEFAULT_DEEPSEEK_VLM_MODEL
        else:
            base = DEFAULT_VLM_BASE
    return key, base, model or DEFAULT_VLM_MODEL


def build_client() -> Optional[VlmClient]:
    key, base, model = resolve_vlm_config()
    if not key:
        return None
    return VlmClient(api_key=key, base_url=base, model=model)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract and curate lecture key frames")
    parser.add_argument("--course", default=os.environ.get("COURSE", ""))
    parser.add_argument("--lecture", default=os.environ.get("LECTURE", ""))
    parser.add_argument("--video", default=os.environ.get("BILI_VIDEO_FILE", ""))
    parser.add_argument("--srt-dir", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--work-dir", default=os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
    parser.add_argument("--max-count", type=int, default=DEFAULT_MAX_FRAMES)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--per-interval", type=int, default=DEFAULT_PER_INTERVAL)
    parser.add_argument("--max-raw", type=int, default=DEFAULT_MAX_RAW)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    video = Path(args.video) if args.video else None
    srt_dir = Path(args.srt_dir) if args.srt_dir else Path("inputs") / args.course / args.lecture
    if args.out:
        out_dir = Path(args.out)
    else:
        out_dir = Path("inbox-checkout") / "inbox" / args.course / args.lecture / "frames"
    work_dir = Path(args.work_dir) / "frames-work"
    cover_file = extract_cover_frame(video, work_dir)

    try:
        result = run_pipeline(
            video=video,
            srt_dir=srt_dir,
            out_dir=out_dir,
            work_dir=work_dir,
            client=build_client(),
            max_count=args.max_count,
            max_bytes=args.max_bytes,
            per_interval=args.per_interval,
            max_raw=args.max_raw,
            cover_file=cover_file,
        )
    except Exception as exc:  # noqa: BLE001 - never fail the workflow on frames
        log("frames: skipped reason=unexpected_error type=%s" % type(exc).__name__)
        return 0
    result.emit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
