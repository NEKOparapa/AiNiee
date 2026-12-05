"""Entry point for the independently frozen backend executable."""
import multiprocessing
import sys


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if sys.argv[1:] == ["--check-media-tools"]:
        import json
        from Backend.core.media_tools_check import check_bundled_media_tools
        try:
            result = check_bundled_media_tools()
        except Exception as error:
            if sys.stderr is not None:
                print(f"Bundled media tool check failed: {error}", file=sys.stderr)
            sys.exit(1)
        if sys.stdout is not None:
            print(json.dumps(result))
    elif sys.argv[1:] == ["--check-language-detector"]:
        from Backend.infrastructure.files.readers.reader_util import close_lang_detector, get_lang_detector

        detector = get_lang_detector()
        try:
            result = detector.detect("This sentence is written in English.")
            if not result.detections or result.detections[0].language_code != "en":
                raise RuntimeError(f"Unexpected MediaPipe language detection result: {result}")
        finally:
            close_lang_detector()
    elif sys.argv[1:] == ["--check-pdf-runtime"]:
        from importlib.metadata import version
        from pathlib import Path
        from tempfile import TemporaryDirectory

        if sys.stdout is not None:
            print(f"Checking PDF runtime with BabelDOC {version('babeldoc')}", flush=True)
        # Load the application's PDF adapter and the layout model's dependencies.
        from Backend.infrastructure.files.accessors.babeldoc_pdf_accessor import BabeldocPdfAccessor
        from babeldoc.docvision.doclayout import OnnxModel
        from babeldoc._rust_il import parse_prepared_pdf
        import pymupdf

        with TemporaryDirectory(prefix="ainiee pdf check ") as working:
            sample = Path(working) / "sample.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((72, 72), "AiNiee PDF check")
                pdf.save(sample)
            if parse_prepared_pdf(str(sample)).page_count != 1:
                raise RuntimeError("BabelDOC could not parse the one-page PDF sample")
    else:
        from Backend.__main__ import main
        main()
