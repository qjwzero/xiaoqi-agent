"""Small OpenAI-compatible streaming adapter. Provider details stay here."""

import json
from collections.abc import AsyncIterator

import httpx

from .config import Settings


class ModelError(Exception):
    """A safe, user-facing error that never includes provider bodies or secrets."""


async def sse_payloads(response: httpx.Response) -> AsyncIterator[str]:
    lines: list[str] = []
    async for line in response.aiter_lines():
        if not line:
            if lines:
                yield "\n".join(lines)
                lines = []
        elif line.startswith("data:"):
            lines.append(line[5:].lstrip(" "))
    if lines:
        yield "\n".join(lines)


class ModelClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http

    async def stream(self, messages: list[dict], tools: list[dict] | None = None, allow_tools: bool = True) -> AsyncIterator[dict]:
        request = {
            "model": self.settings.model, "messages": messages,
            "stream": True, "max_tokens": self.settings.max_tokens,
        }
        if tools:
            request.update({"tools": tools, "tool_choice": "auto" if allow_tools else "none"})
        try:
            async with self.http.stream(
                "POST",
                f"{self.settings.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self.settings.api_key}", "Accept": "text/event-stream"},
                json=request,
            ) as response:
                if response.status_code in {401, 403}:
                    raise ModelError("模型认证失败，请检查后端 API Key 是否有效。")
                if response.status_code == 429:
                    raise ModelError("模型请求受限，请检查账户余额或稍后重试。")
                if response.status_code >= 400:
                    raise ModelError(f"模型服务暂时不可用（HTTP {response.status_code}），请检查模型配置或稍后重试。")
                saw_content = False
                finish_reason: str | None = None
                complete = False
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                calls: dict[int, dict] = {}
                async for payload in sse_payloads(response):
                    if payload.strip() == "[DONE]":
                        complete = True
                        break
                    try:
                        chunk = json.loads(payload)
                        if not isinstance(chunk, dict) or "error" in chunk:
                            raise ModelError("模型服务返回了错误，请稍后重试。")
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        finish_reason = choice.get("finish_reason") or finish_reason
                        delta = choice.get("delta") or {}
                        content = delta.get("content")
                        if content:
                            if not isinstance(content, str):
                                raise TypeError("Unexpected delta type")
                            saw_content = True
                            content_parts.append(content)
                            yield {"type": "delta", "content": content}
                        reasoning = delta.get("reasoning_content")
                        if isinstance(reasoning, str):
                            reasoning_parts.append(reasoning)
                        for fragment in delta.get("tool_calls") or []:
                            index = fragment["index"]
                            if type(index) is not int or not 0 <= index < 8:
                                raise ModelError("模型请求的工具过多或格式不正确。")
                            call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            call["id"] += fragment.get("id") or ""
                            function = fragment.get("function") or {}
                            for key in ("name", "arguments"):
                                call["function"][key] += function.get(key) or ""
                            if len(call["id"]) > 200 or len(call["function"]["name"]) > 100 or len(call["function"]["arguments"]) > 4096:
                                raise ModelError("模型返回的工具参数过长。")
                    except (json.JSONDecodeError, TypeError, IndexError, AttributeError, KeyError):
                        raise ModelError("模型响应格式异常，请检查接口兼容性。") from None
                if not complete and not finish_reason:
                    raise ModelError("模型连接意外中断，请重试。")
                if calls:
                    ordered_calls = [calls[index] for index in sorted(calls)]
                    if finish_reason == "length" or any(not call["id"] or not call["function"]["name"] for call in ordered_calls):
                        raise ModelError("模型未能完整生成工具请求，请重试。")
                    if len({call["id"] for call in ordered_calls}) != len(ordered_calls):
                        raise ModelError("模型返回了重复的工具调用标识。")
                    assistant = {"role": "assistant", "content": "".join(content_parts) or None, "tool_calls": ordered_calls}
                    if reasoning_parts:
                        assistant["reasoning_content"] = "".join(reasoning_parts)
                    yield {"type": "tool_calls", "message": assistant}
                    return
                if not saw_content:
                    raise ModelError("模型没有返回文本，请重试。")
                yield {"type": "done", "finish_reason": finish_reason or "stop"}
        except httpx.TimeoutException:
            raise ModelError("模型响应超时，请稍后重试。") from None
        except httpx.HTTPError:
            raise ModelError("无法连接模型服务，请检查后端网络和接口地址。") from None
