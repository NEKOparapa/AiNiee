from pathlib import Path

from Backend.domain.models.cache_file import CacheFile
from Backend.domain.models.cache_project import ProjectType
from Backend.infrastructure.files.accessors.docx_accessor import DocxAccessor
from Backend.infrastructure.files.writers.base_writer import (
    BaseTranslatedWriter,
    OutputConfig,
    PreWriteMetadata
)


class DocxWriter(BaseTranslatedWriter):
    def __init__(self, output_config: OutputConfig):
        super().__init__(output_config)
        self.file_accessor = DocxAccessor()

    def on_write_translated(
        self, translation_file_path: Path, cache_file: CacheFile,
        pre_write_metadata: PreWriteMetadata,
        source_file_path: Path = None,
    ):
        # 主文档 + 每个页眉页脚 part，顺序与 DocxReader 读取时一致
        parts = self.file_accessor.read_parts(source_file_path)
        start_index = 0
        items = cache_file.items
        for content in parts.values():
            # 根据 w:t 标签找到原文；页码类域不在可翻译序列里，保持原样
            for match in self.file_accessor.iter_text_tags(content):
                if not self.file_accessor.is_translatable_text(match.string):
                    continue
                # 在翻译结果中查找是否存在原文，存在则替换并右移开始下标
                for content_index in range(start_index, len(items)):
                    if match.string == items[content_index].source_text:
                        match.string = items[content_index].final_text
                        start_index = content_index + 1
                        break
        self.file_accessor.write_parts(
            parts, translation_file_path, source_file_path
        )

    @classmethod
    def get_project_type(self):
        return ProjectType.DOCX
