import unittest

from Backend.api.audio_schemas import SubtitleOptions
from Backend.api.video_schemas import VideoSubtitleOptions
from Backend.application.video_translation_service import video_subtitle_options
from Backend.core.config import config_snapshot
from Backend.domain.config.media_task_config import migrate_media_task_settings
from Backend.infrastructure.config.defaults import get_default_section
from Frontend.core.media_task_config import read_media_export_settings


class SubtitleDefaultsTest(unittest.TestCase):
    def test_missing_mode_defaults_to_translation_only(self):
        for kind, options in (("audio", SubtitleOptions), ("video", VideoSubtitleOptions)):
            with self.subTest(kind=kind):
                key = f"{kind}_translation_settings"
                defaults = get_default_section(f"{kind.title()}TranslationSettingsPage")
                self.assertEqual(defaults[key]["export"]["mode"], "translated")
                self.assertEqual(options(output_dir=".").mode, "translated")
                config = {key: {"export": {"format": "vtt"}}}
                self.assertEqual(read_media_export_settings(config, kind)["mode"], "translated")
                migrate_media_task_settings(config)
                self.assertEqual(config[key]["export"]["mode"], "translated")
                self.assertEqual(config[key]["export"]["format"], "vtt")
        with config_snapshot({}):
            self.assertEqual(video_subtitle_options({})["mode"], "translated")

    def test_saved_modes_and_explicit_overrides_take_precedence(self):
        config = {
            "audio_translation_settings": {"export": {"mode": "source"}},
            "video_translation_settings": {"export": {"mode": "bilingual"}},
        }
        migrate_media_task_settings(config)
        self.assertEqual(read_media_export_settings(config, "audio")["mode"], "source")
        self.assertEqual(read_media_export_settings(config, "video")["mode"], "bilingual")
        with config_snapshot(config):
            self.assertEqual(video_subtitle_options({})["mode"], "bilingual")
            self.assertEqual(video_subtitle_options({"mode": "source"})["mode"], "source")
