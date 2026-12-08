"""Native Alibaba Cloud Qwen-MT-Image translation adapter (QwenMTImage).

Protocol references:
- https://help.aliyun.com/zh/model-studio/qwen-mt-image-api
- https://help.aliyun.com/zh/model-studio/get-temporary-file-url

Local images are uploaded to DashScope's free temporary OSS bucket first
(pre-billing; failures here are safe to retry), followed by a single paid
image-synthesis call (synchronous for qwen-mt-image-2.0, async task polling
for legacy qwen-mt-image).
"""
import json
import re
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from Backend.application.pipeline_common import PipelineError
from Backend.infrastructure.image_generation.dashscope import MAX_RESPONSE_BYTES, _https_url

MAX_INPUT_BYTES = 100 * 1024 * 1024
SYNTHESIS_PATH = "/api/v1/services/aigc/image2image/image-synthesis"
UPLOADS_PATH = "/api/v1/uploads"
TASKS_PREFIX = "/api/v1/tasks/"

_LANGUAGE_MAP = {
    "auto": "auto",
    "chinese_simplified": "zh",
    "chinese_traditional": "zh-tw",
    "zh-cn": "zh",
    "zh-hans": "zh",
    "zh-hant": "zh-tw",
    "zh_tw": "zh-tw",
    "english": "en",
    "japanese": "ja",
    "korean": "ko",
    "german": "de",
    "spanish": "es",
    "russian": "ru",
    "french": "fr",
    "portuguese": "pt",
    "italian": "it",
    "vietnamese": "vi",
    "indonesian": "id",
    "malay": "ms",
    "thai": "th",
    "arabic": "ar",
    "dutch": "nl",
    "polish": "pl",
    "turkish": "tr",
    "ukrainian": "uk",
    "greek": "el",
    "hungarian": "hu",
    "romanian": "ro",
    "czech": "cs",
    "swedish": "sv",
    "danish": "da",
    "finnish": "fi",
    "norwegian": "no",
    "hindi": "hi",
}

_SUPPORTED_V2_CODES = frozenset({
    "zh", "zh-tw", "en", "ja", "ko", "de", "es", "ru", "fr", "pt", "it",
    "vi", "id", "ms", "th", "ar", "nl", "pl", "tr", "uk", "el", "hu", "ro",
    "cs", "sv", "da", "fi", "no", "hi", "ta", "te", "ne", "fa", "az", "kk",
    "uz", "mn", "ug", "be", "bg", "sr", "hr", "bs", "sl", "sk", "mk", "lv",
    "lt", "ga", "lb", "af", "la", "ce", "inh", "chm",
})
_V1_SOURCE_CODES = frozenset({"zh", "en", "ko", "ja", "ru", "es", "fr", "pt", "it", "de", "vi"})
_V1_TARGET_CODES = frozenset({"zh", "en", "ko", "ja", "ru", "es", "fr", "pt", "it", "vi", "ms", "th", "id", "ar"})


def qwen_mt_image_endpoints(api_url):
    """Validate and resolve synthesis, temporary-upload, and task-query URLs."""
    if not isinstance(api_url, str) or "{" in api_url or "}" in api_url or any(c.isspace() for c in api_url):
        raise PipelineError(
            "IMAGE_GENERATION_CONFIG_ERROR",
            "千问图像翻译地址无效；如使用业务空间域名，请将 {WorkspaceId} 替换为真实空间 ID，或使用 dashscope.aliyuncs.com",
            422,
        )
    try:
        parsed = urlsplit(api_url.strip())
        path = parsed.path.rstrip("/")
        valid = (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
            and path in ("", "/api/v1", SYNTHESIS_PATH)
        )
        _ = parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise PipelineError(
            "IMAGE_GENERATION_CONFIG_ERROR",
            f"千问图像翻译请填写百炼基地址或完整 {SYNTHESIS_PATH} 地址",
            422,
        )
    synthesis_url = urlunsplit((parsed.scheme, parsed.netloc, SYNTHESIS_PATH, "", ""))
    tasks_base_url = urlunsplit((parsed.scheme, parsed.netloc, TASKS_PREFIX, "", ""))
    host = (parsed.hostname or "").lower()
    if host.endswith(".cn-beijing.maas.aliyuncs.com") and parsed.port is None:
        uploads_url = f"https://dashscope.aliyuncs.com{UPLOADS_PATH}"
    elif host.endswith(".ap-southeast-1.maas.aliyuncs.com") and parsed.port is None:
        uploads_url = f"https://dashscope-intl.aliyuncs.com{UPLOADS_PATH}"
    else:
        uploads_url = urlunsplit((parsed.scheme, parsed.netloc, UPLOADS_PATH, "", ""))
    return synthesis_url, uploads_url, tasks_base_url


def normalize_qwen_mt_languages(source_language, target_language, model="qwen-mt-image-2.0"):
    """Normalize AiNiee language identifiers to Qwen-MT-Image language codes."""
    raw_src = (source_language or "").strip()
    raw_tgt = (target_language or "").strip()
    src = _LANGUAGE_MAP.get(raw_src.lower(), raw_src.lower())
    tgt = _LANGUAGE_MAP.get(raw_tgt.lower(), raw_tgt.lower())
    if not src or not tgt or tgt == "auto":
        raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "千问图像翻译必须指定明确的目标语言（不能为 auto）", 422)
    is_v1 = (model or "").strip().lower() == "qwen-mt-image"
    if is_v1:
        if (src != "auto" and src not in _V1_SOURCE_CODES) or tgt not in _V1_TARGET_CODES:
            raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "qwen-mt-image 旧版模型不支持所选语种，请改用 qwen-mt-image-2.0", 422)
        if src != "auto" and src not in ("zh", "en") and tgt not in ("zh", "en"):
            raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "qwen-mt-image 旧版要求源语言或目标语言至少有一项为中文或英文，请改用 qwen-mt-image-2.0", 422)
    else:
        if (src != "auto" and src not in _SUPPORTED_V2_CODES) or tgt not in _SUPPORTED_V2_CODES:
            raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", f"千问图像翻译暂不支持语种组合：{raw_src} -> {raw_tgt}", 422)
    if src != "auto" and src == tgt:
        raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "千问图像翻译的源语言与目标语言不能相同", 422)
    return src, tgt


def _request_id(payload, header=""):
    value = (payload.get("request_id", "") if isinstance(payload, dict) else "") or header
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{0,128}", value) else ""


def _usage(payload):
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return {}
    count = usage.get("image_count")
    return {"image_count": count} if type(count) is int and 0 <= count <= 10 ** 9 else {}


def _normalize_result_url(value):
    """Upgrade http://*.aliyuncs.com result links to HTTPS before strict URL validation."""
    if isinstance(value, str):
        try:
            parsed = urlsplit(value)
            host = (parsed.hostname or "").lower()
            if parsed.scheme == "http" and parsed.port is None and (host == "aliyuncs.com" or host.endswith(".aliyuncs.com")):
                value = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
        except ValueError:
            pass
    return _https_url(value)


def _read_json(response, *, unknown_code="IMAGE_GENERATION_UNKNOWN", prefix="千问图像翻译"):
    data = bytearray()
    for chunk in response.iter_bytes():
        data.extend(chunk)
        if len(data) > MAX_RESPONSE_BYTES:
            raise PipelineError(unknown_code, f"{prefix}响应超过接收上限", 502)
    try:
        return json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise PipelineError(unknown_code, f"{prefix}响应不是有效JSON", 502) from None


def _upload_temporary_image(client, uploads_url, api_key, model, image_bytes):
    """Upload image bytes to DashScope's temporary bucket. No synthesis charge occurs here."""
    try:
        with client.stream(
            "GET",
            uploads_url,
            params={"action": "getPolicy", "model": model},
            headers={"Authorization": f"Bearer {api_key}"},
            follow_redirects=False,
        ) as response:
            if response.is_redirect or response.is_error:
                raise PipelineError(
                    "IMAGE_GENERATION_REJECTED",
                    f"千问图像翻译获取临时上传凭证失败（HTTP {response.status_code}），请检查 API Key、模型名称与地域是否匹配",
                    502,
                )
            document = _read_json(response, unknown_code="IMAGE_GENERATION_REJECTED", prefix="千问临时存储凭证")
    except PipelineError:
        raise
    except httpx.HTTPError as error:
        raise PipelineError(
            "IMAGE_GENERATION_REJECTED",
            f"千问图像翻译获取临时上传凭证网络失败（{type(error).__name__}），尚未发起计费请求，可直接重试",
            502,
        ) from None

    policy = document.get("data") if isinstance(document, dict) else None
    required = ("upload_host", "upload_dir", "oss_access_key_id", "signature", "policy", "x_oss_object_acl")
    if not isinstance(policy, dict) or any(not isinstance(policy.get(k), str) or not policy.get(k).strip() for k in required):
        raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译返回的临时上传凭证结构无效，尚未计费", 502)
    try:
        upload_host = _https_url(policy["upload_host"].strip())
    except PipelineError:
        raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译返回的临时上传地址不安全，已中止上传", 502) from None
    upload_dir = policy["upload_dir"].strip().strip("/")
    if not upload_dir or any(ord(c) > 127 or c.isspace() for c in upload_dir):
        raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译返回的临时存储路径无效，尚未计费", 502)
    forbid_overwrite = policy.get("x_oss_forbid_overwrite", "true")
    forbid_overwrite = "true" if forbid_overwrite is True else "false" if forbid_overwrite is False else str(forbid_overwrite)
    object_key = f"{upload_dir}/image.png"
    # Alibaba Cloud OSS PostObject requires 'file' to be the last form field.
    # Never forward DashScope Authorization headers to the OSS storage host.
    multipart = [
        ("OSSAccessKeyId", (None, policy["oss_access_key_id"])),
        ("Signature", (None, policy["signature"])),
        ("policy", (None, policy["policy"])),
        ("x-oss-object-acl", (None, policy["x_oss_object_acl"])),
        ("x-oss-forbid-overwrite", (None, forbid_overwrite)),
        ("key", (None, object_key)),
        ("success_action_status", (None, "200")),
        ("file", ("image.png", image_bytes, "image/png")),
    ]
    try:
        request = client.build_request("POST", upload_host, files=multipart)
        request.headers.pop("authorization", None)
        oss_response = client.send(request, auth=None, follow_redirects=False)
        try:
            if oss_response.status_code not in (200, 201, 204):
                raise PipelineError(
                    "IMAGE_GENERATION_REJECTED",
                    f"千问图像翻译上传原图至临时存储失败（HTTP {oss_response.status_code}），尚未发起计费请求",
                    502,
                )
        finally:
            oss_response.close()
    except PipelineError:
        raise
    except httpx.HTTPError as error:
        raise PipelineError(
            "IMAGE_GENERATION_REJECTED",
            f"千问图像翻译上传原图网络失败（{type(error).__name__}），尚未发起计费请求，可直接重试",
            502,
        ) from None
    return f"oss://{object_key}"


def parse_generation_response(payload, *, header_request_id=""):
    if not isinstance(payload, dict):
        raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译响应结构无效，请先检查请求记录再决定是否重新生成", 502)
    request_id = _request_id(payload, header_request_id)
    details = {"request_id": request_id, "usage": _usage(payload)}
    code = str(payload.get("code") or "")
    if code:
        if "Throttling" in code:
            raise PipelineError(
                "IMAGE_GENERATION_REJECTED",
                "千问图像翻译触发限流（官方默认 1 RPM），本次未计费，请稍后继续执行或将并发数设为 1",
                502,
                details,
            )
        raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译服务拒绝请求，请检查模型、密钥、额度与语种参数", 502, details)
    output = payload.get("output")
    if not isinstance(output, dict):
        raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译缺少 output 结果，请检查请求记录", 502, details)
    status = output.get("task_status")
    if status in ("FAILED", "CANCELED"):
        raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译任务执行失败，本次未计费，请检查图片与语种配置", 502, details)
    image_url = output.get("image_url")
    if not isinstance(image_url, str) or not image_url.strip():
        raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译未返回结果图片地址，请检查请求记录", 502, details)
    try:
        url = _normalize_result_url(image_url.strip())
    except PipelineError:
        raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译返回的下载地址无效，请检查请求记录", 502, details) from None
    return {"result_url": url, **details}


def _poll_async_task(client, tasks_base_url, task_id, api_key, timeout_seconds, initial_details):
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译返回的任务 ID 无效，请检查请求记录", 502, initial_details)
    deadline = time.monotonic() + max(5.0, float(timeout_seconds))
    task_url = tasks_base_url.rstrip("/") + "/" + task_id
    last_details = dict(initial_details)
    while time.monotonic() < deadline:
        time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))
        try:
            with client.stream("GET", task_url, headers={"Authorization": f"Bearer {api_key}"}, follow_redirects=False) as response:
                header_id = response.headers.get("x-request-id", "")
                if response.is_redirect or response.status_code >= 500 or response.status_code in (408, 429):
                    continue
                document = _read_json(response, prefix="千问图像翻译任务查询")
                last_details = {"request_id": _request_id(document, header_id) or last_details.get("request_id", ""), "usage": _usage(document)}
                if response.is_error:
                    raise PipelineError("IMAGE_GENERATION_UNKNOWN", f"千问图像翻译任务查询失败（HTTP {response.status_code}），请检查请求记录", 502, last_details)
                output = document.get("output") if isinstance(document, dict) else None
                status = output.get("task_status") if isinstance(output, dict) else None
                if status in ("PENDING", "RUNNING"):
                    continue
                if status == "SUCCEEDED":
                    return parse_generation_response(document, header_request_id=header_id)
                if status in ("FAILED", "CANCELED"):
                    raise PipelineError("IMAGE_GENERATION_REJECTED", "千问图像翻译异步任务失败，本次未计费", 502, last_details)
                raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译异步任务状态未知，请检查请求记录", 502, last_details)
        except PipelineError:
            raise
        except httpx.HTTPError as error:
            raise PipelineError("IMAGE_GENERATION_UNKNOWN", f"千问图像翻译任务查询中断（{type(error).__name__}），请检查请求记录", 502, last_details) from None
    raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译等待任务完成超时，请先检查请求记录，勿盲目重发", 502, last_details)


def request_generation(image_bytes, *, prompt, size, config, client=None):
    if not image_bytes or len(image_bytes) > MAX_INPUT_BYTES:
        raise PipelineError("IMAGE_GENERATION_INPUT_TOO_LARGE", "提交图片超过千问图像翻译100MiB限制", 422)
    if size not in (None, "auto"):
        raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "千问图像翻译固定保持原图尺寸，生图尺寸需设为 auto", 422)
    synthesis_url, uploads_url, tasks_base_url = qwen_mt_image_endpoints(config["api_url"])
    model = config["model"].strip()
    source_lang, target_lang = normalize_qwen_mt_languages(
        config.get("source_language", "auto"),
        config.get("target_language", "chinese_simplified"),
        model,
    )
    api_key = config["api_key"]
    if not isinstance(api_key, str) or not api_key.strip() or any(not 33 <= ord(c) <= 126 for c in api_key):
        raise PipelineError("IMAGE_GENERATION_CONFIG_ERROR", "千问图像翻译 API Key 必须为不含空白的 ASCII 文本", 422)

    ext = {"config": {"imageSegment": False}}
    if isinstance(prompt, str) and prompt.strip() and prompt.strip().isascii():
        ext["domainHint"] = prompt.strip()[:2000]

    owned = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(config["request_timeout"], connect=30), follow_redirects=False)
    try:
        oss_url = _upload_temporary_image(client, uploads_url, api_key, model, image_bytes)
        payload = {
            "model": model,
            "input": {
                "image_url": oss_url,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "ext": ext,
            },
        }
        use_async = model.lower() == "qwen-mt-image"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-DashScope-OssResourceResolve": "enable",
        }
        if use_async:
            headers["X-DashScope-Async"] = "enable"

        with client.stream("POST", synthesis_url, json=payload, headers=headers, follow_redirects=False) as response:
            header_id = response.headers.get("x-request-id", "")
            document = _read_json(response)
            details = {"request_id": _request_id(document, header_id), "usage": _usage(document)}
            if response.is_redirect or response.status_code >= 500 or response.status_code == 408:
                raise PipelineError("IMAGE_GENERATION_UNKNOWN", "千问图像翻译服务未确认生成结果，请检查请求记录，勿自动重发", 502, details)
            if response.status_code == 429:
                raise PipelineError(
                    "IMAGE_GENERATION_REJECTED",
                    "千问图像翻译触发限流（HTTP 429，官方默认 1 RPM），本次未计费，请稍后重试或将并发数设为 1",
                    502,
                    details,
                )
            if response.is_error:
                raise PipelineError(
                    "IMAGE_GENERATION_REJECTED",
                    f"千问图像翻译拒绝请求（HTTP {response.status_code}），请检查业务空间域名、密钥、模型权限和额度",
                    502,
                    details,
                )
            output = document.get("output") if isinstance(document, dict) else None
            if isinstance(output, dict) and output.get("task_id") and not output.get("image_url"):
                result = _poll_async_task(client, tasks_base_url, output["task_id"], api_key, config["request_timeout"], details)
            else:
                result = parse_generation_response(document, header_request_id=header_id)
            if api_key in json.dumps(result, ensure_ascii=False):
                raise PipelineError("IMAGE_GENERATION_UNKNOWN", "服务返回了不安全的结果地址", 502)
            return result
    except PipelineError as error:
        if api_key and api_key in json.dumps(error.details, ensure_ascii=False):
            error.details = None
        raise
    except httpx.HTTPError as error:
        raise PipelineError(
            "IMAGE_GENERATION_UNKNOWN",
            f"千问图像翻译请求结果未知（{type(error).__name__}），请先检查请求记录；显式重新生成可能再次计费",
            502,
        ) from None
    finally:
        if owned:
            client.close()
