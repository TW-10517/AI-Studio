"""Phase A — Ollama auto-config and model preparation.

Reads the hardware probe and:
  * sets Ollama environment variables (flash attention, KV-cache quant,
    OLLAMA_NUM_PARALLEL, OLLAMA_MAX_LOADED_MODELS) in-process. These are
    consumed by any Ollama server we launch; they do not affect an already-
    running `ollama serve` process.
  * verifies the recommended models are installed; emits pull instructions
    rather than pulling automatically (pulls are multi-GB and should be an
    explicit user decision).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from .config import Config
from .hardware import HardwareReport
from .util import logging as log

logger = log.get(__name__)


@dataclass
class OllamaSetupResult:
    env_applied: dict[str, str]
    installed: list[str]
    missing: list[str]
    pull_commands: list[str]
    ready: bool


def apply_env(report: HardwareReport, config: Config) -> dict[str, str]:
    env = {
        "OLLAMA_FLASH_ATTENTION": "1" if config.ollama.flash_attention else "0",
        "OLLAMA_KV_CACHE_TYPE": config.ollama.kv_cache_type,
        "OLLAMA_NUM_PARALLEL": str(report.recommended_parallel_slots),
        "OLLAMA_MAX_LOADED_MODELS": str(config.ollama.max_loaded_models),
    }
    for k, v in env.items():
        os.environ.setdefault(k, v)
    return env


def _installed_model_names(report: HardwareReport) -> set[str]:
    """Return the set of full `name:tag` identifiers Ollama has installed.

    Tag matters: `qwen2.5:3b` and `qwen2.5:7b` are DIFFERENT models and we
    must not treat one as a substitute for the other. A bare `name` with no
    tag is treated as `name:latest` (how Ollama resolves it).
    """
    out: set[str] = set()
    for m in report.ollama.installed_models:
        name = m.get("name") or m.get("model")
        if not name:
            continue
        if ":" not in name:
            name = f"{name}:latest"
        out.add(name)
    return out


def _wanted_norm(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def general_model_for(main_coder: str, helper: str) -> str:
    """The general (non-coder) model in the same size class as the coder,
    e.g. qwen2.5-coder:7b -> qwen2.5:7b. Falls back to the helper when the
    coder is a tiny model (<3B), where a separate general model buys nothing."""
    name = main_coder.replace("-coder", "")
    size = name.split(":")[-1] if ":" in name else ""
    if size.endswith("b"):
        try:
            if float(size[:-1]) < 3:
                return helper
        except ValueError:
            pass
    return name


def prepare(report: HardwareReport, config: Config) -> OllamaSetupResult:
    env = apply_env(report, config)
    # Resolve the model assignment first (env overrides always win), then
    # check that every model we will actually use is installed.
    if "AI_STUDIO_MAIN_CODER" not in os.environ:
        config.models.main_coder = report.recommended_main_coder
    if "AI_STUDIO_HELPER" not in os.environ:
        config.models.helper = report.recommended_helper
    if "AI_STUDIO_GENERAL" not in os.environ:
        config.models.general = general_model_for(config.models.main_coder,
                                                  config.models.helper)
    wanted = [config.models.helper] if config.models.fast_mode else [
        config.models.main_coder, config.models.general]
    wanted.append(config.models.embedder)
    installed = _installed_model_names(report)
    missing: list[str] = []
    present: list[str] = []
    for name in wanted:
        if _wanted_norm(name) in installed:
            present.append(name)
        else:
            missing.append(name)

    pulls = [f"ollama pull {m}" for m in missing]
    ready = report.ollama.reachable and not missing

    if missing:
        logger.warning("Missing Ollama models: %s", ", ".join(missing))
    if not report.ollama.reachable:
        logger.warning("Ollama server unreachable at %s", config.ollama.base_url)

    config.schedule.parallel_slots_main = report.recommended_parallel_slots

    return OllamaSetupResult(
        env_applied=env,
        installed=present,
        missing=missing,
        pull_commands=pulls,
        ready=ready,
    )


async def pull_model(base_url: str, name: str):
    """Async generator yielding progress dicts from Ollama's /api/pull."""
    async with httpx.AsyncClient(timeout=None) as c:
        async with c.stream("POST", f"{base_url}/api/pull",
                            json={"name": name}) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                import json as _json
                try:
                    yield _json.loads(line)
                except Exception:
                    continue
