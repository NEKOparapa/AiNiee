import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Backend.application.execution_context import ExecutionContext
from Backend.application.tasks.task_executor import TaskExecutor
from Backend.application.translation_service import translate_model
from Backend.domain.models.cache_file import CacheFile
from Backend.domain.models.cache_item import CacheItem, TranslationStatus
from Backend.domain.models.cache_project import CacheProject, ProjectType
from Backend.domain.models.intermediate import parse_model
from Backend.domain.text.filters.code_text_filter import CodeTextFilter, ContentTypeLabel
from Backend.domain.text.filters.progress import StageProgress
from Backend.infrastructure.files.readers.reader_util import remove_html_tags


def project_with(texts):
    items = [CacheItem(text_index=i, source_text=text) for i, text in enumerate(texts)]
    file = CacheFile(storage_path="sample.json", file_project_type=ProjectType.MTOOL, items=items)
    return CacheProject(project_type=ProjectType.MTOOL, files={file.storage_path: file})


def settings():
    return SimpleNamespace(source_language="japanese", target_language="chinese_simplified",
                           retranslate=True, language_filter_switch=True, code_filter_switch=True,
                           load_project_table_data=Mock(), rpm_limit=60000, round_limit=1,
                           lines_limit=1, tokens_limit_switch=False, pre_line_counts=1,
                           worker_thread_counts=1, target_platform="sakura")


class TranslationPreparation(unittest.TestCase):
    def test_cancelled_preparation_counts_only_ready_files_and_parses_once(self):
        project = project_with(["日本語です"])
        project.files["sample.json"].items[0].translated_text = "旧译文"
        project.add_file(CacheFile(storage_path="old.wav", media_type="audio",
                                   extra={"transcription_checkpoint": {}},
                                   items=[CacheItem(text_index=1, source_text="old")]))
        for model in (project, project.to_dict()):
            context = ExecutionContext()
            with self.subTest(input_type=type(model)), \
                    patch("Backend.application.translation_service.parse_model", wraps=parse_model) as parse, \
                    patch("Backend.application.translation_service.resolve_translation_config", return_value=settings()), \
                    patch("Backend.application.translation_service.TextFilter.filter_project",
                          side_effect=lambda *_: context.cancel()):
                result = translate_model(model, context=context)
                parse.assert_called_once()
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(result["report"]["total"], 1)
                self.assertEqual(result["report"]["skipped"], 1)
                self.assertEqual(next(result["model"].items_iter()).translated_text, "旧译文")
                self.assertTrue(result["model"].files["old.wav"].transcription_pending)

    def test_code_filter_matches_independent_inference(self):
        texts = ["物語の続きは明日です。", "魔法", "const f = () => 42;", "123", "a,b,c\n1,2,3"] * 30
        project = project_with(texts)
        detector = CodeTextFilter()
        expected = {text: detector.get_label(text) == ContentTypeLabel.TXT for text in set(texts)}
        items = list(project.items_iter())
        items[0].translation_status = TranslationStatus.EXCLUDED
        items[1].translation_status = TranslationStatus.TRANSLATED
        detector.filter_text(project)
        self.assertEqual([item.translation_status for item in items[:2]], [7, 1])
        for item in items[2:]:
            self.assertEqual(item.translation_status, 0 if expected[item.source_text] else 8)

    def test_stop_during_filter_preserves_desktop_cache(self):
        project = project_with([f"こんにちは世界{i}" for i in range(1000)])
        first = next(project.items_iter())
        first.translation_status, first.translated_text = 1, "旧译文"
        cache = Mock(project=project)
        context = ExecutionContext(source="desktop")

        def identify(text):
            context.cancel()
            return ContentTypeLabel.TXT

        with patch("Backend.application.translation_service.resolve_translation_config", return_value=settings()), \
                patch.object(CodeTextFilter, "get_label", side_effect=identify) as identify_mock, \
                patch("Backend.application.translation_service.TranslatorTask") as task:
            result = TaskExecutor(cache).translate(context=context)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("model", result)
        self.assertLessEqual(identify_mock.call_count, 64)
        self.assertIs(project, cache.project)
        self.assertEqual(first.translated_text, "旧译文")
        cache.save_to_file.assert_not_called()
        task.assert_not_called()

    def test_first_request_before_all_prompts_and_stop(self):
        project = project_with(["日本語です", "次の文章です", "最後です"])
        context = ExecutionContext(on_batch_complete=lambda *_: context.cancel())
        cfg = settings()
        cfg.code_filter_switch = False
        with patch("Backend.application.translation_service.resolve_translation_config", return_value=cfg), \
                patch("Backend.application.translation_service.TranslatorTask") as task, \
                self.assertLogs("AiNiee.translation") as log:
            task.return_value.start.return_value = {"check_result": False}
            result = translate_model(project, context=context)
        self.assertEqual(result["status"], "cancelled")
        task.return_value.prepare.assert_called_once()
        task.return_value.start.assert_called_once()
        self.assertTrue(any("[LanguageFilter] 累计排除 0 条" in line for line in log.output))
        self.assertTrue(any("[正式翻译]" in line for line in log.output))

    def test_progress_is_throttled_and_uses_actual_total(self):
        with patch("Backend.domain.text.filters.progress.time.monotonic", side_effect=[0, 1, 3, 5]), \
                self.assertLogs("AiNiee.translation") as log:
            stage = StageProgress("测试", 100)
            for step in (20, 30, 50):
                stage.advance(step)
        self.assertEqual(len(log.output), 3)
        self.assertIn("50/100 (50.0%)，本阶段预计剩余 0:03", log.output[1])
        self.assertIn("100/100", log.output[2])

    def test_file_names_are_plain_text_but_entities_still_decode(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(remove_html_tags("file.txt"), "file.txt")
            self.assertEqual(remove_html_tags("a &amp; b"), "a & b")
            self.assertEqual(remove_html_tags("<b>例</b>"), "例")
