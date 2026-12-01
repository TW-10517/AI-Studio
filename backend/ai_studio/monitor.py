"""Phase A — live resource monitor.

Samples CPU/RAM/GPU/VRAM once per second and publishes `resource.sample`
events on the event bus. Also tracks per-agent tokens/sec by consuming
`log.token` events.
"""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

import httpx
import psutil

from .util import logging as log

logger = log.get(__name__)


@dataclass
class _TokenWindow:
    """Sliding-window token counter (last 10 s)."""
    samples: deque[tuple[float, int]]  # (ts, tokens)

    def add(self, tokens: int) -> None:
        self.samples.append((time.monotonic(), tokens))
        self._trim()

    def _trim(self) -> None:
        cutoff = time.monotonic() - 10.0
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()

    def rate(self) -> float:
        self._trim()
        if len(self.samples) < 2:
            return 0.0
        total = sum(t for _, t in self.samples)
        span = self.samples[-1][0] - self.samples[0][0]
        return total / span if span > 0 else 0.0


class ResourceMonitor:
    def __init__(self, bus, ollama_base_url: str,
                 interval_sec: float = 1.0) -> None:
        self.bus = bus
        self.ollama_base_url = ollama_base_url
        self.interval_sec = interval_sec
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._tokens: dict[str, _TokenWindow] = defaultdict(
            lambda: _TokenWindow(deque()))
        self._client: httpx.AsyncClient | None = None

    def record_tokens(self, agent: str, tokens: int) -> None:
        self._tokens[agent].add(tokens)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._client = httpx.AsyncClient(timeout=2.0)
        # Prime psutil's per-core CPU counter (first call returns zeros).
        psutil.cpu_percent(percpu=True)
        self._task = asyncio.create_task(self._run(), name="resource-monitor")
        logger.info("ResourceMonitor started (interval=%.1fs)", self.interval_sec)

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task
            self._task = None
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                sample = await self._sample()
                await self.bus.publish({
                    "type": "resource.sample",
                    "agent": "system",
                    "payload": sample,
                })
                try:
                    await asyncio.wait_for(self._stop.wait(), self.interval_sec)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.exception("ResourceMonitor crashed")

    async def _sample(self) -> dict[str, Any]:
        per_core = psutil.cpu_percent(percpu=True)
        vm = psutil.virtual_memory()
        gpus = _sample_gpus()
        ollama = await self._sample_ollama()
        tps = {a: round(w.rate(), 2) for a, w in self._tokens.items()
               if w.rate() > 0}
        return {
            "ts": time.time(),
            "cpu_percent_per_core": [round(x, 1) for x in per_core],
            "cpu_percent_total": round(sum(per_core) / max(len(per_core), 1), 1),
            "ram_used_gb": round((vm.total - vm.available) / 1024**3, 2),
            "ram_total_gb": round(vm.total / 1024**3, 2),
            "gpus": gpus,
            "ollama": ollama,
            "tokens_per_sec_by_agent": tps,
        }

    async def _sample_ollama(self) -> dict[str, Any]:
        if not self._client:
            return {"reachable": False}
        try:
            r = await self._client.get(f"{self.ollama_base_url}/api/ps")
            r.raise_for_status()
            loaded = r.json().get("models", [])
            return {"reachable": True, "loaded_models": loaded,
                    "queue_depth": sum(
                        m.get("details", {}).get("parent_model", 0) and 0 or 0
                        for m in loaded)}
        except Exception:
            return {"reachable": False, "loaded_models": [], "queue_depth": 0}


def _sample_gpus() -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    # NVIDIA
    try:
        import pynvml
        pynvml.nvmlInit()
        try:
            for i in range(pynvml.nvmlDeviceGetCount()):
                h = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(h)
                if isinstance(name, bytes):
                    name = name.decode()
                mem = pynvml.nvmlDeviceGetMemoryInfo(h)
                util = pynvml.nvmlDeviceGetUtilizationRates(h)
                try:
                    temp = pynvml.nvmlDeviceGetTemperature(
                        h, pynvml.NVML_TEMPERATURE_GPU)
                except Exception:
                    temp = None
                gpus.append({
                    "index": i, "vendor": "nvidia", "name": name,
                    "util_percent": util.gpu,
                    "vram_used_gb": round((mem.total - mem.free) / 1024**3, 2),
                    "vram_total_gb": round(mem.total / 1024**3, 2),
                    "temp_c": temp,
                })
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        pass
    return gpus
