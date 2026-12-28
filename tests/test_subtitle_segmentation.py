from contextlib import nullcontext
from copy import deepcopy
import hashlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from Backend.application.execution_context import ExecutionContext
from Backend.application.pipeline_common import PipelineError
from Backend.application.subtitle_segmentation import split_caption, split_segments, wrap_lines
from Backend.application.subtitle_service import write_subtitles
from Backend.application.transcription_service import transcribe_model
from Backend.domain.config.transcription_config import TranscriptionConfig, resolve_transcription_config
from Backend.infrastructure.transcription.audio_chunks import AudioChunk, PreparedAudio
from Frontend.core.media_task_config import (
    build_audio_translation_settings_update, build_video_translation_settings_update,
)


def segment(text, start, end, **extra):
    return {"text": text, "start_ms": start, "end_ms": end, **extra}


class SegmentationTests(unittest.TestCase):
    def test_word_times_honor_pauses_and_keep_original_spacing(self):
        words = [segment("Hello,", 1000, 2400), segment("everyone.", 2400, 3900),
                 segment("Welcome", 7100, 9000), segment("back!", 9000, 10300)]
        source = segment("Hello, everyone. Welcome back!", 1000, 10300, words=words, speaker_id="a")
        rows, estimated = split_segments([source])
        self.assertEqual(estimated, 0)
        self.assertEqual(rows, [segment("Hello, everyone.", 1000, 3900, speaker_id="a"),
                                segment("Welcome back!", 7100, 10300, speaker_id="a")])

    def test_incomplete_word_list_never_loses_the_original_text(self):
        original = "这是测试字幕，注意保留标点。第二句也不能丢失！" * 16
        row = segment(original, 478000, 722000, words=[segment("这是", 478000, 479000)])
        next_row = segment("接下来。", 719200, 723000)
        rows, estimated = split_segments([row, next_row])
        self.assertEqual(estimated, 1)
        self.assertEqual(rows[0]["start_ms"], 478000)
        self.assertEqual(rows[-2]["end_ms"], 719200)
        self.assertEqual(rows[-1], next_row)
        self.assertEqual(row["end_ms"], 722000)
        self.assertEqual("".join(r["text"] for r in rows[:-1]), original)
        self.assertTrue(all(600 <= r["end_ms"] - r["start_ms"] <= 7500 for r in rows))
        self.assertTrue(all(a["end_ms"] == b["start_ms"] for a, b in zip(rows, rows[1:])))
        self.assertTrue(all(not r["text"].startswith(("，", "。", "！")) for r in rows))

    def test_short_utterance_after_silence_and_overlapping_speakers(self):
        utterance = segment("嗯。", 0, 29040, speaker_id="a")
        rows, _ = split_segments([utterance])
        self.assertEqual(rows, [segment("嗯。", 0, 7500, speaker_id="a")])
        dialogue = [segment("yes", 0, 1500, speaker_id="a"), segment("no", 800, 2200, speaker_id="b")]
        self.assertEqual(split_segments(dialogue), (dialogue, 0))

    def test_detected_speech_can_guide_coarse_timing_but_sparse_detection_cannot_drop_text(self):
        source = [segment("第一句话。第二句话。", 0, 15000)]
        spans = [{"start_ms": 1000, "end_ms": 5000}, {"start_ms": 10000, "end_ms": 14000}]
        rows, estimated = split_segments(source, spans)
        self.assertEqual(estimated, 1)
        self.assertEqual(rows, [segment("第一句话。", 1000, 5000, speaker_id=None),
                                segment("第二句话。", 10000, 14000, speaker_id=None)])
        self.assertEqual(split_segments(source, spans[:1]), split_segments(source))

    def test_short_but_dense_caption_and_indivisible_tokens(self):
        text = "这是一段较长的字幕，需要按标点断开。" * 3
        rows, _ = split_segments([segment(text, 0, 5200)])
        self.assertEqual(len(rows), 2)
        self.assertEqual("".join(r["text"] for r in rows), text)
        english = "Please pay 3.14 dollars for the coffee. " * 3
        parts = list(split_caption((english.strip(),), 0, 15400))
        self.assertEqual(" ".join(row[0] for row, _, _ in parts), english.strip())
        self.assertEqual(sum(row[0].count("3.14") for row, _, _ in parts), 3)
        parts = list(split_caption(("x" * 130,), 0, 15000))
        self.assertEqual(len(parts), 3)
        self.assertEqual("".join(row[0] for row, _, _ in parts), "x" * 130)
        self.assertEqual(list(split_caption(("短句",), 900, 901)), [(("短句",), 900, 901)])
        self.assertEqual(wrap_lines("甲" * 18 + "。" + "乙" * 18), "甲" * 18 + "。\n" + "乙" * 18)

    def test_old_project_exports_keep_both_languages_and_do_not_change_items(self):
        for kind in ("audio", "video"):
            item = {"source_text": "甲" * 48, "translated_text": "乙" * 48, "translation_status": 1,
                    "text_index": 0, "locator": {"kind": kind, "start_ms": 120, "end_ms": 24120}}
            model = {"files": {"sample": {"media_type": kind, "file_id": "sample", "items": [item]}}}
            before = deepcopy(model)
            with TemporaryDirectory() as out:
                for fmt in ("srt", "vtt", "ass", "lrc"):
                    result = write_subtitles(model, {"output_dir": out, "mode": "bilingual", "format": fmt,
                                                     "bilingual_order": "translation_first"})
                    self.assertEqual(result["status"], "success")
                    self.assertEqual(result["files"][0]["item_count"], 4)
                    content = Path(result["files"][0]["path"]).read_text("utf-8-sig")
                    self.assertEqual(content.count("甲"), 48)
                    self.assertEqual(content.count("乙"), 48)
                    self.assertLess(content.index("乙"), content.index("甲"))
                    self.assertEqual(result["report"]["warnings"][0]["code"], "SUBTITLE_ESTIMATED_TIMING")
                self.assertEqual(model, before)


class SpeechWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "sample.wav"
        with wave.open(str(self.path), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", ""))
            output.writeframes(bytes(32000 * 40))
        self.reference = {"verified": True, "path": str(self.path),
                          "sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}
        self.metadata = {"duration_ms": 40000, "format": "wav", "sample_rate": 16000}
        self.artifact = {"identity": {}, "media_metadata": self.metadata, "source_ref": self.reference}
        self.enterContext(patch("Backend.infrastructure.transcription.video_audio.verified_video_source"))
        self.enterContext(patch("Backend.infrastructure.transcription.video_audio.prepare_video_audio",
                                return_value=self.artifact))
        self.enterContext(patch("Backend.application.read_service.ensure_media_language_metadata"))
        self.prepared = PreparedAudio(40000, 16000, [], [], {}, self.path)
        self.prepare = self.enterContext(patch("Backend.application.long_transcription_service.prepare_audio_chunks",
                                               side_effect=lambda *a, **kw: nullcontext(self.prepared)))
        self.send = self.enterContext(patch("Backend.application.transcription_service.request_transcription"))
        self.text = "今天出发去海边。明天我们去爬山。最后回家休息。"
        self.first = {"segments": [segment("前言", 0, 800),
                                   segment(self.text, 1000, 37000, speaker_id="b"),
                                   segment("完", 38000, 39000)]}

    def run_asr(self, kind, refine=False, context=None):
        model = {"files": {"sample": {"media_type": kind, "file_id": "sample", "source_ref": self.reference,
                                      "media_metadata": self.metadata,
                                      "extra": {"video_audio": self.artifact}}}}
        config = TranscriptionConfig(api_key="test", user_thread_counts=1, refine_long_subtitles=refine)
        return transcribe_model(model, config, context=context)

    def test_local_auto_split_by_default_before_translation(self):
        for kind in ("audio", "video"):
            self.send.reset_mock()
            self.send.return_value = deepcopy(self.first)
            result = self.run_asr(kind)
            self.assertEqual(result["status"], "success")
            self.send.assert_called_once()
            self.prepare.assert_not_called()
            items = result["model"].files["sample"].items
            self.assertEqual("".join(i.source_text for i in items), "前言" + self.text + "完")
            self.assertGreater(len(items), 3)
            self.assertEqual(len({i.item_id for i in items}), len(items))
            self.assertEqual([i.locator["index"] for i in items], list(range(len(items))))
            self.assertTrue(all(i.locator["kind"] == kind and i.locator["speaker_id"] == "b" for i in items[1:-1]))
            self.assertEqual(result["report"]["warnings"][0]["code"], "ASR_ESTIMATED_SUBTITLE_TIMING")

    def test_opt_in_reuses_long_audio_and_rebases_short_requests(self):
        for kind, long_audio in (("audio", False), ("video", True)):
            if long_audio:
                self.metadata["duration_ms"] = 310000
                self.prepared = PreparedAudio(310000, 16000, [
                    AudioChunk(0, 0, 40000, 0, 40000, self.path),
                    AudioChunk(1, 40000, 310000, 40000, 310000, self.path)],
                    [{"start_ms": 0, "end_ms": 37000}],
                    {"chunk_duration_ms": 240000, "chunk_overlap_ms": 2000}, self.path)
            self.prepare.reset_mock()
            self.send.reset_mock()
            self.send.side_effect = [deepcopy(self.first),
                                     {"segments": [segment(self.text[:8], 100, 5000)], "usage": {"duration": 18}},
                                     {"segments": [segment(self.text[8:], 3000, 9000)], "usage": {"duration": 18}}]
            result = self.run_asr(kind, refine=True)
            self.assertEqual(result["status"], "success")
            self.prepare.assert_called_once()
            self.assertEqual(result["report"]["usage"]["requests"], 3)
            self.assertEqual(result["report"]["usage"]["duration"], 36)
            for call in self.send.call_args_list[1:]:
                with wave.open(BytesIO(call.args[0]), "rb") as audio:
                    self.assertEqual(audio.getnframes(), 18 * 16000)
                self.assertNotIn("refine_long_subtitles", call.kwargs["config"])
            items = result["model"].files["sample"].items
            self.assertEqual([i.locator["start_ms"] for i in items], [0, 1100, 22000, 38000])
            self.assertEqual("".join(i.source_text for i in items), "前言" + self.text + "完")

    def test_failed_or_inconsistent_refinement_falls_back_and_cancellation_stops(self):
        for replies in ([PipelineError("ASR_HTTP_ERROR", "secret", 500, {"attempts": 2})],
                        [{"segments": [segment("错误内容" * 3, 0, 1000)]}] * 2):
            self.send.side_effect = [deepcopy(self.first), *replies]
            result = self.run_asr("audio", refine=True)
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["report"]["usage"]["requests"], 3)
            self.assertNotIn("secret", str(result["report"]))
            self.assertIn("ASR_REFINEMENT_FALLBACK", [w["code"] for w in result["report"]["warnings"]])
            items = result["model"].files["sample"].items
            self.assertEqual("".join(i.source_text for i in items), "前言" + self.text + "完")
        self.send.reset_mock()
        self.send.side_effect = [deepcopy(self.first), PipelineError("ASR_CANCELLED", "cancelled", 409)]
        result = self.run_asr("video", refine=True, context=ExecutionContext())
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.send.call_count, 2)

    def test_second_pass_only_retries_the_still_coarse_window(self):
        with wave.open(str(self.path), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", ""))
            output.writeframes(bytes(32000 * 60))
        self.reference["sha256"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.metadata["duration_ms"] = 60000
        self.prepared = PreparedAudio(60000, 16000, [], [], {}, self.path)
        self.send.side_effect = [
            {"segments": [segment(self.text + "结束。", 0, 60000)]},
            {"segments": [segment(self.text, 3000, 49000)]},
            {"segments": [segment(self.text[:8], 3200, 7000)]},
            {"segments": [segment(self.text[8:16], 1200, 5200)]},
            {"segments": [segment(self.text[16:], 2500, 8100)]},
            {"segments": [segment("结束。", 1500, 4000)]},
        ]
        result = self.run_asr("video", refine=True)
        self.assertEqual(result["status"], "success")
        self.assertEqual([call.kwargs["duration_ms"] for call in self.send.call_args_list],
                         [60000, 50000, 18000, 18000, 14000, 10000])
        items = result["model"].files["sample"].items
        self.assertEqual([item.locator["start_ms"] for item in items], [3200, 19200, 38500, 51500])
        self.assertEqual("".join(item.source_text for item in items), self.text + "结束。")

    def test_audio_and_video_options_are_independent(self):
        for kind, build in (("audio", build_audio_translation_settings_update),
                            ("video", build_video_translation_settings_update)):
            values = {"active_transcription_platform": "test", "transcription_platforms": {"test": {"api_key": "test"}},
                      "audio_translation_settings": {}, "video_translation_settings": {},
                      **build({}, {"refine_long_subtitles": True})}
            with patch.object(TranscriptionConfig, "read_snapshot", return_value=values):
                for field in ("audio", "video"):
                    self.assertEqual(resolve_transcription_config(kind=field).refine_long_subtitles, field == kind)
                self.assertFalse(resolve_transcription_config({"refine_long_subtitles": False}, kind=kind).refine_long_subtitles)
