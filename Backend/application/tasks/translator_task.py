import re
import time
import itertools

from rich import box
from rich.table import Table
from rich.markup import escape

from Backend.core.base import Base
from Backend.core.log import LogMixin
from Backend.domain.models.cache_item import CacheItem, TranslationStatus
from Backend.domain.config.task_config import TaskConfig
from Backend.infrastructure.llm.llm_requester import LLMRequester
from Backend.domain.prompts.prompt_builder import PromptBuilder
from Backend.domain.prompts.prompt_builder_local import PromptBuilderLocal
from Backend.domain.prompts.prompt_builder_sakura import PromptBuilderSakura
from Backend.domain.responses.response_extractor import ResponseExtractor
from Backend.domain.responses.response_checker import ResponseChecker
from Backend.domain.text.text_normalizer import TextNormalizer
from Backend.domain.text.text_symbol_repair import TextSymbolRepair
from Backend.infrastructure.llm.request_limiter import RequestLimiter
from Backend.infrastructure.tokenizers.tokener import Tokener

from Backend.domain.text.text_processor import TextProcessor
from Backend.domain.translation_models import split_translation_text
from Backend.domain.text.epub_markup import (
    TOKEN_RE, EPUB_TOKEN_INSTRUCTION, validate_tokens,
)


class TranslatorTask(LogMixin, Base):

    def __init__(self, config: TaskConfig, request_limiter: RequestLimiter, source_lang, context=None) -> None:
        super().__init__()

        self.config = config
        self.adapter = getattr(config, "translation_adapter", None)
        self.context = context
        self.request_limiter = request_limiter
        self.text_normalizer = TextNormalizer()
        self.text_processor = TextProcessor(self.config) # 文本处理器
        self.text_symbol_repair = TextSymbolRepair()

        # 源语言对象
        self.source_lang = source_lang

        # 提示词与信息内容存储
        self.messages = []
        self.system_prompt = ""
        self.system_cache_prefix_len = 0

        # 输出日志存储
        self.extra_log = []
        # 前后缀处理信息存储
        self.prefix_codes = {}
        self.suffix_codes = {}
        # 占位符顺序存储结构
        self.placeholder_order = {}
        # 前后换行空格处理信息存储
        self.affix_whitespace_storage = {}

    @classmethod
    def translate_one(cls, config, limiter, source_lang, context, item, previous_items=()):
        """Run all parts of a dedicated model translation before committing the item."""
        task = cls(config, limiter, source_lang, context)
        task.set_items([item])
        task.set_previous_items(previous_items)
        task.prepare(config.target_platform)
        return task.start()


    # 设置缓存数据
    def set_items(self, items: list[CacheItem]) -> None:
        self.items = items

    # 设置上文数据
    def set_previous_items(self, previous_items: list[CacheItem]) -> None:
        self.previous_items = previous_items

    # 消息构建预处理
    def prepare(self, target_platform: str) -> None:

        # 生成上文文本列表
        self.previous_text_list = [v.source_text for v in self.previous_items]

        # 生成原文文本字典
        self.source_text_dict = {str(i): v.source_text for i, v in enumerate(self.items)}

        # 生成文本行数信息
        self.row_count = len(self.source_text_dict)

        # 文本规范化
        self.source_text_dict = self.text_normalizer.normalize_text_dict(self.source_text_dict)

        # 各种替换步骤，译前替换，提取首尾与占位中间代码
        self.source_text_dict, self.prefix_codes, self.suffix_codes, self.placeholder_order, self.affix_whitespace_storage = \
            self.text_processor.replace_all(
                self.config,
                self.source_lang, 
                self.source_text_dict
            )
        
        # Dedicated prompts are rendered per segment, after preprocessing. Never
        # append chat instructions (including the EPUB instruction) to the source.
        if self.adapter:
            if self.row_count != 1:
                raise ValueError("专用翻译模型每次仅支持一个文本条目")
            return

        # 生成请求指令
        if target_platform.startswith("sakura"):  # sakura接口的标签都是sakura开头
            self.messages, self.system_prompt, self.extra_log = PromptBuilderSakura.generate_prompt_sakura(
                self.config,
                self.source_text_dict,
                self.previous_text_list, 
                self.source_lang, 
            )
        elif target_platform.startswith("LocalLLM"): # localllm接口的标签都是LocalLLM开头
            self.messages, self.system_prompt, self.extra_log = PromptBuilderLocal.generate_prompt_LocalLLM(
                self.config,
                self.source_text_dict,
                self.previous_text_list,
                self.source_lang,
            )
        else:
            self.messages, self.system_prompt, self.extra_log = PromptBuilder.generate_prompt(
                self.config,
                self.source_text_dict,
                self.previous_text_list,
                self.source_lang,
            )
            # 系统提示词开头不随批次变化的长度，供 Claude 提示词缓存定位断点
            stable_system, _ = PromptBuilder.build_stable_system(self.config, self.source_lang)
            if self.system_prompt.startswith(stable_system):
                self.system_cache_prefix_len = len(stable_system)

        if any(TOKEN_RE.search(item.source_text) for item in self.items):
            self.system_prompt += "\n\n" + EPUB_TOKEN_INSTRUCTION

        # 预估 Token 消费
        self.request_tokens_consume = Tokener.calculate_tokens(self,self.messages,self.system_prompt,)


    # 启动任务
    def start(self) -> dict:
        return self.unit_translation_task()


    def _request(self, messages, system_prompt, tokens):
        started = time.monotonic()
        while True:
            # 检测是否收到停止翻译事件
            if self.context is not None and self.context.is_cancelled():
                raise InterruptedError("操作已取消")

            # 检查是否超时，超时则直接跳过当前任务，以避免死循环
            if time.monotonic() - started >= self.config.request_timeout:
                raise TimeoutError("等待请求限流超时")

            # 检查 RPM 和单次 token 上限，如果符合条件，则继续
            allowed = (self.request_limiter.token_limiter(tokens)
                       if self.config._auto_concurrency is not None
                       else self.request_limiter.check_limiter(tokens))
            if allowed:
                break

            # 如果以上条件都不符合，则间隔 1 秒再次检查
            if self.context is not None:
                self.context.cancel_event.wait(0.1)
            else:
                time.sleep(1)

        # 获取接口配置信息包
        platform_config = self.config.get_active_platform_configuration()
        if self.context is not None:
            platform_config["is_cancelled"] = self.context.is_cancelled
        platform_config["system_cache_prefix_len"] = self.system_cache_prefix_len

        # 发起请求
        return LLMRequester().sent_request(messages, system_prompt, platform_config)

    def _translate_plain_text(self, task_start_time):
        usage = {"request_count": 0, "prompt_tokens": 0, "completion_tokens": 0}

        def translate_part(part):
            if not part.strip():
                return part
            messages = self.adapter.messages(
                self.source_lang, self.config.target_language, part,
                config=self.config, previous=self.previous_text_list,
            )
            estimate = Tokener.calculate_tokens(self, messages, "")
            skip, _, content, prompt_tokens, completion_tokens = self._request(messages, "", estimate)
            usage["request_count"] += 1
            usage["prompt_tokens"] += prompt_tokens if prompt_tokens is not None else estimate
            usage["completion_tokens"] += completion_tokens or 0
            if self.context is not None and self.context.is_cancelled():
                raise InterruptedError("操作已取消")
            if skip or not content or not content.strip():
                raise ValueError("专用翻译请求失败或译文不完整")
            # restore_all associates whitespace and markup with physical lines.
            # If a model merged them, translate each line once before giving up.
            if part.strip().count("\n") != content.strip().count("\n"):
                if "\n" not in part.strip():
                    raise ValueError("专用翻译模型返回了多余的换行")
                return "\n".join(translate_part(line) for line in part.split("\n"))
            prefix = part[:len(part) - len(part.lstrip())]
            suffix = part[len(part.rstrip()):]
            return prefix + content.strip() + suffix

        try:
            parts = split_translation_text(self.source_text_dict["0"], self.adapter.max_source_bytes)
            content = "".join(translate_part(part) for part in parts)
        except (ValueError, TimeoutError, InterruptedError) as error:
            return {**usage, "check_result": False, "row_count": 0, "error": str(error),
                    "cancelled": isinstance(error, InterruptedError)}
        result = self._finish_translation(task_start_time, "", content, usage["prompt_tokens"],
                                          usage["completion_tokens"], {"0": content})
        return {**result, **usage}

    def unit_translation_task(self) -> dict:
        task_start_time = time.time()
        if self.adapter:
            return self._translate_plain_text(task_start_time)
        try:
            skip, response_think, response_content, prompt_tokens, completion_tokens = self._request(
                self.messages, self.system_prompt, self.request_tokens_consume,
            )
        except (InterruptedError, TimeoutError) as error:
            return {"check_result": False, "row_count": 0, "error": str(error),
                    "cancelled": isinstance(error, InterruptedError)}

        # 如果请求结果标记为 skip，即有运行错误发生，则直接返回错误信息，停止后续任务
        if skip == True:
            return {
                "check_result": False,
                "row_count": 0,
                "prompt_tokens": self.request_tokens_consume,
                "completion_tokens": 0,
                "error": "模型请求失败",
            }

        # 返空判断
        if response_content is None or not response_content.strip():
            error = "API请求错误，模型回复内容为空，将在下一轮次重试"
            self.print(
                self.generate_log_table(
                    *self.generate_log_rows(
                        error,
                        task_start_time,
                        prompt_tokens if prompt_tokens is not None else self.request_tokens_consume,
                        0,
                        [],  
                        [], 
                        []   
                    )
                )
            )
            return {
                "check_result": False,
                "row_count": 0,
                "prompt_tokens": self.request_tokens_consume,
                "completion_tokens": 0,
                "error": "模型回复内容为空",
            }         

        # 提取回复内容
        response_dict = ResponseExtractor.text_extraction(self, self.source_text_dict, response_content)
        return self._finish_translation(task_start_time, response_think, response_content,
                                        prompt_tokens, completion_tokens, response_dict)

    def _finish_translation(self, task_start_time, response_think, response_content,
                            prompt_tokens, completion_tokens, response_dict):
        # Alignment is a batch invariant; semantic failures belong to an item.
        batch_error, item_errors = ResponseChecker.check_response_items(
            self.config, self.placeholder_order, response_content,
            response_dict, self.source_text_dict, self.source_lang,
            plain_text=bool(self.adapter),
        )
        if not self.adapter:
            response_dict = (ResponseExtractor.remove_numbered_prefix(self, response_dict)
                             if isinstance(response_dict, dict) else {})
        accepted = {}
        if not batch_error:
            for index, item in enumerate(self.items):
                key = str(index)
                if key in item_errors:
                    continue
                try:
                    restored = self.text_processor.restore_all(
                        self.config, {key: response_dict[key]}, self.prefix_codes, self.suffix_codes,
                        self.placeholder_order, self.affix_whitespace_storage,
                    )
                    restored = self.text_symbol_repair.repair_response_dict(self.config, restored)
                    response = self.text_symbol_repair.repair_text(self.config, item.source_text, restored[key])
                    if not isinstance(response, str) or not response.strip():
                        item_errors[key] = "【译文为空】 - 后处理后未获得有效译文"
                    elif not validate_tokens(item.source_text, response):
                        item_errors[key] = "【EPUB 注释】 - 后处理后的链接标记不完整，将重新翻译"
                    else:
                        accepted[key] = response
                except Exception as error:
                    from Backend.core.log_system import redact
                    item_errors[key] = "【后处理失败】 - " + redact(str(error))

        # Commit only independently validated items. Existing batching selects
        # UNTRANSLATED items, so later rounds retry just the rejected ones.
        for key, response in accepted.items():
            item = self.items[int(key)]
            with item.atomic_scope():
                item.model = self.config.model
                item.translated_text = response
                item.translation_status = TranslationStatus.TRANSLATED

        check_result = not batch_error and not item_errors
        error_content = batch_error or next(iter(item_errors.values()), "")
        if response_think:
            self.extra_log.append("模型思考内容：\n" + response_think)
        self.extra_log.append("模型回复内容：\n" + response_content)
        log_error = ""
        if not check_result:
            log_error = (f"已保留 {len(accepted)}/{self.row_count} 项有效译文，"
                         f"其余将在下一轮次重试 - {error_content}")
        self.print(self.generate_log_table(*self.generate_log_rows(
            log_error, task_start_time, prompt_tokens, completion_tokens,
            self.source_text_dict.values(), response_dict.values(), self.extra_log,
        )))
        result = {
            "check_result": check_result,
            "row_count": len(accepted),
            # A rejected/partial response was still billed by the provider.
            "prompt_tokens": prompt_tokens if prompt_tokens is not None else self.request_tokens_consume,
            "completion_tokens": completion_tokens if completion_tokens is not None else 0,
        }
        if not check_result:
            result["error"] = error_content
            result["item_errors"] = {
                item.item_id: batch_error or item_errors[str(index)]
                for index, item in enumerate(self.items)
                if batch_error or str(index) in item_errors
            }
        return result


    # 生成日志行
    def generate_log_rows(self, error: str, start_time: int, prompt_tokens: int, completion_tokens: int, source: list[str], translated: list[str], extra_log: list[str]) -> tuple[list[str], bool]:
        rows = []

        if error != "":
            rows.append(error)
        else:
            rows.append(
                f"任务耗时 {(time.time() - start_time):.2f} 秒，"
                + f"文本行数 {len(source)} 行，提示消耗 {prompt_tokens} Tokens，补全消耗 {completion_tokens} Tokens"
            )

        # 添加额外日志
        for v in extra_log:
            rows.append(v.strip())

        # 原文译文对比
        pair = ""
        # 修复变量名冲突问题，将循环变量改为 s 和 t
        for idx, (s, t) in enumerate(itertools.zip_longest(source, translated, fillvalue=""), 1):
            pair += f"\n"
            # 处理原文和译文的换行，分割成多行
            s_lines = s.split('\n') if s is not None else ['']
            t_lines = t.split('\n') if t is not None else ['']
            # 逐行对比，确保对齐
            for s_line, t_line in itertools.zip_longest(s_lines, t_lines, fillvalue=""):
                pair += f"{s_line} [bright_blue]-->[/] {t_line}\n"
        
        rows.append(pair.strip())

        return rows, error == ""

    # 生成日志表格
    def generate_log_table(self, rows: list, success: bool) -> Table:
        table = Table(
            box = box.ASCII2,
            expand = True,
            title = " ",
            caption = " ",
            highlight = True,
            show_lines = True,
            show_header = False,
            show_footer = False,
            collapse_padding = True,
            border_style = "green" if success else "red",
        )
        table.add_column("", style = "white", ratio = 1, overflow = "fold")

        for row in rows:
            if isinstance(row, str):
                table.add_row(escape(row, re.compile(r"(\\*)(\[(?!bright_blue\]|\/\])[a-z#/@][^[]*?)").sub)) # 修复rich table不显示[]内容问题
            else:
                table.add_row(*row)

        return table
