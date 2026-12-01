# AI Studio — Architecture

A local-only multi-agent software studio. Users describe apps in plain language;
a team of specialized LLM agents takes them through the full SDLC and produces
runnable apps hosted inside the studio.

## 1. Guiding principles

1. **Local only.** No cloud calls at runtime. All inference via Ollama (first
   choice) or llama.cpp/vLLM through a thin adapter.
2. **Hardware-adaptive.** The studio probes CPU/RAM/GPU on startup and picks
   model sizes, parallel-slot counts, and worker-process counts. Nothing is
   hard-coded.
3. **Events, not polls.** Every agent action emits a typed event. The UI is a
   live view over that event stream — no fake progress bars.
4. **Single source of truth per project.** Requirements, design, decisions,
   assumptions, task board, and code index live in one SQLite DB + git
   workspace per generated app. Only the orchestrator writes shared docs;
   agents propose patches.
5. **Think-then-act.** Every agent checks sufficiency, then either asks a
   clarifying question or logs an explicit ASSUMPTION and continues.

## 2. Top-level components

```
+-------------------------+        +---------------------------------+
|  React/Vite frontend    | <----> |  FastAPI backend                |
|  - Agent-office view    |   WS   |   - Orchestrator                |
|  - App gallery          |  SSE   |   - Scheduler + task DAG        |
|  - Resource dashboard   |        |   - Event bus (asyncio + WS)    |
|  - Live log / timeline  |        |   - Agent runtime               |
+-------------------------+        |   - LLM adapter (Ollama/...)    |
                                   |   - Hardware probe + monitor    |
                                   |   - Project storage (SQLite+git)|
                                   +---------------------------------+
                                             |            |
                                             v            v
                                   +-----------------+  +------------------+
                                   | Ollama server   |  | Generated-app    |
                                   | (local, 11434)  |  | sandboxes (proc) |
                                   +-----------------+  +------------------+
```

## 3. Folder layout

```
ai-studio/
  backend/
    ai_studio/
      config.py            # Hardware-adapted runtime config
      hardware.py          # Phase A: CPU/RAM/GPU probe
      monitor.py           # Phase A: live resource telemetry
      ollama_setup.py      # Phase A: Ollama env + model recommender
      llm/                 # LLM adapter layer
        base.py
        ollama_adapter.py
        registry.py
      orchestrator/        # Phase B
        events.py          # Event schema + async bus
        dag.py             # Task DAG
        scheduler.py       # VRAM/CPU-aware scheduler
        agent_base.py      # Base agent runtime
        project.py         # Project workspace + git
      agents/              # Phase C: one module per role
      api/
        app.py             # FastAPI app factory
        ws.py              # WebSocket endpoints
        routes.py          # REST
      storage/
        db.py              # SQLite
        models.py          # Pydantic domain models
      util/
        logging.py
    main.py                # uvicorn entry
    requirements.txt
  frontend/                # Phase D: React + Vite + Tailwind
  docs/
    ARCHITECTURE.md
    AGENTS.md
  workspaces/              # one subfolder per generated app (git repos)
  data/
    ai_studio.sqlite
  scripts/
    bootstrap.ps1
```

## 4. Data model (SQLite)

- `projects(id, name, slug, created_at, status, workspace_path)`
- `events(id, project_id, ts, agent, phase, type, payload_json)`
- `tasks(id, project_id, phase, agent, status, inputs_json, outputs_json,
   depends_on_json, priority, created_at, started_at, finished_at)`
- `assumptions(id, project_id, agent, text, resolved, created_at)`
- `questions(id, project_id, agent, text, answer, created_at, answered_at)`
- `decisions(id, project_id, title, body_md, created_at)`
- `commits(id, project_id, sha, message, author_agent, ts)`

All shared-document writes (requirements.md, design.md, decisions log) are
plain files in the project workspace committed through git.

## 5. Event schema

Events are JSON objects on an asyncio pub/sub bus, persisted to `events` and
broadcast over `/ws/events` to subscribed UIs.

```jsonc
{
  "id": "evt_01HXYZ...",
  "ts": "2026-11-25T08:30:00Z",
  "project_id": "proj_abc",
  "agent": "frontend_dev",          // or "orchestrator", "system"
  "phase": "development",
  "type": "task.started",           // see event types below
  "payload": { /* type-specific */ }
}
```

Event types:
- `project.created | project.updated | project.failed`
- `agent.state_changed` — `{ from, to }` (idle/thinking/working/waiting_user/blocked/done)
- `task.queued | task.started | task.progress | task.finished | task.failed`
- `handoff` — `{ from_agent, to_agent, reason, artifact_refs }`
- `question.asked | question.answered`
- `assumption.logged`
- `file.written | file.patched` — `{ path, bytes, commit_sha }`
- `commit.created` — `{ sha, message }`
- `log.token` — streaming partial model output (optional, throttled)
- `resource.sample` — periodic telemetry (CPU/RAM/GPU/VRAM/tokens-per-sec)

## 6. Task DAG

Each project run is a DAG. Nodes are tasks; edges are `depends_on`. Scheduler
walks the frontier — any task whose deps are all `finished` and whose required
model slots are available is dispatched.

Default template for a new app:

```
req_gather -> req_analyze -> design -> [fe_dev, be_dev, db_dev] -> integrate
            -> review -> qa_test -> (loop on bugs) -> devops_build -> ready
```

Change requests re-enter via `maintenance_triage` which decides the lowest
phase that must restart and splices new nodes in.

Retry-loop guard: every edge carries `max_bounces` (default 3). Exceeding it
promotes to a user question rather than looping forever.

## 7. Agent communication protocol

Agents never call each other directly. They write **task outputs** (structured
JSON + optional file patches) and **emit events**. The orchestrator routes
outputs to the next agent's task inputs.

Each agent's step runs this loop:

```
1. read_context(project)       # requirements, design, prior decisions, code index
2. plan()                      # private chain-of-thought, stored, not streamed to UI
3. check_sufficiency()
     -> ok:        act()
     -> missing:   ask_question() OR log_assumption_and_act()
4. act()                       # produce structured output
5. self_check(checklist)
6. emit handoff / events
```

Agent outputs are strict JSON validated against a per-agent Pydantic schema.
On a JSON-parse failure the adapter runs a "repair" turn with the schema and
the raw output; after 2 failed repairs the task is marked `failed` and routed
to the orchestrator.

## 8. LLM adapter

`llm/base.py` defines:

```python
class LLMAdapter(Protocol):
    async def chat(messages, *, model, schema=None, temperature=0.2,
                   max_tokens=None, stream=False) -> LLMResult: ...
    async def embed(texts, *, model) -> list[list[float]]: ...
    async def list_models() -> list[ModelInfo]: ...
    async def pull(model: str) -> AsyncIterator[PullProgress]: ...
```

`ollama_adapter.py` implements it over Ollama's `/api/chat`, `/api/embeddings`,
`/api/tags`, `/api/pull`. A `registry.py` keeps per-role model assignments
(main-coder, helper, embedder) resolved from the hardware probe.

## 9. Scheduler design

Inputs: task DAG frontier, each task's required role, estimated prompt+output
token count, priority.

Resource model (phase A probes these):

- `cpu_physical_cores`
- `ram_total_gb`, `ram_free_gb`
- For each GPU: `vram_total_gb`, `vram_free_gb`
- Loaded models (from Ollama `/api/ps`) with memory cost

Decisions:

1. **Parallel inference slots** per model = `floor(vram_free / kv_cache_per_slot)`
   on GPU, or `min(2, physical_cores // 4)` on CPU-only.
2. **Model placement:** pin the main coder to the GPU with most free VRAM.
   Helper model runs CPU if GPU space tight. Never duplicate weights.
3. **Dispatch:** task goes to first available slot of its required model.
   Independent dev tasks (fe/be/db) run concurrently when slots exist.
4. **CPU workers** (builds, tests, lint, file-indexing) run in a
   `ProcessPoolExecutor(max_workers = physical_cores - 2)`.
5. **Back-pressure:** if Ollama queue > N or VRAM critical, scheduler holds
   new dispatches and emits `resource.pressure`.

## 10. Hardware probe (Phase A)

- `platform`, `cpu` via `psutil` + `cpuinfo` (model name, physical cores,
  threads, base clock).
- `ram`: `psutil.virtual_memory()`.
- GPUs:
  - NVIDIA: `pynvml` (optional import; gracefully skipped if absent).
  - AMD: `rocm-smi --json` subprocess (optional).
  - Apple Silicon: `system_profiler SPDisplaysDataType -json` + unified-memory
    heuristic.
- Ollama: query `/api/tags`, `/api/ps`, `/api/version`. If server unreachable,
  monitor stays active and reports `ollama.down`.

Recommender table (installed on first run; the user can override):

| Tier               | Main coder                 | Helper             | Parallel slots |
|--------------------|----------------------------|--------------------|----------------|
| CPU-only, ≤16 GB   | qwen2.5-coder:1.5b-q4      | qwen2.5:1.5b       | 1              |
| CPU-only, 24–32 GB | qwen2.5-coder:7b-q4        | qwen2.5:3b         | 1–2            |
| 8 GB VRAM          | qwen2.5-coder:7b-q4        | qwen2.5:3b         | 2              |
| 16 GB VRAM         | qwen2.5-coder:14b-q4       | qwen2.5:3b         | 3              |
| 24 GB+ VRAM        | qwen2.5-coder:32b-q4       | qwen2.5:7b         | 4              |

Phase-1 target (current laptop: i5-1334U, 32 GB, no dGPU) → CPU-only 24–32 GB
row. Main coder is slow on CPU but correctness still holds; the UI shows this
honestly ("CPU-only mode — expect minutes per step").

## 11. Monitor (Phase A)

A `ResourceMonitor` asyncio task samples every 1 s and publishes
`resource.sample` events:

```jsonc
{
  "cpu_percent_per_core": [...],
  "cpu_percent_total": 54.2,
  "ram_used_gb": 17.3, "ram_total_gb": 31.7,
  "gpus": [ { "index": 0, "name": "...", "util_percent": 71,
              "vram_used_gb": 6.1, "vram_total_gb": 8.0, "temp_c": 68 } ],
  "ollama": { "loaded_models": [...], "queue_depth": 2 },
  "tokens_per_sec_by_agent": { "architect": 11.4 }
}
```

The frontend's dashboard subscribes to this and renders per-core bars, VRAM
gauges, a live tokens/sec sparkline per agent, and the loaded-model list.

## 12. UI design direction (Phase D)

Modern, calm, information-dense but not noisy. Not a retro skeuomorphic
"office", not a flat 2010s dashboard.

- **Stack:** Vite + React + TypeScript, Tailwind CSS, shadcn/ui for primitives,
  Framer Motion for state transitions, Recharts for small timeseries, Lucide
  icons. Canvas (or PixiJS) layer only for the agent-office hand-off animations.
- **Visual language:** dark-first with a true-light variant; neutral slate
  background; a single accent hue (electric indigo) for live/active states;
  success/warn/error restricted to status chips. System font stack
  (Inter/SF/Segoe). Generous 8-pt spacing grid. Soft 1-px borders, no
  drop-shadow cards.
- **Agent office view:** nine workstations arranged as a hex/grid with a
  subtle isometric tilt. Each station = an SVG character + nameplate + state
  halo (color-coded ring, Framer-animated). Hand-offs render as a small
  document glyph traveling along a bezier from one station to another, with
  a short caption pulled from the `handoff` event.
- **App gallery:** card grid with cover (auto-generated gradient from app
  name), status chip, version, last-change timestamp; click opens the app in
  an in-studio runner frame with a side rail of change requests.
- **Resource dashboard:** sticky right rail or dedicated tab; compact per-core
  bars (not 100 giant gauges), VRAM donuts, a sparkline strip for tokens/sec
  per active agent.
- **Motion:** every state change (idle → thinking → working → done) animates,
  but each animation ≤ 300 ms. No perpetual spinners; use shimmer only where
  streaming output appears.
- **Accessibility:** WCAG AA contrast, focus rings visible, prefers-reduced-
  motion disables the office choreography and keeps only state-color changes.

This is described here so Phase A+B output is shaped to feed this UI cleanly
(every event carries what the UI will want to render).

## 13. Sandboxing generated apps

Phase-1: `subprocess.Popen` with a working directory inside the project
workspace, `resource.setrlimit` on POSIX / `Job Objects` on Windows for CPU +
memory caps, stdout/stderr piped into `events`. Web apps get a random
`127.0.0.1` port; the studio proxies them under `/apps/<id>/` and renders in
an `<iframe sandbox>`. Phase-2 optional Docker runner behind the same interface.

## 14. Change-request flow

Inside a running app the studio injects a floating "Request a change" button
(for apps it generated). Submissions become `change_request` events tagged
with the app id, routed to the Maintenance agent, which produces a
`maintenance_plan` task that splices new DAG nodes into the project.

## 15. Failure handling

- **Ollama down:** scheduler holds, UI banner "Local model server unreachable",
  monitor keeps trying `/api/version` every 5 s.
- **Out-of-VRAM:** adapter catches Ollama 500 → scheduler reduces parallel
  slots by 1 and retries; if slots == 0, pauses and emits `resource.pressure`.
- **Bad JSON from model:** adapter runs a repair turn (schema + raw text);
  after 2 fails, task → `failed`, orchestrator routes to a review step.
- **Build/test failures:** QA emits `qa.failed` with logs; orchestrator loops
  back to developer up to `max_bounces`, then asks the user.
- **Agent loop guard:** per-task retry counter, per-edge bounce counter, and
  a global per-project wall-clock budget (default 30 min on CPU-only).

## 16. Phase roadmap (implementation order)

- **Phase A** (this delivery): hardware probe, resource monitor, Ollama setup
  & recommender, config loader, logging. CLI `python -m ai_studio.hardware`
  prints a full probe report.
- **Phase B** (this delivery): FastAPI app, WebSocket event bus, DAG + task
  model, scheduler skeleton (role-based dispatch, no agents yet),
  agent-base class, Ollama LLM adapter, project/workspace scaffolding, SQLite
  storage. `/healthz`, `/api/hardware`, `/ws/events`, `/api/projects`.
- **Phase C**: all 9 agents with full system prompts + clarify/assumption
  loop + back-and-forth.
- **Phase D**: React UI — office view, gallery, dashboard.
- **Phase E**: running generated apps inside the studio + in-app change
  requests.
- **Phase F**: perf tuning, batching, multi-GPU placement, bigger-machine
  scaling.
