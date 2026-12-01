"""DeepSeek Chat Completions through the asynchronous OpenAI SDK."""

from typing import TypeVar
from urllib.parse import urlsplit

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from .config import Settings

Result = TypeVar("Result", bound=BaseModel)


class ModelError(Exception):
    """An error safe to show without exposing provider bodies or credentials."""


class ModelClient:
    def __init__(self, settings: Settings, client: AsyncOpenAI):
        self.settings = settings
        self.client = client

    async def json(self, schema: type[Result], system: str, payload: str) -> Result:
        if not self.settings.api_key:
            raise ModelError("尚未配置模型服务。")
        extra_body = (
            {"thinking": {"type": "disabled"}}
            if urlsplit(self.settings.base_url).hostname == "api.deepseek.com" else None
        )
        try:
            result = await self.client.chat.completions.create(
                model=self.settings.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": payload}],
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
                raise ModelError("模型认证失败，请检查后端配置。") from None
            if exc.status_code == 429:
                raise ModelError("模型请求受限，请稍后重试。") from None
            raise ModelError("模型服务暂时不可用，请重试。") from None
        except (ValidationError, OpenAIError, TypeError, AttributeError):
            raise ModelError("模型没有返回有效的结构化结果，请重试。") from None
