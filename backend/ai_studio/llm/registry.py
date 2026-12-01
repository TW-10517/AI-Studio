"""Per-role model registry: maps agent role → model name + parallel budget."""
from __future__ import annotations

from dataclasses import dataclass

from ..config import Config


@dataclass
class RoleSlot:
    model: str
    parallel: int


class ModelRegistry:
    """Role -> model. Developers and the reviewer get the coder model; every
    analytic role gets the general model of the same size class. Nothing is
    silently downgraded: fast mode is an explicit opt-in (AI_STUDIO_FAST=1)."""

    CODER_ROLES = {"frontend_dev", "backend_dev", "db_dev", "reviewer"}

    def __init__(self, config: Config) -> None:
        self._config = config

    def kind(self, role: str) -> str:
        if self._config.models.fast_mode:
            return "helper"
        return "coder" if role in self.CODER_ROLES else "general"

    def for_role(self, role: str) -> RoleSlot:
        m = self._config.models
        kind = self.kind(role)
        model = {"coder": m.main_coder, "general": m.general, "helper": m.helper}[kind]
        par = (self._config.schedule.parallel_slots_main if kind == "coder"
               else self._config.schedule.parallel_slots_helper)
        return RoleSlot(model=model, parallel=max(1, par))

    @property
    def num_ctx(self) -> int:
        return self._config.models.num_ctx

    def embedder(self) -> str:
        return self._config.models.embedder
