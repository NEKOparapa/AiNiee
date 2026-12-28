"""Dispatch the configured speech protocol without changing paid services."""
import logging

from Backend.application.execution_context import ExecutionContext
from Backend.application.pipeline_common import PipelineError
from Backend.infrastructure.transcription import dashscope, deepseek, minimax, openai, volcengine


SUPPORTED_FORMATS = dashscope.SUPPORTED_FORMATS | volcengine.FAST_FORMATS | minimax.SUPPORTED_FORMATS | openai.SUPPORTED_FORMATS


def request_transcription(audio_bytes, *, audio_format, sample_rate, duration_ms, config, context=None,
                          retry_context=None):
    send = {"DashScope": dashscope.request_transcription, "DeepSeek": deepseek.request_transcription,
            "OpenAI": openai.request_transcription, "MiniMax": minimax.request_transcription,
            "VolcengineASRFast": volcengine.request_fast}.get(config["api_format"])
    if send is None:
        raise PipelineError("ASR_CONFIG_ERROR", "未知的转录协议", 400, {"attempts": 0})
    context = context or ExecutionContext()
    gate = retry_context or context
    retries = config.get("max_retries", 0)
    for attempt in range(1, retries + 2):
        if gate.is_cancelled() or context.is_cancelled():
            raise PipelineError("ASR_CANCELLED", "转录已取消", 409, {"attempts": attempt - 1})
        try:
            result = send(audio_bytes, audio_format=audio_format, sample_rate=sample_rate, duration_ms=duration_ms,
                          config=config, context=context, retry_context=gate)
            result["attempts"] = attempt
            return result
        except PipelineError as error:
            details = error.details or {}
            error.details = {**details, "attempts": attempt - 1 + details.get("attempts", 1)}
            # Never repeat a rejected input, a lost response, or a partial paid stream.
            transient = (error.code == "ASR_HTTP_ERROR" and details.get("http_status") in (408, 429, 500, 502, 503, 504)
                         or error.code == "ASR_NETWORK_ERROR" and details.get("before_upload"))
            if not transient or attempt > retries:
                raise
            delay = min(2 ** (attempt - 1), 8)
            logging.getLogger("AiNiee.backend").warning(
                "%s 转录请求失败，%s 秒后重试（%s/%s）：%s", config["api_format"], delay, attempt, retries, error.message)
            gate.cancel_event.wait(delay)
