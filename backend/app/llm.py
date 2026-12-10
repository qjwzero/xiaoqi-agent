"""DeepSeek Chat Completions through the asynchronous OpenAI SDK."""

from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlsplit

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from .config import Settings

Result = TypeVar("Result", bound=BaseModel)


class ModelError(Exception):
    """An error safe to show without exposing provider bodies or credentials."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


class ModelClient:
    def __init__(self, settings: Settings, client: AsyncOpenAI):
        self.settings = settings
        self.client = client

    async def json(self, schema: type[Result], system: str, payload: str, *, image_url: str | None = None) -> Result:
        if not self.settings.api_key:
            raise ModelError("尚未配置模型服务。")
        endpoint = urlsplit(self.settings.base_url)
        if image_url and (endpoint.scheme != "https" or endpoint.hostname != "api.deepseek.com"):
            raise ModelError("图片识别需要配置 DeepSeek 官方 HTTPS 地址。")
        content = payload if image_url is None else [
            {"type": "text", "text": payload},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
        result = await self._complete(
            [{"role": "system", "content": system}, {"role": "user", "content": content}],
            response_format={"type": "json_object"},
        )
        if not result.choices or result.choices[0].finish_reason != "stop":
            raise ModelError("模型没有生成完整结果，请重试。")
        try:
            return schema.model_validate_json(result.choices[0].message.content or "")
        except (ValidationError, TypeError, AttributeError):
            raise ModelError("模型没有返回有效的结构化结果，请重试。") from None

    async def choose_tool(self, messages: list[dict], tools: list[dict]) -> ToolCall | None:
        result = await self._complete(messages, tools=tools, tool_choice="auto")
        if not result.choices or result.choices[0].finish_reason not in {"stop", "tool_calls"}:
            raise ModelError("模型没有生成完整的工具选择，请重试。")
        for call in result.choices[0].message.tool_calls or []:
            if call.type == "function":
                return ToolCall(call.id, call.function.name, call.function.arguments)
        return None

    async def _complete(self, messages: list[dict], **options):
        if not self.settings.api_key:
            raise ModelError("尚未配置模型服务。")
        extra_body = (
            {"thinking": {"type": "disabled"}}
            if urlsplit(self.settings.base_url).hostname == "api.deepseek.com" else None
        )
        try:
            return await self.client.chat.completions.create(
                model=self.settings.model, messages=messages, max_tokens=self.settings.max_tokens,
                extra_body=extra_body, **options,
            )
        except APITimeoutError:
            raise ModelError("模型响应超时，请稍后重试。") from None
        except APIConnectionError:
            raise ModelError("无法连接模型服务，请稍后重试。") from None
        except APIStatusError as exc:
            if exc.status_code in (401, 403):
                raise ModelError("模型认证失败，请检查后端配置。") from None
            if exc.status_code == 429:
                raise ModelError("模型请求受限，请稍后重试。") from None
            raise ModelError("模型服务暂时不可用，请重试。") from None
        except (OpenAIError, TypeError, AttributeError):
            raise ModelError("模型没有返回有效的结构化结果，请重试。") from None
