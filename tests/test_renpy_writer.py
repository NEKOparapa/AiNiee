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

    def test_preserves_trailing_say_arguments_with_quoted_strings(self):
        self.assert_export(
            'catgb "So you do have a heart." (800, 350, "bottomLeft")',
            "[catgb]原来你还是有心的。",
            'catgb "原来你还是有心的。" (800, 350, "bottomLeft")',
        )
        self.assert_export(
            'catgb "[mainc], you\'re here." (600, 400, "topRight")',
            "［catgb］[mainc]，你来了。",
            'catgb "[mainc]，你来了。" (600, 400, "topRight")',
        )
        self.assert_export(
            '"Narration bubble." (100, 800, "bottomLeft")',
            "旁白气泡。",
            '"旁白气泡。" (100, 800, "bottomLeft")',
        )

    def test_translates_speaker_name_with_trailing_say_clauses(self):
        self.assert_export(
            'Character("c", color="#ffffff") "Hello!" (800, 350, "bottomLeft")',
            "［小猫］你好！",
            'Character("小猫", color="#ffffff") "你好！" (800, 350, "bottomLeft")',
        )
        self.assert_export(
            '"Prince Silentwalker" "Good." with Fade(0.5, 0.0, 0.5, color="#000") nointeract',
            "［静行王子］很好。",
            '"静行王子" "很好。" with Fade(0.5, 0.0, 0.5, color="#000") nointeract',
        )
        self.assert_export(
            'scottb "Wait!" id "forestcat_01" # inline note',
            "[scottb]等等！",
            'scottb "等等！" id "forestcat_01" # inline note',
        )

    def test_supports_unescaped_inner_quotes_and_escaped_quotes(self):
        self.assert_export(
            'tag "\\"yyy\\"" (800, 350, "bottomLeft")',
            '[tag]\\"译文\\"',
            'tag "\\"译文\\"" (800, 350, "bottomLeft")',
        )
        self.assert_export(
            '"Text with "quotes" inside"',
            '带"引号"的文本',
            '"带\\"引号\\"的文本"',
        )
        self.assert_export(
            'tag ""yyy",yyy"yyy""',
            '[tag]"甲",乙"丙"',
            'tag "\\"甲\\",乙\\"丙\\""',
        )

    def test_exports_old_new_strings_with_empty_new(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "strings.rpy", root / "translated.rpy"
            source.write_text(
                'translate chinese strings:\n\n'
                '    # game/beginforestcat.rpy:151\n'
                '    old "I\'m not cleaning your litter box."\n'
                '    new ""\n',
                encoding="utf-8",
            )
            reader = RenpyReader(InputConfig(root))
            cache_file = reader.on_read_source(source, PreReadMetadata())
            item, = cache_file.items
            self.assertEqual(item.source_text, "I'm not cleaning your litter box.")
            item.translated_text = "我才不给你清理猫砂盆。"
            item.translation_status = TranslationStatus.TRANSLATED
            RenpyWriter(OutputConfig()).write_translated_file(output, cache_file, source)
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                'translate chinese strings:\n\n'
                '    # game/beginforestcat.rpy:151\n'
                '    old "I\'m not cleaning your litter box."\n'
                '    new "我才不给你清理猫砂盆。"\n',
            )

    def test_handles_utf8_bom_on_first_line(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "bom.rpy", root / "translated.rpy"
            source.write_text(
                '\ufeff    # catgb "Perfect." (600, 400, "topRight")\n'
                '    catgb "Perfect." (600, 400, "topRight")\n',
                encoding="utf-8",
            )
            reader = RenpyReader(InputConfig(root))
            cache_file = reader.on_read_source(source, PreReadMetadata())
            item, = cache_file.items
            item.translated_text = "[catgb]太好了。"
            item.translation_status = TranslationStatus.TRANSLATED
            RenpyWriter(OutputConfig()).write_translated_file(output, cache_file, source)
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                '\ufeff    # catgb "Perfect." (600, 400, "topRight")\n'
                '    catgb "太好了。" (600, 400, "topRight")\n',
            )

