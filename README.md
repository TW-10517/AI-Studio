# AI Studio

A local-only multi-agent software studio. You describe an app in plain
language; a team of specialist LLM agents takes it through the full SDLC
(requirements → analysis → design → dev → review → QA → ops → maintenance)
and produces a runnable app hosted inside the studio. Every model runs on
your own machine via Ollama — no cloud calls.

Status: **Phase A + Phase B** complete. The backend boots, probes your
hardware, auto-selects model sizes, exposes REST + WebSocket APIs, and ships
a scheduler that can walk the SDLC DAG. Real agent prompts (Phase C) and the
React UI (Phase D) are next.

## What's in the box

- `docs/ARCHITECTURE.md` — full component map, event schema, scheduler design,
  UI direction.
- `docs/AGENTS.md` — persona + system prompt + output schema + checklist for
  every SDLC agent.
- `backend/ai_studio/hardware.py` — Phase A hardware probe (CPU, RAM,
  NVIDIA/AMD/Apple-Silicon GPUs, Ollama status). Auto-recommends main-coder,
  helper, and parallel-slot count.
- `backend/ai_studio/monitor.py` — 1 Hz resource telemetry streamed as
  `resource.sample` events.
- `backend/ai_studio/ollama_setup.py` — sets `OLLAMA_FLASH_ATTENTION`,
  `OLLAMA_KV_CACHE_TYPE`, `OLLAMA_NUM_PARALLEL`, `OLLAMA_MAX_LOADED_MODELS`,
  verifies installed models, and prints the exact `ollama pull` commands for
  anything missing.
- `backend/ai_studio/llm/` — adapter protocol + Ollama implementation with a
  JSON-tolerant parser and a one-shot repair turn.
- `backend/ai_studio/orchestrator/` — event bus, task DAG, workspace/git
  helper, agent base class, scheduler.
- `backend/ai_studio/api/` — FastAPI app with `/api/healthz`,
  `/api/hardware`, `/api/models`, `/api/projects`, `/api/events`, and a
  `/ws/events` WebSocket that streams live telemetry + lifecycle events.

## Setup (Windows / PowerShell)

Prerequisites: Python 3.11+, git, and [Ollama](https://ollama.com) running
locally. On this machine (i5-1334U, 32 GB, no dGPU) the probe will pick the
CPU-only 24 GB tier → `qwen2.5-coder:7b` main + `qwen2.5:3b` helper.

```powershell
# from the repo root
./scripts/bootstrap.ps1
```

The script creates `.venv/`, installs dependencies, and runs the hardware
probe so you can see the detected tier before starting the server.

Pull the recommended models (the probe prints the exact commands):

```powershell
ollama pull qwen2.5-coder:7b
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
```

Start the backend:

```powershell
./.venv/Scripts/python.exe backend/main.py
# → http://127.0.0.1:8765
```

Try it:

```powershell
curl http://127.0.0.1:8765/api/healthz
curl http://127.0.0.1:8765/api/hardware
curl http://127.0.0.1:8765/api/models
```

## Setup (macOS / Linux)

```bash
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements.txt
python -m ai_studio.hardware         # inspect your tier
python backend/main.py               # start the API
```

## Tests

```powershell
./.venv/Scripts/python.exe -m pytest backend/tests -q
```

Covers the DAG (default template, parallel devs, cycle detection, bounce
budget), the hardware probe smoke test, and the JSON-tolerant parser.

## Model tiers (auto-detected)

| Tier               | Main coder             | Helper        | Slots |
|--------------------|------------------------|---------------|-------|
| CPU-only, ≤16 GB   | qwen2.5-coder:1.5b     | qwen2.5:1.5b  | 1     |
| CPU-only, 24–32 GB | qwen2.5-coder:7b       | qwen2.5:3b    | 1     |
| 8 GB VRAM          | qwen2.5-coder:7b       | qwen2.5:3b    | 2     |
| 16 GB VRAM         | qwen2.5-coder:14b      | qwen2.5:3b    | 3     |
| 24 GB+ VRAM        | qwen2.5-coder:32b      | qwen2.5:7b    | 4     |

Override by exporting `AI_STUDIO_MAIN_CODER` / `AI_STUDIO_HELPER`.

## Roadmap

- **Phase A** ✅ hardware probe, monitor, Ollama auto-config.
- **Phase B** ✅ orchestrator, DAG, scheduler, event bus, agent base, Ollama
  adapter, SQLite, API skeleton.
- **Phase C** — all 9 agents with real system prompts, clarify/assumption
  loop, phase-to-phase hand-offs.
- **Phase D** — React + Vite + Tailwind UI: animated agent office, app
  gallery, resource dashboard. See `docs/ARCHITECTURE.md` §12 for the visual
  language.
- **Phase E** — running generated apps inside the studio + in-app change
  requests.
- **Phase F** — perf tuning, batching, multi-GPU placement.

## Why this design

Three choices worth calling out:

1. **Events are the UI contract.** Every agent action emits a typed event
   with everything the UI will later want to render (role, phase, duration,
   tokens, hand-off reason). Phase D can be built against recorded event
   streams.
2. **Hardware-adaptive from the probe, never hard-coded.** The CPU-only
   laptop and a 24 GB workstation share the same code path; only the
   recommended-model table changes.
3. **JSON + repair turn, not tool-calling.** Smaller local coder models are
   unreliable at native tool-call protocols. A strict JSON schema plus one
   repair turn on parse failure is cheaper and more deterministic.
