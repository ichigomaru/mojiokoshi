"""後で見返したい所の印のテスト (Whisper とマイクは偽物)"""
import os
import tempfile
import unittest
from unittest import mock

from test_mojiokoshi import SR, block, mojiokoshi, run_with_timeout

import session_log
from marks import is_mark, mark_line, remove_marks, space_marks

A, B = mark_line("0:01"), mark_line("1:02:03")


class SegmentModel:
    """2秒ごとに1文の区間を返す偽 Whisper"""

    def transcribe(self, audio, language=None):
        n = -(-len(audio) // 32000)
        return {"segments": [{"start": i * 2.0, "end": i * 2.0 + 2, "text": f"文{i}。"} for i in range(n)]}



class FailingModel:
    def transcribe(self, audio, language=None):
        raise RuntimeError("だめ")


class PiecesTest(unittest.TestCase):
    SEGMENTS = [{"start": 0.5, "end": 4, "text": "あ。"}, {"start": 6, "end": 10, "text": "い。"}]

    def pieces(self, *marks, segments=None):
        return mojiokoshi.transcription_pieces({"segments": segments or self.SEGMENTS}, list(marks))

    def test_nearest_boundary(self):
        for seconds, expected in ((0, ["", A, "あ。い。"]), (1, ["", A, "あ。い。"]), (3.5, ["あ。", A, "い。"]),
                                  (5, ["あ。", A, "い。"]), (7, ["あ。", A, "い。"]), (9.5, ["あ。い。", A, ""]),
                                  (60, ["あ。い。", A, ""])):
            self.assertEqual(self.pieces((seconds, A)), expected, seconds)

    def test_several_marks(self):
        self.assertEqual(self.pieces((5, A), (5.5, B)), ["あ。", A, "", B, "い。"])

    def test_no_timing_puts_mark_last(self):
        self.assertEqual(self.pieces((0, A), segments=[{"text": "あ。"}]), ["あ。", A, ""])

    def test_no_segments(self):
        self.assertEqual(mojiokoshi.transcription_pieces({"text": "あ。"}, [(0, A)]), ["あ。", A])
        self.assertEqual(mojiokoshi.transcription_pieces({"segments": []}, [(0, A)]), ["", A])

    def test_without_marks_is_unchanged(self):
        self.assertEqual(self.pieces(), ["あ。い。"])


class RecordingTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.m = mojiokoshi.MojiOkoshi()
        self.assertTrue(self.m.model_ready.wait(5))
        self.m.model = SegmentModel()
        # 音声はまとめて流すので、実際の経過時間は足さない
        clock = mock.patch.object(mojiokoshi.time, "monotonic", return_value=0.0)
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def feed(self, n):
        for _ in range(n):
            self.m.audio_callback(block(), SR, None, None)

    def stop(self):
        self.assertTrue(run_with_timeout(self.m.stop))
        return self.m.scene_transcriptions

    def test_mark_does_not_cut_audio(self):
        self.m.start()
        self.feed(4)
        self.assertTrue(self.m.add_mark("0:04"))
        self.assertEqual(self.m.audio_queue.qsize(), 0)
        self.feed(4)
        self.assertEqual(self.stop()["default"], ["文0。文1。", mark_line("0:04"), "文2。文3。"])

    def test_only_while_recording(self):
        self.assertFalse(self.m.add_mark("0:00"))
        self.m.start()
        self.feed(1)
        self.m.pause()
        self.assertFalse(self.m.add_mark("0:01"))
        self.assertEqual(self.stop()["default"], ["文0。"])
        self.assertFalse(self.m.add_mark("0:01"))

    def test_mark_without_audio_survives(self):
        self.m.start()
        self.m.add_mark("0:00")
        self.m.switch_scene("A")
        self.m.add_mark("0:00")
        t = self.stop()
        self.assertEqual(t["default"], [mark_line("0:00")])
        self.assertEqual(t["A"], [mark_line("0:00")])

    def test_mark_stays_in_its_scene(self):
        self.m.start()
        self.feed(2)
        self.m.add_mark("0:02")
        self.m.switch_scene("A")
        self.feed(2)
        t = self.stop()
        self.assertEqual(t["default"], ["文0。", mark_line("0:02")])
        self.assertEqual(t["A"], ["文0。"])

    def test_time_since_last_block_is_limited(self):
        self.m.start()
        self.feed(2)
        with mock.patch.object(mojiokoshi.time, "monotonic", return_value=30.0):
            self.m.add_mark("0:03")
        self.assertEqual(self.m.pending_marks[0][0], 3 * SR)
        self.stop()

    def test_error_and_silence_keep_mark(self):
        for model in (FailingModel(), mock.Mock(transcribe=lambda *a, **k: {"segments": [], "text": ""})):
            self.m.model = model
            self.m.scene_transcriptions = {}
            self.m.start()
            self.feed(1)
            self.m.add_mark("0:01")
            self.assertEqual(self.stop()["default"][-1], mark_line("0:01"))

    def test_skipped_transcription_logs_mark(self):
        self.m.model = None  # モデルを読み込めなかったとき
        self.m.start()
        self.feed(1)
        self.m.add_mark("0:01")
        path = self.m.current_text_log_path
        self.stop()
        self.assertTrue(self.m.last_stop_skipped)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read().split("\n").count(mark_line("0:01")), 1)

    def test_scene_files_and_log_keep_mark(self):
        self.m.start()
        self.feed(2)
        self.m.add_mark("0:02")
        path = self.m.current_text_log_path
        self.stop()
        self.m.save_all_scenes()
        for p in (path, "log/output/default.txt"):
            with open(p, encoding="utf-8") as f:
                self.assertIn(mark_line("0:02"), f.read().split("\n"))


class TextTest(unittest.TestCase):
    SCENES = {"導入": f"あ。い\n{A}\nう。\n{B}", "探索": "え。"}

    def test_is_mark(self):
        self.assertTrue(is_mark(A) and is_mark(B))
        self.assertFalse(is_mark("＊注意") or is_mark(f"あ{A}"))

    def test_blank_line_around(self):
        self.assertEqual(session_log.scene_text(self.SCENES),
                         f"【導入】\nあ。\nい\n\n{A}\n\nう。\n\n{B}\n\n【探索】\nえ。\n\n\n")

    def test_text_without_marks_is_unchanged(self):
        for text in ("", "あ\n\n\nい\n", "\n\nあ"):
            self.assertEqual(space_marks(text), text)
            self.assertEqual(remove_marks(text), text)

    def test_posted_but_not_sent_to_maker(self):
        segments = session_log.build_segments("題", session_log.group_segments(self.SCENES, {}))
        self.assertIn(f"\n\n{A}\n\n", segments[0]["posts"][0][1])
        self.assertNotIn("＊", segments[0]["plain_text"])
        self.assertIn("う。", segments[0]["plain_text"])


if __name__ == "__main__":
    unittest.main()
