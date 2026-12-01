#!/usr/bin/env python3
"""Parse course-semester reference books with local MinerU Basic (no remote API)."""
from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from pypdf import PdfReader, PdfWriter

MAX_PAGES_PER_VOLUME = 200
MAX_BOOK_BYTES = 90 * 1024 * 1024
DAILY_PAGE_BUDGET = 2000


def mineru_package_version() -> str:
    try:
        return version("mineru")
    except PackageNotFoundError:
        return "unknown"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    temporary.replace(path)


def safe_extract(zip_path: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if target != root and root not in target.parents:
                raise RuntimeError(f"MinerU ZIP contains an unsafe path: {member.filename}")
        archive.extractall(destination)


def ignore_embedded_pdfs(directory: str, names: list[str]) -> set[str]:
    """The immutable original PDF is stored once; omit MinerU's per-volume PDF copies."""
    return {name for name in names if Path(name).suffix.lower() == ".pdf"}


def find_result_root(root: Path) -> Path:
    markdown = list(root.rglob("full.md"))
    if not markdown:
        markdown = [path for path in root.rglob("*.md") if path.is_file()]
    if not markdown:
        raise RuntimeError("MinerU ZIP contains no Markdown output")
    selected = markdown[0]
    result_root = selected.parent
    if selected.name != "full.md":
        shutil.copy2(selected, result_root / "full.md")
    oversized = [path for path in result_root.rglob("*") if path.is_file() and path.suffix.lower() != ".pdf" and path.stat().st_size > MAX_BOOK_BYTES]
    if oversized:
        raise RuntimeError(f"MinerU output contains a file larger than 90 MiB: {oversized[0].name}")
    json_files = [path for path in result_root.rglob("*.json") if path.is_file()]
    if not json_files:
        raise RuntimeError("MinerU ZIP contains no JSON structure output")
    return result_root


def reserve_daily_pages(inbox: Path, book_id: str, pages: int) -> tuple[bool, Path]:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ledger_path = inbox / "_quota" / f"mineru-local-{day}.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.is_file() else {
        "schema_version": 1, "date_utc": day, "page_budget": DAILY_PAGE_BUDGET,
        "reserved_pages": 0, "books": {},
    }
    if book_id in ledger.get("books", {}):
        entry = ledger["books"][book_id]
        attempts = int(entry.get("attempts", 1))
        if attempts >= 2:
            return False, ledger_path
        entry["attempts"] = attempts + 1
        entry["status"] = "retry_reserved"
        entry["updated_at"] = now_iso()
        atomic_json(ledger_path, ledger)
        return True, ledger_path
    if int(ledger.get("reserved_pages", 0)) + pages > DAILY_PAGE_BUDGET:
        return False, ledger_path
    ledger["reserved_pages"] = int(ledger.get("reserved_pages", 0)) + pages
    ledger.setdefault("books", {})[book_id] = {"pages": pages, "attempts": 1, "reserved_at": now_iso(), "status": "reserved"}
    atomic_json(ledger_path, ledger)
    return True, ledger_path


def update_ledger(inbox: Path, book_id: str, status: str, ledger_path: Path | None = None) -> None:
    if ledger_path is None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ledger_path = inbox / "_quota" / f"mineru-local-{day}.json"
    if not ledger_path.is_file():
        return
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    if book_id in ledger.get("books", {}):
        ledger["books"][book_id]["status"] = status
        ledger["books"][book_id]["updated_at"] = now_iso()
        atomic_json(ledger_path, ledger)


def parse_book(inbox: Path, book_id: str, retry_failed: bool = False) -> int:
    if not book_id or "/" in book_id or chr(92) in book_id or book_id in {".", ".."}:
        raise ValueError("Invalid book_id")
    book_dir = inbox / "books" / book_id
    manifest_path = book_dir / "manifest.json"
    original = book_dir / "original.pdf"
    if not manifest_path.is_file() or not original.is_file():
        raise FileNotFoundError(f"Course book or manifest is missing: {book_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("book_id") != book_id:
        raise RuntimeError("book_id does not match manifest; refusing to parse")
    expected_sha = manifest.get("original_sha256")
    actual_sha = sha256_file(original)
    if expected_sha and expected_sha != actual_sha:
        raise RuntimeError("Original PDF SHA-256 mismatch; refusing to parse")
    if original.stat().st_size > MAX_BOOK_BYTES:
        raise RuntimeError("Original PDF exceeds the 90 MiB safe GitHub storage limit")
    status = (manifest.get("mineru") or {}).get("status")
    if status == "completed":
        print(f"{book_id}: already parsed; skipping")
        return 0
    if status == "failed" and not retry_failed:
        print(f"{book_id}: previous parse failed; rerun with --retry-failed after inspecting the failure")
        return 0

    reader = PdfReader(str(original), strict=False)
    if reader.is_encrypted:
        raise RuntimeError("Encrypted PDFs are not supported")
    page_count = len(reader.pages)
    if page_count < 1:
        raise RuntimeError("PDF contains no readable pages")
    allowed, ledger_path = reserve_daily_pages(inbox, book_id, page_count)
    if not allowed:
        manifest["mineru"] = {
            "status": "pending_quota", "model_version": "basic-local",
            "page_count": page_count, "daily_page_budget": DAILY_PAGE_BUDGET,
            "reason": "daily_page_budget_or_retry_cap_exceeded", "updated_at": now_iso(),
        }
        atomic_json(manifest_path, manifest)
        print(f"{book_id}: {page_count} pages deferred; daily local MinerU budget is {DAILY_PAGE_BUDGET}")
        return 0

    attempt_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    attempt_root = book_dir / "parsed" / f"attempt_{attempt_id}"
    manifest["original_page_count"] = page_count
    manifest["original_retained"] = True
    manifest["mineru"] = {
        "status": "running", "model_version": "basic-local", "package_version": mineru_package_version(), "parser_version": "course-local-basic-v1",
        "attempt_id": attempt_id, "started_at": now_iso(),
        "page_count": page_count, "max_pages_per_volume": MAX_PAGES_PER_VOLUME,
        "volumes": [],
    }
    atomic_json(manifest_path, manifest)

    try:
        with tempfile.TemporaryDirectory(prefix=f"course-book-{book_id}-") as temp_name:
            temp_root = Path(temp_name)
            volumes = []
            for number, first in enumerate(range(0, page_count, MAX_PAGES_PER_VOLUME), start=1):
                last = min(first + MAX_PAGES_PER_VOLUME, page_count)
                volume_pdf = temp_root / f"volume_{number:03d}.pdf"
                writer = PdfWriter()
                for page_index in range(first, last):
                    writer.add_page(reader.pages[page_index])
                with volume_pdf.open("wb") as output:
                    writer.write(output)
                volumes.append((number, first + 1, last, volume_pdf))

            parsed_records = []
            for number, page_start, page_end, volume_pdf in volumes:
                zip_path = temp_root / f"volume_{number:03d}.zip"
                command = [
                    "mineru-kit", "parse", str(volume_pdf), "-o", str(zip_path),
                    "--tier", "basic", "--ocr-mode", "ocr", "--format", "zip",
                ]
                environment = dict(os.environ)
                environment["MINERU_TELEMETRY_DISABLED"] = "1"
                environment["MINERU_MODEL_ONNX_DEVICE"] = "cpu"
                environment["MINERU_INTRA_OP_NUM_THREADS"] = "4"
                environment["MINERU_INTER_OP_NUM_THREADS"] = "1"
                result = subprocess.run(
                    command, env=environment, capture_output=True, text=True,
                    timeout=4 * 60 * 60, check=False,
                )
                if result.returncode != 0:
                    # Never expose MinerU stdout/stderr in the public Runner logs; it may contain private document text.
                    raise RuntimeError(
                        f"MinerU failed on volume {number} (exit code {result.returncode}); "
                        "private parser output was suppressed."
                    )
                if not zip_path.is_file():
                    raise RuntimeError(f"MinerU did not create expected ZIP for volume {number}")
                extracted = temp_root / f"extract_{number:03d}"
                extracted.mkdir()
                safe_extract(zip_path, extracted)
                result_root = find_result_root(extracted)
                volume_dir = attempt_root / f"volume_{number:03d}"
                volume_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(result_root, volume_dir, ignore=ignore_embedded_pdfs)
                parsed_records.append({
                    "volume": number, "page_start": page_start, "page_end": page_end,
                    "parsed_path": str(volume_dir.relative_to(inbox)),
                    "status": "completed",
                    "full_md_bytes": (volume_dir / "full.md").stat().st_size,
                    "json_files": len(list(volume_dir.rglob("*.json"))),
                })
                manifest["mineru"]["volumes"] = list(parsed_records)
                atomic_json(manifest_path, manifest)
                print(f"Parsed {book_id} volume {number}: pages {page_start}-{page_end}")

        expected_start = 1
        for record in parsed_records:
            if record["page_start"] != expected_start or record["page_end"] < record["page_start"]:
                raise RuntimeError("Parsed volume page ranges are not contiguous")
            expected_start = record["page_end"] + 1
        if expected_start != page_count + 1:
            raise RuntimeError("Parsed volumes do not cover the complete source page range")
        manifest["mineru"] = {
            "status": "completed", "model_version": "basic-local", "package_version": mineru_package_version(), "parser_version": "course-local-basic-v1",
            "attempt_id": attempt_id, "processed_at": now_iso(),
            "page_count": page_count, "max_pages_per_volume": MAX_PAGES_PER_VOLUME,
            "volumes": parsed_records,
        }
        manifest["quality_check"] = {
            "status": "structure_validated", "validated_at": now_iso(),
            "checks": ["source_sha256", "contiguous_page_ranges", "nonempty_full_md", "json_structure_present"],
            "note": "OCR correctness and visual completeness still require human review",
        }
        atomic_json(manifest_path, manifest)
        update_ledger(inbox, book_id, "completed", ledger_path)
        return 0
    except Exception as exc:
        manifest["mineru"] = {
            **manifest.get("mineru", {}),
            "status": "failed", "failed_at": now_iso(), "package_version": mineru_package_version(), "parser_version": "course-local-basic-v1",
            "error_type": type(exc).__name__, "error": str(exc)[:2000],
        }
        atomic_json(manifest_path, manifest)
        update_ledger(inbox, book_id, "failed", ledger_path)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inbox", default=".")
    parser.add_argument("--book-id", required=True)
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    return parse_book(Path(args.inbox).resolve(), args.book_id, args.retry_failed)


if __name__ == "__main__":
    raise SystemExit(main())
