import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Backend.infrastructure.files.accessors.docx_accessor import DocxAccessor

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class DocxAccessorMergeTest(unittest.TestCase):
    def read_items(self, body: str):
        content = self._read_content(body)
        return [
            str(t.string) for t in content.find_all("w:t")
            if isinstance(t.string, str) and t.string.strip()
        ]

    def _read_content(self, body: str):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.docx"
            document = f'<w:document {NS}><w:body><w:p>{body}</w:p></w:body></w:document>'
            with zipfile.ZipFile(path, "w") as zipf:
                zipf.writestr("word/document.xml", document)
            return DocxAccessor().read_content(path)

    def count_tags(self, body: str, tag_name: str):
        return len(self._read_content(body).find_all(tag_name))

    def test_bold_first_letter_is_not_split(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.read_items(body), ["This is a test"])

    def test_same_style_runs_are_merged(self):
        body = '<w:r><w:t>Hello </w:t></w:r><w:r><w:t>World</w:t></w:r>'
        self.assertEqual(self.read_items(body), ["Hello World"])

    def test_empty_trailing_text_node_does_not_break_merge(self):
        # 首个 run 的文字后面还跟着一个空 <w:t/>，后续同格式 run 仍要能安全合并，
        # 修复前这里会取到空节点并抛 TypeError
        body = '<w:r><w:t>Hel</w:t><w:t/></w:r><w:r><w:t>lo</w:t></w:r>'
        self.assertEqual(self.read_items(body), ["Hello"])

    def test_empty_trailing_text_node_keeps_space_preserve(self):
        body = (
            '<w:r><w:t>Hello </w:t><w:t/></w:r>'
            '<w:r><w:t xml:space="preserve">World</w:t></w:r>'
        )
        content = self._read_content(body)
        texts = [
            t for t in content.find_all("w:t")
            if isinstance(t.string, str) and t.string.strip()
        ]
        self.assertEqual([str(t.string) for t in texts], ["Hello World"])
        self.assertEqual(texts[0].get("xml:space"), "preserve")

    def test_next_run_with_empty_trailing_text_node_is_merged(self):
        # 后续 run 是「非空文字 + 尾部空 <w:t/>」，仍要取非空节点承接，不能放弃合并
        body = (
            '<w:r><w:t>Hel</w:t></w:r>'
            '<w:r><w:t>lo</w:t><w:t/></w:r>'
        )
        self.assertEqual(self.read_items(body), ["Hello"])

    def test_bold_first_letter_with_empty_trailing_text_node_is_not_split(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t>his is a test</w:t><w:t/></w:r>'
        )
        self.assertEqual(self.read_items(body), ["This is a test"])

    def test_bold_first_letter_with_empty_trailing_text_node_keeps_space(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t xml:space="preserve">his is </w:t><w:t/></w:r>'
            '<w:r><w:t>a test</w:t></w:r>'
        )
        content = self._read_content(body)
        texts = [
            t for t in content.find_all("w:t")
            if isinstance(t.string, str) and t.string.strip()
        ]
        self.assertEqual([str(t.string) for t in texts], ["This is a test"])
        self.assertEqual(texts[0].get("xml:space"), "preserve")

    def test_next_run_with_only_empty_text_node_is_not_merged(self):
        # 后续 run 只有一个空 <w:t/>，没有可承接的文字，保守地不合并
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t/></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        content = self._read_content(body)
        self.assertEqual(len(content.find_all("w:t")), 3)
        self.assertEqual(self.read_items(body), ["T", "his is a test"])

    def test_cjk_runs_with_different_style_stay_separate(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>\u6d4b\u8bd5</w:t></w:r>'
            '<w:r><w:t>\u6587\u672c</w:t></w:r>'
        )
        self.assertEqual(
            self.read_items(body), ["\u6d4b\u8bd5", "\u6587\u672c"]
        )

    def test_cjk_runs_with_multiple_text_nodes_stay_separate(self):
        # 汉字之间没有单词边界，即使后续 run 更长、含多个 <w:t> 也不能拼成一条
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>\u6d4b</w:t></w:r>'
            '<w:r><w:t>\u8bd5</w:t><w:t>\u6587\u672c</w:t></w:r>'
        )
        self.assertEqual(
            self.read_items(body), ["\u6d4b", "\u8bd5", "\u6587\u672c"]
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

    def test_no_break_hyphen_after_bold_letter_is_preserved(self):
        # 粗体 T 之后紧跟 noBreakHyphen，原版必须保留该连字符，不能被合并删除
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t><w:noBreakHyphen/></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.count_tags(body, "w:noBreakHyphen"), 1)

    def test_soft_hyphen_after_bold_letter_is_preserved(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t><w:softHyphen/></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.count_tags(body, "w:softHyphen"), 1)

    def test_symbol_before_bold_letter_is_preserved(self):
        # T 之前的 sym 也要保留，不能被“把文字挪到下一个 run”时丢掉
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:sym w:font="Wingdings" w:char="F0B7"/>'
            '<w:t>T</w:t></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.count_tags(body, "w:sym"), 1)

    def test_last_rendered_page_break_after_bold_letter_is_preserved(self):
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t><w:lastRenderedPageBreak/>'
            '</w:r><w:r><w:t>his is a test</w:t></w:r>'
        )
        self.assertEqual(self.count_tags(body, "w:lastRenderedPageBreak"), 1)

    def test_unknown_run_child_prevents_merge(self):
        # 出现无法识别的 run 子节点时保守地不合并，且原始内容全部保留
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t><w:unknownChild/></w:r>'
            '<w:r><w:t>his is a test</w:t></w:r>'
        )
        content = self._read_content(body)
        self.assertEqual(len(content.find_all("w:unknownChild")), 1)
        self.assertEqual(self.read_items(body), ["T", "his is a test"])

    def test_bold_letter_with_multiple_text_nodes_in_next_run_is_one_item(self):
        # 第 5 轮 P2：后续 run 是「h」+「is」两个 <w:t>，合并时必须全部拍平到
        # 同一个承接节点，否则读取端会得到 ["Th", "is"] 两条条目
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t>h</w:t><w:t>is</w:t></w:r>'
        )
        self.assertEqual(self.read_items(body), ["This"])

    def test_bold_letter_flatten_keeps_space_preserve(self):
        # 拍平多个 <w:t> 时，任意一个带 xml:space="preserve" 都要沿用到承接节点
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<w:r><w:t xml:space="preserve">h</w:t><w:t>is is a test</w:t></w:r>'
        )
        content = self._read_content(body)
        texts = [
            t for t in content.find_all("w:t")
            if isinstance(t.string, str) and t.string.strip()
        ]
        self.assertEqual([str(t.string) for t in texts], ["This is a test"])
        self.assertEqual(texts[0].get("xml:space"), "preserve")

    def test_bold_split_word_with_multiple_text_nodes_in_next_run(self):
        # 后续 run 内含多个非空 <w:t>（c、d），合并时必须按顺序全部保留，
        # 不能只取最后一个节点而把前面的 c 丢掉（修复前会得到 "abd"）
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>ab</w:t></w:r>'
            '<w:r><w:t>c</w:t><w:t>d</w:t></w:r>'
        )
        self.assertEqual(self.read_items(body), ["abcd"])

    def test_next_run_with_text_and_empty_text_node_is_merged(self):
        # 上轮用例不回归：后续 run 是「非空文字 + 尾部空 <w:t/>」
        body = (
            '<w:r><w:t>Hel</w:t></w:r>'
            '<w:r><w:t>lo</w:t><w:t/></w:r>'
        )
        self.assertEqual(self.read_items(body), ["Hello"])

    def test_next_run_with_leading_empty_text_node_keeps_order(self):
        # 后续 run 第一个 <w:t> 为空、第二个有文字：文字不能丢，顺序也要正确
        body = (
            '<w:r><w:t>ab</w:t></w:r>'
            '<w:r><w:t/><w:t>cd</w:t></w:r>'
        )
        self.assertEqual(self.read_items(body), ["abcd"])

    def test_run_with_foreign_prefix_rpr_is_not_treated_as_same_style(self):
        # 非 w 前缀的 run（<x:r><x:rPr/></x:r>）也要参与格式判断：按本地名找到 rPr，
        # 否则粗体 <w:t> 的文字会被搬进 <x:t>，只收集 w:t 的读取端就丢条目。
        # 这里同时断言文字整体不丢失（含全部原文）。
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>T</w:t></w:r>'
            '<x:r><x:rPr/><x:t>his is a test</x:t></x:r>'
        )
        content = self._read_content(body)
        self.assertIn("T", self.read_items(body))
        all_text = "".join(
            str(node.string) for node in content.find_all("t")
            if isinstance(node.string, str)
        )
        self.assertIn("T", all_text)
        self.assertIn("his is a test", all_text)

    def test_issue_attachment_paragraph_round_trip(self):
        # 复刻 issue 附件 test_do.docx 中的典型段落：制表符 + 粗体 T + 斜体拆分单词，
        # 合并后应得到完整的一整句，且制表符不丢失
        body = (
            '<w:r><w:rPr><w:b/></w:rPr><w:t>Abstract:</w:t></w:r>'
            '<w:r><w:rPr/><w:t xml:space="preserve"> </w:t></w:r>'
            '<w:r><w:rPr/><w:tab/><w:t>T</w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr>'
            '<w:t xml:space="preserve">his document provides test results </w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr><w:t>of Silicone Adhesive</w:t></w:r>'
        )
        content = self._read_content(body)
        self.assertEqual(len(content.find_all("w:tab")), 1)
        self.assertEqual(
            [str(t.string) for t in content.find_all("w:t") if t.string and t.string.strip()],
            ["Abstract:", "This document provides test results of Silicone Adhesive"],
        )

    def test_attachment_file_round_trip_if_available(self):
        # 若已下载 issue 附件，则做一次真实往返：合并后句子完整、非文本节点不丢失
        fixture = Path(__file__).parent / "fixtures" / "test_do.docx"
        if not fixture.exists():
            self.skipTest("issue attachment test_do.docx not available")
        with TemporaryDirectory() as directory:
            out = Path(directory) / "out.docx"
            accessor = DocxAccessor()
            content = accessor.read_content(fixture)
            accessor.write_content(content, out, fixture)
            self.assertTrue(out.exists())
            reparsed = accessor.read_content(out)
            texts = [
                str(t.string) for t in reparsed.find_all("w:t")
                if isinstance(t.string, str) and t.string.strip()
            ]
            # 每个完整单词不应再被拆成单独的字母
            for text in texts:
                self.assertNotEqual(text.strip(), "T")
                self.assertNotEqual(text.strip(), "F")


if __name__ == "__main__":
    unittest.main()
