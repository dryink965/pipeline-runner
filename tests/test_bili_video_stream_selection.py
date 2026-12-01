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


def _load_function(name):
    """Compile one pure helper out of the embedded download script."""
    tree = ast.parse(_embedded_download_script())
    node = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == name)
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {}
    exec(compile(module, "<%s>" % name, "exec"), namespace)
    return namespace[name]


def _load_select_video():
    return _load_function("select_video")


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
        # 登录档：1080P 优先，拿不到退 720P。
        self.assertIn("for qn in (80, 64):", source)
        self.assertIn("cand = playurl_get(qn, False, [H_UA_SESS])", source)
        # 匿名档：逐级降清晰度（没有 cookie 时的唯一活路）。
        # 前两档刻意不带 try_look——"试看"语义会把受限视频截成预览片段，属于静默降质。
        self.assertIn("for qn in (64, 32, 16):", source)
        self.assertIn("cand = playurl_get(qn, qn == 16, [H_UA_R, H_UA_B, H_UA])", source)
        # 最后一档：fnval=16 的 durl 整片。
        self.assertIn('fnval="16"', source)
        self.assertIn('print(f"OK video qn={qn} tier={tier_} source={source} bytes=', source)
        self.assertIn("BILI_VIDEO_SOURCE=", source)


class AnonymousNoCredentialFallbackTests(unittest.TestCase):
    """没有 SESSDATA 时也必须拿到视频（低清晰度），不能空手而归。

    分镜帧只要求能看清板书：480P/360P 够用，而"没有视频"是净损失
    （frames 阶段直接没有画面可抽）。
    """

    @classmethod
    def setUpClass(cls):
        cls.usable = staticmethod(_load_function("usable"))
        cls.select_video = staticmethod(_load_select_video())

    def test_durl_only_payload_counts_as_usable(self):
        # fnval=16 的整片兜底：没有 dash 也算拿到了东西。
        self.assertTrue(self.usable({"data": {"durl": [{"url": "https://example.invalid/a.mp4"}]}}))
        self.assertTrue(self.usable({"data": {"dash": {"audio": [{"id": 30216}]}}}))
        self.assertTrue(self.usable({"data": {"dash": {"video": [{"id": 32}]}}}))
        self.assertFalse(self.usable({"data": {}}))
        self.assertFalse(self.usable(None))

    def test_anonymous_low_tier_is_selected_when_that_is_all_there_is(self):
        streams = [_stream(16, 640, 400_000)]
        sel = self.select_video(streams, 1800, False)
        self.assertEqual(sel["qn"], 16)
        self.assertEqual(sel["tier"], "anonymous")
        self.assertIs(sel["stream"], streams[0])


if __name__ == "__main__":
    unittest.main()
