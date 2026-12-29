from Backend.core.base import Base
from Backend.domain.config.request_defaults import REQUEST_TIMEOUT_SECONDS
from Backend.infrastructure.llm.request_control import request_cancelled
from Backend.core.log import LogMixin
from Backend.infrastructure.llm.llm_client_factory import LLMClientFactory


# 接口请求器
class SakuraRequester(LogMixin, Base):
    def __init__(self):
        pass

    # 发起请求
    def request_sakura(self, messages, system_prompt, platform_config) -> tuple[bool, str, str, int, int]:
        try:
            model_name = platform_config.get("model_name")
            request_timeout = platform_config.get("request_timeout", REQUEST_TIMEOUT_SECONDS)
            temperature = platform_config.get("temperature", 0.1)

            # 插入系统消息
            if system_prompt:
                messages.insert(
                    0,
                    {
                        "role": "system",
                        "content": system_prompt
                    })

            # 从工厂获取客户端
            client = LLMClientFactory().get_openai_client_sakura(platform_config)
            if platform_config.get("_node_attempt"):
                client = client.with_options(max_retries=0)

            response = client.chat.completions.create(
                model=model_name,
                messages=messages,
                top_p=platform_config.get("top_p", 0.3),
                temperature=temperature,
                timeout=request_timeout,
                max_tokens=512,
                extra_query={
                    "do_sample": True,
                    "num_beams": 1,
                    "repetition_penalty": 1.0
                },
            )

            # 提取回复的文本内容
            response_content = response.choices[0].message.content
        except Exception as e:
            if request_cancelled(platform_config):
                return True, None, None, None, None
            if platform_config.get("_node_attempt"):
                from openai import APIError
                if isinstance(e, APIError):
                    raise
                self.error(f"节点请求错误：{type(e).__name__}")
            else:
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

        # Sakura 返回的内容多行文本，将其转换为 textarea标签包裹，方便提取
        response_content = "<textarea>\n" + response_content + "\n</textarea>"

        return False, "", response_content, prompt_tokens, completion_tokens
