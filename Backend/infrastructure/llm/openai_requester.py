from Backend.core.base import Base
from Backend.domain.config.request_defaults import REQUEST_TIMEOUT_SECONDS
from Backend.infrastructure.llm.request_control import request_cancelled
from Backend.core.log import LogMixin
from Backend.infrastructure.llm.llm_client_factory import LLMClientFactory

import copy
import json
from urllib.parse import urlsplit
from openai.types.chat import ChatCompletion


# 接口请求器
class OpenaiRequester(LogMixin, Base):
    def __init__(self) -> None:
        pass

    # 识别火山方舟接口，并映射该平台的思考参数；非火山接口返回 None
    def _apply_volcengine_thinking_params(
        self,
        base_params: dict,
        platform_config: dict,
    ) -> dict | None:
        target_platform = str(
            platform_config.get("target_platform") or platform_config.get("tag") or ""
        ).lower()
        api_url = str(platform_config.get("api_url") or "").lower()
        is_volcengine = (
            target_platform.startswith("volcengine")
            or "volces.com" in api_url
            or "volcengine" in api_url
        )
        if not is_volcengine:
            return None

        params = copy.deepcopy(base_params)
        raw_extra_body = params.get("extra_body", {})
        extra_body = (
            copy.deepcopy(raw_extra_body)
            if isinstance(raw_extra_body, dict)
            else {}
        )
        params["extra_body"] = extra_body

        think_switch = bool(platform_config.get("think_switch"))
        think_depth = platform_config.get("think_depth") or "medium"
        valid_efforts = {"low", "medium", "high", "xhigh", "max"}
        reasoning_effort = think_depth if think_depth in valid_efforts else "medium"

        raw_thinking = extra_body.get("thinking", {})
        thinking = copy.deepcopy(raw_thinking) if isinstance(raw_thinking, dict) else {}
        thinking["type"] = "enabled" if think_switch else "disabled"
        extra_body["thinking"] = thinking

        # 清理自定义请求体或调用方遗留的同名字段，避免与界面设置冲突。
        params.pop("reasoning_effort", None)
        extra_body.pop("reasoning_effort", None)
        if think_switch:
            params["reasoning_effort"] = reasoning_effort

        return params

    # 根据 OpenAI 兼容平台的差异，按需添加各自支持的思考参数
    def apply_platform_thinking_params(self, base_params: dict, platform_config: dict) -> dict:
        volcengine_params = self._apply_volcengine_thinking_params(base_params, platform_config)
        if volcengine_params is not None:
            return volcengine_params

        params = copy.deepcopy(base_params)

        target_platform = str(
            platform_config.get("target_platform") or platform_config.get("tag") or ""
        ).lower()
        api_url = str(platform_config.get("api_url") or "").strip().lower()
        try:
            parsed_api_url = (
                urlsplit(api_url if "://" in api_url else f"https://{api_url}")
                if api_url
                else None
            )
            api_host = (parsed_api_url.hostname or "").lower() if parsed_api_url else ""
        except ValueError:
            api_host = ""
        model_name = str(platform_config.get("model_name") or params.get("model") or "")
        model_name_lower = model_name.lower()
        think_depth = platform_config.get("think_depth") or "medium"

        # extra_body 中可能已有用户自定义参数，这里复制后再合并平台专用字段
        raw_extra_body = params.get("extra_body", {})
        extra_body = copy.deepcopy(raw_extra_body) if isinstance(raw_extra_body, dict) else {}
        params["extra_body"] = extra_body

        is_openai = target_platform.startswith("openai") or "api.openai.com" in api_url
        is_deepseek = target_platform.startswith("deepseek") or "api.deepseek.com" in api_url
        is_xai = target_platform.startswith("xai") or "api.x.ai" in api_url
        is_zhipu = target_platform.startswith("zhipu") or "bigmodel.cn" in api_url
        is_dashscope = (
            target_platform.startswith("dashscope")
            or "dashscope.aliyuncs.com" in api_url
            or "bailian" in api_url
            or ("aliyuncs.com" in api_url and "compatible-mode" in api_url)
        )
        is_bf16 = (
            target_platform == "bf16"
            or target_platform.startswith("bf16_")
            or api_host == "api.bf16.ai"
        )

        # Grok 4.6 的推理无法关闭，始终按界面强度发送 reasoning_effort。
        if is_xai:
            xai_effort = think_depth if think_depth in {"low", "medium", "high", "xhigh"} else "xhigh"
            params["reasoning_effort"] = xai_effort
            return params

        # 关闭开关时，对默认启用思考的平台显式发送禁用参数。
        if not platform_config.get("think_switch"):
            if is_openai and model_name_lower.startswith("gpt-5.6"):
                params["reasoning_effort"] = "none"
            elif is_deepseek:
                extra_body["thinking"] = {"type": "disabled"}
            elif is_zhipu and model_name_lower.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")):
                extra_body["thinking"] = {"type": "disabled"}
            elif is_dashscope and model_name_lower.startswith("qwen3"):
                extra_body["enable_thinking"] = False
            elif is_bf16:
                extra_body.pop("reasoning_effort", None)
                params["reasoning_effort"] = "none"
            return params

        # 如果是OpenAI 平台----
        if is_openai:
            # 推理模型使用顶层 reasoning_effort，普通模型不传该字段
            if model_name_lower.startswith(("o1", "o3", "o4", "gpt-5")):
                valid_efforts = {"low", "medium", "high", "xhigh", "max"}
                params["reasoning_effort"] = think_depth if think_depth in valid_efforts else "medium"
                # 新一代推理模型开启 reasoning 时不发送采样温度。
                params.pop("temperature", None)
            return params

        # 如果是DeepSeek 平台----
        if is_deepseek:
            # 使用顶层 reasoning_effort；low/medium/high 统一映射为 high，xhigh 映射为 max
            deepseek_effort = "max" if think_depth in {"xhigh", "max"} else "high"
            params["reasoning_effort"] = deepseek_effort
            extra_body["thinking"] = {"type": "enabled"}
            return params

        # 如果是智谱平台---- 
        if is_zhipu:

            # GLM 新系列支持 extra_body.thinking，旧模型保持默认参数
            if model_name_lower.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")):
                extra_body["thinking"] = {"type": "enabled"}
            if model_name_lower.startswith("glm-5.2"):
                valid_efforts = {"low", "medium", "high", "xhigh", "max"}
                params["reasoning_effort"] = think_depth if think_depth in valid_efforts else "high"
            return params

        # 如果是阿里百炼平台----
        if is_dashscope:
            
            # 兼容模式使用 enable_thinking，并可选传入 thinking_budget
            extra_body["enable_thinking"] = True
            try:
                thinking_budget = int(platform_config.get("thinking_budget"))
            except (TypeError, ValueError):
                thinking_budget = None
            if thinking_budget is not None and thinking_budget >= 0:
                extra_body["thinking_budget"] = thinking_budget
            return params

        # 如果是 bf16.ai 平台----
        if is_bf16:
            extra_body.pop("reasoning_effort", None)
            valid_efforts = {"low", "medium", "high", "xhigh", "max"}
            params["reasoning_effort"] = think_depth if think_depth in valid_efforts else "medium"
            return params

        # 如果是其他平台----
        params["reasoning_effort"] = think_depth

        # 返回最终参数，包含原有参数和根据平台规则添加的思考相关参数
        return params

    # 手动解析SSE流式响应，合并为完整的ChatCompletion结果
    def _parse_sse_response(self, raw_text: str) -> tuple[str, str, int, int]:
        """
        解析SSE格式的流式响应，将多个chunk合并为完整结果。
        返回: (response_think, response_content, prompt_tokens, completion_tokens)
        """
        response_content = ""
        response_think = ""
        prompt_tokens = 0
        completion_tokens = 0

        for line in raw_text.splitlines():
            # 跳过空行和非data行（如 event:、id:、retry:）
            if not line.startswith("data:"):
                continue

            data_str = line[5:].strip()

            if data_str == "[DONE]":
                break

            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            # 提取 delta 中的内容
            choices = chunk.get("choices")
            if choices:
                delta = choices[0].get("delta", {})
                if delta.get("content"):
                    response_content += delta["content"]
                if delta.get("reasoning_content"):
                    response_think += delta["reasoning_content"]

            # 提取 usage 信息（通常在最后一个 chunk）
            usage = chunk.get("usage")
            if usage:
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)

        return response_think, response_content, prompt_tokens, completion_tokens

    # 从响应中提取内容和token消耗
    def _extract_from_completion(self, response: ChatCompletion) -> tuple[str, str, int, int]:
        """
        从ChatCompletion对象中提取内容。
        返回: (response_think, response_content, prompt_tokens, completion_tokens)
        """
        message = response.choices[0].message

        # 自适应提取推理过程
        if "</think>" in message.content:
            splited = message.content.split("</think>")
            response_think = splited[0].removeprefix("<think>").replace("\n\n", "\n")
            response_content = splited[-1]
        else:
            try:
                response_think = message.reasoning_content
                if not response_think:
                    response_think = ""
            except Exception:
                response_think = ""
            response_content = message.content

        # 获取token消耗
        try:
            prompt_tokens = int(response.usage.prompt_tokens)
        except Exception:
            prompt_tokens = 0
        try:
            completion_tokens = int(response.usage.completion_tokens)
        except Exception:
            completion_tokens = 0

        return response_think, response_content, prompt_tokens, completion_tokens

    # 发起请求
    def request_openai(self, messages, system_prompt, platform_config) -> tuple[bool, str, str, int, int]:
        try:
            # 获取具体配置
            model_name = platform_config.get("model_name")
            request_timeout = platform_config.get("request_timeout", REQUEST_TIMEOUT_SECONDS)
            temperature = platform_config.get("temperature", 1.0)
            extra_body = platform_config.get("extra_body", {})

            # 插入系统消息
            if system_prompt:
                messages.insert(
                    0,
                    {
                        "role": "system",
                        "content": system_prompt
                    })

            # 从工厂获取客户端
            client = LLMClientFactory().get_openai_client(platform_config)

            # 针对ds模型的特殊处理，因为该模型不支持模型预输入回复
            if 'deepseek' in model_name.lower():
                # 检查最后一条是否为用户消息，避免误删实际翻译请求。
                if messages and isinstance(messages[-1], dict) and messages[-1].get('role') != 'user':
                    messages = messages[:-1]  # 移除最后一个元素

            # 参数基础配置
            base_params = {
                "extra_body": extra_body,
                "model": model_name,
                "messages": messages,
                "timeout": request_timeout,
                "stream": False
            }

            # 按需添加参数
            if temperature != 1:
                base_params["temperature"] = temperature

            # 根据平台规则注入思考参数
            base_params = self.apply_platform_thinking_params(base_params, platform_config)

            # 使用with_raw_response获取原始响应，以便处理中转站强制返回流式响应的情况
            raw_response = client.chat.completions.with_raw_response.create(**base_params)

            # 尝试解析响应，部分中转站可能无视stream=False强制返回流式响应
            try:
                response = raw_response.parse()
            except Exception as parse_error:
                # parse报错（如text/json头但内容是SSE导致JSON解析失败），降级为SSE处理
                self.debug(f"响应解析失败: {parse_error}，尝试作为SSE处理")
                response = None

            # 根据响应类型选择处理方式
            if isinstance(response, ChatCompletion):
                # 标准非流式响应处理
                response_think, response_content, prompt_tokens, completion_tokens = self._extract_from_completion(
                    response)
            else:
                # 非标准响应，尝试作为SSE流式响应解析
                self.debug(f"收到非标准响应，尝试作为SSE处理")

                raw_text = raw_response.text
                response_think, response_content, prompt_tokens, completion_tokens = self._parse_sse_response(raw_text)

                # 自适应提取推理过程（针对某些模型将推理内容嵌入content的情况）
                if response_content and "</think>" in response_content:
                    splited = response_content.split("</think>")
                    response_think = splited[0].removeprefix("<think>").replace("\n\n", "\n")
                    response_content = splited[-1]

                # SSE解析后仍无内容，视为失败
                if not response_content:
                    raise ValueError(f"无法解析响应内容，原始响应: {raw_text[:500]}")

        except Exception as e:
            if request_cancelled(platform_config):
                return True, None, None, None, None
            self.error(f"请求任务错误 ... {e}", e)
            return True, None, None, None, None

        return False, response_think, response_content, prompt_tokens, completion_tokens
