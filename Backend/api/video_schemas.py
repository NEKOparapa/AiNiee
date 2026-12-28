"""Video contracts reuse ASR, translation and subtitle options."""
from Backend.api.audio_schemas import AudioReadRequest, AudioTranslateRequest, AudioTranslateResponse, SubtitleOptions


class VideoReadRequest(AudioReadRequest):
    pass


class VideoSubtitleOptions(SubtitleOptions):
    pass


class VideoTranslateRequest(AudioTranslateRequest):
    output: VideoSubtitleOptions


class VideoTranslateResponse(AudioTranslateResponse):
    pass
