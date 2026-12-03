"""Настройки и запросы к OpenAI-совместимым API бота."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx
from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
)

GIGACHAT_BASE_URL = "https://contest.ctai.dev/v1"
GIGACHAT_ASR_MODEL = "GigaChat/GigaASR"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_ASR_MODEL = "qwen/qwen3-asr-1.7b"
EMPTY_ANSWER = "(пустой ответ модели)"


def require_env(name: str, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    value = source.get(name, "").strip()
    if not value:
        raise ValueError(f"Задайте {name} в .env или в окружении")
    return value


def gigachat_model(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return (
        source.get("GIGACHAT_MODEL")
        or source.get("MODEL")
        or "ai-sage/GigaChat3-10B-A1.8B"
    )


@dataclass(frozen=True)
class BackendConfig:
    provider: str
    base_url: str
    api_key: str = field(repr=False)
    chat_model: str
    transcription_model: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BackendConfig:
        source = os.environ if env is None else env
        provider = (source.get("LLM_PROVIDER", "").strip() or "openrouter").lower()
        if provider == "openrouter":
            return cls(
                provider=provider,
                base_url=OPENROUTER_BASE_URL,
                api_key=require_env("OPENROUTER_API_KEY", source),
                chat_model=source.get("OPENROUTER_MODEL") or "google/gemini-2.5-flash-lite",
                transcription_model=(
                    source.get("OPENROUTER_TRANSCRIPTION_MODEL") or OPENROUTER_ASR_MODEL
                ),
            )
        if provider == "gigachat":
            return cls(
                provider=provider,
                base_url=GIGACHAT_BASE_URL,
                api_key=require_env("TEAM_KEY", source),
                chat_model=gigachat_model(source),
                transcription_model=GIGACHAT_ASR_MODEL,
            )
        raise ValueError("LLM_PROVIDER должен быть openrouter или gigachat")


class LLMBackend:
    def __init__(self, config: BackendConfig, http_client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = AsyncOpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            http_client=http_client,
        )

    async def complete(self, system: str, text: str) -> str:
        message = await self.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ])
        return message.content if message and message.content else EMPTY_ANSWER

    async def chat(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionFunctionToolParam] | None = None,
    ) -> ChatCompletionMessage | None:
        options = {"tools": tools} if tools else {}
        response = await self.client.chat.completions.create(
            model=self.config.chat_model,
            messages=messages,
            **options,
        )
        return response.choices[0].message if response.choices else None

    async def transcribe(self, audio: bytes) -> str:
        response = await self.client.audio.transcriptions.create(
            model=self.config.transcription_model,
            file=("voice.ogg", audio, "audio/ogg"),
        )
        return response.text.strip()
