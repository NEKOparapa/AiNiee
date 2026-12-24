from pathlib import Path

from Backend.domain.models.cache_file import CacheFile
from Backend.domain.models.cache_item import CacheItem
from Backend.domain.models.cache_project import ProjectType
from Backend.infrastructure.files.accessors.docx_accessor import DocxAccessor
from Backend.infrastructure.files.readers.base_reader import (
    BaseSourceReader,
    InputConfig,
    PreReadMetadata
)


class DocxReader(BaseSourceReader):
    def __init__(self, input_config: InputConfig):
        super().__init__(input_config)
        self.file_accessor = DocxAccessor()

    @classmethod
    def get_project_type(cls):
        return ProjectType.DOCX

    @property
    def support_file(self):
        return 'docx'

    def on_read_source(self, file_path: Path, pre_read_metadata: PreReadMetadata) -> CacheFile:
        # 主文档 + 每个页眉页脚 part，顺序固定，与 DocxWriter 的写回顺序一致
        parts = self.file_accessor.read_parts(file_path)
        items = []
        for soup in parts.values():
            for text_tag in self.file_accessor.iter_text_tags(soup):
                text = text_tag.string
                # 过滤掉空的内容；页码类域（PAGE/NUMPAGES 等）不提取，保持原样
                if not self.file_accessor.is_translatable_text(text):
                    continue
                items.append(CacheItem(source_text=str(text)))
        return CacheFile(items=items)
