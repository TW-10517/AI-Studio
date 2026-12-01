"""Ollama HTTP adapter.

Uses Ollama's native `/api/chat`, `/api/embeddings`, `/api/tags`, `/api/pull`.
Supports streaming; when a JSON `schema` is supplied, uses Ollama's
`format=json` plus an in-prompt schema hint, then validates and runs a single
repair turn on parse failure.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, AsyncIterator, Callable

import httpx

from ..util import logging as log
from .base import LLMResult, Message, ModelInfo, PullProgress

logger = log.get(__name__)


class OllamaAdapter:
    def __init__(self, base_url: str = "http://127.0.0.1:11434",
                 request_timeout: float = 600.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = request_timeout
        self._sem: dict[str, asyncio.Semaphore] = {}

    # ---- slot limiter ----------------------------------------------------

    def _slot(self, model: str, max_parallel: int) -> asyncio.Semaphore:
        s = self._sem.get(model)
        if s is None:
            s = asyncio.Semaphore(max(1, max_parallel))
            self._sem[model] = s
        return s

    # ---- chat ------------------------------------------------------------

    async def chat(
        self,
        messages: list[Message],
        *,
        model: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        stream: bool = False,
        on_token: Callable[[str], Any] | None = None,
        max_parallel: int = 1,
        num_ctx: int | None = None,
    ) -> LLMResult:
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": stream,
            "options": {"temperature": temperature},
            "keep_alive": "30m",
        }
        if max_tokens is not None:
            body["options"]["num_predict"] = max_tokens
        if num_ctx:
            body["options"]["num_ctx"] = int(num_ctx)
        if schema is not None:
            body["format"] = "json"

        async with self._slot(model, max_parallel):
            return await self._chat_once(body, on_token=on_token, stream=stream)

    async def _chat_once(
        self, body: dict[str, Any], *,
        on_token: Callable[[str], Any] | None, stream: bool,
    ) -> LLMResult:
        start = time.monotonic()
        url = f"{self.base_url}/api/chat"

        def _raise_for_status(r: httpx.Response) -> None:
            # A 404 from /api/chat means the model isn't downloaded (Ollama
            # returns `{"error":"model '<name>' not found, try pulling it first"}`).
            # Surface a clear instruction instead of httpx's default message.
            if r.status_code == 404:
                try:
                    detail = r.json().get("error", "")
                except Exception:
                    detail = r.text
                model_name = body.get("model", "?")
                raise RuntimeError(
                    f"Model {model_name} is not installed — run "
                    f"`ollama pull {model_name}` (ollama said: {detail})"
                )
            r.raise_for_status()

        if not stream:
            async with httpx.AsyncClient(timeout=self._timeout) as c:
                r = await c.post(url, json=body)
                _raise_for_status(r)
                data = r.json()
            return self._to_result(data, body["model"], time.monotonic() - start)

        # streaming
        content_parts: list[str] = []
        last: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=self._timeout) as c:
            async with c.stream("POST", url, json=body) as r:
                _raise_for_status(r)
                async for line in r.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = chunk.get("message", {}).get("content", "")
                    if msg:
                        content_parts.append(msg)
                        if on_token is not None:
                            res = on_token(msg)
                            if inspect.isawaitable(res):
                                await res
                    if chunk.get("done"):
                        last = chunk
        last.setdefault("message", {})["content"] = "".join(content_parts)
        return self._to_result(last, body["model"], time.monotonic() - start)

    @staticmethod
    def _to_result(data: dict[str, Any], model: str, duration: float) -> LLMResult:
        content = (data.get("message") or {}).get("content", "")
        return LLMResult(
            content=content,
            model=model,
            prompt_tokens=data.get("prompt_eval_count", 0),
            completion_tokens=data.get("eval_count", 0),
            duration_sec=duration,
            raw=data,
        )

    # ---- structured chat with JSON repair --------------------------------

    async def chat_json(
        self,
        messages: list[Message],
        *,
        model: str,
        schema: dict[str, Any],
        temperature: float = 0.2,
        max_parallel: int = 1,
        on_token: Callable[[str], Any] | None = None,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
    ) -> tuple[dict[str, Any], LLMResult]:
        """Chat and return a validated JSON object.

        Retries up to 2 times on parse failure by appending a repair turn.
        """
        sys_amend = Message(
            role="system",
            content=("Respond with a single JSON object matching this schema. "
                     "No prose, no markdown, no code fences.\n"
                     f"SCHEMA:\n{json.dumps(schema, indent=2)}"),
        )
        msgs = [sys_amend, *messages]

        for attempt in range(3):
            result = await self.chat(
                msgs, model=model, schema=schema,
                temperature=temperature if attempt == 0 else 0.0,
                stream=on_token is not None, on_token=on_token,
                max_parallel=max_parallel, num_ctx=num_ctx, max_tokens=max_tokens,
            )
            parsed = _try_parse_json(result.content)
            if parsed is not None:
                return parsed, result
            logger.warning("JSON parse failed (attempt %d); running repair turn",
                           attempt + 1)
            msgs = [
                sys_amend,
                *messages,
                Message(role="assistant", content=result.content),
                Message(role="user", content=(
                    "Your previous response was not valid JSON. Return ONLY a "
                    "single JSON object matching the schema. No commentary.")),
            ]
        # final failure: return empty dict but include raw content for diagnosis
        return {}, result

    # ---- embeddings ------------------------------------------------------

    async def embed(self, texts: list[str], *, model: str) -> list[list[float]]:
        url = f"{self.base_url}/api/embeddings"
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as c:
            for t in texts:
                r = await c.post(url, json={"model": model, "prompt": t})
                r.raise_for_status()
                out.append(r.json().get("embedding", []))
        return out

    # ---- catalog ---------------------------------------------------------

    async def list_models(self) -> list[ModelInfo]:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{self.base_url}/api/tags")
            r.raise_for_status()
            data = r.json()
        out: list[ModelInfo] = []
        for m in data.get("models", []):
            details = m.get("details", {}) or {}
            out.append(ModelInfo(
                name=m.get("name") or m.get("model") or "?",
                size_bytes=m.get("size"),
                family=details.get("family"),
                parameter_size=details.get("parameter_size"),
                quantization=details.get("quantization_level"),
            ))
        return out

    async def pull(self, model: str) -> AsyncIterator[PullProgress]:
        async with httpx.AsyncClient(timeout=None) as c:
            async with c.stream("POST", f"{self.base_url}/api/pull",
                                json={"name": model}) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    yield PullProgress(
                        status=chunk.get("status", ""),
                        completed=chunk.get("completed"),
                        total=chunk.get("total"),
                    )


def _try_parse_json(text: str) -> dict[str, Any] | None:
    """Parse text as JSON, tolerating surrounding fences / prose."""
    text = (text or "").strip()
    if not text:
        return None
    # fast path
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    # strip ```json ... ``` fences
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            candidate = parts[1]
            if candidate.lower().startswith("json"):
                candidate = candidate[4:]
            try:
                obj = json.loads(candidate.strip())
                return obj if isinstance(obj, dict) else None
            except Exception:
                pass
    # scan for first {...} block
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None
