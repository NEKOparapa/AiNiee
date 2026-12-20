import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Backend.infrastructure.files.accessors.docx_accessor import DocxAccessor

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class DocxAccessorMergeTest(unittest.TestCase):
    def read_items(self, body: str):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.docx"
            document = f'<w:document {NS}><w:body><w:p>{body}</w:p></w:body></w:document>'
            with zipfile.ZipFile(path, "w") as zipf:
                zipf.writestr("word/document.xml", document)
            content = DocxAccessor().read_content(path)
            return [
                str(t.string) for t in content.find_all("w:t")
                if isinstance(t.string, str) and t.string.strip()
            ]

    def test_bold_first_letter_is_not_split(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.read_items(body), ["This is a test"])

    def test_same_style_runs_are_merged(self):
        body = '<w:r><w:t>Hello </w:t></w:r><w:r><w:t>World</w:t></w:r>'
        self.assertEqual(self.read_items(body), ["Hello World"])

    def test_cjk_runs_with_different_style_stay_separate(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>\u6d4b\u8bd5</w:t></w:r>'
            '<w:r><w:t>\u6587\u672c</w:t></w:r>'
        )
        self.assertEqual(
            self.read_items(body), ["\u6d4b\u8bd5", "\u6587\u672c"]
        )

    def test_tab_before_split_word_is_preserved(self):
        body = (
            '<w:r><w:tab/><w:t>T</w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr><w:t>his is a test</w:t></w:r>'
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.docx"
            document = f'<w:document {NS}><w:body><w:p>{body}</w:p></w:body></w:document>'
            with zipfile.ZipFile(path, "w") as zipf:
                zipf.writestr("word/document.xml", document)
            content = DocxAccessor().read_content(path)
            self.assertEqual(len(content.find_all("w:tab")), 1)
            self.assertEqual(
                [str(t.string) for t in content.find_all("w:t")],
                ["This is a test"],
            )

    def test_line_break_is_preserved(self):
        body = '<w:r><w:t>line1</w:t><w:br/></w:r><w:r><w:t>line2</w:t></w:r>'
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.docx"
            document = f'<w:document {NS}><w:body><w:p>{body}</w:p></w:body></w:document>'
            with zipfile.ZipFile(path, "w") as zipf:
                zipf.writestr("word/document.xml", document)
            content = DocxAccessor().read_content(path)
            self.assertEqual(len(content.find_all("w:br")), 1)
            self.assertEqual(
                [str(t.string) for t in content.find_all("w:t")],
                ["line1", "line2"],
            )


if __name__ == "__main__":
    unittest.main()
