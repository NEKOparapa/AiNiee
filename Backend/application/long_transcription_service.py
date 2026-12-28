"""Bounded long-audio requests with portable, credential-free checkpoints."""
import copy
import math
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from difflib import SequenceMatcher
from pathlib import Path

from Backend.application.execution_context import ExecutionContext
from Backend.application.pipeline_common import PipelineError
from Backend.application.subtitle_segmentation import needs_refinement, trim_overlaps
from Backend.infrastructure.files.pipeline_support import file_sha256
from Backend.infrastructure.transcription.audio_chunks import prepare_audio_chunks, subtitle_slices
from Backend.infrastructure.transcription.chunk_merge import merge_chunk_results
from Backend.infrastructure.transcription.deepseek import MAX_DURATION_MS as DEEPSEEK_MAX_DURATION_MS


CHECKPOINT_KEY = "transcription_checkpoint"
USAGE_KEYS = ("duration", "input_tokens", "output_tokens", "total_tokens")


def empty_usage():
    return {"requests": 0, **dict.fromkeys(USAGE_KEYS, 0)}


def _usage(value):
    value = value if isinstance(value, dict) else {}
    return {key: number for key in USAGE_KEYS
            if isinstance((number := value.get(key)), (int, float))
            and not isinstance(number, bool) and math.isfinite(number) and number >= 0}


def _attempts(value, default=1):
    return value if type(value) is int and value >= 0 else default


def _safe_result(result, duration_ms):
    """Persist only the provider's text/timing, never its request or raw payload."""
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
        raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片转录结果格式无效", 502)
    segments = []
    warnings = [{"code": warning["code"], "message": warning["message"]}
                for warning in result.get("warnings", [])
                if isinstance(warning, dict) and isinstance(warning.get("code"), str)
                and isinstance(warning.get("message"), str)]
    for segment in result["segments"]:
        if not isinstance(segment, dict):
            raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片转录结果格式无效", 502)
        start, end, text = segment.get("start_ms"), segment.get("end_ms"), segment.get("text")
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= duration_ms or not isinstance(text, str):
            raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片转录时间戳或文本无效", 502)
        speaker = segment.get("speaker_id")
        cleaned = {"text": text, "start_ms": start, "end_ms": end,
                   "speaker_id": str(speaker) if isinstance(speaker, (str, int)) else None}
        if "words" in segment:
            words = segment["words"]
            if not isinstance(words, list):
                raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片词级时间戳无效", 502)
            valid_words = []
            for word in words:
                if not isinstance(word, dict):
                    raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片词级时间戳无效", 502)
                begin, finish = word.get("start_ms"), word.get("end_ms")
                if (type(begin) is not int or type(finish) is not int or not start <= begin < finish <= end
                        or valid_words and begin < valid_words[-1]["start_ms"]):
                    if not text.strip():
                        raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片词级时间戳无效", 502)
                    warnings.append({"code": "ASR_SENTENCE_TIMESTAMPS", "message": "词时间戳异常，已使用句级时间戳"})
                    break
                if not isinstance(word.get("text"), str):
                    raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片词文本无效", 502)
                valid_words.append({"text": word["text"], "start_ms": begin, "end_ms": finish})
            else:
                cleaned["words"] = valid_words
        segments.append(cleaned)
    text = result.get("text", "".join(segment["text"] for segment in segments))
    if not isinstance(text, str):
        raise PipelineError("ASR_INVALID_CHUNK_RESULT", "分片转录文本无效", 502)
    language = result.get("language")
    return {"text": text, "segments": segments,
            "language": language if isinstance(language, str) else None,
            "usage": _usage(result.get("usage")), "attempts": _attempts(result.get("attempts")),
            "warnings": warnings}


def refine_subtitles(result, path, resolved, context, requester, executor, usage, *, prepared=None):
    """Optionally retry only coarse spans. Never discard a usable first pass on failure."""
    if not resolved.refine_long_subtitles:
        return
    segments = trim_overlaps(result["segments"])
    candidates = {i for i, row in enumerate(segments) if needs_refinement(row)}
    if not candidates:
        return
    warnings = result.setdefault("warnings", [])
    config = resolved.to_request_config()

    def request(audio, duration):
        if context.is_cancelled():
            raise PipelineError("ASR_CANCELLED", "转录已取消", 409, {"attempts": 0})
        return requester(audio, audio_format="wav", sample_rate=source.sample_rate,
                         duration_ms=duration, config=config,
                         context=ExecutionContext(source=context.source), retry_context=context)

    def refine(segment, target):
        refined = []
        for left, right, audio in subtitle_slices(source, segment["start_ms"], segment["end_ms"], target, context):
            try:
                reply = (executor.submit(request, audio, right - left).result() if executor is not None
                         else request(audio, right - left))
            except PipelineError as error:
                usage["requests"] += _attempts((error.details or {}).get("attempts"))
                raise
            usage["requests"] += _attempts(reply.get("attempts"))
            for key, value in _usage(reply.get("usage")).items():
                usage[key] += value
            if context.is_cancelled():
                raise PipelineError("ASR_CANCELLED", "转录已取消", 409)
            rows = _safe_result(reply, right - left)["segments"]
            if not rows or not all(row["text"].strip() for row in rows):
                return [segment]
            for row in rows:
                for timed in [row, *row.get("words", [])]:
                    timed["start_ms"] += left
                    timed["end_ms"] += left
                if segment.get("speaker_id") is not None:
                    row["speaker_id"] = segment["speaker_id"]
            # At most one further pass for a slice still missing timestamps.
            if target == 50_000 and len(rows) == 1 and needs_refinement(rows[0]):
                rows = refine({**rows[0], "start_ms": left, "end_ms": right}, 18_000)
            refined.extend(rows)
        original = "".join(segment["text"].split())
        replacement = "".join("".join(row["text"].split()) for row in refined)
        if (len(refined) < 2 or not .6 <= len(replacement) / len(original) <= 1.8
                or SequenceMatcher(None, original, replacement, autojunk=False).ratio() < .5):
            return [segment]
        return refined

    output = []
    replaced = 0
    processed = 0
    try:
        preparation = (nullcontext(prepared) if prepared is not None else
                       prepare_audio_chunks(path, chunk_overlap_ms=0, vad_threshold=resolved.vad_threshold,
                                            context=context))
        with preparation as source:
            result["speech_intervals"] = source.speech_intervals
            for i, segment in enumerate(segments):
                rows = [segment]
                if i in candidates:
                    # Text-only providers will never improve the timestamps
                    # on a second pass over a 50-second slice.
                    long_span = segment["end_ms"] - segment["start_ms"] > 52_000
                    text_only = any(w.get("code") == "ASR_NO_SENTENCE_TIMESTAMPS" for w in warnings)
                    target = 50_000 if long_span and not text_only else 18_000
                    rows = refine(segment, target)
                replaced += int(len(rows) > 1)
                output.extend(rows)
                processed += 1
    except Exception as error:
        if context.is_cancelled() or isinstance(error, PipelineError) and error.code == "ASR_CANCELLED":
            raise PipelineError("ASR_CANCELLED", "转录已取消", 409) from None
        # Avoid further paid attempts after a provider or decoding failure.
        output.extend(segments[processed:])
    result["segments"] = output
    result["text"] = "\n".join(row["text"] for row in output)
    if replaced < len(candidates):
        warnings.append({"code": "ASR_REFINEMENT_FALLBACK",
                         "message": "部分超长字幕重新识别失败或内容差异过大，已保留原文并在本地拆分"})


def _checkpoint(cache_file, prepared, resolved):
    plan = [{key: getattr(chunk, key) for key in
             ("index", "start_ms", "end_ms", "core_start_ms", "core_end_ms")} for chunk in prepared.chunks]
    identity = {
        "source_sha256": cache_file.source_ref["sha256"].lower(),
        "endpoint": resolved.api_url, "model": resolved.model, "api_format": resolved.api_format,
        "language_hints": list(resolved.language_hints),
        "speaker_diarization_enabled": resolved.speaker_diarization_enabled,
        "keep_dialect": resolved.keep_dialect,
        "chunk_duration_ms": prepared.report["chunk_duration_ms"],
        "chunk_overlap_ms": prepared.report["chunk_overlap_ms"],
        "vad_threshold": resolved.vad_threshold,
        "duration_ms": prepared.duration_ms, "sample_rate": prepared.sample_rate,
    }
    if resolved.api_format == "VolcengineASRFast":
        identity["resource_id"] = resolved.resource_id
    if cache_file.media_type == "video":
        identity["video_audio"] = cache_file.extra["video_audio"]["identity"]
    previous = cache_file.extra.get(CHECKPOINT_KEY)
    completed = {}
    reusable = (not resolved.retranscribe and isinstance(previous, dict)
                and previous.get("schema_version") == 1 and previous.get("identity") == identity
                and previous.get("plan") == plan and isinstance(previous.get("completed"), dict))
    if reusable:
        for chunk in prepared.chunks:
            value = previous["completed"].get(str(chunk.index))
            if value is not None:
                try:
                    completed[str(chunk.index)] = _safe_result(value, chunk.end_ms - chunk.start_ms)
                except PipelineError:
                    # A malformed/imported checkpoint must not skip a paid chunk.
                    continue
    checkpoint = {"schema_version": 1, "status": "incomplete", "identity": identity,
                  "plan": plan, "completed": completed}
    cache_file.extra[CHECKPOINT_KEY] = checkpoint
    return checkpoint


def transcribe_long_audio(cache_file, path, resolved, context, requester, *, audio_reference=None, audio_metadata=None, executor=None):
    """Keep completed chunks on the operation's model, even after cancellation."""
    audio_reference = cache_file.source_ref if audio_reference is None else audio_reference
    audio_metadata = cache_file.media_metadata if audio_metadata is None else audio_metadata
    report = {"total": 0, "cached_chunks": 0, "succeeded": 0, "failed": 0, "cancelled_chunks": 0,
              "chunks": [], "errors": [], "warnings": [], "operation_errors": [], "usage": empty_usage()}
    chunk_duration_ms = round(resolved.chunk_duration_seconds * 1000)
    chunk_overlap_ms = round(resolved.chunk_overlap_seconds * 1000)
    if resolved.api_format == "DeepSeek":
        # There are no word timestamps to reconcile overlapping transcripts.
        chunk_duration_ms = min(chunk_duration_ms, DEEPSEEK_MAX_DURATION_MS)
        chunk_overlap_ms = 0
    with prepare_audio_chunks(
        path, chunk_duration_ms=chunk_duration_ms, chunk_overlap_ms=chunk_overlap_ms,
        vad_threshold=resolved.vad_threshold, context=context,
    ) as prepared:
        if prepared.duration_ms != audio_metadata["duration_ms"]:
            # Container duration estimates may drift, especially with VBR audio.
            # The decoded sample count is authoritative once the source matches.
            report["warnings"].append({"code": "ASR_DURATION_CORRECTED", "message": "已按完整解码后的样本数量校正音频时长"})
        if file_sha256(path).lower() != audio_reference["sha256"].lower():
            cache_file.extra.pop(CHECKPOINT_KEY, None)
            raise PipelineError("ASR_SOURCE_CHANGED", "准备分片期间音频原文件发生变化，请重新读取", 409)
        if not prepared.chunks:
            raise PipelineError("ASR_INVALID_AUDIO", "音频切片结果为空", 400)
        checkpoint = _checkpoint(cache_file, prepared, resolved)
        completed = checkpoint["completed"]
        report["total"] = len(prepared.chunks)
        # This is the chunker's documented JSON report, never its temporary paths.
        preparation_keys = {
            "duration_ms", "decoded_duration_ms", "sample_rate", "channels", "format", "total_samples",
            "chunk_count", "chunk_duration_ms", "chunk_overlap_ms", "uploaded_duration_ms",
            "vad_detected_speech", "vad_model", "vad_model_sha256", "vad_threshold", "vad_frame_samples",
            "speech_interval_count", "speech_duration_ms", "hard_cuts", "forced_cuts", "silence_cuts",
            "coverage_start_ms", "coverage_end_ms", "cuts", "warnings",
        }
        report["preparation"] = {key: copy.deepcopy(value) for key, value in prepared.report.items() if key in preparation_keys}
        report["cached_chunks"] = len(completed)
        report["succeeded"] = len(completed)
        report["chunks"].extend({"index": chunk.index, "start_ms": chunk.start_ms, "end_ms": chunk.end_ms,
                                 "status": "cached", "attempts": 0}
                                for chunk in prepared.chunks if str(chunk.index) in completed)
        # A detector that missed the entire recording is not evidence of silence.
        # Only omit a trailing slice after positive speech detection elsewhere,
        # checking its full upload interval (including the overlap).
        tail = prepared.chunks[-1]
        if (str(tail.index) not in completed and prepared.speech_intervals
                and all(span["end_ms"] <= tail.start_ms for span in prepared.speech_intervals)):
            warning = {"code": "ASR_NO_SPEECH_TAIL",
                       "message": f"末尾分片从 {tail.start_ms / 1000:g} 秒起未检测到语音，已跳过转录，请复核片尾"}
            completed[str(tail.index)] = _safe_result(
                {"segments": [], "warnings": [warning], "attempts": 0}, tail.end_ms - tail.start_ms)
            report["succeeded"] += 1
            report["chunks"].append({"index": tail.index, "start_ms": tail.start_ms, "end_ms": tail.end_ms,
                                     "status": "no_speech", "attempts": 0, **warning})
        missing = iter(chunk for chunk in prepared.chunks if str(chunk.index) not in completed)
        request_config = resolved.to_request_config()

        def request(chunk):
            if context.is_cancelled():
                raise PipelineError("ASR_CANCELLED", "转录已取消", 409, {"attempts": 0})
            # Only bounded, decoded slices are read into memory; never the long
            # original asset. The context manager retains slices until workers join.
            try:
                audio = Path(chunk.path).read_bytes()
            except OSError:
                raise PipelineError("ASR_CHUNK_READ_FAILED", "无法读取准备好的音频分片，请重试", 500, {"attempts": 0}) from None
            if context.is_cancelled():
                raise PipelineError("ASR_CANCELLED", "转录已取消", 409, {"attempts": 0})
            # Once sent, finish receiving this paid request even if the parent
            # cancels. The parent still gates every first POST and retry.
            request_context = ExecutionContext(source=context.source)
            return requester(audio, audio_format="wav", sample_rate=prepared.sample_rate,
                             duration_ms=chunk.end_ms - chunk.start_ms,
                             config=request_config, context=request_context, retry_context=context)

        pending = {}
        shared_executor = executor
        pool = (nullcontext(executor) if executor is not None else
                ThreadPoolExecutor(max_workers=resolved.user_thread_counts, thread_name_prefix="asr-request"))
        with pool as executor:
            def submit_available():
                while len(pending) < resolved.user_thread_counts and not context.is_cancelled():
                    chunk = next(missing, None)
                    if chunk is None:
                        break
                    pending[executor.submit(request, chunk)] = chunk

            submit_available()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda item: pending[item].index):
                    chunk = pending.pop(future)
                    entry = {"index": chunk.index, "start_ms": chunk.start_ms, "end_ms": chunk.end_ms}
                    attempts = 0
                    try:
                        raw = future.result()
                        attempts = _attempts(raw.get("attempts")) if isinstance(raw, dict) else 1
                        report["usage"]["requests"] += attempts
                        for key, value in _usage(raw.get("usage") if isinstance(raw, dict) else {}).items():
                            report["usage"][key] += value
                        result = _safe_result(raw, chunk.end_ms - chunk.start_ms)
                        completed[str(chunk.index)] = result
                        report["succeeded"] += 1
                        entry.update(status="success", attempts=attempts, usage=result["usage"])
                    except PipelineError as error:
                        if attempts == 0:
                            attempts = _attempts((error.details or {}).get("attempts"), 0 if error.code == "ASR_CANCELLED" else 1)
                            report["usage"]["requests"] += attempts
                        entry.update(status="cancelled" if error.code == "ASR_CANCELLED" else "failed",
                                     code=error.code, message=error.message, attempts=attempts)
                        if error.code == "ASR_CANCELLED":
                            context.cancel()
                            report["cancelled_chunks"] += 1
                        else:
                            report["failed"] += 1
                            report["errors"].append({**entry})
                    except Exception:
                        if attempts == 0:
                            report["usage"]["requests"] += 1
                        entry.update(status="failed", code="ASR_INTERNAL_ERROR", message="分片转录处理失败，请重试", attempts=attempts or 1)
                        report["failed"] += 1
                        report["errors"].append({**entry})
                    report["chunks"].append(entry)
                    if context.on_progress and not report["operation_errors"]:
                        try:
                            context.on_progress({"operation": "transcription", "stage": "transcription", "phase": "chunks",
                                                 "file_id": cache_file.file_id, "path": cache_file.storage_path,
                                                 "chunk_index": chunk.index, "chunk_status": entry["status"],
                                                 "completed_chunks": len(completed), "total_chunks": len(prepared.chunks),
                                                 "cached_chunks": report["cached_chunks"], "failed_chunks": report["failed"],
                                                 "usage": copy.deepcopy(report["usage"])})
                        except Exception:
                            report["operation_errors"].append({"code": "ASR_CALLBACK_FAILED", "message": "转录进度回调失败"})
                            context.cancel()
                submit_available()

        report["pending_chunks"] = len(prepared.chunks) - len(completed) - report["failed"] - report["cancelled_chunks"]
        report["chunks"].sort(key=lambda entry: entry["index"])
        if report["operation_errors"]:
            return {"status": "failed", "report": report}
        if context.is_cancelled():
            return {"status": "cancelled", "report": report}
        if len(completed) != len(prepared.chunks):
            return {"status": "failed", "report": report}
        try:
            result = merge_chunk_results(prepared.chunks, {int(key): value for key, value in completed.items()},
                                         duration_ms=prepared.duration_ms)
        except PipelineError as error:
            report["errors"].append({"code": error.code, "message": error.message})
            return {"status": "failed", "report": report}
        except Exception:
            report["errors"].append({"code": "ASR_INVALID_CHUNK_RESULT", "message": "转录分片合并失败，请检查返回结果"})
            return {"status": "failed", "report": report}
        result["warnings"] = report["warnings"] + prepared.report.get("warnings", []) + result.get("warnings", [])
        try:
            refine_subtitles(result, path, resolved, context, requester, shared_executor, report["usage"], prepared=prepared)
        except PipelineError as error:
            if error.code == "ASR_CANCELLED":
                return {"status": "cancelled", "report": report}
            raise
        languages = {value.get("language") for value in completed.values() if value.get("language")}
        result["language"] = next(iter(languages)) if len(languages) == 1 else None
        result["attempts"] = report["usage"]["requests"]
        result["duration_ms"] = prepared.duration_ms
        result["speech_intervals"] = prepared.speech_intervals
        result["usage"] = {key: report["usage"][key] for key in USAGE_KEYS}
        report["merge"] = result.get("report", {})
        return {"status": "success", "result": result, "report": report}
