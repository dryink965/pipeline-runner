#!/usr/bin/env python3
"""Feishu course lane: Bilibili links and recordings -> course-notes pipeline.

Runs as the course-only intake handler from feishu-inbox.yml. It claims:
  - text messages containing Bilibili links (www.bilibili.com / b23.tv)
  - audio/video file messages (mp3/m4a/aac/wav/flac/ogg/opus/mp4/mov/mkv/webm)
  - image messages, assigned to a course/lecture and stored under inbox/.../board/
  - course reference PDFs preceded by the “课程_” text marker, archived immutably under books/<book-id>/ and indexed by course + semester

This runner does not perform general textbook translation. Course reference PDFs
are retained and parsed locally as source material that lecture notes may cite.

Interaction protocol:
  - recordings/Bilibili: course + lecture, then one lecture title
  - board images: send one or more image messages, answer course + lecture once,
    keep sending images, then send “结束板书上传” to close the batch.
  Board images never ask for per-image or per-lecture titles; the existing
  lecture.yaml is the source of lecture metadata.

State lives in the PRIVATE course-notes-inbox repo:
  incoming/feishu_course_state.json   (Contents API, commit message [skip ci])
Dispatch target: dryink965/pipeline-runner course-notes-bilibili.yml.

Privacy: no lecture content and no titles are printed to the (public) runner
logs; only state transitions. Everything the user sees happens in Feishu.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit, urlunsplit

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

CHAT_ID_DEFAULT = "oc_82814d9b030f1ccc0120bae43fa5faa3"
STATE_REPO = "dryink965/course-notes-inbox"
STATE_PATH = "incoming/feishu_course_state.json"
RUNNER_REPO = "dryink965/pipeline-runner"
WORKFLOW = "course-notes-bilibili.yml"

AUTO_PATTERN = re.compile(r"^[#＃]$")
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
MEDIA_EXTS = AUDIO_EXTS | {".mp4", ".mov", ".mkv", ".webm"}

DEFAULT_STATE = {
    "chat_id": CHAT_ID_DEFAULT,
    "last_create_time": None,
    "pending": None,
}


def log(msg: str) -> None:
    print(msg, flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def github_api(method: str, path: str, token: str, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "feishu-course-lane",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            body = res.read().decode("utf-8")
            return res.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:300]


def load_state(token: str) -> tuple[dict, str | None]:
    inbox_root = os.environ.get("COURSE_INBOX_PATH", "")
    if inbox_root:
        local_state = Path(inbox_root).resolve() / STATE_PATH
        if not local_state.is_file():
            return json.loads(json.dumps(DEFAULT_STATE)), None
        return json.loads(local_state.read_text(encoding="utf-8")), None

    status, resp = github_api(
        "GET", f"/repos/{STATE_REPO}/contents/{STATE_PATH}?ref=main", token
    )
    if status == 404:
        return json.loads(json.dumps(DEFAULT_STATE)), None
    if status != 200:
        raise RuntimeError(f"cannot read lane state: HTTP {status} {str(resp)[:120]}")
    content = base64.b64decode(resp["content"]).decode("utf-8")
    return json.loads(content), resp.get("sha")


def save_state(token: str, state: dict, sha: str | None) -> None:
    inbox_root = os.environ.get("COURSE_INBOX_PATH", "")
    if inbox_root:
        local_state = Path(inbox_root).resolve() / STATE_PATH
        local_state.parent.mkdir(parents=True, exist_ok=True)
        local_state.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return

    body = {
        "message": "ci: course feishu lane state [skip ci]",
        "content": base64.b64encode(
            json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("utf-8"),
        "branch": "main",
    }
    if sha:
        body["sha"] = sha
    status, resp = github_api(
        "PUT", f"/repos/{STATE_REPO}/contents/{STATE_PATH}", token, body
    )
    if status == 409:
        # Someone else wrote the file meanwhile; refresh and retry once.
        _, fresh = github_api("GET", f"/repos/{STATE_REPO}/contents/{STATE_PATH}?ref=main", token)
        if isinstance(fresh, dict) and fresh.get("sha"):
            body["sha"] = fresh["sha"]
            status, resp = github_api(
                "PUT", f"/repos/{STATE_REPO}/contents/{STATE_PATH}", token, body
            )
    if status not in (200, 201):
        raise RuntimeError(f"cannot save lane state: HTTP {status} {str(resp)[:120]}")


class Feishu:
    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self.token = ""

    def _request(self, path: str, *, method: str = "GET", body=None, raw: bool = False, params: str = ""):
        url = f"https://open.feishu.cn/open-apis{path}" + (f"?{params}" if params else "")
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as res:
            payload = res.read()
        if raw:
            return payload
        return json.loads(payload.decode("utf-8"))

    def auth(self) -> None:
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as res:
            data = json.loads(res.read().decode("utf-8"))
        if data.get("code") != 0:
            raise RuntimeError(f"feishu auth failed: {data.get('code')} {data.get('msg')}")
        self.token = data["tenant_access_token"]

    def list_messages(self, chat_id: str, start_time_ms: str | None) -> list[dict]:
        params = [
            "container_id_type=chat",
            f"container_id={chat_id}",
            "sort_type=ByCreateTimeAsc",
            "page_size=50",
        ]
        if start_time_ms:
            # 该接口的 start_time 是秒级时间戳；消息 create_time 是毫秒。
            params.append(f"start_time={int(start_time_ms) // 1000}")
        out: list[dict] = []
        page_token = ""
        while True:
            p = "&".join(params + ([f"page_token={page_token}"] if page_token else []))
            data = self._request("/im/v1/messages", params=p)
            if data.get("code") != 0:
                raise RuntimeError(f"list messages failed: {data.get('code')} {data.get('msg')}")
            items = data.get("data", {}).get("items", []) or []
            out.extend(items)
            if not data.get("data", {}).get("has_more"):
                break
            page_token = data["data"].get("page_token", "")
            if not page_token:
                break
        return out

    def download_resource(self, message_id: str, resource_key: str, resource_type: str) -> bytes:
        return self._request(
            f"/im/v1/messages/{message_id}/resources/{resource_key}",
            params=f"type={resource_type}", raw=True,
        )

    def reply(self, message_id: str, text: str) -> None:
        try:
            self._request(
                f"/im/v1/messages/{message_id}/reply",
                method="POST",
                body={"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
            )
        except Exception as exc:  # reply failure must never break the lane
            log(f"reply failed: {exc}")


def find_bilibili_url(text: str) -> str | None:
    for candidate in re.findall(r"https?://[^\s\"'<>【】（）()]+", text):
        host = urlparse(candidate).netloc.lower()
        if "bilibili.com" in host or "b23.tv" in host:
            return candidate
    return None


# --- Multi-part (P) selection ------------------------------------------------
# Only api.bilibili.com is contacted. No cookie is read or logged; the view API
# is public. Part titles are shown only in the Feishu reply, never in runner logs.
BILIBILI_VIEW_API = "https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
BILIBILI_VIEW_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}


def parse_bilibili_link(url: str) -> tuple[str | None, int | None]:
    """Return (bvid, explicit ?p= number) for a Bilibili video link.

    Short links (b23.tv) have no bvid in the path and are left to the legacy
    flow; a missing bvid never blocks the lane.
    """
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return None, None
    host = parsed.netloc.lower()
    if "bilibili.com" not in host and "b23.tv" not in host:
        return None, None
    match = re.search(r"(?i)/video/(BV[0-9A-Za-z]{10})", parsed.path)
    if not match:
        match = re.search(r"(?i)\b(BV[0-9A-Za-z]{10})\b", parsed.path)
    bvid = match.group(1) if match else None
    explicit_page = None
    if bvid:
        raw = parse_qs(parsed.query).get("p", [""])[0]
        if str(raw).isdigit() and int(raw) > 0:
            explicit_page = int(raw)
    return bvid, explicit_page


def _format_duration(seconds: int) -> str:
    total = max(0, int(seconds or 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def fetch_bilibili_pages(bvid: str, timeout: int = 10) -> list[dict]:
    """Read the view API page list. Never raises: intake must stay available."""
    if not bvid:
        return []
    req = urllib.request.Request(
        BILIBILI_VIEW_API.format(bvid=bvid), headers=BILIBILI_VIEW_HEADERS
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            data = json.loads(res.read().decode("utf-8"))
        if data.get("code") != 0:
            return []
        raw_pages = (data.get("data") or {}).get("pages") or []
        if not isinstance(raw_pages, list):
            return []
        pages = []
        for item in raw_pages:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get("page"))
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            pages.append({
                "page": number,
                "part": str(item.get("part") or "").strip() or f"P{number}",
                "duration": int(item.get("duration") or 0),
            })
        return pages
    except Exception:
        return []


def needs_part_selection(explicit_page: int | None, pages: list[dict] | None) -> bool:
    """Ask only for links without ?p= that the view API reports as multi-part."""
    return explicit_page is None and len(pages or []) > 1


def make_bilibili_pending(
    url: str,
    message_id: str,
    pages: list[dict] | None = None,
    explicit_page: int | None = None,
) -> dict:
    """Build a fresh pending: a new link always overrides any earlier pending."""
    pending = {
        "stage": "q1",
        "kind": "bilibili",
        "bilibili_url": url,
        "source_message_id": message_id,
        "asked_at": now_iso(),
    }
    if needs_part_selection(explicit_page, pages):
        pending["stage"] = "parts"
        pending["parts"] = list(pages or [])
    return pending


PARTS_Q_TEXT = (
    "检测到这个视频有多个分P。请回复要导入的分P：\n"
    "支持 1,3-5（逗号和区间）、全部、或单个数字（如 2）。\n"
    "讲次名将自动取每个分P的标题。"
)


def parts_question_text(pages: list[dict]) -> str:
    """List every part (number, title, duration) for the user to choose from."""
    lines = [PARTS_Q_TEXT, ""]
    for item in pages:
        lines.append(
            f"P{item['page']} {item['part']}（{_format_duration(item.get('duration', 0))}）"
        )
    lines.extend(["", "请回复：1,3-5 / 全部 / 2"])
    return "\n".join(lines)


def parse_part_selection(text: str, pages: list[dict]) -> list[dict] | None:
    """Parse '1,3-5', '全部' or '2' into page dicts; None means retry."""
    value = str(text or "").strip()
    if not value:
        return None
    available: dict[int, dict] = {}
    for item in pages or []:
        try:
            number = int(item["page"])
        except (KeyError, TypeError, ValueError):
            continue
        available[number] = item
    if not available:
        return None
    if value in {"全部", "所有", "全", "all", "ALL"}:
        return [available[number] for number in sorted(available)]
    selected: set[int] = set()
    for token in re.split(r"[,，、\s]+", value):
        token = token.strip()
        if not token:
            continue
        span = re.fullmatch(r"(\d+)\s*[-~～—–]\s*(\d+)", token)
        if span:
            start, end = int(span.group(1)), int(span.group(2))
            if start > end or end - start > 100:
                return None
            selected.update(
                number for number in range(start, end + 1) if number in available
            )
            continue
        if not token.isdigit():
            return None
        number = int(token)
        if number in available:
            selected.add(number)
    if not selected:
        return None
    return [available[number] for number in sorted(selected)]


def with_page_param(url: str, page: int) -> str:
    """Return the link with ?p=page set, preserving other query parameters."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return url
    query = parse_qs(parts.query, keep_blank_values=True)
    query["p"] = [str(int(page))]
    return urlunsplit((
        parts.scheme, parts.netloc, parts.path,
        urlencode(query, doseq=True), parts.fragment,
    ))


PARTS_MULTI_Q1_TEXT = (
    "已选择 {count} 个分P。\n"
    "请回复课程名（讲次名用 # 代替即可；各P的讲次名会自动取对应分P标题）。"
)


def dispatch_selected_parts(token: str, pending: dict, pages: list[dict]) -> tuple[int, int]:
    """Dispatch one workflow per part; lecture names come from each part title."""
    succeeded = 0
    failed = 0
    base_url = pending["bilibili_url"]
    for page in pages:
        part_pending = dict(pending)
        part_pending["bilibili_url"] = with_page_param(base_url, page["page"])
        part_pending["lecture"] = page["part"]
        ok, _ = dispatch(token, part_pending, "")
        if ok:
            succeeded += 1
        else:
            failed += 1
    return succeeded, failed


def is_auto(text: str) -> bool:
    return bool(AUTO_PATTERN.match(text.strip()))


def parse_course_lecture(text: str) -> tuple[str, str] | None:
    """Return (course, lecture); empty part = auto-name. None = unparseable."""
    tokens = [t for t in re.split(r"\s+", text.strip()) if t]
    if len(tokens) == 1 and is_auto(tokens[0]):
        return "", ""
    if len(tokens) == 2:
        course, lecture = tokens
        if is_auto(course):
            course = ""
        elif course in {".", ".."} or "/" in course or "\\" in course:
            return None
        if is_auto(lecture):
            lecture = ""
        elif lecture in {".", ".."} or "/" in lecture or "\\" in lecture:
            return None
        return course, lecture
    return None


def sanitize_slug(name: str) -> str:
    kept = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in name)
    kept = re.sub(r"-{2,}", "-", kept).strip("-._")
    return kept


def q1_text(kind: str, file_name: str, override: bool) -> str:
    head = "✅ 已收到新的" if override else "✅ 已收到"
    what = ("B站链接" if kind == "bilibili" else
            f"板书图片《{file_name}》" if kind == "board_image" else
            f"录音《{file_name}》")
    return (
        f"{head}{what}。\n"
        + ("请回复【课程名 讲次名】（用空格隔开，例如：微分几何 第02讲）；板书图片必须填写两项，且该讲次需先有录音和 lecture.yaml。"
         if kind == "board_image" else
         "请回复【课程名 讲次名】（用空格隔开，例如：微分几何 第02讲）。\n"
         "哪一部分不确定，就用 # 代替（只发一个 # 就是全部自动取名）。")
    )


Q1_HINT = (
    "格式没认出来。请回复【课程名 讲次名】（用空格隔开，两部分都要有；"
    "不确定的部分用 # 代替）；或只发一个 # 全部自动取名。"
)

Q2_TEXT = (
    "已记录：课程《{course}》讲次《{lecture}》。\n"
    "请回复本讲标题；不确定就回复 # 自动取名。"
)

BOARD_BATCH_CLOSE = {"结束板书上传", "板书上传完成", "完成板书上传", "结束上传"}

def is_board_batch_close(text: str) -> bool:
    return str(text or "").strip() in BOARD_BATCH_CLOSE

def board_image_item(message_id: str, image_key: str) -> dict:
    return {"file_message_id": str(message_id), "file_key": str(image_key)}


def extract_post_image_keys(content: dict) -> list[str]:
    """Extract image_key values from Feishu rich-post content, preserving order."""
    found: list[str] = []

    def walk(value):
        if isinstance(value, dict):
            if value.get("tag") == "img" and value.get("image_key"):
                found.append(str(value["image_key"]))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(content)
    return list(dict.fromkeys(found))


RUN_TEXT = (
    "🚀 开跑：课程《{course}》讲次《{lecture}》标题《{title}》。\n"
    "预计几十分钟（长的录音更久）；完成或失败我都会在这里回复你。"
)

DISPATCH_FAIL_TEXT = "⚠️ 开跑失败（系统原因），请稍后再发一次链接或录音。"


def effective_names(pending: dict) -> tuple[str, str]:
    default_course = "bilibili-import" if pending["kind"] == "bilibili" else "飞书录音"
    course = pending.get("course") or default_course
    lecture = pending.get("lecture") or "（自动）"
    return course, lecture


def resolve_existing_lecture_dir(inbox_root: Path, course: str, lecture: str) -> Path:
    """Resolve an exact lecture directory or a unique numbered-lecture prefix."""
    course_dir = inbox_root / "inbox" / course
    exact = course_dir / lecture
    if exact.is_dir():
        return exact
    if not course_dir.is_dir():
        return exact
    prefixes = tuple(lecture + separator for separator in ("_", "-", " "))
    candidates = [
        path for path in course_dir.iterdir()
        if path.is_dir() and path.name.startswith(prefixes)
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise FileNotFoundError(
            f"讲次“{lecture}”匹配到多个目录，请回复完整讲次名以明确归属："
            + "、".join(path.name for path in sorted(candidates))
        )
    return exact


class BoardImageSourceError(ValueError):
    """Raised when a lecture is not explicitly eligible for board-photo intake."""


def _yaml_direct_child_scalar(content: str, section: str, key: str) -> str | None:
    """Read a generated lecture.yaml scalar without requiring a YAML dependency."""
    section_match = re.search(
        rf"(?ms)^{re.escape(section)}:[ \t]*\r?\n"
        rf"((?:^[ \t]+.*(?:\r?\n|$))*)",
        content,
    )
    if not section_match:
        return None
    child = re.search(
        rf"(?m)^  {re.escape(key)}:[ \t]*(.*?)[ \t]*$",
        section_match.group(1),
    )
    if not child:
        return None
    value = child.group(1).strip()
    if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
        value = value[1:-1]
    return value or None


def validate_board_image_source(meta: Path) -> None:
    """Allow board photos only for explicitly tagged Feishu classroom recordings."""
    content = meta.read_text(encoding="utf-8")
    source_type = _yaml_direct_child_scalar(content, "source", "type")
    site_source_type = _yaml_direct_child_scalar(content, "site", "source_type")

    if source_type == "bilibili" or site_source_type == "B站视频":
        raise BoardImageSourceError(
            "该课程来自 B站链接，不需要上传板书；本次图片未下载、未归档"
        )
    if source_type != "recording" or site_source_type != "课堂录音":
        raise BoardImageSourceError(
            "课程来源未明确标记为课堂录音；为避免误归档，本次图片未下载、未归档"
        )


def save_board_image(fs: Feishu, pending: dict, title: str, inbox_root: Path) -> str:
    course = sanitize_slug(pending.get("course", ""))
    lecture = sanitize_slug(pending.get("lecture", ""))
    if not course or not lecture:
        raise ValueError("课程名和讲次名不能为空；板书图片必须明确归属")
    lecture_dir = resolve_existing_lecture_dir(inbox_root, course, lecture)
    meta = lecture_dir / "lecture.yaml"
    if not meta.is_file():
        raise FileNotFoundError("该讲次尚无 lecture.yaml；请先上传课程录音和讲次配置，再发送板书图片")
    # Enforce source policy before checking/downloading any Feishu image bytes.
    validate_board_image_source(meta)
    audio_files = [
        path for path in lecture_dir.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_EXTS
    ]
    if not audio_files:
        raise FileNotFoundError("该讲次尚无录音文件；请先上传课程录音，再发送板书图片")
    payload = fs.download_resource(pending["file_message_id"], pending["file_key"], "image")
    if not payload:
        raise RuntimeError("飞书返回了空图片")
    if len(payload) > 20 * 1024 * 1024:
        raise RuntimeError("板书图片超过 20 MiB 上限")
    if payload.startswith(b"\xff\xd8\xff"):
        ext = ".jpg"
    elif payload.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif payload[4:12] in (b"ftypheic", b"ftypheix", b"ftyphevc", b"ftypmif1"):
        ext = ".heic"
    else:
        raise RuntimeError("无法识别板书图片格式（仅接受 HEIC/JPG/PNG）")
    board_dir = lecture_dir / "board"
    board_dir.mkdir(parents=True, exist_ok=True)
    existing = [p for p in board_dir.iterdir() if p.is_file() and p.suffix.lower() in {".heic", ".jpg", ".jpeg", ".png"}]
    key_suffix = hashlib.sha256(str(pending["file_key"]).encode("utf-8")).hexdigest()[:8]
    target = board_dir / f"feishu-{pending['file_message_id']}-{key_suffix}{ext}"
    if target.exists():
        return str(target.relative_to(inbox_root))
    if len(existing) >= 9:
        raise RuntimeError("每讲最多接收 9 张板书照片")
    target.write_bytes(payload)

    # A metadata comment makes lecture.yaml part of the push diff. The existing
    # stage-0 receiver resolves the target lecture from changed lecture.yaml paths.
    meta_text = meta.read_text(encoding="utf-8")
    if "board:" not in meta_text:
        meta_text = meta_text.rstrip() + "\n\nboard:\n  photos: board/\n  caption_model: auto\n"
    meta_text = meta_text.rstrip() + f"\n# Feishu board image update: {pending['file_message_id']}\n"
    meta.write_text(meta_text, encoding="utf-8")
    return str(target.relative_to(inbox_root))


def save_board_images(fs: Feishu, pending: dict, inbox_root: Path) -> list[str]:
    """Save every image in a board batch; repeated calls are idempotent."""
    saved = []
    images = pending.get("images") or []
    if not images and pending.get("file_message_id"):
        images = [pending]
    for item in images:
        image_pending = {
            "course": pending.get("course", ""),
            "lecture": pending.get("lecture", ""),
            "file_message_id": item["file_message_id"],
            "file_key": item["file_key"],
        }
        saved.append(save_board_image(fs, image_pending, "", inbox_root))
    return saved


def dispatch(token: str, pending: dict, title: str) -> tuple[bool, str]:
    inputs: dict = {"course_name": pending.get("course_name") or pending.get("course", ""), "lecture_title": title}
    if pending["kind"] == "bilibili":
        inputs["bilibili_url"] = pending["bilibili_url"]
    elif pending["kind"] == "recording":
        inputs["feishu_message_id"] = pending["file_message_id"]
        inputs["feishu_file_key"] = pending["file_key"]
        inputs["feishu_file_name"] = pending["file_name"]
    inputs["course"] = pending.get("course", "")
    inputs["lecture"] = pending.get("lecture", "")
    status, resp = github_api(
        "POST",
        f"/repos/{RUNNER_REPO}/actions/workflows/{WORKFLOW}/dispatches",
        token,
        {"ref": "main", "inputs": inputs},
    )
    if status != 204:
        return False, f"HTTP {status} {str(resp)[:120]}"
    return True, ""


def parse_course_semester(text: str) -> tuple[str, str] | None:
    """Parse the required '课程名 学期' answer for a course reference book."""
    value = str(text or "").strip()
    parts = [part.strip() for part in value.split("|", 1)] if "|" in value else value.split(maxsplit=1)
    if len(parts) != 2:
        return None
    course, semester = (part.strip() for part in parts)
    if not course or not semester:
        return None
    combined = course + semester
    if "/" in combined or chr(92) in combined or any(ord(char) < 32 for char in combined):
        return None
    if course in {".", ".."} or semester in {".", ".."}:
        return None
    return course, semester


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    temporary.replace(path)


def archive_course_book(
    fs: Feishu, pending: dict, inbox_root: Path, course: str, semester: str
) -> dict:
    """Archive an immutable course book and link it into a course-semester catalogue."""
    file_name = str(pending.get("file_name") or "course-book.pdf")
    file_key = str(pending.get("file_key") or "")
    message_id = str(pending.get("file_message_id") or "")
    if not file_key or not message_id:
        raise ValueError("课程教材消息缺少 file_key 或 message_id")
    payload = fs.download_resource(message_id, file_key, "file")
    if not payload.startswith(b"%PDF-"):
        raise RuntimeError("下载内容不是有效 PDF")
    # Leave margin below GitHub's 100 MiB single-file hard limit.
    if len(payload) > 90 * 1024 * 1024:
        raise RuntimeError("课程教材超过 90 MiB 安全上限；请压缩 PDF 或改用经确认的对象存储入口")
    digest = hashlib.sha256(payload).hexdigest()
    book_id = "book-" + digest[:20]
    book_dir = inbox_root / "books" / book_id
    original = book_dir / "original.pdf"
    manifest_path = book_dir / "manifest.json"
    title = Path(file_name).stem.strip() or book_id

    if original.exists():
        existing_digest = hashlib.sha256(original.read_bytes()).hexdigest()
        if existing_digest != digest:
            raise RuntimeError(f"教材 ID 冲突，拒绝覆盖原件：{book_id}")
    else:
        original.parent.mkdir(parents=True, exist_ok=True)
        temporary_original = original.with_name("original.pdf.tmp")
        temporary_original.write_bytes(payload)
        temporary_original.replace(original)

    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("original_sha256") != digest:
            raise RuntimeError(f"现有 manifest 与原件 SHA-256 不一致，拒绝修改：{book_id}")
    else:
        manifest = {
            "schema_version": 1,
            "book_id": book_id,
            "title": title,
            "source_file_name": file_name,
            "original_file": f"books/{book_id}/original.pdf",
            "original_file_size_bytes": len(payload),
            "original_sha256": digest,
            "original_retained": True,
            "created_at": now_iso(),
            "mineru": {"status": "pending_local", "model_version": "basic-local", "volumes": []},
            "quality_check": {"status": "not_started"},
            "associations": [],
        }

    course_slug = sanitize_slug(course).lower()
    semester_slug = sanitize_slug(semester).lower()
    if not course_slug or not semester_slug:
        raise ValueError("课程名或学期无法转换为有效目录标识")
    association = {
        "course": course,
        "course_slug": course_slug,
        "semester": semester,
        "semester_slug": semester_slug,
    }
    associations = manifest.setdefault("associations", [])
    if not any(
        item.get("course_slug") == course_slug and item.get("semester_slug") == semester_slug
        for item in associations
    ):
        associations.append(association)
    manifest["updated_at"] = now_iso()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")

    semester_dir = inbox_root / "courses" / course_slug / semester_slug
    catalogue_path = semester_dir / "manifest.json"
    catalogue_path.parent.mkdir(parents=True, exist_ok=True)
    if catalogue_path.exists():
        catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
        if catalogue.get("course_slug") != course_slug or catalogue.get("semester_slug") != semester_slug:
            raise RuntimeError("课程学期索引与目录标识冲突，拒绝覆盖")
    else:
        catalogue = {
            "schema_version": 1,
            "course": course,
            "course_slug": course_slug,
            "semester": semester,
            "semester_slug": semester_slug,
            "created_at": now_iso(),
            "books": [],
        }
    books = catalogue.setdefault("books", [])
    if not any(item.get("book_id") == book_id for item in books):
        books.append({
            "book_id": book_id,
            "title": title,
            "source_file_name": file_name,
            "original_sha256": digest,
        })
    catalogue["updated_at"] = now_iso()
    write_json_atomic(catalogue_path, catalogue)
    return {"book_id": book_id, "title": title, "size_bytes": len(payload), "sha256": digest}


def is_course_pdf_marker(text: str) -> bool:
    return str(text or "").strip().lower() in {"课程_", "course_"}


def course_pdf_marker_is_fresh(marker: dict | None, create_time: str | int) -> bool:
    if not marker:
        return False
    try:
        delta = int(create_time) - int(marker.get("create_time", 0))
    except (TypeError, ValueError):
        return False
    return 0 <= delta <= 30 * 60 * 1000

def course_pdf_marker_applies_to_message(
    marker: dict | None, msg_type: str, file_name: str, create_time: str | int
) -> bool:
    """Only the immediately following user PDF may consume a course marker."""
    return (
        bool(marker)
        and msg_type == "file"
        and Path(str(file_name or "")).suffix.lower() == ".pdf"
        and course_pdf_marker_is_fresh(marker, create_time)
    )


def advance_course_pdf_marker(
    marker: dict | None, message: dict, content: dict
) -> tuple[bool, bool, dict | None]:
    """Advance the one-shot marker for one user message.

    Returns (is_marker_text, is_tagged_pdf, next_marker). Call only for user messages.
    """
    msg_type = str(message.get("msg_type", ""))
    create_time = message.get("create_time", "0")
    marker_text = msg_type == "text" and is_course_pdf_marker(content.get("text", ""))
    tagged_pdf = course_pdf_marker_applies_to_message(
        marker, msg_type, str(content.get("file_name", "") or ""), create_time
    )
    if marker_text:
        next_marker = {
            "message_id": str(message.get("message_id", "")),
            "create_time": str(create_time),
        }
    elif marker is not None and not tagged_pdf:
        next_marker = None
    elif tagged_pdf:
        next_marker = None
    else:
        next_marker = None
    return marker_text, tagged_pdf, next_marker


def is_course_reference_pdf(file_name: str, tagged_by_chat_marker: bool = False) -> bool:
    """Classify course reference PDFs. Recognition is chat-marker-only: the user
    must first send the “课程_” text marker, then the PDF. Filename prefixes no
    longer trigger classification (removed 2026-12-02 to avoid accidental intake)."""
    if not tagged_by_chat_marker:
        return False
    return Path(str(file_name or "")).suffix.lower() == ".pdf"


def select_new_user_messages(messages: list[dict], state: dict) -> tuple[list[dict], bool]:
    """Filter the inclusive, second-granularity Feishu query by millisecond watermark."""
    watermark = int(state.get("last_create_time") or 0)
    migrated = "last_message_ids" not in state
    if migrated:
        state["last_message_ids"] = [
            str(m.get("message_id", ""))
            for m in messages
            if int(m.get("create_time", "0")) == watermark and m.get("message_id")
        ]
    seen = set(state.get("last_message_ids") or [])
    selected = []
    for message in messages:
        if (message.get("sender") or {}).get("sender_type") != "user":
            continue
        timestamp = int(message.get("create_time", "0"))
        message_id = str(message.get("message_id", ""))
        if timestamp > watermark or (timestamp == watermark and message_id not in seen):
            selected.append(message)
    return selected, migrated


def advance_message_watermark(messages: list[dict], state: dict) -> bool:
    previous = int(state.get("last_create_time") or 0)
    newest = max((int(m.get("create_time", "0")) for m in messages), default=0)
    if newest < previous or newest == 0:
        return False
    ids = [
        str(m.get("message_id", ""))
        for m in messages
        if int(m.get("create_time", "0")) == newest and m.get("message_id")
    ]
    if newest > previous:
        state["last_create_time"] = str(newest)
        state["last_message_ids"] = ids
        return True
    merged = list(dict.fromkeys((state.get("last_message_ids") or []) + ids))
    changed = merged != state.get("last_message_ids", [])
    state["last_message_ids"] = merged
    return changed


def main() -> int:
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    inbox_token = os.environ.get("INBOX_TOKEN", "")
    runner_token = os.environ.get("RUNNER_PAT", "")
    dry_run = os.environ.get("COURSE_DRY_RUN", "") == "1"
    if not app_id or not app_secret:
        log("FEISHU_APP_ID / FEISHU_APP_SECRET missing")
        return 2
    if not inbox_token:
        log("INBOX_TOKEN missing (course-notes-inbox contents RW)")
        return 2

    state, state_sha = load_state(inbox_token)
    chat_id = state.get("chat_id") or CHAT_ID_DEFAULT

    fs = Feishu(app_id, app_secret)
    fs.auth()

    messages = fs.list_messages(chat_id, state.get("last_create_time"))
    user_messages, cursor_migrated = select_new_user_messages(messages, state)
    log(f"history fetched: {len(messages)} messages, {len(user_messages)} new user messages")

    if state.get("last_create_time") is None:
        # Bootstrap: never interrogate the user about old history.
        newest = max(
            (int(m.get("create_time", "0")) for m in messages),
            default=int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
        )
        state["last_create_time"] = str(newest)
        state["last_message_ids"] = [
            str(m.get("message_id", ""))
            for m in messages
            if int(m.get("create_time", "0")) == newest and m.get("message_id")
        ]
        log("bootstrap: starting from the latest message; history skipped")
        if not dry_run:
            save_state(inbox_token, state, state_sha)
        return 0

    pending = state.get("pending")
    course_pdf_marker = state.get("course_pdf_marker")
    state_changed = cursor_migrated

    for msg in user_messages:
        message_id = msg.get("message_id", "")
        msg_type = msg.get("msg_type", "")
        try:
            content = json.loads(msg.get("body", {}).get("content", "{}"))
        except ValueError:
            content = {}

        marker_message, marker_pdf_message, next_course_pdf_marker = advance_course_pdf_marker(
            course_pdf_marker, msg, content
        )
        if next_course_pdf_marker != course_pdf_marker:
            course_pdf_marker = next_course_pdf_marker
            state_changed = True

        if msg_type == "text":
            text = str(content.get("text", "") or "")
            if marker_message:
                state_changed = True
                log("input: one-shot course PDF marker")
                if not dry_run:
                    fs.reply(message_id, "✅ 已识别为课程资料备注。请紧接着发送 PDF，无需修改文件名；该备注只对下一条 PDF 生效。")
                continue
            if course_pdf_marker:
                course_pdf_marker = None
                state_changed = True
            if pending and pending.get("kind") == "course_book" and pending.get("stage") == "metadata" and text.strip() in {"取消教材", "取消", "cancel"}:
                pending = None
                state_changed = True
                if not dry_run:
                    fs.reply(message_id, "已取消本次课程教材登记。原 PDF 未下载、未归档；你可以重新发送教材。")
                continue
            if pending and pending.get("kind") == "course_book" and pending.get("stage") == "metadata":
                parsed = parse_course_semester(text)
                if parsed is None:
                    if not dry_run:
                        fs.reply(message_id, "格式未识别。请回复【课程名 | 学期】，例如：微分几何 | 2026-秋季。课程名含空格时请使用竖线分隔。回复“取消教材”可取消本次登记。")
                    continue
                course_name, semester_name = parsed
                inbox_root = Path(os.environ.get("COURSE_INBOX_PATH", "course-inbox")).resolve()
                try:
                    result = archive_course_book(fs, pending, inbox_root, course_name, semester_name)
                    pending = None
                    state_changed = True
                    log("input: course-semester textbook archived")
                    if not dry_run:
                        fs.reply(
                            message_id,
                            f"✅ 已归档《{result['title']}》到【{course_name} / {semester_name}】教材库。\n"
                            f"教材 ID：{result['book_id']}\n"
                            "原始 PDF 已保留；MinerU 本地解析任务将在归档提交后启动。后续讲次可在 lecture.yaml 中引用这个教材 ID。",
                        )
                except Exception as exc:
                    log(f"course book archive failed: {exc}")
                    if not dry_run:
                        fs.reply(message_id, f"⚠️ 课程教材归档失败：{str(exc)[:180]}。原文件不会被覆盖。可重新回复课程名和学期重试。")
                continue

            if pending and pending.get("kind") == "board_image" and pending.get("stage") == "board_batch":
                if is_board_batch_close(text):
                    inbox_root = Path(os.environ.get("COURSE_INBOX_PATH", "course-inbox")).resolve()
                    try:
                        remaining = [] if dry_run else save_board_images(fs, pending, inbox_root)
                        count = int(pending.get("saved_count", 0)) + len(remaining)
                        pending = None
                        state_changed = True
                        if not dry_run:
                            fs.reply(message_id, f"✅ 本讲板书图片收集完成，共归档 {count} 张。")
                    except BoardImageSourceError as exc:
                        pending = None
                        state_changed = True
                        log(f"board batch cancelled by source policy: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ {exc}；板书批次已取消。")
                    except Exception as exc:
                        state_changed = True
                        log(f"board batch close blocked by unsaved images: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ 还有图片未成功归档，批次暂不关闭：{str(exc)[:140]}。请重新发送失败图片后再结束。")
                elif not dry_run:
                    fs.reply(message_id, "当前正在收集这一讲的板书图片。请继续发送图片；全部发完后回复【结束板书上传】。")
                continue
            url = find_bilibili_url(text)
            if url:
                override = bool(pending)
                # A new link always replaces the current pending, exactly like
                # the legacy flow. Query the view API only for a plain link so
                # an explicit ?p=N keeps the unchanged legacy behaviour.
                bvid, explicit_page = parse_bilibili_link(url)
                pages = fetch_bilibili_pages(bvid) if (bvid and explicit_page is None) else []
                pending = make_bilibili_pending(url, message_id, pages, explicit_page)
                state_changed = True
                log("input: bilibili link" + (" (override)" if override else ""))
                if pending["stage"] == "parts":
                    log("parts question sent")
                if not dry_run:
                    if pending["stage"] == "parts":
                        fs.reply(message_id, parts_question_text(pages))
                    else:
                        fs.reply(message_id, q1_text("bilibili", "", override))
                continue
            if pending and pending.get("stage") == "parts":
                selected = parse_part_selection(text, pending.get("parts") or [])
                if selected is None:
                    log("parts answer: unparseable; hint sent")
                    if not dry_run:
                        fs.reply(message_id, PARTS_Q_TEXT)
                    continue
                base_url = pending["bilibili_url"]
                pending.pop("parts", None)
                state_changed = True
                if len(selected) == 1:
                    # Exactly one P: continue the unchanged q1 -> q2 flow with
                    # the chosen page pinned into the URL.
                    pending["bilibili_url"] = with_page_param(base_url, selected[0]["page"])
                    pending["stage"] = "q1"
                    log("parts answered: single P; q1/q2 continues")
                    if not dry_run:
                        fs.reply(message_id, q1_text("bilibili", "", False))
                    continue
                # Multiple P: one shared course answer; lecture names come from
                # each part title. There is deliberately no Q2 title question.
                pending["selected_pages"] = selected
                pending["stage"] = "q1"
                log(f"parts answered: {len(selected)} P selected")
                if not dry_run:
                    fs.reply(message_id, PARTS_MULTI_Q1_TEXT.format(count=len(selected)))
                continue
            if pending and pending.get("stage") == "q1":
                parsed = parse_course_lecture(text)
                if parsed is None:
                    log("q1 answer: unparseable; hint sent")
                    if not dry_run:
                        fs.reply(message_id, Q1_HINT)
                    continue
                if pending.get("kind") == "board_image" and (not parsed[0] or not parsed[1]):
                    if not dry_run:
                        fs.reply(message_id, "板书图片必须填写课程名和讲次名，请按【课程名 讲次名】回复。")
                    continue
                pending["course"], pending["lecture"] = parsed
                state_changed = True
                course, lecture = effective_names(pending)
                if pending.get("kind") == "bilibili" and len(pending.get("selected_pages") or []) > 1:
                    # Multi-part import: lecture names are taken from each part
                    # title; there is deliberately no Q2 title question.
                    pages = pending["selected_pages"]
                    if dry_run:
                        log(f"dry-run: multi-part dispatch skipped ({len(pages)} P)")
                    else:
                        succeeded, failed = dispatch_selected_parts(runner_token, pending, pages)
                        log(f"multi-part dispatch: {succeeded} ok, {failed} failed")
                        fs.reply(
                            message_id,
                            f"✅ 课程《{course}》的 {len(pages)} 个分P已提交"
                            f"（成功 {succeeded}，失败 {failed}）。",
                        )
                    pending = None
                    continue
                pending["stage"] = "q1" if pending.get("kind") == "board_image" else "q2"
                log("q1 ok: course/lecture recorded (auto parts allowed)")
                if pending.get("kind") == "board_image":
                    inbox_root = Path(os.environ.get("COURSE_INBOX_PATH", "course-inbox")).resolve()
                    if not inbox_root.is_dir():
                        if not dry_run:
                            fs.reply(message_id, "⚠️ 课程收件箱不可用；图片仍待归档，请稍后重试。")
                        continue
                    try:
                        saved = [] if dry_run else save_board_images(fs, pending, inbox_root)
                        pending["stage"] = "board_batch"
                        pending["saved_count"] = int(pending.get("saved_count", 0)) + len(saved)
                        pending["images"] = []
                        state_changed = True
                        if not dry_run:
                            fs.reply(
                                message_id,
                                f"✅ 已归档本批 {len(saved)} 张板书图片。你可以继续发送同一讲的图片；全部发完后回复【结束板书上传】。",
                            )
                    except BoardImageSourceError as exc:
                        pending = None
                        state_changed = True
                        log(f"board image rejected by source policy: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ {exc}")
                    except Exception as exc:
                        pending["stage"] = "q1"
                        state_changed = True
                        log(f"board image batch archive failed: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ 板书图片归档未完成：{str(exc)[:160]}。请重新回复【课程名 讲次名】重试。")
                    continue
                if not dry_run:
                    fs.reply(
                        message_id,
                        Q2_TEXT.format(
                            course=course if pending.get("course") else "自动",
                            lecture=lecture if pending.get("lecture") else "自动",
                        ),
                    )
                continue
            if pending and pending.get("stage") == "q2":
                title = "" if is_auto(text) else text.strip()
                pending["title"] = title
                course, lecture = effective_names(pending)
                log(f"q2 answered: title auto={not title}")
                if pending["kind"] == "board_image":
                    # Backward compatibility: finish a legacy pending image without a title.
                    pending["images"] = pending.get("images") or (
                        [board_image_item(pending["file_message_id"], pending["file_key"])]
                        if pending.get("file_message_id") else []
                    )
                    inbox_root = Path(os.environ.get("COURSE_INBOX_PATH", "course-inbox")).resolve()
                    try:
                        saved = [] if dry_run else save_board_images(fs, pending, inbox_root)
                        pending["saved_count"] = int(pending.get("saved_count", 0)) + len(saved)
                        pending["images"] = []
                        pending["stage"] = "board_batch"
                        state_changed = True
                        if not dry_run:
                            fs.reply(message_id, f"✅ 已归档 {len(saved)} 张板书图片。继续发送同一讲的图片，完成后回复【结束板书上传】。")
                    except BoardImageSourceError as exc:
                        pending = None
                        state_changed = True
                        log(f"legacy board image rejected by source policy: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ {exc}")
                    except Exception as exc:
                        log(f"legacy board image archive failed: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ 板书图片归档失败：{str(exc)[:160]}")
                    continue
                if dry_run:
                    log("dry-run: dispatch skipped")
                    pending = None
                    state_changed = True
                    continue
                ok, detail = dispatch(runner_token, pending, title)
                if ok:
                    log("dispatched course-notes workflow")
                    fs.reply(
                        message_id,
                        RUN_TEXT.format(
                            course=course,
                            lecture=lecture,
                            title=title or "（自动取名）",
                        ),
                    )
                else:
                    log(f"dispatch FAILED: {detail}")
                    fs.reply(message_id, DISPATCH_FAIL_TEXT)
                pending = None
                state_changed = True
                continue
            # stray text with nothing pending: stay silent
            continue

        if msg_type in {"image", "post"}:
            image_keys = (
                [str(content.get("image_key", "") or "")]
                if msg_type == "image" else extract_post_image_keys(content)
            )
            image_keys = [key for key in image_keys if key]
            if not image_keys:
                log("image/post message without image_key; skipped")
                continue
            incoming = [board_image_item(message_id, key) for key in image_keys]
            if pending and pending.get("kind") == "board_image":
                if pending.get("stage") == "q1":
                    pending.setdefault("images", []).extend(incoming)
                    state_changed = True
                    log(f"input: {len(incoming)} board image(s) added to pending batch")
                    if not dry_run:
                        fs.reply(message_id, f"已加入本批板书图片（当前 {len(pending['images'])} 张）；请一次性回复课程名和讲次名即可。")
                elif pending.get("stage") == "board_batch":
                    pending.setdefault("images", []).extend(incoming)
                    inbox_root = Path(os.environ.get("COURSE_INBOX_PATH", "course-inbox")).resolve()
                    try:
                        saved = [] if dry_run else save_board_images(fs, pending, inbox_root)
                        pending["saved_count"] = int(pending.get("saved_count", 0)) + len(saved)
                        pending["images"] = []
                        state_changed = True
                        log(f"input: {len(saved)} board image(s) appended to active lecture batch")
                        if not dry_run:
                            fs.reply(message_id, f"✅ 已加入本讲板书图片（本次 {len(saved)} 张，累计 {pending['saved_count']} 张）。继续发送即可，完成后回复【结束板书上传】。")
                    except BoardImageSourceError as exc:
                        pending = None
                        state_changed = True
                        log(f"board batch cancelled by source policy: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ {exc}；板书批次已取消。")
                    except Exception as exc:
                        state_changed = True
                        log(f"board image append failed: {exc}")
                        if not dry_run:
                            fs.reply(message_id, f"⚠️ 本批图片尚未全部归档：{str(exc)[:160]}。可以重新发送图片消息重试。")
                continue
            if pending:
                if not dry_run:
                    fs.reply(message_id, "⚠️ 你还有一项课程资料正在处理。请先完成它，再发送板书图片；当前图片未覆盖原任务。")
                continue
            pending = {
                "stage": "q1", "kind": "board_image",
                "images": incoming, "saved_count": 0,
                "source_message_id": message_id,
                "asked_at": now_iso(),
            }
            state_changed = True
            log(f"input: new board image batch ({len(incoming)} image(s))")
            if not dry_run:
                fs.reply(message_id, "✅ 已收到板书图片。你可以连续发送本讲的其他图片；发送完后，回复一次【课程名 讲次名】即可。")
            continue

        if msg_type == "file":
            file_name = str(content.get("file_name", "") or "")
            file_key = str(content.get("file_key", "") or "")
            ext = Path(file_name).suffix.lower()
            # Use marker_pdf_message captured by advance_course_pdf_marker above.
            # course_pdf_marker has already advanced (and is now None) for this same PDF.
            if is_course_reference_pdf(file_name, marker_pdf_message):
                course_pdf_marker = None
                state_changed = True
                if pending:
                    if not dry_run:
                        fs.reply(message_id, "⚠️ 还有一项课程资料正在等待归属确认。请先完成上一项，再发送下一本教材。")
                    continue
                if not file_key:
                    if not dry_run:
                        fs.reply(message_id, "⚠️ 飞书文件消息缺少 file_key，未下载或归档。")
                    continue
                pending = {
                    "stage": "metadata",
                    "kind": "course_book",
                    "file_message_id": message_id,
                    "file_key": file_key,
                    "file_name": file_name,
                    "asked_at": now_iso(),
                }
                state_changed = True
                log("input: course textbook PDF; awaiting course and semester metadata")
                if not dry_run:
                    fs.reply(
                        message_id,
                        f"✅ 已收到课程教材 PDF《{Path(file_name).name}》。\n"
                        "请回复【课程名 | 学期】确认它属于哪个课程学期，例如：微分几何 | 2026-秋季。课程名含空格时请使用竖线分隔。回复“取消教材”可取消本次登记。\n"
                        "原始 PDF 会保存在课程教材库；同一学期可登记多本教材/参考书，之后每讲只需引用教材 ID。",
                    )
                continue
            if course_pdf_marker:
                course_pdf_marker = None
                state_changed = True
            if ext not in MEDIA_EXTS:
                continue  # 普通 PDF 走教材翻译 lane；其他类型忽略
            override = bool(pending)
            pending = {
                "stage": "q1",
                "kind": "recording",
                "file_message_id": message_id,
                "file_key": file_key,
                "file_name": file_name,
                "source_message_id": message_id,
                "asked_at": now_iso(),
            }
            state_changed = True
            log("input: recording file" + (" (override)" if override else ""))
            if not dry_run:
                fs.reply(message_id, q1_text("recording", file_name, override))
            continue

        # audio(voice)/image/post/...: not claimed by this lane
        continue

    watermark_advanced = advance_message_watermark(messages, state)
    state["pending"] = pending
    state["course_pdf_marker"] = course_pdf_marker
    if state_changed or watermark_advanced:
        state["updated_at"] = now_iso()
        log("state changed" if state_changed else "watermark advanced")
        if not dry_run:
            save_state(inbox_token, state, state_sha)
    else:
        log("state unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
