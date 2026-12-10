"""Server-only model configuration; no credentials are sent to the browser."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


DEEPSEEK_FLASH_MODELS = ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp")
DEEPSEEK_CONTEXT_WINDOW = 1_048_576
DEFAULT_CONTEXT_WINDOW = 32_768


def first_env(*names: str, default: str = "") -> str:
    return next((value.strip() for name in names if (value := os.getenv(name, "")).strip()), default)


@dataclass(frozen=True)
class Settings:
    api_key: str = field(default="", repr=False)
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    timeout_seconds: float = 90
    max_tokens: int = 4096
    agent_engine: str = "langgraph"
    context_window: int | None = None

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("AGENT_BASE_URL 必须是有效的 HTTP(S) 接口地址，不得包含认证信息、查询参数或片段。")
        if not self.model.strip() or not 1 <= self.timeout_seconds <= 600 or not 1 <= self.max_tokens <= 32768:
            raise ValueError("请检查 AGENT_MODEL、AGENT_TIMEOUT_SECONDS（1–600）和 AGENT_MAX_TOKENS（1–32768）。")
        if self.agent_engine not in {"langgraph", "manual", "react"}:
            raise ValueError("AGENT_ENGINE 必须是 langgraph、manual 或 react。")
        if self.context_window is not None and self.context_window <= self.max_tokens:
            raise ValueError("AGENT_CONTEXT_WINDOW 必须大于 AGENT_MAX_TOKENS。")

    @property
    def uses_deepseek_flash(self) -> bool:
        return urlsplit(self.base_url).hostname == "api.deepseek.com" and self.model in DEEPSEEK_FLASH_MODELS

    @property
    def context_input_budget(self) -> int:
        window = self.context_window
        if window is None:
            official_pro = urlsplit(self.base_url).hostname == "api.deepseek.com" and self.model == "deepseek-v4-pro"
            window = DEEPSEEK_CONTEXT_WINDOW if self.uses_deepseek_flash or official_pro else DEFAULT_CONTEXT_WINDOW
        return min(window * 3 // 5, window - self.max_tokens)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
        context_window = first_env("AGENT_CONTEXT_WINDOW")
        return cls(
            api_key=first_env("AGENT_API_KEY", "SPRING_AI_OPENAI_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            base_url=first_env("AGENT_BASE_URL", "SPRING_AI_OPENAI_BASE_URL", default="https://api.deepseek.com").rstrip("/"),
            model=first_env("AGENT_MODEL", "DEEPSEEK_MODEL", default="deepseek-flash"),
            timeout_seconds=float(first_env("AGENT_TIMEOUT_SECONDS", default="90")),
            max_tokens=int(first_env("AGENT_MAX_TOKENS", default="4096")),
            agent_engine=first_env("AGENT_ENGINE", default="langgraph"),
            context_window=int(context_window) if context_window else None,
        )
