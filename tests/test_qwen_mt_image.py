import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

from Backend.application.image_generation_service import generate_image_model
from Backend.application.image_read_service import read_image
from Backend.application.pipeline_common import PipelineError
from Backend.domain.config.image_generation_config import ImageGenerationConfig, resolve_image_generation_config
from Backend.infrastructure.image_generation import client as generation_client
from Backend.infrastructure.image_generation.qwen_mt_image import (
    SYNTHESIS_PATH,
    normalize_qwen_mt_languages,
    qwen_mt_image_endpoints,
    request_generation,
)
from Frontend.core.image_generation_config import validate_image_generation_platform as fe_validate_platform
from Frontend.core.media_provider_config import get_media_provider_presets, validate_media_provider


def _sample_image_bytes(fmt="PNG", size=(64, 48), color=(120, 180, 220)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


class QwenMTImageProtocolTests(unittest.TestCase):
    def test_endpoints_resolution_and_validation(self):
        syn, up, tasks = qwen_mt_image_endpoints(f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}")
        self.assertEqual(syn, f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}")
        self.assertEqual(up, "https://dashscope.aliyuncs.com/api/v1/uploads")
        self.assertEqual(tasks, "https://dashscope.aliyuncs.com/api/v1/tasks/")

        syn_bj, up_bj, tasks_bj = qwen_mt_image_endpoints("https://llm-ws123.cn-beijing.maas.aliyuncs.com")
        self.assertEqual(syn_bj, f"https://llm-ws123.cn-beijing.maas.aliyuncs.com{SYNTHESIS_PATH}")
        self.assertEqual(up_bj, "https://dashscope.aliyuncs.com/api/v1/uploads")
        self.assertEqual(tasks_bj, "https://llm-ws123.cn-beijing.maas.aliyuncs.com/api/v1/tasks/")

        syn_sg, up_sg, _ = qwen_mt_image_endpoints(
            f"https://llm-ws123.ap-southeast-1.maas.aliyuncs.com{SYNTHESIS_PATH}"
        )
        self.assertEqual(syn_sg, f"https://llm-ws123.ap-southeast-1.maas.aliyuncs.com{SYNTHESIS_PATH}")
        self.assertEqual(up_sg, "https://dashscope-intl.aliyuncs.com/api/v1/uploads")

        for bad_url in (
            f"https://{{WorkspaceId}}.cn-beijing.maas.aliyuncs.com{SYNTHESIS_PATH}",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            f"https://user:pass@dashscope.aliyuncs.com{SYNTHESIS_PATH}",
            f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}?foo=1",
        ):
            with self.assertRaises(PipelineError, msg=bad_url):
                qwen_mt_image_endpoints(bad_url)

    def test_language_mapping_and_model_constraints(self):
        self.assertEqual(normalize_qwen_mt_languages("japanese", "chinese_simplified"), ("ja", "zh"))
        self.assertEqual(normalize_qwen_mt_languages("auto", "chinese_traditional"), ("auto", "zh-tw"))
        self.assertEqual(normalize_qwen_mt_languages("japanese", "korean", "qwen-mt-image-2.0"), ("ja", "ko"))

        with self.assertRaises(PipelineError):
            normalize_qwen_mt_languages("japanese", "korean", "qwen-mt-image")
        with self.assertRaises(PipelineError):
            normalize_qwen_mt_languages("japanese", "auto")
        with self.assertRaises(PipelineError):
            normalize_qwen_mt_languages("japanese", "ja")

    def test_sync_upload_and_synthesis_flow(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path == "/api/v1/uploads":
                self.assertEqual(request.headers.get("authorization"), "Bearer sk-test123")
                self.assertEqual(request.url.params.get("action"), "getPolicy")
                self.assertEqual(request.url.params.get("model"), "qwen-mt-image-2.0")
                return httpx.Response(200, json={
                    "data": {
                        "upload_host": "https://dashscope-file.oss-cn-beijing.aliyuncs.com",
                        "upload_dir": "dashscope-instant/abc/2026-12-08/uuid1",
                        "oss_access_key_id": "LTAI_TEST",
                        "signature": "sig123=",
                        "policy": "eyJ0ZXN0IjoxfQ==",
                        "x_oss_object_acl": "private",
                        "x_oss_forbid_overwrite": "true",
                    }
                })
            if request.url.host == "dashscope-file.oss-cn-beijing.aliyuncs.com":
                self.assertNotIn("authorization", request.headers)
                raw_body = request.read()
                key_pos = raw_body.find(b'name="key"')
                file_pos = raw_body.find(b'name="file"; filename="image.png"')
                self.assertGreater(key_pos, -1)
                self.assertGreater(file_pos, key_pos, "OSS PostObject requires file to be the last field")
                return httpx.Response(200, text="")
            if request.url.path == SYNTHESIS_PATH:
                self.assertEqual(request.headers.get("authorization"), "Bearer sk-test123")
                self.assertEqual(request.headers.get("x-dashscope-ossresourceresolve"), "enable")
                self.assertNotIn("x-dashscope-async", request.headers)
                body = json.loads(request.read())
                self.assertEqual(body["model"], "qwen-mt-image-2.0")
                self.assertEqual(
                    body["input"],
                    {
                        "image_url": "oss://dashscope-instant/abc/2026-12-08/uuid1/image.png",
                        "source_lang": "ja",
                        "target_lang": "zh",
                        "ext": {
                            "config": {"imageSegment": False},
                            "domainHint": "Manga dialogue with casual tone.",
                        },
                    },
                )
                return httpx.Response(200, json={
                    "output": {
                        "image_url": "http://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/result.jpg?Expires=999"
                    },
                    "usage": {"image_count": 1},
                    "request_id": "req-qwen-mt-200",
                })
            raise AssertionError(f"Unexpected request: {request.url}")

        config = {
            "api_url": f"https://llm-ws99.cn-beijing.maas.aliyuncs.com{SYNTHESIS_PATH}",
            "api_key": "sk-test123",
            "api_format": "QwenMTImage",
            "model": "qwen-mt-image-2.0",
            "request_timeout": 30,
            "source_language": "japanese",
            "target_language": "chinese_simplified",
        }
        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            result = request_generation(
                _sample_image_bytes(),
                prompt="Manga dialogue with casual tone.",
                size="auto",
                config=config,
                client=http_client,
            )
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            result["result_url"],
            "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/result.jpg?Expires=999",
        )
        self.assertEqual(result["request_id"], "req-qwen-mt-200")
        self.assertEqual(result["usage"], {"image_count": 1})

    def test_legacy_v1_async_polling_flow(self):
        polls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal polls
            if request.url.path == "/api/v1/uploads":
                return httpx.Response(200, json={
                    "data": {
                        "upload_host": "https://dashscope-file.oss-cn-beijing.aliyuncs.com",
                        "upload_dir": "dashscope-instant/v1",
                        "oss_access_key_id": "LTAI",
                        "signature": "sig=",
                        "policy": "pol==",
                        "x_oss_object_acl": "private",
                    }
                })
            if request.url.host == "dashscope-file.oss-cn-beijing.aliyuncs.com":
                return httpx.Response(200)
            if request.url.path == SYNTHESIS_PATH:
                self.assertEqual(request.headers.get("x-dashscope-async"), "enable")
                return httpx.Response(200, json={
                    "output": {"task_status": "PENDING", "task_id": "task_v1_001"},
                    "request_id": "req-submit",
                })
            if request.url.path == "/api/v1/tasks/task_v1_001":
                polls += 1
                if polls == 1:
                    return httpx.Response(200, json={"output": {"task_id": "task_v1_001", "task_status": "RUNNING"}})
                return httpx.Response(200, json={
                    "output": {
                        "task_id": "task_v1_001",
                        "task_status": "SUCCEEDED",
                        "image_url": "http://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/v1.jpg?Expires=1",
                    },
                    "usage": {"image_count": 1},
                    "request_id": "req-done",
                })
            raise AssertionError(f"Unexpected URL: {request.url}")

        config = {
            "api_url": f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}",
            "api_key": "sk-v1key",
            "api_format": "QwenMTImage",
            "model": "qwen-mt-image",
            "request_timeout": 30,
            "source_language": "japanese",
            "target_language": "chinese_simplified",
        }
        with mock.patch("Backend.infrastructure.image_generation.qwen_mt_image.time.sleep"):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
                result = request_generation(_sample_image_bytes(), prompt="", size="auto", config=config, client=http_client)
        self.assertEqual(polls, 2)
        self.assertTrue(result["result_url"].startswith("https://"))
        self.assertEqual(result["request_id"], "req-done")


class QwenMTImagePipelineAndFrontendTests(unittest.TestCase):
    def test_pipeline_fee_recovery_and_caching(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_img = root / "第01页.png"
            src_img.write_bytes(_sample_image_bytes("PNG", (80, 60)))
            cache_dir = root / "cache"

            read_result = read_image(str(src_img))
            model = read_result["model"]
            cfg = ImageGenerationConfig(
                provider_id="bailian_mt_image",
                api_url=f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}",
                api_key="sk-pipeline",
                api_format="QwenMTImage",
                model="qwen-mt-image-2.0",
                user_thread_counts=1,
                source_language="japanese",
                target_language="chinese_simplified",
                prompt="中文补充要求应被忽略且不影响指纹",
                seed=42,
            )
            resolved = resolve_image_generation_config(cfg)

            # 1) Pre-paid upload failure MUST record "failed" (retryable), never "unknown".
            def fail_upload_transport(request: httpx.Request) -> httpx.Response:
                return httpx.Response(503, text="upload policy unavailable")

            orig_request = generation_client.request_generation
            with mock.patch("Backend.application.image_generation_service.project_cache_root", return_value=cache_dir):
                with httpx.Client(transport=httpx.MockTransport(fail_upload_transport)) as fail_client:
                    with mock.patch(
                        "Backend.application.image_generation_service.request_generation",
                        side_effect=lambda *a, **kw: orig_request(*a, **kw, client=fail_client),
                    ):
                        failed_run = generate_image_model(read_result["model"], resolved)
                self.assertEqual(failed_run["status"], "failed")
                file_entry = next(iter(failed_run["model"].files.values()))
                self.assertEqual(file_entry.extra["image_generation"]["status"], "failed")

                # 2) Immediate retry succeeds without regenerate=True, converts JPG output to PNG, and caches by effective options.
                jpg_result = _sample_image_bytes("JPEG", (80, 60), (200, 100, 50))

                def ok_transport(request: httpx.Request) -> httpx.Response:
                    if request.url.path == "/api/v1/uploads":
                        return httpx.Response(200, json={
                            "data": {
                                "upload_host": "https://dashscope-file.oss-cn-beijing.aliyuncs.com",
                                "upload_dir": "dashscope-instant/ok",
                                "oss_access_key_id": "LTAI",
                                "signature": "sig=",
                                "policy": "pol==",
                                "x_oss_object_acl": "private",
                            }
                        })
                    if request.url.host == "dashscope-file.oss-cn-beijing.aliyuncs.com":
                        return httpx.Response(200)
                    if request.url.path == SYNTHESIS_PATH:
                        return httpx.Response(200, json={
                            "output": {"image_url": "http://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/done.jpg"},
                            "usage": {"image_count": 1},
                            "request_id": "req-ok-1",
                        })
                    if request.url.host == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com":
                        self.assertEqual(request.url.scheme, "https")
                        return httpx.Response(200, content=jpg_result)
                    raise AssertionError(f"Unexpected URL: {request.url}")

                with httpx.Client(transport=httpx.MockTransport(ok_transport)) as ok_client:
                    with mock.patch(
                        "Backend.application.image_generation_service.request_generation",
                        side_effect=lambda *a, **kw: orig_request(*a, **kw, client=ok_client),
                    ), mock.patch(
                        "Backend.application.image_generation_service.download_image",
                        side_effect=lambda url: generation_client.download_image(url, client=ok_client),
                    ):
                        ok_run = generate_image_model(failed_run["model"], resolved)
                        self.assertEqual(ok_run["status"], "success")
                        self.assertEqual(ok_run["report"]["succeeded"], 1)
                        self.assertTrue(any(w["code"] == "IMAGE_GENERATION_UNSUPPORTED_PARAMETERS" for w in ok_run["report"]["warnings"]))

                        # Changing unrelated seed or non-English prompt reuses cached artifact without a second paid POST.
                        cfg_changed_ignored = ImageGenerationConfig(
                            provider_id="bailian_mt_image",
                            api_url=f"https://dashscope.aliyuncs.com{SYNTHESIS_PATH}",
                            api_key="sk-pipeline",
                            api_format="QwenMTImage",
                            model="qwen-mt-image-2.0",
                            user_thread_counts=1,
                            source_language="japanese",
                            target_language="chinese_simplified",
                            prompt="另一段无关中文提示",
                            seed=999,
                        )
                        cached_run = generate_image_model(ok_run["model"], cfg_changed_ignored)
                        self.assertEqual(cached_run["status"], "success")
                        self.assertEqual(cached_run["report"]["skipped"], 1)
                        self.assertEqual(cached_run["report"]["usage"]["requests"], 0)

    def test_frontend_preset_and_validation(self):
        presets = get_media_provider_presets("image_generation")
        self.assertIn("bailian_mt_image", presets)
        preset = presets["bailian_mt_image"]
        self.assertEqual(preset["api_format"], "QwenMTImage")
        self.assertEqual(preset["model"], "qwen-mt-image-2.0")
        self.assertEqual(preset["user_thread_counts"], 1)
        self.assertNotEqual(preset["api_format"], presets["bailian"]["api_format"])

        validated = validate_media_provider("image_generation", {**preset, "api_key": "sk-abc123"}, require_credentials=True)
        self.assertEqual(validated["api_format"], "QwenMTImage")

        fe_platform = fe_validate_platform({**preset, "api_key": "sk-abc123"}, require_api_key=True)
        self.assertEqual(fe_platform["size"], "auto")

        with self.assertRaises(ValueError):
            fe_validate_platform({**preset, "size": "1024*1024"})
        with self.assertRaises(ValueError):
            validate_media_provider(
                "image_generation",
                {**preset, "api_url": f"https://{{WorkspaceId}}.cn-beijing.maas.aliyuncs.com{SYNTHESIS_PATH}"},
            )


if __name__ == "__main__":
    unittest.main()
