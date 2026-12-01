"""LLM adapter protocol. Lets us swap Ollama for llama.cpp or vLLM."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Literal, Protocol, runtime_checkable


Role = Literal["system", "user", "assistant", "tool"]


@dataclass
class Message:
    role: Role
    content: str


@dataclass
class LLMResult:
    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_sec: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelInfo:
    name: str
    size_bytes: int | None = None
    family: str | None = None
    parameter_size: str | None = None
    quantization: str | None = None


@dataclass
class PullProgress:
    status: str
    completed: int | None = None
    total: int | None = None


@runtime_checkable
class LLMAdapter(Protocol):
    async def chat(
        self,
        messages: list[Message],
        *,
        model: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        stream: bool = False,
        on_token: Any = None,          # callable(str) -> None | awaitable
    ) -> LLMResult: ...

    async def embed(self, texts: list[str], *, model: str) -> list[list[float]]: ...

    async def list_models(self) -> list[ModelInfo]: ...

    async def pull(self, model: str) -> AsyncIterator[PullProgress]: ...
