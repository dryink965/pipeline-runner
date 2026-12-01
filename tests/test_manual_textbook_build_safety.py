import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ManualTextbookBuildSafetyTests(unittest.TestCase):
    def test_manual_build_is_explicit_and_checks_out_private_book_inbox(self):
        source = (ROOT / ".github" / "workflows" / "build-pdf.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", source)
        self.assertIn("ref: book-inbox", source)
        self.assertIn("repository: dryink965/textbook-translation-automation", source)
        self.assertIn("token: ${{ secrets.RUNNER_PAT }}", source)
        self.assertIn("concurrency:", source)
        self.assertIn("cancel-in-progress: false", source)

    def test_public_build_logs_do_not_dump_the_full_compiler_output(self):
        source = (ROOT / ".github" / "workflows" / "build-pdf.yml").read_text(encoding="utf-8")
        self.assertIn('python scripts/build_book.py > "${RUNNER_TEMP}/build_output.log" 2>&1', source)
        self.assertIn("grep -E '^::(error|warning|notice)::'", source)
        self.assertNotIn("cat \"${RUNNER_TEMP}/build_output.log\"", source)
        self.assertNotIn("upload-artifact", source)

    def test_validated_outputs_are_written_only_to_the_private_book_branch(self):
        source = (ROOT / ".github" / "workflows" / "build-pdf.yml").read_text(encoding="utf-8")
        self.assertIn('git add "$MANIFEST" "$OUTPUT"', source)
        self.assertIn("git push origin HEAD:book-inbox", source)
        self.assertIn("SITE_REPO_TOKEN", source)
        self.assertIn("course-notes-site-v3", source)


if __name__ == "__main__":
    unittest.main()
