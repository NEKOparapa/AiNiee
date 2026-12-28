from contextlib import nullcontext
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx

from Backend.application.execution_context import ExecutionContext
from Backend.application.long_transcription_service import _safe_result, transcribe_long_audio
from Backend.application.pipeline_common import PipelineError
from Backend.application.subtitle_service import write_subtitles
from Backend.application.transcription_service import transcribe_model
from Backend.application.translation_service import translate_model
from Backend.domain.config.transcription_config import TranscriptionConfig
from Backend.domain.models.cache_file import CacheFile
from Backend.infrastructure.transcription.audio_chunks import AudioChunk, PreparedAudio
from Backend.infrastructure.transcription.dashscope import _Accumulator
from Backend.infrastructure.transcription.provider import request_transcription
from Frontend.pages.media.workflow_state import prerequisite_message, workflow_states


class TimingTests(unittest.TestCase):
    def test_bad_word_times_keep_sentence_text_and_boundaries(self):
        row = {"sentence_id": 0, "sentence_end": True, "text": "one two",
               "begin_time": 100, "end_time": 800, "words": [
                   {"text": "one", "fixed": True, "begin_time": 400, "end_time": 650},
                   {"text": "two", "fixed": True, "begin_time": 200, "end_time": 300}]}
        for start in (200, -1, None):
            row["words"][1]["begin_time"] = start
            acc = _Accumulator(1000)
            acc.add({"output": {"sentence": row}})
            result = acc.finish()
            self.assertEqual(result["segments"], [
                {"start_ms": 100, "end_ms": 800, "text": "one two", "speaker_id": None}])
            self.assertEqual(result["warnings"][0]["code"], "ASR_SENTENCE_TIMESTAMPS")
        row["end_time"] = 1500
        with self.assertRaises(PipelineError):
            acc.finish()

    def test_unfinished_sentence_does_not_become_final(self):
        acc = _Accumulator(1000)
        acc.add({"output": {"sentence": {"sentence_id": 1, "text": "hello",
                                         "begin_time": 0, "end_time": 800, "sentence_end": False}}})
        with self.assertRaises(PipelineError) as raised:
            acc.finish()
        self.assertEqual(raised.exception.code, "ASR_INCOMPLETE_RESPONSE")

    def test_checkpoint_word_order_falls_back_to_valid_sentence(self):
        segment = {"start_ms": 0, "end_ms": 800, "text": "AB", "words": [
            {"text": "A", "start_ms": 400, "end_ms": 600},
            {"text": "B", "start_ms": 200, "end_ms": 400}]}
        result = _safe_result({"segments": [segment]}, 1000)
        self.assertNotIn("words", result["segments"][0])
        self.assertEqual(result["segments"][0]["text"], "AB")


class SpeechProviderTests(unittest.TestCase):
    def setUp(self):
        self.config = TranscriptionConfig(api_key="private-test-key").to_request_config()
        self.context = ExecutionContext()
        self.wait = self.enterContext(patch.object(self.context.cancel_event, "wait", return_value=False))
        self.send = Mock()
        client_type = httpx.Client
        self.enterContext(patch("httpx.Client", side_effect=lambda **kw: client_type(
            transport=httpx.MockTransport(self.send))))

    def request(self):
        return request_transcription(b"sample", audio_format="wav", sample_rate=16000, duration_ms=1000,
                                     config=self.config, retry_context=self.context)

    def test_retry_transient_errors_and_count_attempts(self):
        self.send.side_effect = [httpx.ConnectTimeout("offline"), httpx.Response(429),
                                 httpx.Response(200, json={"output": {"text": "ok"}})]
        with self.assertLogs("AiNiee.backend", level="WARNING"):
            self.assertEqual(self.request()["attempts"], 3)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual([call.args[0] for call in self.wait.call_args_list], [1, 2])

    def test_rejected_input_has_redacted_diagnostic_and_no_retry(self):
        for provider in ("DashScope", "OpenAI", "VolcengineASRFast", "DeepSeek", "MiniMax"):
            with self.subTest(provider=provider):
                self.config.update(api_url="https://example.org/v1", api_format=provider)
                self.send.return_value = httpx.Response(400, json={
                    "request_id": "req-123", "error": {"code": "InvalidAudio",
                    "message": "Invalid file private-test-key token=secret-value https://example.org/key"},
                    "input": "should-not-be-copied",
                })
                with self.assertRaises(PipelineError) as raised:
                    self.request()
                error = raised.exception
                self.assertEqual(error.details, {"attempts": 1, "http_status": 400})
                for expected in ("HTTP 400", "InvalidAudio", "Invalid file", "req-123"):
                    self.assertIn(expected, error.message)
                for secret in ("private-test-key", "secret-value", "example.org", "should-not-be-copied"):
                    self.assertNotIn(secret, str(error.to_dict()))
        self.wait.assert_not_called()

    def test_no_retry_on_uncertain_paid_request(self):
        self.send.side_effect = httpx.ReadTimeout("secret")
        with self.assertRaises(PipelineError) as raised:
            self.request()
        self.assertEqual(raised.exception.details["attempts"], 1)
        self.assertNotIn("secret", str(raised.exception))
        self.wait.assert_not_called()

    def test_explicit_retry_limit_and_non_json_response(self):
        self.config["max_retries"] = 1
        self.send.side_effect = [httpx.Response(503, text="raw input"), httpx.Response(503, text="raw reply")]
        with self.assertLogs("AiNiee.backend", level="WARNING") as logs, self.assertRaises(PipelineError) as raised:
            self.request()
        self.assertEqual(raised.exception.details["attempts"], 2)
        self.assertNotIn("raw", str(logs.output) + str(raised.exception))
        self.assertEqual(self.send.call_count, 2)

    def test_credentials_and_audio_not_in_provider_error(self):
        self.send.return_value = httpx.Response(200, json={
            "code": "InvalidInput", "message": "data:audio/wav;base64,SECRET_AUDIO",
            "request_id": "private-test-key"})
        with self.assertRaises(PipelineError) as raised:
            self.request()
        self.assertIn("InvalidInput", str(raised.exception))
        self.assertNotIn("private-test-key", str(raised.exception))
        self.assertNotIn("SECRET_AUDIO", str(raised.exception))
        self.wait.assert_not_called()

    def test_cancel_during_backoff(self):
        self.send.return_value = httpx.Response(503)
        self.wait.side_effect = lambda _: self.context.cancel()
        with self.assertLogs("AiNiee.backend", level="WARNING"), self.assertRaises(PipelineError) as raised:
            self.request()
        self.assertEqual(raised.exception.code, "ASR_CANCELLED")
        self.assertEqual(raised.exception.details["attempts"], 1)
        self.assertEqual(self.send.call_count, 1)


class MediaRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "sample.wav"
        self.path.write_bytes(b"mock audio")
        self.reference = {"path": str(self.path), "verified": True,
                          "sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}
        self.config = TranscriptionConfig(api_key="private-test-key", user_thread_counts=1)

    def test_silent_tail_and_resume(self):
        chunks = [AudioChunk(0, 0, 2200, 0, 2000, self.path), AudioChunk(1, 1800, 4000, 2000, 4000, self.path)]
        prepared = PreparedAudio(4000, 16000, chunks, [{"start_ms": 0, "end_ms": 1400}],
                                 {"chunk_duration_ms": 2000, "chunk_overlap_ms": 200})
        reply = {"segments": [{"text": "hello", "start_ms": 100, "end_ms": 1100}]}
        for kind in ("audio", "video"):
            file = CacheFile(media_type=kind, source_ref=self.reference, media_metadata={"duration_ms": 4000},
                             extra={"video_audio": {"identity": {}}})
            sender = Mock(side_effect=[PipelineError("ASR_HTTP_ERROR", "offline"), reply])
            with patch("Backend.application.long_transcription_service.prepare_audio_chunks",
                       side_effect=lambda *a, **kw: nullcontext(prepared)):
                first = transcribe_long_audio(file, self.path, self.config, ExecutionContext(), sender)
                self.assertEqual(first["status"], "failed")
                self.assertEqual(first["report"]["chunks"][1]["status"], "no_speech")
                resumed = transcribe_long_audio(file, self.path, self.config, ExecutionContext(), sender)
                self.assertEqual(resumed["status"], "success")
                self.assertEqual(resumed["report"]["cached_chunks"], 1)
                self.assertEqual(resumed["result"]["warnings"][0]["code"], "ASR_NO_SPEECH_TAIL")
                self.assertEqual(sender.call_count, 2)
                self.assertTrue(all(call.kwargs["duration_ms"] == 2200 for call in sender.call_args_list))

    def test_no_positive_detection_or_speech_in_overlap_keeps_audio(self):
        for intervals in ([], [{"start_ms": 1700, "end_ms": 1950}]):
            chunks = [AudioChunk(0, 0, 2200, 0, 2000, self.path), AudioChunk(1, 1800, 4000, 2000, 4000, self.path)]
            prepared = PreparedAudio(4000, 16000, chunks, intervals, {"chunk_duration_ms": 2000, "chunk_overlap_ms": 200})
            file = CacheFile(media_type="audio", source_ref=self.reference, media_metadata={"duration_ms": 4000})
            sender = Mock(return_value={"segments": []})
            with patch("Backend.application.long_transcription_service.prepare_audio_chunks",
                       return_value=nullcontext(prepared)):
                transcribe_long_audio(file, self.path, self.config, ExecutionContext(), sender)
            self.assertEqual(sender.call_count, 2)

    def test_stale_subtitles_excluded_from_batches_counts_and_exports(self):
        for kind in ("audio", "video"):
            model = {"files": {}}
            for index, name in enumerate(("good", "old")):
                model["files"][name] = {"file_id": name, "media_type": kind, "items": [{
                    "text_index": index, "source_text": name, "translated_text": name + " translation",
                    "translation_status": 1, "locator": {"kind": kind, "start_ms": 0, "end_ms": 1000}}]}
            old = model["files"]["old"]
            old["extra"] = {"transcription_checkpoint": {"status": "incomplete"}}
            states = workflow_states({"model": model}, kind)
            self.assertEqual(states["translate"]["status"], "部分完成")
            self.assertIn("1 / 1", states["translate"]["detail"])
            config = Mock(source_language="english", target_language="chinese_simplified", language_filter_switch=False,
                          retranslate=True, rpm_limit=10, round_limit=1, lines_limit=20, tokens_limit_switch=False,
                          worker_thread_counts=1, pre_line_counts=0)
            prepared = Mock()
            with patch("Backend.application.translation_service.resolve_translation_config", return_value=config), \
                 patch("Backend.application.translation_service.TextFilter.filter_project") as apply_filter, \
                 patch("Backend.application.translation_service.TranslatorTask") as task:
                def translate_batch():
                    for item in task.return_value.set_items.call_args.args[0]:
                        item.translated_text = "new translation"
                        item.translation_status = 1
                    return {"check_result": True}

                task.return_value.start.side_effect = translate_batch
                result = translate_model(model, context=ExecutionContext(on_model_prepared=prepared))
                self.assertEqual(set(prepared.call_args.args[0].files), {"good", "old"})
                self.assertEqual(list(apply_filter.call_args.args[1].files), ["good"])
                task.return_value.start.assert_called_once()
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["report"]["errors"][0]["file_id"], "old")
                self.assertEqual(result["report"]["succeeded"], 1)
                self.assertEqual(result["report"]["total"], 1)
                self.assertEqual(result["model"].files["good"].items[0].translated_text, "new translation")
                self.assertEqual(result["model"].files["old"].items[0].translated_text, "old translation")
            out = self.root / kind
            exported = write_subtitles(result["model"], {"output_dir": str(out)})
            self.assertEqual(exported["status"], "partial")
            self.assertEqual([entry["file_id"] for entry in exported["files"]], ["good"])
            self.assertFalse((out / "old_subtitles.srt").exists())
            del model["files"]["good"]
            with self.assertRaises(PipelineError):
                translate_model(model)
            for stage in ("translate", "export"):
                self.assertTrue(prerequisite_message({"model": model}, kind, None, [stage]))

    def test_short_rerun_failure_marks_old_rows_pending_until_success(self):
        model = {"files": {"sample": {"file_id": "sample", "media_type": "audio", "source_ref": self.reference,
                 "media_metadata": {"duration_ms": 1000, "format": "wav", "sample_rate": 16000},
                 "items": [{"source_text": "old"}]}}}
        results = [PipelineError("ASR_HTTP_ERROR", "bad audio"), {"segments": [
            {"text": "new", "start_ms": 0, "end_ms": 900}]}]
        with patch("Backend.application.transcription_service.request_transcription", side_effect=results), \
             patch("Backend.application.read_service.ensure_media_language_metadata"):
            failed = transcribe_model(model, TranscriptionConfig(api_key="test", retranscribe=True))
            file = failed["model"].files["sample"]
            self.assertTrue(file.transcription_pending)
            self.assertEqual(file.items[0].source_text, "old")
            completed = transcribe_model(failed["model"], self.config)
            file = completed["model"].files["sample"]
            self.assertFalse(file.transcription_pending)
            self.assertEqual(file.items[0].source_text, "new")

    def test_audio_and_video_resume_only_failed_chunks_and_report_location(self):
        metadata = {"duration_ms": 320000, "format": "wav", "sample_rate": 16000}
        chunks = [AudioChunk(0, 0, 160000, 0, 160000, self.path),
                  AudioChunk(1, 160000, 320000, 160000, 320000, self.path)]
        prepared = PreparedAudio(320000, 16000, chunks, [], {"chunk_duration_ms": 160000, "chunk_overlap_ms": 0})
        artifact = {"identity": {}, "source_ref": self.reference, "media_metadata": metadata}
        self.enterContext(patch("Backend.infrastructure.transcription.video_audio.verified_video_source"))
        self.enterContext(patch("Backend.infrastructure.transcription.video_audio.prepare_video_audio", return_value=artifact))
        self.enterContext(patch("Backend.application.read_service.ensure_media_language_metadata"))
        self.enterContext(patch("Backend.application.long_transcription_service.prepare_audio_chunks",
                                side_effect=lambda *a, **kw: nullcontext(prepared)))
        for kind in ("audio", "video"):
            model = {"files": {"sample": {"file_id": "sample", "media_type": kind, "source_ref": self.reference,
                     "media_metadata": metadata, "extra": {"video_audio": artifact}, "items": [{"source_text": "old"}]}}}
            reply = {"segments": [{"text": "new", "start_ms": 100, "end_ms": 1000}]}
            responses = [reply, PipelineError("ASR_HTTP_ERROR", "InvalidAudio"), reply]
            with patch("Backend.application.transcription_service.request_transcription", side_effect=responses) as send:
                failed = transcribe_model(model, TranscriptionConfig(api_key="test", retranscribe=True, user_thread_counts=1))
                self.assertEqual(failed["status"], "failed")
                message = failed["report"]["errors"][0]["message"]
                self.assertIn("2/2", message)
                self.assertIn("160–320", message)
                self.assertIn("InvalidAudio", message)
                self.assertTrue(failed["model"].files["sample"].transcription_pending)
                resumed = transcribe_model(failed["model"], self.config)
                self.assertEqual(resumed["status"], "success")
                self.assertEqual(send.call_count, 3)
                self.assertEqual(resumed["report"]["files"][0]["chunks"]["cached_chunks"], 1)
                self.assertEqual([i.source_text for i in resumed["model"].files["sample"].items], ["new", "new"])
