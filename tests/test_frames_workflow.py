"""Static checks for the block-9 frame pipeline wiring in the course workflow."""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "course-notes-bilibili.yml"


class FramesWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.source = WORKFLOW.read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(self.source)
        self.steps = self.workflow["jobs"]["course-intake"]["steps"]
        self.by_name = {step.get("name"): step for step in self.steps}

    def test_workflow_parses_and_keeps_stage0_contract(self):
        self.assertIn("course-notes ingest --profile actions", self.source)
        self.assertIn("private-course-notes-agent", self.source)

    def test_runner_checkout_for_frames_script(self):
        step = self.by_name.get("Check out runner repo (frames pipeline)")
        self.assertIsNotNone(step)
        self.assertEqual(step["with"]["path"], "runner-self")

    def test_frames_step_runs_after_stage0_and_invokes_script(self):
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("Stage-0 ingest (normalize, part split, Groq ASR) with quota-aware retries"),
                        names.index("Extract key frames and VLM captions (bilibili video)"))
        step = self.by_name["Extract key frames and VLM captions (bilibili video)"]
        self.assertIn("runner-self/scripts/frames_pipeline.py", step["run"])
        self.assertIn('--srt-dir "inputs/${COURSE}/${LECTURE}"', step["run"])
        self.assertIn('inbox/${COURSE}/${LECTURE}/frames', step["run"])
        self.assertIn("steps.stage0.outcome == 'success'", step["if"])
        self.assertIn("inputs.bilibili_url != ''", step["if"])

    def test_frames_step_uses_llm_secret_without_echoing_it(self):
        step = self.by_name["Extract key frames and VLM captions (bilibili video)"]
        env = step["env"]
        self.assertEqual(env["LLM_API_KEY"], "${{ secrets.LLM_API_KEY }}")
        # 聊天模型的 base 也要传：脚本靠它判断 key 属于哪家、该配哪个端点。
        self.assertEqual(env["LLM_API_BASE_URL"], "${{ secrets.LLM_API_BASE_URL }}")
        self.assertIn("ZHIPU_API_KEY", env)
        # base/model 不能在这里兜底成智谱。手上唯一的 key 是 DeepSeek 聊天 key
        # 时，钉死智谱端点 = 必然 401 = 静默无图（2026-12-01 的实际状态）。
        # 留空交给 resolve_vlm_config() 跟着 key 的来源走。
        self.assertEqual(env["VLM_API_BASE_URL"], "${{ vars.VLM_API_BASE_URL }}")
        self.assertEqual(env["VLM_MODEL"], "${{ vars.VLM_MODEL }}")
        self.assertNotIn("bigmodel", str(env))
        self.assertNotIn("glm-4v", str(env))
        # The key must never be printed by the step itself.
        self.assertNotIn("echo $LLM_API_KEY", step["run"])
        self.assertNotIn("echo ${LLM_API_KEY}", step["run"])
        self.assertNotIn("set -x", step["run"])

    def test_frames_commit_step_is_gated_on_manifest(self):
        step = self.by_name["Commit frames to inbox [skip ci]"]
        self.assertIn("${FRAMES_DIR}/manifest.json", step["run"])
        self.assertIn("git -C inbox-checkout add", step["run"])
        self.assertIn("[skip ci]", step["run"])
        self.assertIn("git -C inbox-checkout push", step["run"])

    def test_no_video_path_in_public_workflow_log(self):
        # Only the temp path is passed around; never a URL/title/cookie.
        self.assertNotIn("BILIBILI_SESSDATA:", self.by_name["Extract key frames and VLM captions (bilibili video)"]["run"])

    def test_video_failure_is_warn_only_and_never_blocks_audio(self):
        """Owner decision 2026-12-01: a video failure must not block audio.mp3."""
        run = self.by_name["Download Bilibili audio (title captured here)"]["run"]
        self.assertIn("def download_video():", run)
        self.assertIn("WARN video unavailable", run)
        # every video failure path returns instead of raising
        self.assertNotIn('raise SystemExit("ERR video', run)
        self.assertNotIn('raise SystemExit("ERR qn64', run)
        # audio remains mandatory
        self.assertIn('raise SystemExit("ERR playurl returned no dash audio")', run)
        # the call site is guarded so an unexpected exception cannot abort the step
        self.assertIn("except Exception as exc:", run)

    def test_generation_dispatch_happens_after_frames_commit(self):
        """Owner decision 2026-12-01: commit curated frames first, dispatch second."""
        names = [step.get("name") for step in self.steps]
        frames_at = names.index("Commit frames to inbox [skip ci]")
        dispatch_at = names.index("Dispatch lecture generation after frames")
        self.assertLess(frames_at, dispatch_at)

        dispatch = self.by_name["Dispatch lecture generation after frames"]
        self.assertEqual(dispatch["if"], "${{ steps.stage0.outcome == 'success' }}")
        self.assertIn("generate-lecture.yml/dispatches", dispatch["run"])
        self.assertIn("transcript_p1.srt", dispatch["run"])
        self.assertIn("lecture.yaml", dispatch["run"])
        self.assertEqual(dispatch["env"]["AGENT_DISPATCH_TOKEN"], "${{ secrets.AGENT_TOKEN }}")

    def test_stage0_no_longer_dispatches_inline(self):
        """The pipeline dispatches inline when AGENT_DISPATCH_TOKEN is set; the workflow
        must leave it unset so exactly one dispatch runs, and it runs after frames."""
        stage0_env = self.by_name["Stage-0 ingest (normalize, part split, Groq ASR) with quota-aware retries"]["env"]
        self.assertNotIn("AGENT_DISPATCH_TOKEN", stage0_env)


if __name__ == "__main__":
    unittest.main()
