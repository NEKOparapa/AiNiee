import json
import unittest
from pathlib import Path
from unittest import mock

import httpx

from Backend.domain.config.task_config import TaskConfig
from Backend.infrastructure.config.store import ConfigStore
from Backend.infrastructure.llm.catalog import compatible_models
from Backend.infrastructure.llm.openai_requester import OpenaiRequester


REPO_ROOT = Path(__file__).resolve().parents[1]
PRESET_PATH = REPO_ROOT / "Backend" / "resources" / "platforms" / "preset.json"
ICON_PATH = REPO_ROOT / "Frontend" / "resources" / "platform_icons" / "bf16.png"

EXPECTED_MODELS = [
    "deepseek/deepseek-v4.1-flash-uncensored",
    "deepseek/deepseek-v4.1-flash-uncensored-fast",
    "qwen/qwen4-35b-a3b-uncensored",
    "zai-org/glm-5.3-flash-uncensored",
    "zai-org/glm-5.3-uncensored",
    "zai-org/glm-5.4-uncensored",
    "moonshotai/kimi-k3.1-pro-uncensored",
    "bf16/auto",
    "bf16/auto:fast",
    "bf16/auto:coding",
    "bf16/auto:reasoning",
]


class Bf16PresetTests(unittest.TestCase):
    def test_preset_definition_and_icon(self):
        data = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
        self.assertEqual(ConfigStore.get_platform_presets(), data)
        platforms = data["platforms"]
        self.assertIn("bf16", platforms)

        preset = platforms["bf16"]
        self.assertEqual(preset["tag"], "bf16")
        self.assertEqual(preset["group"], "online")
        self.assertEqual(preset["name"], "bf16.ai")
        self.assertEqual(preset["api_url"], "https://api.bf16.ai/v1")
        self.assertEqual(preset["api_format"], "OpenAI")
        self.assertEqual(preset["icon"], "bf16")
        self.assertEqual(preset["auto_complete"], False)
        self.assertEqual(preset["model"], "deepseek/deepseek-v4.1-flash-uncensored")
        self.assertEqual(preset["model_datas"], EXPECTED_MODELS)
        self.assertEqual(len(preset["model_datas"]), len(set(preset["model_datas"])))
        self.assertIn(preset["model"], preset["model_datas"])
        self.assertEqual(
            preset["key_in_settings"],
            ["api_key", "model", "rpm_limit", "temperature", "think_switch", "think_depth"],
        )
        self.assertTrue(ICON_PATH.is_file(), f"Missing platform icon: {ICON_PATH}")

    def test_process_api_url_preserves_v1_path(self):
        cfg = TaskConfig()
        self.assertEqual(
            cfg.process_api_url("https://api.bf16.ai/v1", "bf16_123456", False, "OpenAI"),
            "https://api.bf16.ai/v1",
        )
        self.assertEqual(
            cfg.process_api_url("https://api.bf16.ai/v1/", "bf16_123456", True, "OpenAI"),
            "https://api.bf16.ai/v1",
        )
        self.assertEqual(
            cfg.process_api_url("https://api.bf16.ai/v1/chat/completions", "bf16_123456", False, "OpenAI"),
            "https://api.bf16.ai/v1",
        )

    def test_thinking_params_when_disabled(self):
        requester = OpenaiRequester()
        base = {
            "model": "deepseek/deepseek-v4.1-flash-uncensored",
            "messages": [{"role": "user", "content": "hi"}],
            "extra_body": {"reasoning_effort": "high", "custom_flag": True},
        }
        result = requester.apply_platform_thinking_params(
            base,
            {
                "target_platform": "bf16_123456",
                "api_url": "https://api.bf16.ai/v1",
                "model_name": "deepseek/deepseek-v4.1-flash-uncensored",
                "think_switch": False,
                "think_depth": "low",
            },
        )
        self.assertEqual(result["reasoning_effort"], "none")
        self.assertEqual(result["extra_body"], {"custom_flag": True})

    def test_thinking_params_when_enabled_and_custom_host(self):
        requester = OpenaiRequester()
        for effort in ("low", "medium", "high", "xhigh", "max"):
            result = requester.apply_platform_thinking_params(
                {"model": "zai-org/glm-5.3-uncensored", "messages": [], "extra_body": {}},
                {
                    "target_platform": "custom_999999",
                    "api_url": "https://api.bf16.ai/v1",
                    "model_name": "zai-org/glm-5.3-uncensored",
                    "think_switch": True,
                    "think_depth": effort,
                },
            )
            self.assertEqual(result["reasoning_effort"], effort)

        fallback = requester.apply_platform_thinking_params(
            {"model": "bf16/auto:reasoning", "messages": [], "extra_body": {}},
            {
                "tag": "bf16",
                "api_url": "https://api.bf16.ai/v1",
                "think_switch": True,
                "think_depth": "invalid_level",
            },
        )
        self.assertEqual(fallback["reasoning_effort"], "medium")

    def test_non_bf16_url_not_misclassified(self):
        requester = OpenaiRequester()
        result = requester.apply_platform_thinking_params(
            {"model": "deepseek/deepseek-v4.1-flash-uncensored", "messages": [], "extra_body": {}},
            {
                "target_platform": "custom_111111",
                "api_url": "https://proxy.example.com/api.bf16.ai/v1",
                "think_switch": False,
                "think_depth": "low",
            },
        )
        self.assertNotIn("reasoning_effort", result)

        deepseek_off = requester.apply_platform_thinking_params(
            {"model": "deepseek-v4-flash", "messages": [], "extra_body": {}},
            {
                "target_platform": "deepseek_123456",
                "api_url": "https://api.deepseek.com/v1",
                "think_switch": False,
                "think_depth": "low",
            },
        )
        self.assertEqual(deepseek_off["extra_body"]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", deepseek_off)

        malformed = requester.apply_platform_thinking_params(
            {"model": "gpt-4o", "messages": [], "extra_body": {}},
            {
                "target_platform": "custom_222222",
                "api_url": "https://[invalid",
                "think_switch": False,
                "think_depth": "low",
            },
        )
        self.assertNotIn("reasoning_effort", malformed)

    def test_compatible_models_discovers_all_bf16_endpoints(self):
        payload = {"object": "list", "data": [{"id": model_id} for model_id in EXPECTED_MODELS]}

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "https://api.bf16.ai/v1/models")
            return httpx.Response(200, json=payload)

        real_client = httpx.Client

        def mock_client(*args, **kwargs):
            kwargs.pop("http2", None)
            return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

        with mock.patch("Backend.infrastructure.llm.catalog.httpx.Client", side_effect=mock_client):
            discovered = compatible_models("https://api.bf16.ai/v1/models", {})

        self.assertEqual(discovered, EXPECTED_MODELS)


if __name__ == "__main__":
    unittest.main()
