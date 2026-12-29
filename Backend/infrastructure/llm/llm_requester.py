from Backend.infrastructure.llm.sakura_requester import SakuraRequester
from Backend.infrastructure.llm.local_llm_requester import LocalLLMRequester
from Backend.infrastructure.llm.google_requester import GoogleRequester
from Backend.infrastructure.llm.anthropic_requester import AnthropicRequester
from Backend.infrastructure.llm.amazonbedrock_requester import AmazonbedrockRequester
from Backend.infrastructure.llm.openai_requester import OpenaiRequester

# 接口请求器
class LLMRequester():
    def __init__(self) -> None:
        self.response_model = None

    # 分发请求
    def sent_request(self, messages: list[dict], system_prompt: str, platform_config: dict) -> tuple[bool, str, str, int, int]:
        self.response_model = None
        if "_node_pool" in platform_config:
            config = dict(platform_config)
            pool = config.pop("_node_pool")

            def dispatch(params):
                result = self._dispatch_request(list(messages), system_prompt, params)
                if not result[0]:
                    self.response_model = params["model_name"]
                return result

            return pool.request(config, dispatch)
        controller = platform_config.get("_auto_concurrency")
        if controller is None:
            return self._dispatch_request(messages, system_prompt, platform_config)
        # This runtime-only controller is never passed to provider SDKs or logs.
        platform_config = dict(platform_config)
        platform_config.pop("_auto_concurrency")
        is_cancelled = platform_config.get("is_cancelled")
        started = controller.acquire(is_cancelled)
        if started is None:
            return True, None, None, None, None
        success = False
        try:
            result = self._dispatch_request(messages, system_prompt, platform_config)
            success = not result[0]
            return result
        finally:
            cancelled = False
            try:
                cancelled = bool(callable(is_cancelled) and is_cancelled())
            finally:
                controller.finish(started, success=success, cancelled=cancelled)

    def _dispatch_request(self, messages, system_prompt, platform_config):
        # 获取平台参数
        target_platform = platform_config.get("target_platform")
        api_format = platform_config.get("api_format")

        # 发起请求（sakura/LocalLLM 用 startswith，兼容新增平台 key 如 sakura_123456、LocalLLM_456789）
        if target_platform.startswith("sakura"):
            sakura_requester = SakuraRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = sakura_requester.request_sakura(
                messages,
                system_prompt,
                platform_config,
            )
        elif target_platform.startswith("LocalLLM"):
            local_llm_requester = LocalLLMRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = local_llm_requester.request_LocalLLM(
                messages,
                system_prompt,
                platform_config,
            )
        elif target_platform.startswith("google") or (
            (target_platform.startswith("custom_platform_") or target_platform.startswith("custom_"))
            and api_format == "Google"
        ):
            google_requester = GoogleRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = google_requester.request_google(
                messages,
                system_prompt,
                platform_config,
            )
        elif target_platform.startswith("anthropic") or (
            (target_platform.startswith("custom_platform_") or target_platform.startswith("custom_"))
            and api_format == "Anthropic"
        ):
            anthropic_requester = AnthropicRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = anthropic_requester.request_anthropic(
                messages,
                system_prompt,
                platform_config,
            )
        elif target_platform.startswith("amazonbedrock"):
            amazonbedrock_requester = AmazonbedrockRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = amazonbedrock_requester.request_amazonbedrock(
                messages,
                system_prompt,
                platform_config,
            )
        else:
            openai_requester = OpenaiRequester()
            skip, response_think, response_content, prompt_tokens, completion_tokens = openai_requester.request_openai(
                messages,
                system_prompt,
                platform_config,
            )

        return skip, response_think, response_content, prompt_tokens, completion_tokens
