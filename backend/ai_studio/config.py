"""Runtime config. Merges defaults, hardware probe, and environment overrides."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .util import logging as log

logger = log.get(__name__)

ROOT = Path(__file__).resolve().parents[2]  # ai-studio/
DATA_DIR = ROOT / "data"
WORKSPACES_DIR = ROOT / "workspaces"
LOG_DIR = ROOT / "data" / "logs"


@dataclass
class ModelAssignment:
    """Which Ollama model fills each role.

    main_coder -> the developer roles (frontend/backend/db) and code review.
    general    -> the analytic roles (requirements, analysis, architecture, QA,
                  devops, maintenance). Same size class as the coder model.
    helper     -> small, fast model; only used when AI_STUDIO_FAST=1.
    """
    main_coder: str = "qwen2.5-coder:7b"
    general: str = "qwen2.5:7b"
    helper: str = "qwen2.5:3b"
    embedder: str = "nomic-embed-text"
    num_ctx: int = 8192          # Ollama context window per call
    fast_mode: bool = False      # True: every role on the helper model


@dataclass
class ScheduleConfig:
    parallel_slots_main: int = 1
    parallel_slots_helper: int = 1
    cpu_workers: int = 2
    max_bounces_per_edge: int = 3
    project_budget_sec: int = 1800


@dataclass
class OllamaConfig:
    base_url: str = "http://127.0.0.1:11434"
    flash_attention: bool = True
    kv_cache_type: str = "q8_0"
    max_loaded_models: int = 2


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = DATA_DIR
    workspaces_dir: Path = WORKSPACES_DIR
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    models: ModelAssignment = field(default_factory=ModelAssignment)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.workspaces_dir, LOG_DIR):
            d.mkdir(parents=True, exist_ok=True)


def from_env() -> Config:
    c = Config()
    c.host = os.environ.get("AI_STUDIO_HOST", c.host)
    c.port = int(os.environ.get("AI_STUDIO_PORT", c.port))
    c.ollama.base_url = os.environ.get("OLLAMA_HOST_URL", c.ollama.base_url)
    # Model overrides (documented in README). Applied again after the
    # hardware probe so they always win.
    c.models.main_coder = os.environ.get("AI_STUDIO_MAIN_CODER", c.models.main_coder)
    c.models.general = os.environ.get("AI_STUDIO_GENERAL", c.models.general)
    c.models.helper = os.environ.get("AI_STUDIO_HELPER", c.models.helper)
    c.models.num_ctx = int(os.environ.get("AI_STUDIO_NUM_CTX", c.models.num_ctx))
    c.models.fast_mode = os.environ.get("AI_STUDIO_FAST", "") not in ("", "0", "false")
    c.ensure_dirs()
    return c
