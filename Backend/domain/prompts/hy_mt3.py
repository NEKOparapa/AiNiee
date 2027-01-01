"""Hy-MT3 text translation, following Tencent-Hunyuan/Hy-MT3's README_CN.md."""
import re
from functools import lru_cache

import langcodes

from Backend.domain.languages import map_language_name_to_code, pair, pair_en
from Backend.domain.prompts.glossary_helper import GlossaryHelper
from Backend.domain.text.epub_markup import TOKEN_RE


def sampling_params(model: str) -> dict:
    """Use the published size-specific defaults even for quantized model IDs."""
    if re.search(r"30b[-_. ]?a3b", model, re.I):
        return {"top_p": 1.0, "top_k": -1, "repetition_penalty": 1.0}
    if re.search(r"(?:1[._]8|(?<!\d)7)b", model, re.I):
        return {"top_p": 0.6, "top_k": 20, "repetition_penalty": 1.05}
    # Hosted endpoints and custom aliases may only accept standard OpenAI fields.
    return {"top_p": 0.6}


@lru_cache(maxsize=256)
def _target_name(target: str, chinese: bool) -> str:
    names = pair if chinese else pair_en
    if target in names:
        return names[target]
    code = map_language_name_to_code(target)
    if code in ("auto", "un", "und", "") or not langcodes.tag_is_valid(code):
        raise ValueError("Hy-MT3 需要指定有效的目标语言。")
    lang = langcodes.Language.get(code)
    if lang.language == "zh":
        traditional = lang.script == "Hant" or (not lang.script and lang.territory in ("TW", "HK", "MO"))
        return names["chinese_traditional" if traditional else "chinese_simplified"]
    return lang.display_name("zh-Hans" if chinese else "en")


def _is_chinese(value: str) -> bool:
    return map_language_name_to_code(value).replace("_", "-").split("-")[0].lower() == "zh"


def _terms(config, text: str, chinese: bool) -> list[str]:
    """Prefer explicit glossary entries to project term and character suggestions."""
    rows = GlossaryHelper.collect_matched_table_rows(config, {"0": text})
    project_rows = [
        {"src": row["source"], "dst": row["recommended_translation"]}
        for field in ("project_terms_data", "project_characters_data")
        for row in getattr(config, field, ())
        if row.get("source") and row.get("recommended_translation")
    ]
    rows.extend(GlossaryHelper.collect_matched_rows(project_rows, {"0": text}))
    result = []
    seen = set()
    budget = 2048
    for row in rows:
        src, dst = row["src"].strip(), row.get("dst", "").strip()
        if not src or not dst or src in seen:
            continue
        line = f"{src} 翻译成 {dst}" if chinese else f"{src} translates to {dst}"
        if len(line) <= budget:
            result.append(line)
            seen.add(src)
            budget -= len(line)
    return result


def build_prompt(source: str, target: str, text: str, *, config=None, previous=()) -> str:
    # The default instruction only needs the target, even when detection returns "un".
    chinese = _is_chinese(source) or _is_chinese(target)
    name = _target_name(target, chinese)
    lines = []
    if config is not None:
        terms = _terms(config, text, chinese)
        if terms:
            lines.append("参考下面的翻译：" if chinese else "Reference the following translations:")
            lines.extend(terms)
        if getattr(config, "writing_style_switch", False):
            style = (getattr(config, "writing_style_content", "") or "").strip()[:1024]
            if style:
                lines.append(f"翻译风格：{style}" if chinese else f"Translation style: {style}")
    context = "\n".join(previous)[-2048:].strip()
    if context:
        lines.extend(("〖背景信息〗" if chinese else "[Background Information]", context))
    if "\n" in text or TOKEN_RE.search(text) or re.search(r"\[P\d+\]|%\w|\{[^{}\n]+\}|</?\w+[^>]*>", text):
        lines.append("保留原文的换行、标签、变量和占位符，数量和顺序不变。" if chinese else
                     "Keep line breaks, tags, variables and placeholders unchanged and in the same order.")
    if context:
        lines.append(f"请结合背景信息将以下文本翻译为{name}，仅输出待翻译文本的译文。\n〖待翻译文本〗" if chinese else
                     f"Use the background information to translate the following text into {name}. "
                     "Output only the translation of the source text.\n[Source Text]")
    else:
        lines.append(f"将以下文本翻译为{name}，注意只需要输出翻译后的结果，不要额外解释：" if chinese else
                     f"Translate the following text into {name}. Output only the translation without explanation:")
    return "\n".join(lines) + "\n\n" + text.strip()
