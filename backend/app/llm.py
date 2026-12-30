"""DeepSeek Chat Completions through the asynchronous OpenAI SDK."""

from typing import TypeVar
from urllib.parse import urlsplit

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from .config import Settings

Result = TypeVar("Result", bound=BaseModel)


class ModelError(Exception):
    """An error safe to show without exposing provider bodies or credentials."""

    def __init__(self, message: str, *, code: str = "model_error"):
        super().__init__(message)
        self.code = code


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
        extra_body = (
            {"thinking": {"type": "disabled"}}
            if endpoint.hostname == "api.deepseek.com" else None
        )
        content = payload if image_url is None else [
            {"type": "text", "text": payload},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
        try:
            result = await self.client.chat.completions.create(
                model=self.settings.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": content}],
                max_tokens=self.settings.max_tokens,
                response_format={"type": "json_object"},
                extra_body=extra_body,
            )
            if not result.choices or result.choices[0].finish_reason != "stop":
                raise ModelError("模型没有生成完整结果，请重试。")
            return schema.model_validate_json(result.choices[0].message.content or "")
        except APITimeoutError:
            raise ModelError("模型响应超时，请稍后重试。") from None
        except APIConnectionError:
            raise ModelError("无法连接模型服务，请稍后重试。") from None
        except APIStatusError as exc:
            if exc.status_code in (401, 403):
                raise ModelError("模型认证失败，请检查后端配置。", code="model_auth") from None
            if exc.status_code == 429:
                raise ModelError("模型请求受限，请稍后重试。", code="model_rate_limit") from None
            raise ModelError("模型服务暂时不可用，请重试。") from None
        except (ValidationError, OpenAIError, TypeError, AttributeError):
            raise ModelError("模型没有返回有效的结构化结果，请重试。") from None
