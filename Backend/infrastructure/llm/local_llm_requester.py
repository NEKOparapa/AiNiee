from Backend.core.base import Base
from Backend.domain.config.request_defaults import REQUEST_TIMEOUT_SECONDS
from Backend.infrastructure.llm.request_control import request_cancelled
from Backend.core.log import LogMixin
from Backend.infrastructure.llm.llm_client_factory import LLMClientFactory


# 接口请求器
class LocalLLMRequester(LogMixin, Base):
    def __init__(self) -> None:
        pass

    def request_translation(self, messages, system_prompt, platform_config):
        """Send a single translation, using the chat template on exactly one side."""
        adapter = platform_config["_translation_adapter"]
        if system_prompt or len(messages) != 1 or messages[0].get("role") != "user":
            raise ValueError("专用翻译接口只接受单条翻译请求")
        try:
            client = LLMClientFactory().get_openai_client({
                **platform_config, "api_key": platform_config.get("api_key") or "no_key_required",
            })
            params = {
                "model": platform_config["model_name"],
                "max_tokens": adapter.max_output_tokens,
                "timeout": platform_config.get("request_timeout", REQUEST_TIMEOUT_SECONDS),
            }
            if platform_config.get("temperature") is not None:
                params["temperature"] = platform_config["temperature"]
            if adapter.stop:
                params["stop"] = list(adapter.stop)
            if adapter.request_format == "chat":
                options = adapter.sampling_params(params["model"]) if adapter.sampling_params else {}
                overrides = platform_config.get("extra_body")
                if isinstance(overrides, dict):
                    options.update(overrides)
                for key in ("top_p", "temperature", "max_tokens"):
                    value = options.pop(key, None)
                    if value is not None:
                        params[key] = value
                # A null override omits an extension on strict OpenAI-compatible servers.
                params["extra_body"] = {key: value for key, value in options.items()
                                        if value is not None and key not in ("model", "messages", "prompt", "stream")}
                response = client.chat.completions.create(messages=messages, **params)
                text = response.choices[0].message.content
            else:
                response = client.completions.create(prompt=messages[0]["content"], **params)
                text = response.choices[0].text
            choice = response.choices[0]
            usage = getattr(response, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            completion_tokens = getattr(usage, "completion_tokens", None)
            content = adapter.clean_output(text or "")
            if (not content or getattr(choice, "finish_reason", None) in ("length", "content_filter", "sensitive")
                    or (completion_tokens or 0) >= params["max_tokens"]):
                self.error("专用翻译接口返回空译文或译文被截断")
                return True, None, None, prompt_tokens, completion_tokens
            return False, "", content, prompt_tokens, completion_tokens
        except Exception as error:
            if not request_cancelled(platform_config):
                self.error(f"专用翻译接口请求失败 ... {error}", error)
            return True, None, None, None, None

    # 发起请求
    def request_LocalLLM(self, messages, system_prompt, platform_config) -> tuple[bool, str, str, int, int]:
        try:
            model_name = platform_config.get("model_name")
            request_timeout = platform_config.get("request_timeout", REQUEST_TIMEOUT_SECONDS)
            temperature = platform_config.get("temperature", 1.0)
            think_switch = platform_config.get("think_switch")

            # 参数基础配置
            base_params = {
                "model": model_name,
                "messages": messages,
                "timeout": request_timeout
            }

            # 按需添加参数
            if temperature != 1:
                base_params.update({
                    "temperature": temperature,
                })

            # 假如打开了思考开关
            if think_switch:
                base_params.update({
                    "extra_body": {"enable_thinking": True}
                })


            # 插入系统消息
            if system_prompt:
                messages.insert(
                    0,
                    {
                        "role": "system",
                        "content": system_prompt
                    })

            # 从工厂获取客户端
            client = LLMClientFactory().get_openai_client_local(platform_config)

            response = client.chat.completions.create(**base_params)

            # 提取回复内容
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

        except Exception as e:
            if request_cancelled(platform_config):
                return True, None, None, None, None
            self.error(f"请求任务错误 ... {e}", e)
            return True, None, None, None, None

        # 获取指令消耗
        try:
            prompt_tokens = int(response.usage.prompt_tokens)
        except Exception:
            prompt_tokens = 0

        # 获取回复消耗
        try:
            completion_tokens = int(response.usage.completion_tokens)
        except Exception:
            completion_tokens = 0

        return False, response_think, response_content, prompt_tokens, completion_tokens
