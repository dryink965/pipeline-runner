import importlib.util
import tempfile
import unittest
import zipfile
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "parse_course_textbooks.py"
SPEC = importlib.util.spec_from_file_location("parse_course_textbooks", MODULE_PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class CourseTextbookParserTests(unittest.TestCase):
    def test_daily_page_budget_is_idempotent_for_same_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed, ledger = module.reserve_daily_pages(root, "book-a", 1200)
            self.assertTrue(allowed)
            allowed_again, _ = module.reserve_daily_pages(root, "book-a", 1200)
            self.assertTrue(allowed_again)
            payload = module.json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(payload["reserved_pages"], 1200)
            self.assertFalse(module.reserve_daily_pages(root, "book-a", 1200)[0])

    def test_daily_page_budget_defers_excess_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(module.reserve_daily_pages(root, "book-a", 1500)[0])
            self.assertFalse(module.reserve_daily_pages(root, "book-b", 600)[0])

    def test_ignore_embedded_pdfs_to_avoid_duplicate_storage(self):
        ignored = module.ignore_embedded_pdfs(
            "/tmp/mineru-output",
            ["full.md", "layout.json", "origin.pdf", "page.PDF", "images"],
        )
        self.assertEqual(ignored, {"origin.pdf", "page.PDF"})

    def test_safe_extract_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_path = root / "unsafe.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../outside.txt", "bad")
            destination = root / "out"
            destination.mkdir()
            with self.assertRaises(RuntimeError):
                module.safe_extract(archive_path, destination)
            self.assertFalse((root / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
