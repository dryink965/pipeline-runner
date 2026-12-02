import importlib.util
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "feishu_course_intake.py"
SPEC = importlib.util.spec_from_file_location("feishu_course_intake", MODULE_PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class FakeFeishu:
    def __init__(self, payload):
        self.payload = payload

    def download_resource(self, message_id, resource_key, resource_type):
        self.assertions = (message_id, resource_key, resource_type)
        return self.payload


class CourseIntakeTests(unittest.TestCase):
    def test_parse_course_semester_metadata(self):
        self.assertEqual(module.parse_course_semester("微分几何 2026-秋季"), ("微分几何", "2026-秋季"))
        self.assertEqual(module.parse_course_semester("  优化理论   2027春  "), ("优化理论", "2027春"))
        self.assertIsNone(module.parse_course_semester("只有课程名"))
        self.assertEqual(module.parse_course_semester("线性代数 与 解析几何 | 2026 秋季"), ("线性代数 与 解析几何", "2026 秋季"))
        self.assertIsNone(module.parse_course_semester("../escape 2026秋"))

    def test_course_book_archive_preserves_original_and_indexes_semester(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fs = FakeFeishu(b"%PDF-1.7\\noriginal-pdf")
            pending = {
                "file_message_id": "msg-book-1",
                "file_key": "file-key-1",
                "file_name": "教材A.pdf",
            }
            first = module.archive_course_book(fs, pending, root, "微分几何", "2026-秋季")
            original = root / "books" / first["book_id"] / "original.pdf"
            manifest = root / "books" / first["book_id"] / "manifest.json"
            catalogue = root / "courses" / "微分几何" / "2026-秋季" / "manifest.json"
            self.assertEqual(original.read_bytes(), fs.payload)
            self.assertTrue(json.loads(manifest.read_text(encoding="utf-8"))["original_retained"])
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["mineru"]["status"], "pending_local")
            self.assertEqual(json.loads(catalogue.read_text(encoding="utf-8"))["books"][0]["book_id"], first["book_id"])

            second = module.archive_course_book(fs, pending, root, "微分几何", "2027-春季")
            self.assertEqual(first["book_id"], second["book_id"])
            self.assertEqual(original.read_bytes(), fs.payload)
            second_catalogue = root / "courses" / "微分几何" / "2027-春季" / "manifest.json"
            self.assertEqual(json.loads(second_catalogue.read_text(encoding="utf-8"))["books"][0]["book_id"], first["book_id"])

    def test_parse_course_and_lecture(self):
        self.assertEqual(module.parse_course_lecture("最优化理论 第11讲"), ("最优化理论", "第11讲"))
        self.assertEqual(module.parse_course_lecture("最优化理论 #"), ("最优化理论", ""))
        self.assertIsNone(module.parse_course_lecture("../escape lecture"))

    def test_cursor_filters_messages_replayed_by_second_precision_api(self):
        state = {"last_create_time": "1000", "last_message_ids": ["old"]}
        messages = [
            {"message_id": "old", "create_time": "1000", "sender": {"sender_type": "user"}},
            {"message_id": "new", "create_time": "1001", "sender": {"sender_type": "user"}},
            {"message_id": "bot", "create_time": "1002", "sender": {"sender_type": "app"}},
        ]
        selected, migrated = module.select_new_user_messages(messages, state)
        self.assertFalse(migrated)
        self.assertEqual([m["message_id"] for m in selected], ["new"])
        self.assertTrue(module.advance_message_watermark(messages, state))
        self.assertEqual(state["last_create_time"], "1002")
        self.assertEqual(state["last_message_ids"], ["bot"])
        selected_again, _ = module.select_new_user_messages(messages, state)
        self.assertEqual(selected_again, [])

    def test_cursor_migration_skips_old_watermark_message(self):
        state = {"last_create_time": "1000"}
        messages = [
            {"message_id": "old", "create_time": "1000", "sender": {"sender_type": "user"}},
            {"message_id": "new", "create_time": "1001", "sender": {"sender_type": "user"}},
        ]
        selected, migrated = module.select_new_user_messages(messages, state)
        self.assertTrue(migrated)
        self.assertEqual(state["last_message_ids"], ["old"])
        self.assertEqual([m["message_id"] for m in selected], ["new"])

    def test_course_pdf_marker_is_exact_and_one_shot(self):
        self.assertTrue(module.is_course_pdf_marker(" 课程_ "))
        self.assertTrue(module.is_course_pdf_marker("COURSE_"))
        self.assertFalse(module.is_course_pdf_marker("这本是课程_资料"))
        marker = {"message_id": "note1", "create_time": "1000"}
        self.assertTrue(module.course_pdf_marker_is_fresh(marker, "1801000"))
        self.assertFalse(module.course_pdf_marker_is_fresh(marker, "1801001"))
        self.assertFalse(module.course_pdf_marker_is_fresh(marker, "999"))

    def test_course_pdf_marker_is_cancelled_by_any_non_pdf_user_message(self):
        marker = {"message_id": "note1", "create_time": "1000"}
        self.assertFalse(
            module.course_pdf_marker_applies_to_message(marker, "image", "", "1001")
        )
        self.assertFalse(
            module.course_pdf_marker_applies_to_message(
                marker, "file", "recording.mp4", "1001"
            )
        )
        self.assertFalse(
            module.course_pdf_marker_applies_to_message(
                marker, "file", "notes.pdf", "1801001"
            )
        )
        self.assertTrue(
            module.course_pdf_marker_applies_to_message(
                marker, "file", "notes.pdf", "1001"
            )
        )

    def test_marker_transition_consumes_only_next_user_pdf(self):
        marker = None
        is_marker, is_pdf, marker = module.advance_course_pdf_marker(
            marker,
            {"message_id": "note", "msg_type": "text", "create_time": "1000"},
            {"text": "课程_"},
        )
        self.assertTrue(is_marker)
        self.assertFalse(is_pdf)
        self.assertEqual(marker["message_id"], "note")

        is_marker, is_pdf, marker = module.advance_course_pdf_marker(
            marker,
            {"message_id": "other", "msg_type": "text", "create_time": "1001"},
            {"text": "这不是 PDF"},
        )
        self.assertFalse(is_marker)
        self.assertFalse(is_pdf)
        self.assertIsNone(marker)

    def test_marker_transition_accepts_pdf_and_expires_after_thirty_minutes(self):
        marker = {"message_id": "note", "create_time": "1000"}
        is_marker, is_pdf, next_marker = module.advance_course_pdf_marker(
            marker,
            {"message_id": "pdf", "msg_type": "file", "create_time": "1001"},
            {"file_name": "unchanged-name.pdf"},
        )
        self.assertFalse(is_marker)
        self.assertTrue(is_pdf)
        self.assertIsNone(next_marker)

        is_marker, is_pdf, next_marker = module.advance_course_pdf_marker(
            marker,
            {"message_id": "late", "msg_type": "file", "create_time": "1801001"},
            {"file_name": "unchanged-name.pdf"},
        )
        self.assertFalse(is_marker)
        self.assertFalse(is_pdf)
        self.assertIsNone(next_marker)

    def test_course_pdf_routing_uses_captured_one_shot_marker(self):
        marker = {"message_id": "note", "create_time": "1000"}
        is_marker, tagged_pdf, next_marker = module.advance_course_pdf_marker(
            marker,
            {"message_id": "pdf", "msg_type": "file", "create_time": "1001"},
            {"file_name": "unchanged-name.pdf"},
        )
        self.assertFalse(is_marker)
        self.assertTrue(tagged_pdf)
        self.assertIsNone(next_marker)
        self.assertTrue(module.is_course_reference_pdf("unchanged-name.pdf", tagged_pdf))
        # Filename prefixes no longer classify (removed 2026-12-02): marker-only path.
        self.assertFalse(module.is_course_reference_pdf("课程_讲义.pdf"))
        self.assertFalse(module.is_course_reference_pdf("course_notes.pdf"))
        self.assertFalse(module.is_course_reference_pdf("unchanged-name.pdf"))
        self.assertFalse(module.is_course_reference_pdf("course_notes.docx", True))

    def test_recording_dispatch_preserves_course_lecture_and_user_title(self):
        calls = []
        original = module.github_api

        def fake_github_api(method, path, token, payload=None):
            calls.append((method, path, token, payload))
            return 204, {}

        module.github_api = fake_github_api
        try:
            ok, error = module.dispatch(
                "test-token",
                {
                    "kind": "recording",
                    "course": "optimization-theory",
                    "lecture": "lecture-11",
                    "file_message_id": "message-123",
                    "file_key": "file-key-456",
                    "file_name": "lecture-recording.m4a",
                },
                "稳定性分析",
            )
        finally:
            module.github_api = original

        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertEqual(len(calls), 1)
        method, path, token, payload = calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/repos/dryink965/pipeline-runner/actions/workflows/course-notes-bilibili.yml/dispatches")
        self.assertEqual(token, "test-token")
        self.assertEqual(payload["ref"], "main")
        self.assertEqual(payload["inputs"]["course"], "optimization-theory")
        self.assertEqual(payload["inputs"]["course_name"], "optimization-theory")
        self.assertEqual(payload["inputs"]["lecture"], "lecture-11")
        self.assertEqual(payload["inputs"]["lecture_title"], "稳定性分析")
        self.assertEqual(payload["inputs"]["feishu_message_id"], "message-123")
        self.assertEqual(payload["inputs"]["feishu_file_key"], "file-key-456")
        self.assertEqual(payload["inputs"]["feishu_file_name"], "lecture-recording.m4a")

    def test_bilibili_url_detection(self):
        self.assertEqual(
            module.find_bilibili_url("课程链接 https://www.bilibili.com/video/BV123"),
            "https://www.bilibili.com/video/BV123",
        )
        self.assertIsNone(module.find_bilibili_url("这不是链接"))

    def test_board_image_is_saved_and_metadata_is_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lecture = root / "inbox" / "最优化理论" / "第11讲_稳定性分析"
            lecture.mkdir(parents=True)
            (lecture / "audio.mp3").write_bytes(b"audio")
            (lecture / "lecture.yaml").write_text(
                "schema_version: 1\ncourse: 最优化理论\nlecture: 第11讲\nsource:\n  type: recording\nsite:\n  source_type: 课堂录音\n",
                encoding="utf-8",
            )
            fs = FakeFeishu(b"\x89PNG\r\n\x1a\nimage-data")
            pending = {
                "course": "最优化理论",
                "lecture": "第11讲",
                "file_message_id": "om_test123",
                "file_key": "img_test123",
            }
            relative = module.save_board_image(fs, pending, "板书", root)
            suffix = hashlib.sha256(b"img_test123").hexdigest()[:8]
            self.assertEqual(relative, f"inbox/最优化理论/第11讲_稳定性分析/board/feishu-om_test123-{suffix}.png")
            self.assertTrue((root / relative).is_file())
            metadata = (lecture / "lecture.yaml").read_text(encoding="utf-8")
            self.assertIn("board:", metadata)
            self.assertIn("Feishu board image update: om_test123", metadata)
            self.assertEqual(fs.assertions, ("om_test123", "img_test123", "image"))

    def test_post_message_extracts_multiple_images_in_order(self):
        content = {
            "title": "",
            "content": [
                [{"tag": "text", "text": "板书"}, {"tag": "img", "image_key": "img_a"}],
                [{"tag": "img", "image_key": "img_b"}, {"tag": "img", "image_key": "img_a"}],
            ],
        }
        self.assertEqual(module.extract_post_image_keys(content), ["img_a", "img_b"])

    def test_board_batch_saves_multiple_images_from_one_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lecture = root / "inbox" / "course" / "lecture"
            lecture.mkdir(parents=True)
            (lecture / "audio.mp3").write_bytes(b"audio")
            (lecture / "lecture.yaml").write_text("schema_version: 1\nsource:\n  type: recording\nsite:\n  source_type: 课堂录音\n", encoding="utf-8")
            class MultiFakeFeishu:
                def download_resource(self, message_id, resource_key, resource_type):
                    return b"\x89PNG\r\n\x1a\n" + resource_key.encode()
            pending = {
                "course": "course",
                "lecture": "lecture",
                "images": [
                    module.board_image_item("om_same_message", "img_a"),
                    module.board_image_item("om_same_message", "img_b"),
                ],
            }
            saved = module.save_board_images(MultiFakeFeishu(), pending, root)
            self.assertEqual(len(saved), 2)
            self.assertNotEqual(saved[0], saved[1])
            self.assertTrue(all((root / item).is_file() for item in saved))
            # Retrying after an interrupted workflow must not duplicate the files.
            self.assertEqual(module.save_board_images(MultiFakeFeishu(), pending, root), saved)
            self.assertEqual(len(list((lecture / "board").glob("*.png"))), 2)

    def test_board_image_prompt_does_not_ask_for_a_title(self):
        prompt = module.q1_text("board_image", "板书图片", False)
        self.assertIn("课程名 讲次名", prompt)
        self.assertNotIn("本讲标题", prompt)

    def test_board_batch_close_command(self):
        self.assertTrue(module.is_board_batch_close(" 结束板书上传 "))
        self.assertTrue(module.is_board_batch_close("板书上传完成"))
        self.assertFalse(module.is_board_batch_close("第二讲：空间曲线"))

    def test_board_image_requires_existing_lecture_and_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lecture = root / "inbox" / "course" / "lecture"
            lecture.mkdir(parents=True)
            (lecture / "lecture.yaml").write_text("source:\n  type: recording\nsite:\n  source_type: 课堂录音\n", encoding="utf-8")
            fs = FakeFeishu(b"\x89PNG\r\n\x1a\nimage-data")
            pending = {"course": "course", "lecture": "lecture", "file_message_id": "m1", "file_key": "k1"}
            with self.assertRaisesRegex(FileNotFoundError, "录音文件"):
                module.save_board_image(fs, pending, "", root)

    def test_bilibili_board_image_is_rejected_before_download_or_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lecture = root / "inbox" / "问问几何" / "第01讲"
            lecture.mkdir(parents=True)
            (lecture / "audio.mp3").write_bytes(b"audio")
            (lecture / "lecture.yaml").write_text(
                "source:\n  type: bilibili\n  url: https://www.bilibili.com/video/BV123\n"
                "site:\n  source_type: B站视频\n",
                encoding="utf-8",
            )

            class NoDownloadFeishu:
                called = False
                def download_resource(self, *args):
                    self.called = True
                    raise AssertionError("Bilibili board images must not be downloaded")

            fs = NoDownloadFeishu()
            pending = {
                "course": "问问几何", "lecture": "第01讲",
                "file_message_id": "m-bili", "file_key": "k-bili",
            }
            with self.assertRaisesRegex(module.BoardImageSourceError, "B站链接"):
                module.save_board_image(fs, pending, "", root)
            self.assertFalse(fs.called)
            self.assertFalse((lecture / "board").exists())
            self.assertIn("B站视频", (lecture / "lecture.yaml").read_text(encoding="utf-8"))

    def test_unknown_or_conflicting_board_source_is_rejected(self):
        cases = [
            "schema_version: 1\n",
            "source:\n  type: recording\nsite:\n  source_type: B站视频\n",
            "source:\n  type: bilibili\nsite:\n  source_type: 课堂录音\n",
        ]
        for metadata in cases:
            with self.subTest(metadata=metadata), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                lecture = root / "inbox" / "course" / "lecture"
                lecture.mkdir(parents=True)
                (lecture / "audio.mp3").write_bytes(b"audio")
                (lecture / "lecture.yaml").write_text(metadata, encoding="utf-8")

                class NoDownloadFeishu:
                    def download_resource(self, *args):
                        raise AssertionError("unknown/conflicting source must fail before download")

                pending = {
                    "course": "course", "lecture": "lecture",
                    "file_message_id": "m-unknown", "file_key": "k-unknown",
                }
                with self.assertRaises(module.BoardImageSourceError):
                    module.save_board_image(NoDownloadFeishu(), pending, "", root)
                self.assertFalse((lecture / "board").exists())

    def test_board_image_limit_is_nine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lecture = root / "inbox" / "course" / "lecture"
            board = lecture / "board"
            board.mkdir(parents=True)
            (lecture / "audio.m4a").write_bytes(b"audio")
            (lecture / "lecture.yaml").write_text("source:\n  type: recording\nsite:\n  source_type: 课堂录音\nboard:\n  photos: board/\n", encoding="utf-8")
            for i in range(9):
                (board / f"existing-{i}.jpg").write_bytes(b"x")
            fs = FakeFeishu(b"\x89PNG\r\n\x1a\nimage-data")
            pending = {"course": "course", "lecture": "lecture", "file_message_id": "m10", "file_key": "k10"}
            with self.assertRaisesRegex(RuntimeError, "最多接收 9 张"):
                module.save_board_image(fs, pending, "", root)


    def test_multi_part_question_lists_all_parts_with_duration(self):
        pages = [
            {"page": 1, "part": "Part Alpha", "duration": 125},
            {"page": 2, "part": "Part Beta", "duration": 3725},
        ]
        prompt = module.parts_question_text(pages)
        self.assertIn("P1 Part Alpha（2:05）", prompt)
        self.assertIn("P2 Part Beta（1:02:05）", prompt)
        self.assertIn("1,3-5", prompt)
        self.assertIn("全部", prompt)

    def test_part_selection_parses_ranges_all_and_single(self):
        pages = [{"page": n, "part": f"Part {n}", "duration": 1} for n in (1, 2, 3, 4, 5)]
        self.assertEqual(
            [p["page"] for p in module.parse_part_selection("1,3-5", pages)],
            [1, 3, 4, 5],
        )
        self.assertEqual(
            [p["page"] for p in module.parse_part_selection("全部", pages)],
            [1, 2, 3, 4, 5],
        )
        self.assertEqual(
            [p["page"] for p in module.parse_part_selection(" 2 ", pages)], [2]
        )
        self.assertEqual(
            [p["page"] for p in module.parse_part_selection("5,1-2", pages)], [1, 2, 5]
        )
        self.assertIsNone(module.parse_part_selection("没有这个P", pages))
        self.assertIsNone(module.parse_part_selection("9", pages))

    def test_part_selection_is_skipped_for_explicit_page_and_single_part(self):
        url = "https://www.bilibili.com/video/BVTEST000001"
        single = [{"page": 1, "part": "Part One", "duration": 60}]
        multi = single + [{"page": 2, "part": "Part Two", "duration": 60}]
        self.assertFalse(module.needs_part_selection(1, multi))
        self.assertTrue(module.needs_part_selection(None, multi))
        explicit = module.make_bilibili_pending(url + "?p=1", "m1", multi, 1)
        self.assertEqual(explicit["stage"], "q1")
        self.assertEqual(explicit["bilibili_url"], url + "?p=1")
        only_one = module.make_bilibili_pending(url, "m2", single, None)
        self.assertEqual(only_one["stage"], "q1")
        asked = module.make_bilibili_pending(url, "m3", multi, None)
        self.assertEqual(asked["stage"], "parts")
        self.assertEqual(len(asked["parts"]), 2)

    def test_parse_bilibili_link_extracts_bvid_and_page(self):
        self.assertEqual(
            module.parse_bilibili_link(
                "https://www.bilibili.com/video/BVTEST000001?p=3&spm_id_from=x"
            ),
            ("BVTEST000001", 3),
        )
        self.assertEqual(
            module.parse_bilibili_link("https://www.bilibili.com/video/BVTEST000001"),
            ("BVTEST000001", None),
        )
        bvid, page = module.parse_bilibili_link("https://b23.tv/abc123")
        self.assertIsNone(bvid)
        self.assertIsNone(page)

    def test_with_page_param_pins_selected_part(self):
        url = "https://www.bilibili.com/video/BVTEST000001?spm_id_from=x"
        self.assertEqual(
            module.with_page_param(url, 4),
            "https://www.bilibili.com/video/BVTEST000001?spm_id_from=x&p=4",
        )
        self.assertEqual(
            module.with_page_param(url + "&p=2", 5),
            "https://www.bilibili.com/video/BVTEST000001?spm_id_from=x&p=5",
        )

    def test_fetch_bilibili_pages_parses_view_api_and_tolerates_failure(self):
        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        original = module.urllib.request.urlopen
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            return FakeResponse({
                "code": 0,
                "data": {"pages": [
                    {"page": 1, "part": "Part One", "duration": 90},
                    {"page": 2, "part": "Part Two", "duration": 61},
                ]},
            })

        module.urllib.request.urlopen = fake_urlopen
        try:
            pages = module.fetch_bilibili_pages("BVTEST000001")
        finally:
            module.urllib.request.urlopen = original
        self.assertEqual([p["page"] for p in pages], [1, 2])
        self.assertEqual(pages[1]["duration"], 61)
        self.assertIn("bvid=BVTEST000001", captured["url"])

        def boom(req, timeout=None):
            raise OSError("network down")

        module.urllib.request.urlopen = boom
        try:
            self.assertEqual(module.fetch_bilibili_pages("BVTEST000001"), [])
        finally:
            module.urllib.request.urlopen = original

    def test_new_bilibili_link_overrides_pending_part_selection(self):
        # The link branch runs before the parts branch, so a fresh link replaces
        # any pending stage (including 'parts'), just like the legacy q1/q2 flow.
        old_pending = {
            "stage": "parts",
            "kind": "bilibili",
            "bilibili_url": "https://www.bilibili.com/video/BVOLD000001",
            "parts": [{"page": 1, "part": "Old Part", "duration": 1}],
            "selected_pages": [{"page": 1, "part": "Old Part", "duration": 1}],
        }
        text = "再看这个 https://www.bilibili.com/video/BVNEW0000001?p=2"
        url = module.find_bilibili_url(text)
        self.assertIsNotNone(url)
        bvid, explicit_page = module.parse_bilibili_link(url)
        new_pending = module.make_bilibili_pending(url, "new-msg", [], explicit_page)
        self.assertNotEqual(new_pending["source_message_id"], old_pending.get("source_message_id"))
        self.assertNotIn("selected_pages", new_pending)
        self.assertNotIn("parts", new_pending)
        self.assertEqual(new_pending["stage"], "q1")
        self.assertEqual((bvid, explicit_page), ("BVNEW0000001", 2))

    def test_multi_part_dispatch_pins_page_and_uses_part_title(self):
        calls = []
        original = module.github_api

        def fake_github_api(method, path, token, payload=None):
            calls.append(payload)
            return 204, {}

        module.github_api = fake_github_api
        try:
            result = module.dispatch_selected_parts(
                "test-token",
                {
                    "kind": "bilibili",
                    "course": "课程A",
                    "lecture": "#",
                    "bilibili_url": "https://www.bilibili.com/video/BVTEST000001",
                },
                [
                    {"page": 1, "part": "Part One", "duration": 1},
                    {"page": 3, "part": "Part Three", "duration": 1},
                ],
            )
        finally:
            module.github_api = original

        self.assertEqual(result, (2, 0))
        self.assertEqual(len(calls), 2)
        self.assertIn("p=1", calls[0]["inputs"]["bilibili_url"])
        self.assertIn("p=3", calls[1]["inputs"]["bilibili_url"])
        self.assertEqual(calls[0]["inputs"]["lecture"], "Part One")
        self.assertEqual(calls[1]["inputs"]["lecture"], "Part Three")
        self.assertEqual(calls[0]["inputs"]["course"], "课程A")
        self.assertEqual(calls[1]["inputs"]["course"], "课程A")


if __name__ == "__main__":
    unittest.main()
