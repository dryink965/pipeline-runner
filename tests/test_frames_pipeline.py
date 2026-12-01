"""Unit tests for the block-9 frame extraction / VLM curation pipeline.

Pure helpers are tested directly; ffmpeg-backed functions run against a tiny
lavfi-generated fixture so nothing here depends on Bilibili or the network.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import frames_pipeline as fp  # noqa: E402

HHMMSS_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class SrtParsingTests(unittest.TestCase):
    def test_parse_srt_supports_comma_and_dot_and_multiline(self):
        text = (
            "\ufeff1\r\n00:00:01,000 --> 00:00:03,500\r\n第一行\r\n第二行\r\n\r\n"
            "2\r\n00:00:04.250 --> 00:00:06.000\r\n下一句\r\n"
        )
        cues = fp.parse_srt(text)
        self.assertEqual(len(cues), 2)
        self.assertAlmostEqual(cues[0].start, 1.0)
        self.assertAlmostEqual(cues[0].end, 3.5)
        self.assertEqual(cues[0].text, "第一行 第二行")
        self.assertAlmostEqual(cues[1].start, 4.25)

    def test_parse_srt_drops_reversed_and_malformed_ranges(self):
        text = (
            "1\n00:00:05,000 --> 00:00:04,000\n倒序\n\n"
            "2\nnot a timestamp\n坏行\n\n"
            "3\n00:00:07,000 --> 00:00:08,000\n有效\n"
        )
        cues = fp.parse_srt(text)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, "有效")

    def test_merge_cues_respects_gap_and_max_segment(self):
        cues = [
            fp.Cue(0.0, 2.0, "a"),
            fp.Cue(2.5, 4.0, "b"),   # gap 0.5 -> same segment
            fp.Cue(10.0, 11.0, "c"),  # gap 6 -> new segment
        ]
        segments = fp.merge_cues(cues, merge_gap=1.0, max_segment=30.0)
        self.assertEqual(segments, [(0.0, 4.0), (10.0, 11.0)])

        long_cues = [fp.Cue(0.0, 2.0, "a"), fp.Cue(2.0, 20.0, "b"), fp.Cue(20.0, 40.0, "c")]
        segments = fp.merge_cues(long_cues, merge_gap=1.0, max_segment=25.0)
        self.assertEqual(segments, [(0.0, 20.0), (20.0, 40.0)])

    def test_sample_points_are_interior_and_distinct(self):
        points = fp.sample_points(10.0, 20.0, 3)
        self.assertEqual(len(points), 3)
        self.assertTrue(all(10.0 < p < 20.0 for p in points))
        self.assertEqual(len(set(points)), 3)
        self.assertEqual(fp.sample_points(5.0, 5.0, 2), [5.0, 5.0])
        self.assertEqual(fp.sample_points(0.0, 1.0, 0), [])

    def test_format_hhmmss(self):
        self.assertEqual(fp.format_hhmmss(0), "00:00:00")
        self.assertEqual(fp.format_hhmmss(3725.9), "01:02:05")
        self.assertEqual(fp.format_hhmmss(-3), "00:00:00")

    def test_collect_srt_cues_applies_part_audio_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "transcript_p1.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n一\n", encoding="utf-8"
            )
            (root / "transcript_p1.json").write_text(
                json.dumps({"part": 1, "audio_offset_ms": 0}), encoding="utf-8"
            )
            (root / "transcript_p2.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n二\n", encoding="utf-8"
            )
            (root / "transcript_p2.json").write_text(
                json.dumps({"part": 2, "audio_offset_ms": 2_400_000}), encoding="utf-8"
            )
            cues = fp.collect_srt_cues(root)
        self.assertEqual(len(cues), 2)
        self.assertAlmostEqual(cues[0].start, 1.0)
        self.assertAlmostEqual(cues[1].start, 2401.0)

    def test_load_part_offset_defaults_to_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "transcript.srt"
            srt.write_text("", encoding="utf-8")
            self.assertEqual(fp.load_part_offset(srt), 0.0)


class NamingTests(unittest.TestCase):
    def test_sanitize_slug_keeps_cjk_and_blocks_paths(self):
        self.assertEqual(fp.sanitize_slug("曲率 定义"), "曲率-定义")
        self.assertEqual(fp.sanitize_slug("../../etc/passwd"), "etc-passwd")
        self.assertEqual(fp.sanitize_slug(""), "frame")
        self.assertEqual(fp.sanitize_slug("..."), "frame")
        self.assertLessEqual(len(fp.sanitize_slug("很" * 100)), 32)
        self.assertNotIn("/", fp.sanitize_slug("a/b\\c"))

    def test_frame_filename_is_ordered_and_semantic(self):
        self.assertEqual(fp.frame_filename(3, "曲率定义"), "fig-03-曲率定义.jpg")
        self.assertEqual(fp.frame_filename(1, "!!!"), "fig-01-frame.jpg")


class VlmProviderResolutionTests(unittest.TestCase):
    """key 属于谁，base 就得跟着谁；否则拿 A 家的 key 打 B 家的端点必然 401。

    2026-12-01：回退链末位是 LLM_API_KEY（DeepSeek 的聊天 key），base 写死
    智谱，于是块9 会「有 key、认证失败、静默跳过、一张图不产」。
    """

    def _env(self, **kv):
        return mock.patch.dict(os.environ, kv, clear=True)

    def test_chat_key_follows_chat_provider(self):
        with self._env(LLM_API_KEY="sk-deepseek", LLM_API_BASE_URL="https://api.deepseek.com"):
            key, base, model = fp.resolve_vlm_config()
        self.assertEqual(key, "sk-deepseek")
        self.assertEqual(base, "https://api.deepseek.com")
        self.assertEqual(model, "deepseek-flash")
        self.assertNotIn("bigmodel", base, "绝不能把聊天 key 打到智谱端点")

    def test_explicit_vlm_key_keeps_zhipu_defaults(self):
        with self._env(VLM_API_KEY="zhipu-key"):
            key, base, model = fp.resolve_vlm_config()
        self.assertEqual(key, "zhipu-key")
        self.assertEqual(base, fp.DEFAULT_VLM_BASE)
        self.assertEqual(model, fp.DEFAULT_VLM_MODEL)

    def test_explicit_base_and_model_win(self):
        with self._env(
            LLM_API_KEY="sk-x",
            LLM_API_BASE_URL="https://api.deepseek.com",
            VLM_API_BASE_URL="https://example.test/v1",
            VLM_MODEL="some-vl",
        ):
            _, base, model = fp.resolve_vlm_config()
        self.assertEqual(base, "https://example.test/v1")
        self.assertEqual(model, "some-vl")

    def test_no_key_builds_no_client(self):
        with self._env():
            self.assertIsNone(fp.build_client())
            self.assertIsNone(fp._resolve_vlm_key())


class CropAndVlmParsingTests(unittest.TestCase):
    def test_parse_cropdetect_takes_last_tuple(self):
        log = "crop=1920:1080:0:0\ncrop=1920:1010:0:35\n"
        self.assertEqual(fp.parse_cropdetect(log), (1920, 1010, 0, 35))
        self.assertIsNone(fp.parse_cropdetect("no crop here"))

    def test_parse_vlm_items_accepts_fenced_array(self):
        text = '```json\n[{"id": 2, "content": true}, {"id": 1, "content": false}]\n```'
        items = fp.parse_vlm_items(text)
        self.assertEqual([item["id"] for item in items], [1, 2])

    def test_parse_vlm_items_accepts_wrapped_object(self):
        text = 'prefix {"items": [{"id": 1, "caption": "板书"}]} suffix'
        items = fp.parse_vlm_items(text)
        self.assertEqual(items[0]["caption"], "板书")

    def test_parse_vlm_items_rejects_non_json(self):
        with self.assertRaises(fp.VlmError):
            fp.parse_vlm_items("抱歉，我无法判断")

    def test_is_selected_rules(self):
        self.assertTrue(fp.is_selected({"content": True, "readable": True, "final": True}))
        self.assertTrue(fp.is_selected({"has_content": True, "readable": True}))
        self.assertFalse(fp.is_selected({"content": False, "readable": True}))
        self.assertFalse(fp.is_selected({"content": True, "readable": False}))
        self.assertFalse(fp.is_selected({"content": True, "readable": True, "final": False}))

    def test_build_sheet_prompt_counts_cells(self):
        prompt = fp.build_sheet_prompt(
            [{"id": 1, "t_start": "00:00:01", "t_end": "00:00:02"}], cols=4, rows=3
        )
        self.assertIn("1 到 12", prompt)
        self.assertIn("00:00:01-00:00:02", prompt)


class VlmClientTests(unittest.TestCase):
    def test_judge_sheet_falls_back_to_raw_base64(self):
        seen = []

        def transport(url, headers, payload, timeout):
            value = payload["messages"][0]["content"][0]["image_url"]["url"]
            seen.append(value.startswith("data:image/jpeg;base64,"))
            if value.startswith("data:"):
                raise fp.VlmError("HTTP 400: unsupported url")
            return {"choices": [{"message": {"content": '[{"id": 1, "content": true}]'}}]}

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "sheet.jpg"
            image.write_bytes(b"\xff\xd8\xff\xd9")
            client = fp.VlmClient(api_key="secret-key", transport=transport, attempts=1)
            items = client.judge_sheet(image, "prompt")
        self.assertEqual(items[0]["id"], 1)
        self.assertEqual(seen, [True, False])
        self.assertNotIn("secret-key", repr(client))

    def test_build_client_requires_key(self):
        original = {name: os.environ.pop(name, None) for name in ("VLM_API_KEY", "ZHIPU_API_KEY", "LLM_API_KEY")}
        try:
            self.assertIsNone(fp.build_client())
        finally:
            for name, value in original.items():
                if value is not None:
                    os.environ[name] = value


class SelectionTests(unittest.TestCase):
    def _candidate(self, interval, start, score, caption="板书"):
        return {"interval": interval, "at": start + 1, "t_start": start, "t_end": start + 5,
                "score": score, "caption": caption}

    def test_select_keeps_best_per_interval(self):
        candidates = [
            self._candidate(0, 0.0, 2, "低分"),
            self._candidate(0, 0.0, 3, "高分"),
            self._candidate(1, 10.0, 2, "第二段"),
        ]
        chosen = fp.select_frames(candidates, max_count=30)
        self.assertEqual([item["caption"] for item in chosen], ["高分", "第二段"])

    def test_select_caps_evenly_and_preserves_order(self):
        candidates = [self._candidate(i, i * 10.0, 2) for i in range(10)]
        chosen = fp.select_frames(candidates, max_count=3)
        self.assertEqual(len(chosen), 3)
        starts = [item["t_start"] for item in chosen]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(starts[0], 0.0)
        self.assertEqual(starts[-1], 90.0)

    def test_build_manifest_shape(self):
        manifest = fp.build_manifest(
            [
                {"file": "fig-02-b.jpg", "t_start": 70.0, "t_end": 75.0, "caption": "b"},
                {"file": "fig-01-a.jpg", "t_start": 10.0, "t_end": 15.0, "caption": "a"},
            ]
        )
        self.assertEqual(manifest["version"], 1)
        self.assertEqual([item["file"] for item in manifest["frames"]],
                         ["fig-01-a.jpg", "fig-02-b.jpg"])
        for item in manifest["frames"]:
            self.assertEqual(set(item), {"file", "t_start", "t_end", "caption"})
            self.assertRegex(item["t_start"], HHMMSS_RE)
            self.assertRegex(item["t_end"], HHMMSS_RE)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not available")
class FfmpegPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="frames-test-"))
        self.video = self.tmp / "fixture.mp4"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=duration=6:size=320x180:rate=10",
             "-pix_fmt", "yuv420p", str(self.video)],
            check=True,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _srt(self):
        path = self.tmp / "transcript_p1.srt"
        path.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\n第一段\n\n"
            "2\n00:00:02,200 --> 00:00:04,000\n第二段\n\n"
            "3\n00:00:04,100 --> 00:00:05,800\n第三段\n",
            encoding="utf-8",
        )
        return path

    def _client(self):
        calls = {"n": 0}

        def transport(url, headers, payload, timeout):
            calls["n"] += 1
            self.assertIn("Authorization", headers)
            self.assertIn("data:image/jpeg;base64,", payload["messages"][0]["content"][0]["image_url"]["url"])
            items = [
                {"id": i, "content": True, "final": True, "readable": True,
                 "kind": "板书", "caption": "课堂板书%d" % i}
                for i in range(1, 13)
            ]
            return {"choices": [{"message": {"content": json.dumps(items)}}]}

        return fp.VlmClient(api_key="test-key", transport=transport), calls

    def test_run_pipeline_end_to_end_on_fixture(self):
        self._srt()
        client, calls = self._client()
        out = self.tmp / "out" / "frames"
        cover = fp.extract_cover_frame(self.video, self.tmp / "cover-work")
        self.assertIsNotNone(cover)
        result = fp.run_pipeline(
            video=self.video,
            srt_dir=self.tmp,
            out_dir=out,
            work_dir=self.tmp / "work",
            client=client,
            max_count=2,
            max_bytes=300 * 1024,
            per_interval=2,
            max_raw=4,
            cols=2,
            rows=2,
            cover_file=cover,
        )
        self.assertEqual(result.status, "ok")
        self.assertGreaterEqual(calls["n"], 1)
        self.assertLessEqual(result.selected, 2)

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(len(manifest["frames"]), result.selected)
        self.assertNotIn("cover", manifest)
        self.assertTrue((out / "cover.jpg").is_file())
        self.assertLessEqual((out / "cover.jpg").stat().st_size, 300 * 1024)
        for entry in manifest["frames"]:
            image = out / entry["file"]
            self.assertTrue(image.is_file())
            self.assertLessEqual(image.stat().st_size, 300 * 1024)
            self.assertRegex(entry["t_start"], HHMMSS_RE)
            self.assertRegex(entry["t_end"], HHMMSS_RE)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
                 "-of", "csv=p=0", str(image)],
                capture_output=True, text=True,
            )
            self.assertEqual(probe.stdout.strip(), "mjpeg")

    def test_extract_cover_frame_takes_first_video_frame(self):
        cover = fp.extract_cover_frame(self.video, self.tmp / "cover-work")
        self.assertIsNotNone(cover)
        self.assertTrue(cover.is_file())
        self.assertGreater(cover.stat().st_size, 0)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
             "-of", "csv=p=0", str(cover)],
            capture_output=True, text=True,
        )
        self.assertEqual(probe.stdout.strip(), "mjpeg")

    def test_extract_cover_frame_skips_without_video(self):
        self.assertIsNone(fp.extract_cover_frame(None, self.tmp / "cover-none"))
        self.assertIsNone(fp.extract_cover_frame(self.tmp / "missing.mp4", self.tmp / "cover-missing"))
        self.assertFalse((self.tmp / "cover-none").exists())
        self.assertFalse((self.tmp / "cover-missing").exists())

    def test_run_pipeline_omits_cover_without_video(self):
        self._srt()
        client, _ = self._client()
        out = self.tmp / "out-no-cover" / "frames"
        result = fp.run_pipeline(
            video=self.video,
            srt_dir=self.tmp,
            out_dir=out,
            work_dir=self.tmp / "work-no-cover",
            client=client,
            max_count=1,
            max_bytes=300 * 1024,
            per_interval=2,
            max_raw=2,
            cols=2,
            rows=2,
        )
        self.assertEqual(result.status, "ok")
        self.assertFalse((out / "cover.jpg").exists())
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("cover", manifest)

    def test_compress_to_budget_honours_limit(self):
        frame = self.tmp / "frame.jpg"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=1280x720", "-frames:v", "1", "-q:v", "2", str(frame)],
            check=True,
        )
        small = self.tmp / "small.jpg"
        size, ok = fp.compress_to_budget(frame, small, max_bytes=20000)
        self.assertTrue(small.is_file())
        self.assertEqual(size, small.stat().st_size)
        if ok:
            self.assertLessEqual(size, 20000)

    def test_run_pipeline_skips_when_inputs_missing(self):
        client, _ = self._client()
        result = fp.run_pipeline(
            video=None,
            srt_dir=self.tmp,
            out_dir=self.tmp / "none",
            work_dir=self.tmp / "work2",
            client=client,
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.reason, "video_missing")

    def test_run_pipeline_skips_without_vlm_key(self):
        self._srt()
        result = fp.run_pipeline(
            video=self.video,
            srt_dir=self.tmp,
            out_dir=self.tmp / "none2",
            work_dir=self.tmp / "work3",
            client=None,
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.reason, "vlm_key_missing")


if __name__ == "__main__":
    unittest.main()
