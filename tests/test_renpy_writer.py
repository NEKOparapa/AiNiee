from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Backend.domain.models.cache_item import TranslationStatus
from Backend.infrastructure.files.readers.base_reader import InputConfig, PreReadMetadata
from Backend.infrastructure.files.readers.renpy_reader import RenpyReader
from Backend.infrastructure.files.writers.base_writer import OutputConfig
from Backend.infrastructure.files.writers.renpy_writer import RenpyWriter


class RenpyWriterTest(unittest.TestCase):
    def assert_export(self, source_line, translated_text, expected_line):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "script.rpy", root / "translated.rpy"
            comment = f"    # {source_line}\n"
            source.write_text(f"{comment}    {source_line}\n", encoding="utf-8")
            reader = RenpyReader(InputConfig(root))
            cache_file = reader.on_read_source(source, PreReadMetadata())
            item, = cache_file.items
            item.translated_text = translated_text
            item.translation_status = TranslationStatus.TRANSLATED
            RenpyWriter(OutputConfig()).write_translated_file(output, cache_file, source)
            self.assertEqual(output.read_text(encoding="utf-8"), f"{comment}    {expected_line}\n")

    def test_strips_speaker_prefix_but_preserves_code_tag(self):
        for prefix in ("［艾玛开心］", "[艾玛开心]", "【艾玛开心】"):
            with self.subTest(prefix=prefix):
                self.assert_export('e happy "Getting some cardio in? Hehe!"',
                                   prefix + "在做有氧运动呢？嘿嘿！", 'e happy "在做有氧运动呢？嘿嘿！"')

    def test_translates_display_name_with_interpolation(self):
        self.assert_export('Character("Captain [player!t]") "Hello!"',
                           "［队长 [player!t]］你好！", 'Character("队长 [player!t]") "你好！"')

    def test_restores_dialogue_variable_when_speaker_prefix_is_absent(self):
        self.assert_export('l talk "Where\'s [mc]?"', "［mc］在哪？", 'l talk "[mc]在哪？"')
        self.assert_export('e happy "[mc]! There you are!"', "[mc]！你在这里！", 'e happy "[mc]！你在这里！"')

    def test_speaker_and_dialogue_variable_can_have_the_same_name(self):
        self.assert_export('mc "Call me [mc]."', "［mc］叫我[mc]。", 'mc "叫我[mc]。"')

    def test_preserves_literal_fullwidth_brackets_in_dialogue(self):
        self.assert_export('"［警报］Run!"', "［警报］快跑！", '"［警报］快跑！"')
        self.assert_export('e happy "［警报］Run!"', "［警报］快跑！", 'e happy "［警报］快跑！"')

    def test_keeps_original_line_for_malformed_speaker_prefix(self):
        for translation in ("［］你好！", "［艾玛你好！"):
            with self.subTest(translation=translation):
                self.assert_export('e happy "Hello!"', translation, 'e happy "Hello!"')
