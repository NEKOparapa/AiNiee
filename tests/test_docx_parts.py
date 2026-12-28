import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bs4 import BeautifulSoup

from Backend.infrastructure.files.accessors.docx_accessor import DocxAccessor

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
REL_NS = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
HEADER_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header"
FOOTER_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer"

DOCUMENT = (
    f'<w:document {NS}><w:body>'
    '<w:p><w:r><w:t>Abstract</w:t></w:r></w:p>'
    '</w:body></w:document>'
)

HEADER = (
    f'<w:hdr {NS}><w:p><w:r><w:t>Report title</w:t></w:r></w:p></w:hdr>'
)

# 页脚：页码域（fldChar + instrText）包住 "1"，两侧还有 Page / of 模板词
FOOTER = (
    f'<w:ftr {NS}><w:p>'
    '<w:r><w:t xml:space="preserve">Page </w:t></w:r>'
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
    '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    '<w:r><w:t>1</w:t></w:r>'
    '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    '<w:r><w:t xml:space="preserve"> of </w:t></w:r>'
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
    '<w:r><w:instrText xml:space="preserve"> NUMPAGES </w:instrText></w:r>'
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    '<w:r><w:t>3</w:t></w:r>'
    '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    '</w:p></w:ftr>'
)

RELS = (
    f'<Relationships {REL_NS}>'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    f'officeDocument/2006/relationships/officeDocument" Target="document.xml"/>'
    f'<Relationship Id="rId2" Type="{HEADER_REL}" Target="header1.xml"/>'
    f'<Relationship Id="rId3" Type="{FOOTER_REL}" Target="footer1.xml"/>'
    '</Relationships>'
)


def build_docx(path: Path):
    with zipfile.ZipFile(path, "w") as zipf:
        zipf.writestr("word/document.xml", DOCUMENT)
        zipf.writestr("word/header1.xml", HEADER)
        zipf.writestr("word/footer1.xml", FOOTER)
        zipf.writestr("word/_rels/document.xml.rels", RELS)


class DocxPartsTest(unittest.TestCase):
    def test_story_parts_are_read_in_rels_order(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parts.docx"
            build_docx(path)
            parts = DocxAccessor().read_parts(path, include_story=True)
        self.assertEqual(
            list(parts), ["word/document.xml", "word/header1.xml", "word/footer1.xml"]
        )

    def test_story_parts_can_be_disabled(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parts.docx"
            build_docx(path)
            parts = DocxAccessor().read_parts(path, include_story=False)
        self.assertEqual(list(parts), ["word/document.xml"])

    def test_page_field_result_is_not_translatable(self):
        # 页码由 Word 计算，不能让翻译流程改写；模板词 Page / of 一起跳过
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parts.docx"
            build_docx(path)
            parts = DocxAccessor().read_parts(path, include_story=True)
        footer = parts["word/footer1.xml"]
        texts = [
            str(tag.string) for tag in DocxAccessor().iter_text_tags(footer)
        ]
        self.assertEqual(texts, [])

    def test_document_and_header_texts_are_translatable(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parts.docx"
            build_docx(path)
            parts = DocxAccessor().read_parts(path, include_story=True)
        accessor = DocxAccessor()
        self.assertEqual(
            [str(t.string) for t in accessor.iter_text_tags(parts["word/document.xml"])],
            ["Abstract"],
        )
        self.assertEqual(
            [str(t.string) for t in accessor.iter_text_tags(parts["word/header1.xml"])],
            ["Report title"],
        )

    def test_page_field_outside_page_numbers_is_still_translated(self):
        # TOC / 交叉引用等其它域的正文照常翻译，只有页码类域跳过
        body = (
            '<w:p>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:t>Introduction</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            '</w:p>'
        )
        document = f'<w:document {NS}><w:body>{body}</w:body></w:document>'
        with TemporaryDirectory() as directory:
            path = Path(directory) / "toc.docx"
            with zipfile.ZipFile(path, "w") as zipf:
                zipf.writestr("word/document.xml", document)
            parts = DocxAccessor().read_parts(path, include_story=False)
        texts = [
            str(t.string)
            for t in DocxAccessor().iter_text_tags(parts["word/document.xml"])
        ]
        self.assertEqual(texts, ["Introduction"])

    def test_field_structure_is_preserved_after_merge(self):
        # 合并相邻同格式 run 时不能吞掉 fldChar / instrText，否则页码域结构丢失
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parts.docx"
            build_docx(path)
            parts = DocxAccessor().read_parts(path, include_story=True)
        footer = parts["word/footer1.xml"]
        self.assertEqual(len(footer.find_all("w:fldChar")), 6)
        self.assertEqual(len(footer.find_all("w:instrText")), 2)

    def test_write_parts_only_writes_read_parts(self):
        # 开关关闭时只读到主文档，页眉页脚必须与源文件逐字节相同（不被重排）
        with TemporaryDirectory() as directory:
            src = Path(directory) / "parts.docx"
            out = Path(directory) / "out.docx"
            build_docx(src)
            accessor = DocxAccessor()
            parts = accessor.read_parts(src, include_story=False)
            parts["word/document.xml"].find("w:t").string = "摘要"
            accessor.write_parts(parts, out, src)
            with zipfile.ZipFile(src) as zs, zipfile.ZipFile(out) as zo:
                self.assertNotEqual(
                    zs.read("word/document.xml"), zo.read("word/document.xml")
                )
                self.assertEqual(
                    zs.read("word/header1.xml"), zo.read("word/header1.xml")
                )
                self.assertEqual(
                    zs.read("word/footer1.xml"), zo.read("word/footer1.xml")
                )
                self.assertEqual(zs.namelist(), zo.namelist())

    def test_write_parts_keeps_other_parts_valid_xml(self):
        with TemporaryDirectory() as directory:
            src = Path(directory) / "parts.docx"
            out = Path(directory) / "out.docx"
            build_docx(src)
            accessor = DocxAccessor()
            parts = accessor.read_parts(src, include_story=True)
            parts["word/header1.xml"].find("w:t").string = "报告标题"
            accessor.write_parts(parts, out, src)
            with zipfile.ZipFile(src) as zs, zipfile.ZipFile(out) as zo:
                self.assertNotEqual(
                    zs.read("word/header1.xml"), zo.read("word/header1.xml")
                )
                self.assertEqual(zs.namelist(), zo.namelist())
            # XML 仍然可解析，页脚域结构未被打乱
            with zipfile.ZipFile(out) as zo:
                for name in zo.namelist():
                    BeautifulSoup(zo.read(name), "xml")
                footer = BeautifulSoup(zo.read("word/footer1.xml"), "xml")
                self.assertEqual(len(footer.find_all("w:fldChar")), 6)


if __name__ == "__main__":
    unittest.main()
