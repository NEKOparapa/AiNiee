"""Translation-only models. A preset chooses the adapter independently of the server's model ID."""
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

import langcodes

from Backend.domain.languages import map_language_name_to_code
from Backend.domain.prompts import hy_mt3
from Backend.domain.text.epub_markup import TOKEN_RE


@dataclass(frozen=True)
class TranslationAdapter:
    build_prompt: Callable[..., str]
    stop: tuple[str, ...]
    max_source_bytes: int
    max_output_tokens: int
    request_format: Literal["completions", "chat"] = "completions"
    supports_context: bool = False
    sampling_params: Callable[[str], dict] | None = None

    def messages(self, source: str, target: str, text: str, *, config=None, previous=()) -> list[dict]:
        prompt = self.build_prompt(source, target, text, config=config, previous=previous)
        return [{"role": "user", "content": prompt}]

    def clean_output(self, text: str) -> str:
        for marker in self.stop:
            text = text.partition(marker)[0]
        return text.replace("\r\n", "\n").replace("\r", "\n").strip()


@lru_cache(maxsize=256)
def _gemma_language(value: str) -> tuple[str, str]:
    code = map_language_name_to_code(value).replace("_", "-")
    if code in ("auto", "un", "und", ""):
        raise ValueError("TranslateGemma 无法确定原文语言，请手动指定源语言。")
    lang = langcodes.Language.get(code)
    if lang.language == "zh":
        traditional = lang.script == "Hant" or (not lang.script and lang.territory in ("TW", "HK", "MO"))
        return "Chinese", "zh-Hant" if traditional else "zh-Hans"
    # Use the base ISO code for regional variants, e.g. ja-JP -> ja.
    base = lang.language
    if not base or len(base) != 2 or not langcodes.tag_is_valid(base):
        raise ValueError(f"TranslateGemma 不支持语言代码 {value}，请检查语言设置。")
    return langcodes.Language.get(base).display_name("en"), base


def _gemma_prompt(source: str, target: str, text: str, **_) -> str:
    """Text branch of TranslateGemma's chat_template.jinja. The tokenizer adds BOS."""
    src, src_code = _gemma_language(source)
    dst, dst_code = _gemma_language(target)
    return (
        f"<start_of_turn>user\nYou are a professional {src} ({src_code}) to {dst} ({dst_code}) translator. "
        f"Your goal is to accurately convey the meaning and nuances of the original {src} text while "
        f"adhering to {dst} grammar, vocabulary, and cultural sensitivities.\n"
        f"Produce only the {dst} translation, without any additional explanations or commentary. "
        f"Please translate the following {src} text into {dst}:\n\n\n"
        f"{text.strip()}<end_of_turn>\n<start_of_turn>model\n"
    )


TRANSLATION_ADAPTERS = {
    # Leave room for TranslateGemma's rendered template within the 2K input and 4K NPU context.
    "translategemma": TranslationAdapter(
        build_prompt=_gemma_prompt, stop=("<end_of_turn>", "<eos>"),
        max_source_bytes=1536, max_output_tokens=1800,
    ),
    "hy_mt3": TranslationAdapter(
        build_prompt=hy_mt3.build_prompt, stop=(), max_source_bytes=4096, max_output_tokens=4096,
        request_format="chat", supports_context=True, sampling_params=hy_mt3.sampling_params,
    ),
}


def translation_adapter_for(platform: dict) -> TranslationAdapter | None:
    key = platform.get("translation_adapter")
    if not key and platform.get("group") != "translation":
        return None
    if key not in TRANSLATION_ADAPTERS:
        raise ValueError(f"未知的专用翻译模型适配器：{key}")
    return TRANSLATION_ADAPTERS[key]


_UNIT = re.compile(rf"{TOKEN_RE.pattern}|\[P\d+\]|.", re.DOTALL)


def split_translation_text(text: str, limit: int) -> Iterator[str]:
    """Prefer sentence/word boundaries. Never cut a placeholder or a Unicode code point."""
    if len(text.encode("utf-8")) <= limit:
        yield text
        return
    start = size = boundary = 0
    for match in _UNIT.finditer(text):
        unit = match.group()
        width = len(unit.encode("utf-8"))
        if width > limit:
            raise ValueError("单个占位符超出专用翻译模型的输入限制")
        # After cutting at a word boundary the remaining word and a long
        # placeholder may still need a second cut before the placeholder.
        while size + width > limit:
            end = boundary if boundary > start else match.start()
            yield text[start:end]
            start = end
            size = len(text[start:match.start()].encode("utf-8"))
        size += width
        if unit.isspace() or unit in "。！？.!?；;":
            boundary = match.end()
    if start < len(text):
        yield text[start:]
