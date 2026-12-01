import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bili_cc_subtitle import _ts, choose_subtitle, json_subtitle_to_srt, wbi_sign


class CcSubtitleTests(unittest.TestCase):
    def test_timestamp_format_is_srt(self):
        self.assertEqual(_ts(0), "00:00:00,000")
        self.assertEqual(_ts(75.25), "00:01:15,250")
        self.assertEqual(_ts(3661.5), "01:01:01,500")

    def test_json_fixture_converts_to_srt_with_timeline(self):
        payload = {"body": [
            {"from": 0.0, "to": 1.2, "content": "第一句"},
            {"from": 1.2, "to": 3.456, "content": "第二句"},
        ]}
        srt = json_subtitle_to_srt(payload)
        self.assertIn("1\n00:00:00,000 --> 00:00:01,200\n第一句", srt)
        self.assertIn("2\n00:00:01,200 --> 00:00:03,456\n第二句", srt)

    def test_human_zh_preferred_over_ai_zh(self):
        subs = [
            {"lan": "ai-zh", "subtitle_url": "//x/ai.json"},
            {"lan": "zh-Hans", "subtitle_url": "//x/human.json"},
        ]
        self.assertEqual(choose_subtitle(subs)["lan"], "zh-Hans")

    def test_ai_zh_is_fallback_when_no_human(self):
        subs = [{"lan": "en-US", "subtitle_url": "//x/en.json"},
                {"lan": "ai-zh", "subtitle_url": "//x/ai.json"}]
        self.assertEqual(choose_subtitle(subs)["lan"], "ai-zh")

    def test_no_zh_subtitle_returns_none(self):
        self.assertIsNone(choose_subtitle([{"lan": "en-US", "subtitle_url": "//x/en.json"}]))
        self.assertIsNone(choose_subtitle(None))

    def test_wbi_sign_is_deterministic_and_has_w_rid(self):
        q1 = wbi_sign({"bvid": "BV1", "cid": "2", "wts": "3"}, "k" * 32)
        q2 = wbi_sign({"bvid": "BV1", "cid": "2", "wts": "3"}, "k" * 32)
        self.assertEqual(q1, q2)
        self.assertIn("&w_rid=", q1)
        self.assertIn("bvid=BV1", q1)

    def test_empty_body_is_rejected(self):
        with self.assertRaises(ValueError):
            json_subtitle_to_srt({"body": []})


if __name__ == "__main__":
    unittest.main()
