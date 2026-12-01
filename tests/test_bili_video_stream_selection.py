import ast
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "course-notes-bilibili.yml"


def _embedded_download_script():
    source = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    step = next(s for s in workflow["jobs"]["course-intake"]["steps"]
                if s.get("id") == "source-bilibili")
    match = re.search(r"<<'PY'[^\n]*\n(.*?)\nPY(?:\n|$)", step["run"], re.S)
    assert match, "embedded Bilibili download script not found"
    return match.group(1)


def _load_select_video():
    """Compile only the pure select_video helper out of the embedded script."""
    tree = ast.parse(_embedded_download_script())
    node = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "select_video")
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {}
    exec(compile(module, "<select_video>", "exec"), namespace)
    return namespace["select_video"]


def _stream(sid, width, bandwidth):
    return {"id": sid, "width": width, "bandwidth": bandwidth,
            "base_url": "https://example.invalid/%d.m4s" % sid}


class BiliVideoStreamSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.select_video = staticmethod(_load_select_video())

    def test_login_prefers_qn80_1080p(self):
        streams = [_stream(80, 1920, 4_000_000), _stream(64, 1280, 1_500_000)]
        sel = self.select_video(streams, 1800, True)
        self.assertEqual(sel["qn"], 80)
        self.assertEqual(sel["tier"], "login")
        self.assertFalse(sel["downgraded"])
        self.assertIs(sel["stream"], streams[0])
        self.assertEqual(sel["est_bytes"], 900_000_000)

    def test_over_budget_downgrades_to_qn64(self):
        # 4000s * 8Mbps / 8 = 4GB > 2.5GB (and >1h at high bitrate).
        streams = [_stream(80, 1920, 8_000_000), _stream(64, 1280, 1_200_000)]
        sel = self.select_video(streams, 4000, True)
        self.assertEqual(sel["qn"], 64)
        self.assertEqual(sel["tier"], "login")
        self.assertTrue(sel["downgraded"])
        self.assertIs(sel["stream"], streams[1])

    def test_over_budget_without_720p_requests_requery(self):
        # Over-budget 1080P but no 720P stream in this response: ask for qn=64.
        sel = self.select_video([_stream(80, 1920, 8_000_000)], 4000, True)
        self.assertTrue(sel["downgraded"])
        self.assertTrue(sel["need_requery"])
        self.assertEqual(sel["qn"], 64)

    def test_anonymous_falls_back_to_highest_available(self):
        streams = [_stream(16, 640, 400_000), _stream(64, 1280, 1_500_000),
                   _stream(32, 852, 800_000)]
        sel = self.select_video(streams, 1800, False)
        self.assertEqual(sel["qn"], 64)
        self.assertEqual(sel["tier"], "anonymous")
        self.assertIs(sel["stream"], streams[1])


class BiliCookieAndLadderContractTests(unittest.TestCase):
    def test_sessdata_secret_and_cookie_ladder_wiring(self):
        source = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("BILIBILI_SESSDATA: ${{ secrets.BILIBILI_SESSDATA }}", source)
        self.assertIn('re.search(r"(?:^|[\\s])SESSDATA\\s+(\\S+)", txt)', source)
        self.assertIn('playurl_get(80, False, [H_UA_SESS]) if sessdata else None', source)
        self.assertIn('playurl_get(0, True, [H_UA_R, H_UA_B, H_UA])', source)
        self.assertIn('print(f"OK video qn={sel[\'qn\']} tier={sel[\'tier\']} bytes={video_bytes}")', source)


if __name__ == "__main__":
    unittest.main()
