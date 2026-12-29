import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from magika import Magika
from magika.types.content_type_label import ContentTypeLabel

from Backend.domain.models.cache_item import TranslationStatus
from Backend.domain.models.cache_project import CacheProject, ProjectType
from Backend.domain.text.filters.progress import StageProgress, logger


class CodeTextFilter:
    magika = Magika()
    SUPPORT_PROJECT_TYPES = frozenset([ProjectType.MTOOL])

    def get_label(self, text: str) -> ContentTypeLabel:
        result = self.magika.identify_bytes(text.encode())
        return result.output.label

    def filter_text(self, event_data: CacheProject, is_cancelled=None):
        items = [item for item in event_data.items_iter(self.SUPPORT_PROJECT_TYPES)
                 if item.translation_status == TranslationStatus.UNTRANSLATED]
        if not items:
            return
        progress = StageProgress("MTool 代码过滤", len(items), is_cancelled)
        # Keep Magika inference independent: joint inference can change labels
        # near a confidence threshold. Only cache within this project pass.
        identify = lru_cache(maxsize=8192)(self.get_label)
        workers = min(os.cpu_count() or 1, 8)
        questionable = 0
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="code-filter") as pool:
            for start in range(0, len(items), 64):
                batch = items[start:start + 64]
                labels = pool.map(identify, (item.source_text for item in batch))
                for item, label in zip(batch, labels, strict=True):
                    progress.check()
                    if label != ContentTypeLabel.TXT:
                        item.translation_status = TranslationStatus.QUESTIONABLE
                        questionable += 1
                progress.advance(len(batch))
        logger.info("[预处理] MTool 疑似代码：%d 条", questionable)
