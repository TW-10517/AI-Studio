"""Phase A — hardware probe.

Detects CPU, RAM, GPUs (NVIDIA / AMD / Apple Silicon) and installed Ollama
models. Every optional dependency is imported lazily and failures degrade
gracefully: a machine with no pynvml still gets a valid report (GPUs=[]).
"""
from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

import psutil

from .util import logging as log

logger = log.get(__name__)


@dataclass
class CPUInfo:
    model: str
    arch: str
    physical_cores: int
    logical_threads: int
    base_clock_mhz: float | None = None


@dataclass
class GPUInfo:
    index: int
    vendor: str              # "nvidia" | "amd" | "apple"
    name: str
    vram_total_gb: float
    vram_free_gb: float
    driver_version: str | None = None
    compute_capability: str | None = None


@dataclass
class OllamaStatus:
    reachable: bool
    version: str | None = None
    installed_models: list[dict[str, Any]] = field(default_factory=list)
    loaded_models: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class HardwareReport:
    os: str
    os_version: str
    cpu: CPUInfo
    ram_total_gb: float
    ram_available_gb: float
    gpus: list[GPUInfo]
    ollama: OllamaStatus
    tier: str                # see _classify_tier
    recommended_main_coder: str
    recommended_helper: str
    recommended_parallel_slots: int

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


# -------- CPU --------------------------------------------------------------

def _probe_cpu() -> CPUInfo:
    try:
        import cpuinfo  # py-cpuinfo
        info = cpuinfo.get_cpu_info()
        model = info.get("brand_raw") or info.get("brand") or platform.processor()
        arch = info.get("arch_string_raw") or platform.machine()
        hz = info.get("hz_actual_friendly") or info.get("hz_advertised_friendly")
        clock_mhz: float | None = None
        if hz:
            # "2.50 GHz"
            try:
                v, unit = hz.split(" ")
                clock_mhz = float(v) * (1000 if unit.upper().startswith("GHZ") else 1)
            except Exception:
                clock_mhz = None
    except Exception as e:
        logger.debug("cpuinfo probe failed: %s", e)
        model = platform.processor() or "unknown"
        arch = platform.machine()
        clock_mhz = None

    return CPUInfo(
        model=model or "unknown",
        arch=arch,
        physical_cores=psutil.cpu_count(logical=False) or 1,
        logical_threads=psutil.cpu_count(logical=True) or 1,
        base_clock_mhz=clock_mhz,
    )


# -------- GPUs -------------------------------------------------------------

def _probe_nvidia() -> list[GPUInfo]:
    try:
        import pynvml
    except Exception:
        return []
    try:
        pynvml.nvmlInit()
    except Exception as e:
        logger.debug("nvml init failed: %s", e)
        return []

    gpus: list[GPUInfo] = []
    try:
        count = pynvml.nvmlDeviceGetCount()
        try:
            driver = pynvml.nvmlSystemGetDriverVersion()
            if isinstance(driver, bytes):
                driver = driver.decode()
        except Exception:
            driver = None
        for i in range(count):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            name = pynvml.nvmlDeviceGetName(h)
            if isinstance(name, bytes):
                name = name.decode()
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            try:
                major, minor = pynvml.nvmlDeviceGetCudaComputeCapability(h)
                cc = f"{major}.{minor}"
            except Exception:
                cc = None
            gpus.append(GPUInfo(
                index=i,
                vendor="nvidia",
                name=name,
                vram_total_gb=mem.total / 1024**3,
                vram_free_gb=mem.free / 1024**3,
                driver_version=driver,
                compute_capability=cc,
            ))
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return gpus


def _probe_amd() -> list[GPUInfo]:
    if not shutil.which("rocm-smi"):
        return []
    try:
        out = subprocess.run(
            ["rocm-smi", "--showmeminfo", "vram", "--json"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode != 0:
            return []
        data = json.loads(out.stdout or "{}")
    except Exception as e:
        logger.debug("rocm-smi probe failed: %s", e)
        return []
    gpus: list[GPUInfo] = []
    for i, (card, info) in enumerate(data.items()):
        try:
            total = float(info.get("VRAM Total Memory (B)", 0)) / 1024**3
            used = float(info.get("VRAM Total Used Memory (B)", 0)) / 1024**3
        except Exception:
            continue
        gpus.append(GPUInfo(
            index=i, vendor="amd", name=card,
            vram_total_gb=total, vram_free_gb=max(0.0, total - used),
        ))
    return gpus


def _probe_apple() -> list[GPUInfo]:
    if platform.system() != "Darwin":
        return []
    if platform.machine() not in ("arm64", "aarch64"):
        return []
    # On Apple Silicon RAM is unified. Report a single "gpu" whose VRAM budget
    # is ~70% of total RAM — matches Metal's default upper bound.
    total_ram = psutil.virtual_memory().total / 1024**3
    avail_ram = psutil.virtual_memory().available / 1024**3
    try:
        out = subprocess.run(
            ["system_profiler", "SPDisplaysDataType", "-json"],
            capture_output=True, text=True, timeout=5,
        )
        name = "Apple GPU"
        if out.returncode == 0:
            data = json.loads(out.stdout or "{}")
            arr = data.get("SPDisplaysDataType") or []
            if arr:
                name = arr[0].get("sppci_model") or name
    except Exception:
        name = "Apple GPU"
    return [GPUInfo(
        index=0, vendor="apple", name=name,
        vram_total_gb=round(total_ram * 0.7, 2),
        vram_free_gb=round(avail_ram * 0.7, 2),
    )]


def _probe_gpus() -> list[GPUInfo]:
    gpus = _probe_nvidia() + _probe_amd() + _probe_apple()
    return gpus


# -------- Ollama -----------------------------------------------------------

def _probe_ollama(base_url: str) -> OllamaStatus:
    try:
        import httpx
    except Exception:
        return OllamaStatus(reachable=False)
    try:
        with httpx.Client(timeout=3.0) as c:
            v = c.get(f"{base_url}/api/version")
            v.raise_for_status()
            version = v.json().get("version")
            try:
                tags = c.get(f"{base_url}/api/tags").json().get("models", [])
            except Exception:
                tags = []
            try:
                ps = c.get(f"{base_url}/api/ps").json().get("models", [])
            except Exception:
                ps = []
            return OllamaStatus(reachable=True, version=version,
                                installed_models=tags, loaded_models=ps)
    except Exception as e:
        logger.debug("ollama probe failed: %s", e)
        return OllamaStatus(reachable=False)


# -------- Tier classifier --------------------------------------------------

def _classify_tier(cpu: CPUInfo, ram_gb: float, gpus: list[GPUInfo]) -> tuple[str, str, str, int]:
    """Return (tier, main_coder, helper, parallel_slots)."""
    best_vram = max((g.vram_total_gb for g in gpus), default=0.0)
    if best_vram >= 24:
        return "gpu_24gb_plus", "qwen2.5-coder:32b", "qwen2.5:7b", 4
    if best_vram >= 16:
        return "gpu_16gb", "qwen2.5-coder:14b", "qwen2.5:3b", 3
    if best_vram >= 8:
        return "gpu_8gb", "qwen2.5-coder:7b", "qwen2.5:3b", 2
    # CPU-only
    if ram_gb >= 24:
        return "cpu_24gb_plus", "qwen2.5-coder:7b", "qwen2.5:3b", 1
    return "cpu_small", "qwen2.5-coder:1.5b", "qwen2.5:1.5b", 1


# -------- Public API -------------------------------------------------------

def probe(ollama_base_url: str = "http://127.0.0.1:11434") -> HardwareReport:
    cpu = _probe_cpu()
    vm = psutil.virtual_memory()
    ram_total = vm.total / 1024**3
    ram_avail = vm.available / 1024**3
    gpus = _probe_gpus()
    ollama = _probe_ollama(ollama_base_url)
    tier, main, helper, slots = _classify_tier(cpu, ram_total, gpus)

    # If no GPU and tier is cpu_small, slots stay 1. If tier is cpu_24gb_plus
    # we still cap at 1 because a 7B at Q4 on CPU already saturates threads.
    if not gpus:
        slots = 1

    return HardwareReport(
        os=platform.system(),
        os_version=platform.release(),
        cpu=cpu,
        ram_total_gb=round(ram_total, 2),
        ram_available_gb=round(ram_avail, 2),
        gpus=gpus,
        ollama=ollama,
        tier=tier,
        recommended_main_coder=main,
        recommended_helper=helper,
        recommended_parallel_slots=slots,
    )


def pretty(report: HardwareReport) -> str:
    lines: list[str] = []
    lines.append(f"OS        : {report.os} {report.os_version}")
    c = report.cpu
    clock = f" @ {c.base_clock_mhz/1000:.2f} GHz" if c.base_clock_mhz else ""
    lines.append(f"CPU       : {c.model} ({c.arch}){clock}")
    lines.append(f"            {c.physical_cores} cores / {c.logical_threads} threads")
    lines.append(f"RAM       : {report.ram_available_gb:.1f} GB free / "
                 f"{report.ram_total_gb:.1f} GB total")
    if report.gpus:
        for g in report.gpus:
            cc = f", CC {g.compute_capability}" if g.compute_capability else ""
            drv = f", driver {g.driver_version}" if g.driver_version else ""
            lines.append(f"GPU #{g.index}    : [{g.vendor}] {g.name}{cc}{drv}")
            lines.append(f"            VRAM {g.vram_free_gb:.1f} GB free / "
                         f"{g.vram_total_gb:.1f} GB total")
    else:
        lines.append("GPU       : none (CPU-only mode)")
    o = report.ollama
    if o.reachable:
        lines.append(f"Ollama    : v{o.version}  "
                     f"({len(o.installed_models)} installed, "
                     f"{len(o.loaded_models)} loaded)")
    else:
        lines.append("Ollama    : UNREACHABLE - start it with `ollama serve`")
    lines.append(f"Tier      : {report.tier}")
    lines.append(f"Main coder: {report.recommended_main_coder}")
    lines.append(f"Helper    : {report.recommended_helper}")
    lines.append(f"Slots     : {report.recommended_parallel_slots}")
    return "\n".join(lines)


def main() -> None:
    log.configure()
    rep = probe()
    if "--json" in sys.argv:
        print(json.dumps(rep.to_dict(), indent=2, default=str))
    else:
        print(pretty(rep))


if __name__ == "__main__":
    main()
