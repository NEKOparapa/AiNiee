"""Bounded, redacted diagnostics for speech providers."""
import json
import re

import httpx

from Backend.application.pipeline_common import PipelineError
from Backend.core.log_system import redact


def provider_detail(payload, secrets=(), request_id=""):
    """Only retain scalar diagnostics. Never serialize a provider response or headers."""
    if not isinstance(payload, dict):
        payload = {}
    error = payload.get("error")
    values = error if isinstance(error, dict) else payload
    code = values.get("code") or values.get("type")
    message = values.get("message") or values.get("msg") or values.get("detail") or error
    identifier = payload.get("request_id") or values.get("request_id") or request_id
    parts = []
    for label, value in (("错误码", code), ("原因", message), ("请求 ID", identifier)):
        if not isinstance(value, (str, int)) or not value:
            continue
        text = str(value)
        if len(text) > 1024 or re.search(r"data:|base64|[A-Za-z0-9+/=_-]{100,}", text, re.I):
            continue
        for secret in secrets:
            if secret:
                text = text.replace(secret, "***")
        text = re.sub(r"https?://\S+|Bearer\s+\S+", "***", text, flags=re.I)
        text = " ".join(redact(text).split())[:240]
        text = "".join(c for c in text if c.isprintable() and c not in "<>")
        if text:
            parts.append(f"{label}={text}")
    return "，" + "，".join(parts) if parts else ""


def http_error(response, message, config):
    payload = {}
    try:
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > 8192:
                break
            body.extend(chunk)
        else:
            payload = json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError):
        pass
    detail = provider_detail(payload, (config.get("api_key"), config.get("app_id")),
                             response.headers.get("x-request-id", ""))
    return PipelineError("ASR_HTTP_ERROR", message + detail, 502, {"http_status": response.status_code})


def network_error(error, attempts=1):
    # Only failures before upload are safe to retry. A lost response may be billable.
    before_upload = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    message = "转录接口连接失败" if before_upload else "转录连接中断或超时，为避免重复计费未自动重发"
    return PipelineError("ASR_NETWORK_ERROR", message, 502,
                         {"attempts": attempts, "before_upload": before_upload})
