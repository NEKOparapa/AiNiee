import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(os.environ.get("AINIEE_TEST_PDF") == "1", "需要 BabelDOC 字体和版面模型")
class BabeldocPdfTest(unittest.TestCase):
    _scan_line = "The original English sentence is printed on the scanned page."

    def _make_scan(self, source, *, searchable):
        import pymupdf
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_text((32, 100), self._scan_line, fontsize=12)
            image = page.get_pixmap(dpi=144)
            scan = doc.new_page(width=400, height=300)
            scan.insert_image(scan.rect, pixmap=image)
            if searchable:
                scan.insert_text((32, 100), self._scan_line, fontsize=12, render_mode=3)
            else:
                doc.delete_page(0)
            doc.save(source)

    def test_image_only_scan_requests_ocr(self):
        from Backend.application.pipeline_common import PipelineError
        from Backend.application.read_service import read_document

        source = Path(self.enterContext(TemporaryDirectory())) / "image.pdf"
        self._make_scan(source, searchable=False)
        with self.assertRaises(PipelineError) as raised:
            read_document(source)
        self.assertEqual(raised.exception.code, "SCANNED_PDF_NOT_SUPPORTED")

    def test_searchable_scan_masks_source_image_behind_translation(self):
        import pymupdf
        from Backend.application.read_service import read_document
        from Backend.application.write_service import write_model
        from Backend.domain.models.cache_item import TranslationStatus

        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "scan.pdf"
        self._make_scan(source, searchable=True)

        # The short translation leaves the end of the old line empty. Text
        # extraction alone cannot tell whether the image still shows English.
        tail = pymupdf.Rect(260, 90, 342, 103)
        with pymupdf.open(source) as doc:
            self.assertFalse(doc[1].get_pixmap(clip=tail).is_unicolor)

        project = read_document(source)["model"]
        file = next(iter(project.files.values()))
        self.assertEqual([item.source_text for item in file.items], [self._scan_line] * 2)
        for item in file.items:
            item.translated_text = "测试译文"
            item.translation_status = TranslationStatus.TRANSLATED

        result = write_model(project, {"output_dir": str(root / "out")})
        self.assertEqual(result["status"], "success", result["report"])
        with pymupdf.open(result["files"][0]["path"]) as doc:
            self.assertEqual(len(doc), 2)
            for page in doc:
                self.assertIn("测试译文", "".join(page.get_text().split()))
                self.assertTrue(page.get_pixmap(clip=tail).is_unicolor)

    def test_selected_pages_and_duplicate_paragraphs_round_trip(self):
        import pymupdf
        from Backend.application.read_service import read_document
        from Backend.application.write_service import write_model
        from Backend.domain.models.cache_item import TranslationStatus

        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "source.pdf"
        repeated = "The same paragraph appears on both pages."
        with pymupdf.open() as doc:
            for number in range(3):
                page = doc.new_page()
                page.insert_text((60, 120), repeated)
                page.insert_text((60, 300), f"Page number {number + 1}.")
            doc.save(source)

        project = read_document(source, {"pages": "2-3"})["model"]
        file = next(iter(project.files.values()))
        self.assertEqual([item.source_text for item in file.items],
                         [repeated, "Page number 2.", repeated, "Page number 3."])
        translations = ["第一处译文", "第二页", "另一处译文", "第三页"]
        for item, text in zip(file.items, translations):
            item.translated_text = text
            item.translation_status = TranslationStatus.TRANSLATED

        options = {"mode": "both", "output_dir": str(root / "out")}
        result = write_model(project, options)
        self.assertEqual(result["status"], "success", result["report"])
        self.assertEqual({entry["mode"] for entry in result["files"]}, {"translated", "bilingual"})
        for entry in result["files"]:
            with pymupdf.open(entry["path"]) as doc:
                self.assertEqual(len(doc), 3)
                self.assertIn(repeated, doc[0].get_text())
                for number in (1, 2):
                    text = doc[number].get_text()
                    self.assertIn(translations[2 * (number - 1)], text)
                    self.assertIn(translations[2 * number - 1], text)
                    self.assertEqual(repeated in text, entry["mode"] == "bilingual")

        file.extra["pdf"]["babeldoc_version"] = "0.6.4"
        result = write_model(project, {**options, "overwrite": True})
        self.assertEqual(result["report"]["errors"][0]["code"], "PDF_MAPPING_MISMATCH")
        self.assertEqual(result["files"], [])
