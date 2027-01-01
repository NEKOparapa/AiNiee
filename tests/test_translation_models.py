import json
import os
import unittest
from unittest.mock import patch

import httpx

from Backend.api.task_schemas import ApiTestRequest
from Backend.application.execution_context import ExecutionContext
from Backend.application.pipeline_common import PipelineError
from Backend.application.simple_executor import SimpleExecutor
from Backend.application.translation_service import translate_model
from Backend.core.config import config_snapshot
from Backend.core.paths import bundled_tiktoken_cache_dir, platform_preset_path
from Backend.domain.config.task_config import TaskConfig
from Backend.domain.responses.response_checker import ResponseChecker
from Backend.domain.translation_models import split_translation_text, translation_adapter_for
from Backend.infrastructure.llm.llm_client_factory import LLMClientFactory
from Backend.infrastructure.tokenizers.tokener import Tokener


class TranslationModelsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"TIKTOKEN_CACHE_DIR": str(bundled_tiktoken_cache_dir())}))
        presets = json.loads(platform_preset_path().read_text(encoding="utf-8"))["platforms"]
        self.provider = dict(presets["translategemma"], tag="translategemma_123456", model="my-npu",
                             api_url="http://test.invalid:13305", rpm_limit=60000)
        self.config = {
            "platforms": {self.provider["tag"]: self.provider},
            "api_settings": {"active": self.provider["tag"]},
            "source_language": "japanese", "target_language": "chinese_simplified",
            "language_filter_switch": False, "code_filter_switch": False, "round_limit": 1,
        }
        self.requests = []
        self.replies = []
        # Exercise the real OpenAI client, including URL joining and response decoding.
        self.enterContext(patch.object(LLMClientFactory(), "_clients", {}))
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.respond)))
        self.enterContext(patch("Backend.infrastructure.llm.llm_client_factory.create_httpx_client",
                                return_value=client))

    def respond(self, request):
        self.requests.append((str(request.url), json.loads(request.content)))
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply()
        choice = reply if isinstance(reply, dict) else {"text": reply, "finish_reason": "stop"}
        return httpx.Response(200, json={
            "id": "cmpl-1", "object": "text_completion", "created": 1, "model": "my-npu",
            "choices": [{"index": 0, **choice}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 8, "total_tokens": 88},
        })

    def translate(self, *texts, context=None):
        items = [{"text_index": i, "source_text": text} for i, text in enumerate(texts)]
        project = {"files": {"story.txt": {"items": items, "language_stats": [["ja", 2, 1.0]]}}}
        return translate_model(project, TaskConfig.from_snapshot(self.config), context=context)

    def test_adapter_is_selected_by_preset_not_model_name(self):
        self.assertIsNone(translation_adapter_for({"group": "local", "model": "translategemma"}))
        with self.assertRaises(ValueError):
            translation_adapter_for({"group": "translation", "translation_adapter": "missing"})
        for role in ("extract", "polish", "proofread"):
            with self.assertRaisesRegex(ValueError, "仅支持翻译"):
                TaskConfig.from_snapshot(self.config, role)
        self.assertEqual(TaskConfig.from_snapshot(self.config).worker_thread_counts, 1)
        self.assertGreater(Tokener().calculate_tokens([{"role": "user", "content": "hi"}], ""), 0)

    def test_single_item_requests_and_no_chat_instructions(self):
        self.config.update(world_building_switch=True, world_building_content="SECRET",
                           pre_line_counts=5, tokens_limit=9000)
        self.replies = ["早上好。<end_of_turn>", "2. 再见！<eos>"]
        result = self.translate("おはよう。", "さようなら！")
        self.assertEqual(result["status"], "success", result["report"])
        self.assertEqual([i.translated_text for i in result["model"].items_iter()], ["早上好。", "2. 再见！"])
        self.assertEqual(result["report"]["usage"], {"prompt_tokens": 160, "completion_tokens": 16, "requests": 2})
        for (url, body), src in zip(self.requests, ("おはよう。", "さようなら！"), strict=True):
            self.assertEqual(url, "http://test.invalid:13305/v1/completions")
            self.assertEqual(body["model"], "my-npu")
            self.assertNotIn("messages", body)
            self.assertNotIn("SECRET", body["prompt"])
            self.assertNotIn("<textarea>", body["prompt"])
            self.assertIn("Japanese (ja) to Chinese (zh-Hans)", body["prompt"])
            self.assertTrue(body["prompt"].endswith(f"\n\n\n{src}<end_of_turn>\n<start_of_turn>model\n"))

    def test_merged_lines_retry_and_restore_whitespace(self):
        self.replies = ["合成一行", "你好", "晚安"]
        result = self.translate(" こんにちは\r\n\r\nおやすみ ")
        self.assertEqual(result["report"]["usage"]["requests"], 3)
        self.assertEqual(next(result["model"].items_iter()).translated_text, " 你好\r\n\r\n晚安 ")

    def test_real_list_numbers_are_not_transport_prefixes(self):
        expected = ["1. 你好", "【2】再见"]
        self.replies = expected.copy()
        result = self.translate("1. こんにちは", "【2】さようなら")
        self.assertEqual([i.translated_text for i in result["model"].items_iter()], expected)
        self.assertIn("\n1. こんにちは<end_of_turn>", self.requests[0][1]["prompt"])

    def test_replacements_and_language_detection(self):
        self.config.update(
            source_language="auto",
            pre_translation_tables=[{"rows": [{"src": "にゃんこ", "dst": "ねこ"}]}],
            post_translation_tables=[{"rows": [{"src": "猫", "dst": "猫咪"}]}],
        )
        self.replies = ["猫"]
        result = self.translate("にゃんこ")
        self.assertEqual(next(result["model"].items_iter()).translated_text, "猫咪")
        self.assertIn("\nねこ<end_of_turn>", self.requests[0][1]["prompt"])
        self.assertIn("Japanese (ja)", self.requests[0][1]["prompt"])

    def test_unknown_source_fails_before_writing_or_sending(self):
        self.config["source_language"] = "auto"
        project = {"files": {"x.txt": {"items": [{"source_text": "abc"}]}}}
        context = ExecutionContext(on_model_prepared=lambda model: self.fail("unexpected snapshot"))
        with self.assertRaisesRegex(PipelineError, "指定源语言"):
            translate_model(project, TaskConfig.from_snapshot(self.config), context=context)
        self.assertFalse(self.requests)

    def test_generic_model_still_batches_numbered_translations(self):
        self.provider.pop("translation_adapter")
        self.provider["group"] = "custom"
        self.config.update(tokens_limit_switch=False, lines_limit=2)
        with patch("Backend.application.tasks.translator_task.LLMRequester.sent_request",
                   return_value=(False, "", "<textarea>\n1.早上好\n2.再见\n</textarea>", 100, 10)) as send:
            result = self.translate("おはよう", "さようなら")
        self.assertEqual(result["status"], "success", result["report"])
        send.assert_called_once()
        self.assertNotIn("_translation_adapter", send.call_args.args[2])
        self.assertEqual([i.translated_text for i in result["model"].items_iter()], ["早上好", "再见"])

    def test_split_respects_bytes_and_placeholders(self):
        text = "話です。 hi 你好[P23]⟦EPUB_0012⟧" * 10
        parts = list(split_translation_text(text, 24))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(s.encode()) <= 24 for s in parts))
        for marker in ("[P23]", "⟦EPUB_0012⟧"):
            self.assertEqual(sum(s.count(marker) for s in parts), 10)

    def test_truncated_part_prevents_partial_write(self):
        self.replies = ["第一部分。", {"text": "没写完", "finish_reason": "length"}]
        result = self.translate("今日は良い天気です。" * 65)
        self.assertEqual(result["report"]["usage"]["requests"], 2)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(next(result["model"].items_iter()).translated_text)

    def test_cancel_between_parts(self):
        context = ExecutionContext()
        self.replies = [lambda: context.cancel() or "第一部分。"]
        result = self.translate("今日は良い天気です。" * 65, context=context)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(next(result["model"].items_iter()).translated_text)

    def test_invalid_epub_is_retried_without_repeating_good_items(self):
        self.config["round_limit"] = 2
        self.replies = ["第一章", "缺少标记", "链接⟦EPUB_0001⟧"]
        result = self.translate("第一話", "リンク⟦EPUB_0001⟧")
        self.assertEqual(result["status"], "success", result["report"])
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[1], self.requests[2])
        self.assertNotIn("EPUB tokens such as", self.requests[1][1]["prompt"])

    def test_plain_text_does_not_bypass_other_checks_or_change_chat(self):
        config = TaskConfig.from_snapshot(self.config)
        args = (config, {"0": [{"placeholder": "[P1]"}]}, "你好", {"0": "你好"}, {"0": "こんにちは[P1]"}, "ja")
        self.assertTrue(ResponseChecker.check_response_items(*args)[0])
        batch_error, errors = ResponseChecker.check_response_items(*args, plain_text=True)
        self.assertFalse(batch_error)
        self.assertIn("占位符", errors["0"])

    def test_interface_test_uses_real_translation(self):
        self.replies = ["早上好。", "Good morning."]
        payload = ApiTestRequest.model_validate(self.provider).model_dump()
        self.assertEqual(len(SimpleExecutor().api_test(payload)["success"]), 1)
        self.assertEqual(len(SimpleExecutor().api_test(payload)["failure"]), 1)
        self.assertIn("English (en) to Chinese (zh-Hans)", self.requests[0][1]["prompt"])

    def test_table_and_glossary(self):
        self.config.update(source_language="auto", target_language="chinese_traditional")
        self.replies = ["貓", "飛機"]
        with config_snapshot(self.config):
            result = SimpleExecutor().process_table_translation({
                "file_path": "story.txt", "language_stats": [["ja", 1, 1.0]],
                "items_to_translate": [{"text_index": 42, "source_text": "ねこ"}],
            })
            self.assertEqual(result["updated_items"], {42: "貓"})
            glossary = {"prompt_dictionary_data": [{"src": "ひこうき", "info": "SECRET"}]}
            self.assertIn("指定源语言", SimpleExecutor().glossary_translation(glossary)["message"])
        self.config["source_language"] = "japanese"
        with config_snapshot(self.config):
            result = SimpleExecutor().glossary_translation(glossary)
            self.assertEqual(result["updated_data"][0]["dst"], "飛機")
        for _, body in self.requests:
            self.assertIn("Japanese (ja) to Chinese (zh-Hant)", body["prompt"])
            self.assertNotIn("SECRET", body["prompt"])
