import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


class CourseOnlyRunnerWorkflowTests(unittest.TestCase):
    def test_feishu_intake_runs_only_course_lane(self):
        workflow_path = ROOT / ".github" / "workflows" / "feishu-inbox.yml"
        source = workflow_path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(source)

        self.assertIn("Course-notes Feishu lane", source)
        self.assertIn("scripts/feishu_course_intake.py", source)
        self.assertIn("course-notes-inbox", source)
        self.assertNotIn("textbook-translation-automation", source)
        self.assertNotIn("scripts/feishu_inbox.py", source)
        self.assertNotIn("MINERU_API_TOKEN", source)
        self.assertNotIn("Pull new PDFs from Feishu and parse", source)
        self.assertNotIn("translation-runner[bot]", source)
        self.assertIn("jobs", workflow)

    def test_course_reference_book_parser_remains_separate_and_local(self):
        workflow_path = ROOT / ".github" / "workflows" / "course-textbook-parse.yml"
        source = workflow_path.read_text(encoding="utf-8")
        self.assertIn("mineru>=4.0,<5", source)
        self.assertIn("parse_course_textbooks.py", source)
        self.assertNotIn("MINERU_API_TOKEN", source)
        self.assertIn("course-notes-inbox", source)

    def test_course_notes_workflow_delegates_generation_to_private_agent(self):
        workflow_path = ROOT / ".github" / "workflows" / "course-notes-bilibili.yml"
        source = workflow_path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(source)

        self.assertIn("course-notes ingest --profile actions", source)
        self.assertIn("private-course-notes-agent", source)
        self.assertIn("stage-0 handoff", source)
        self.assertNotIn("python -m core.cli generate-lecture", source)
        self.assertNotIn("LLM_API_BASE_URL: https://open.bigmodel.cn", source)
        self.assertNotIn("LLM_MODEL: glm-4.7-flash", source)
        self.assertNotIn("xelatex -interaction", source)
        self.assertNotIn("publish_site", source)
        self.assertIn("INPUT_LECTURE_TITLE: ${{ inputs.lecture_title }}", source)
        self.assertIn("INPUT_COURSE_NAME: ${{ inputs.course_name }}", source)
        self.assertIn('"course_name": os.environ.get("INPUT_COURSE_NAME", "").strip() or os.environ["COURSE"]', source)
        self.assertIn('os.environ.get("INPUT_LECTURE_TITLE", "").strip()', source)
        self.assertIn("course-intake", workflow["jobs"])

    def test_course_notes_production_dispatch_contract_remains(self):
        source = (ROOT / "scripts" / "feishu_course_intake.py").read_text(encoding="utf-8")
        self.assertIn('WORKFLOW = "course-notes-bilibili.yml"', source)
        self.assertIn('inputs["bilibili_url"]', source)
        self.assertIn('inputs["feishu_message_id"]', source)
        self.assertIn('inputs["feishu_file_key"]', source)
        self.assertIn('inputs["feishu_file_name"]', source)


if __name__ == "__main__":
    unittest.main()
