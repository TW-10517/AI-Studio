"""REST routes."""
from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel


def _port_alive(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _pick_free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

from ..hardware import probe
from ..orchestrator import ProjectWorkspace
from ..orchestrator.dag import build_default_template, build_revision_template
from ..orchestrator.scheduler import ProjectRun
from ..storage.models import ProjectCreate, ProjectOut

router = APIRouter()


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, Any]:
    return {"ok": True, "version": request.app.version}


@router.get("/hardware")
async def hardware(request: Request) -> dict[str, Any]:
    rep = request.app.state.hardware
    live = probe(request.app.state.config.ollama.base_url)
    rep.ollama = live.ollama
    return rep.to_dict()


@router.get("/models")
async def models(request: Request) -> dict[str, Any]:
    llm = request.app.state.llm
    try:
        installed = await llm.list_models()
    except Exception as e:
        return {"reachable": False, "error": str(e), "installed": []}
    cfg = request.app.state.config
    setup = request.app.state.setup
    installed_names = {m.name for m in installed}
    missing = [m for m in setup.missing if m not in installed_names]
    return {
        "reachable": True,
        "installed": [m.__dict__ for m in installed],
        "assignments": {
            "main_coder": cfg.models.main_coder,
            "helper": cfg.models.helper,
            "embedder": cfg.models.embedder,
        },
        "missing": missing,
        "pull_commands": [f"ollama pull {m}" for m in missing],
    }


@router.get("/projects", response_model=list[ProjectOut])
async def list_projects(request: Request) -> list[ProjectOut]:
    return await request.app.state.db.list_projects()


@router.post("/projects", response_model=ProjectOut, status_code=201)
async def create_project(inp: ProjectCreate, request: Request) -> ProjectOut:
    db = request.app.state.db
    cfg = request.app.state.config
    proj = await db.create_project(inp, cfg.workspaces_dir)
    ws = ProjectWorkspace(Path(proj.workspace_path))
    ws.init_git()
    await request.app.state.bus.publish({
        "project_id": proj.id, "agent": "orchestrator",
        "type": "project.created",
        "payload": {"name": proj.name, "slug": proj.slug,
                    "description": proj.description},
    })
    return proj


@router.get("/projects/{pid}", response_model=ProjectOut)
async def get_project(pid: str, request: Request) -> ProjectOut:
    p = await request.app.state.db.get_project(pid)
    if not p:
        raise HTTPException(404, "not found")
    return p


class ProjectPatch(BaseModel):
    name: str | None = None
    description: str | None = None


@router.patch("/projects/{pid}", response_model=ProjectOut)
async def update_project(pid: str, body: ProjectPatch,
                          request: Request) -> ProjectOut:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    await db.update_project(pid, name=body.name, description=body.description)
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "orchestrator", "type": "project.updated",
        "payload": {"name": body.name, "description": body.description},
    })
    return await db.get_project(pid)


def _kill_app_process(workdir: Path) -> None:
    rt = workdir / ".ai_studio_runtime.json"
    if not rt.exists(): return
    try:
        data = json.loads(rt.read_text())
        pid = int(data.get("pid") or 0)
    except Exception:
        pid = 0
    if pid > 0:
        try:
            import psutil
            if psutil.pid_exists(pid):
                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    try: child.kill()
                    except Exception: pass
                try: proc.kill()
                except Exception: pass
        except ImportError:
            # Best-effort without psutil
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True)
                else:
                    import os, signal
                    os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    try: rt.unlink()
    except Exception: pass


@router.post("/projects/{pid}/stop")
async def stop_project(pid: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    runs = request.app.state.project_runs
    task = runs.get(pid)
    if task is not None and not task.done():
        task.cancel()
    _kill_app_process(Path(p.workspace_path))
    await db.set_project_status(pid, "stopped")
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "orchestrator",
        "type": "project.status_changed", "payload": {"status": "stopped"},
    })
    return {"ok": True, "status": "stopped"}


@router.delete("/projects/{pid}", status_code=200)
async def delete_project(pid: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    runs = request.app.state.project_runs
    task = runs.get(pid)
    if task is not None and not task.done():
        task.cancel()
        try: await asyncio.wait_for(task, timeout=2.0)
        except Exception: pass
    workdir = Path(p.workspace_path)
    _kill_app_process(workdir)
    # Move workspace to trash (recoverable).
    from datetime import datetime as _dt
    trash = workdir.parent / "_trash"
    trash.mkdir(exist_ok=True)
    stamp = _dt.utcnow().strftime("%Y%m%dT%H%M%SZ")
    dest = trash / f"{workdir.name}-{stamp}"
    try:
        if workdir.exists(): workdir.rename(dest)
    except Exception:
        pass
    await db.delete_project(pid)
    runs.pop(pid, None)
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "orchestrator", "type": "project.deleted",
        "payload": {"trashed_to": str(dest)},
    })
    return {"ok": True, "trashed_to": str(dest)}


class RerunIn(BaseModel):
    from_phase: str | None = None     # requirements|analysis|design|development|review|testing|deployment


@router.post("/projects/{pid}/rerun")
async def rerun_project(pid: str, body: RerunIn,
                         request: Request) -> dict[str, Any]:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    runs = request.app.state.project_runs
    existing = runs.get(pid)
    if existing is not None and not existing.done():
        raise HTTPException(409, "a run is already active")

    ws = ProjectWorkspace(Path(p.workspace_path))
    ws.init_git()
    dag = build_default_template(pid)

    # Preload earlier roles from latest_results so we start from `from_phase`.
    outputs: dict[str, Any] = {}
    latest = await db.latest_results(pid)
    phase_order = ["requirements", "analysis", "design", "development",
                   "review", "testing", "deployment"]
    cut_idx = phase_order.index(body.from_phase) if body.from_phase in phase_order else 0
    for node in dag.nodes():
        if phase_order.index(node.phase) < cut_idx and node.agent in latest:
            outputs[node.id] = latest[node.agent]
            node.status = TaskStatus_finished()

    scheduler = request.app.state.scheduler
    seed = {"project_name": p.name, "project_description": p.description}
    run = ProjectRun(
        project_id=pid, dag=dag, workspace=ws, outputs=outputs,
        budget_sec=request.app.state.config.schedule.project_budget_sec,
        seed=seed,
    )
    task = asyncio.create_task(scheduler.run(run), name=f"rerun-{pid}")
    runs[pid] = task
    return {"ok": True, "status": "started", "from_phase": body.from_phase}


def TaskStatus_finished():
    from ..storage.models import TaskStatus
    return TaskStatus.finished


@router.get("/projects/{pid}/commits")
async def project_commits(pid: str, request: Request,
                           limit: int = 100) -> list[dict[str, Any]]:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    ws = ProjectWorkspace(Path(p.workspace_path))
    try: return ws.log(limit=limit)
    except Exception: return []


@router.get("/projects/{pid}/files")
async def project_files(pid: str, request: Request) -> list[dict[str, Any]]:
    """Flat list of files in the workspace (excluding .git, node_modules,
    hidden runtime files, and anything above ~512KB)."""
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    root = Path(p.workspace_path)
    if not root.exists(): return []
    out: list[dict[str, Any]] = []
    SKIP = {".git", "node_modules", "__pycache__", ".venv"}
    for fp in sorted(root.rglob("*")):
        if any(part in SKIP for part in fp.parts): continue
        if not fp.is_file(): continue
        rel = fp.relative_to(root).as_posix()
        if rel.startswith(".") and rel not in ("README.md",): continue
        try: size = fp.stat().st_size
        except Exception: continue
        if size > 512 * 1024: continue
        out.append({"path": rel, "size": size})
    return out


@router.get("/projects/{pid}/file", response_class=PlainTextResponse)
async def project_file(pid: str, path: str, request: Request) -> str:
    """Read a single file from the workspace. Path traversal is blocked by
    resolving under the workspace root."""
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p: raise HTTPException(404, "not found")
    root = Path(p.workspace_path).resolve()
    fp = (root / path).resolve()
    if not str(fp).startswith(str(root)): raise HTTPException(400, "bad path")
    if not fp.is_file(): raise HTTPException(404, "no such file")
    try:
        if fp.stat().st_size > 512 * 1024:
            raise HTTPException(413, "file too large")
        return fp.read_text(encoding="utf-8", errors="replace")
    except UnicodeDecodeError:
        raise HTTPException(415, "binary file")


@router.post("/projects/{pid}/start")
async def start_project(pid: str, request: Request) -> dict[str, Any]:
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p:
        raise HTTPException(404, "not found")
    runs = request.app.state.project_runs
    if pid in runs and not runs[pid].done():
        return {"ok": True, "status": "already_running"}

    ws = ProjectWorkspace(Path(p.workspace_path))
    ws.init_git()
    dag = build_default_template(pid)

    # Seed every dev node's inputs with the project name/description so
    # templates can route correctly.
    seed = {"project_name": p.name, "project_description": p.description}
    outputs: dict[str, dict[str, Any]] = {}
    for n in dag.nodes():
        # mutated at dispatch time via _collect_inputs; here we just make
        # project metadata available by placing it in a synthetic upstream
        pass

    scheduler = request.app.state.scheduler
    run = ProjectRun(
        project_id=pid, dag=dag, workspace=ws, outputs=outputs,
        budget_sec=request.app.state.config.schedule.project_budget_sec,
        seed=seed,
    )
    task = asyncio.create_task(scheduler.run(run), name=f"run-{pid}")
    runs[pid] = task
    return {"ok": True, "status": "started", "task": task.get_name()}


@router.get("/projects/{pid}/runtime")
async def project_runtime(pid: str, request: Request) -> dict[str, Any]:
    """Report whether this project's generated app is actually reachable.

    The runtime file alone is not enough — the http.server subprocess dies
    when the backend restarts and leaves a stale `ok: true` on disk. Probe
    the port before trusting it; delete the file if it's dead.
    """
    p = await request.app.state.db.get_project(pid)
    if not p:
        raise HTTPException(404, "not found")
    rt = Path(p.workspace_path) / ".ai_studio_runtime.json"
    index = Path(p.workspace_path) / "index.html"
    if not rt.exists():
        return {"running": False, "can_relaunch": index.exists()}
    try:
        data = json.loads(rt.read_text())
    except Exception:
        return {"running": False, "can_relaunch": index.exists()}
    port = data.get("port")
    alive = bool(port) and _port_alive(int(port))
    if not alive:
        try: rt.unlink()
        except Exception: pass
        return {"running": False, "can_relaunch": index.exists(),
                "reason": "process_dead"}
    data["running"] = True
    data["url"] = f"http://127.0.0.1:{port}/"
    data["embed_url"] = f"/apps/{pid}/"
    return data


@router.post("/projects/{pid}/relaunch")
async def relaunch_project_app(pid: str, request: Request) -> dict[str, Any]:
    """Re-spawn `python -m http.server` for a project whose generated files
    exist on disk. Used when the orchestrator's devops subprocess died
    (backend restart) but the workspace is still valid.
    """
    p = await request.app.state.db.get_project(pid)
    if not p:
        raise HTTPException(404, "not found")
    workdir = Path(p.workspace_path)
    index = workdir / "index.html"
    if not index.exists():
        raise HTTPException(409, "no index.html — run the project first")

    # If something's already alive on the recorded port, nothing to do.
    rt = workdir / ".ai_studio_runtime.json"
    if rt.exists():
        try:
            d = json.loads(rt.read_text())
            if d.get("port") and _port_alive(int(d["port"])):
                return {"ok": True, "status": "already_running",
                        "port": d["port"],
                        "url": f"http://127.0.0.1:{d['port']}/",
                        "embed_url": f"/apps/{pid}/"}
        except Exception:
            pass

    port = _pick_free_port()
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "http.server", str(port),
         "--bind", "127.0.0.1"],
        cwd=str(workdir),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=0x00000200 if sys.platform == "win32" else 0,
    )
    # Wait up to ~3s for the socket to open.
    import time
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not _port_alive(port, 0.2):
        await asyncio.sleep(0.1)
    ok = _port_alive(port)
    rt.write_text(
        f'{{"pid": {proc.pid}, "port": {port}, "ok": {str(ok).lower()}}}'
    )
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "devops", "type": "app.launched",
        "payload": {"port": port, "pid": proc.pid, "ok": ok,
                    "url": f"http://127.0.0.1:{port}/", "relaunched": True},
    })
    return {"ok": ok, "status": "started", "port": port,
            "url": f"http://127.0.0.1:{port}/", "embed_url": f"/apps/{pid}/"}


@router.get("/projects/{pid}/questions")
async def list_questions(pid: str, request: Request,
                         pending_only: bool = False) -> list[dict[str, Any]]:
    db = request.app.state.db
    return await db.list_questions(pid, pending_only=pending_only)


class AnswerIn(BaseModel):
    question_id: str
    answer: str


@router.post("/projects/{pid}/answer")
async def answer_question(pid: str, body: AnswerIn,
                          request: Request) -> dict[str, Any]:
    db = request.app.state.db
    row = await db.answer_question(body.question_id, body.answer)
    if not row:
        raise HTTPException(404, "question not found")
    # Publish the answer so the UI log reflects it, then wake any agent
    # that is parked in its clarification loop for this project.
    await request.app.state.bus.publish({
        "project_id": pid, "agent": row["agent"],
        "type": "question.answered",
        "payload": {"question_id": body.question_id,
                    "text": row["text"], "answer": body.answer},
    })
    request.app.state.bus.signal_answer(pid)
    return {"ok": True, "question": row}


class ReviseIn(BaseModel):
    message: str
    restart_from: str = "dev"      # dev | design | requirements


@router.get("/projects/{pid}/revisions")
async def list_revisions(pid: str, request: Request) -> list[dict[str, Any]]:
    return await request.app.state.db.list_revisions(pid)


@router.post("/projects/{pid}/revise")
async def revise_project(pid: str, body: ReviseIn,
                         request: Request) -> dict[str, Any]:
    """Accept a post-ship correction and kick off a maintenance revision run.

    Flow: user message → maintenance agent (classify) → re-run dev → review
    → qa → devops. The maintenance agent decides the real `restart_from`
    from the message text; the DAG is built assuming `restart_from` as a
    hint so the necessary nodes exist.
    """
    db = request.app.state.db
    p = await db.get_project(pid)
    if not p:
        raise HTTPException(404, "not found")
    msg = (body.message or "").strip()
    if not msg:
        raise HTTPException(422, "message is empty")

    runs = request.app.state.project_runs
    existing = runs.get(pid)
    if existing is not None and not existing.done():
        raise HTTPException(409, "a run is already active for this project")

    rev_count = await db.count_revisions(pid)
    revision_idx = rev_count + 1
    await db.add_revision(pid, "user", msg)

    # Publish the chat message on the bus so the UI updates instantly.
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "user", "type": "revision.requested",
        "payload": {"message": msg, "revision_idx": revision_idx},
    })
    await request.app.state.bus.publish({
        "project_id": pid, "agent": "orchestrator", "type": "project.started",
        "payload": {"revision": revision_idx},
    })

    ws = ProjectWorkspace(Path(p.workspace_path))
    ws.init_git()
    dag = build_revision_template(pid, revision_idx,
                                  restart_from=body.restart_from)

    scheduler = request.app.state.scheduler
    seed = {
        "project_name":        p.name,
        "project_description": p.description,
        "revision_index":      revision_idx,
        "revision_message":    msg,
    }
    run = ProjectRun(
        project_id=pid, dag=dag, workspace=ws, outputs={},
        budget_sec=request.app.state.config.schedule.project_budget_sec,
        seed=seed, is_revision=True,
    )
    task = asyncio.create_task(scheduler.run(run), name=f"revise-{pid}-{revision_idx}")
    runs[pid] = task
    return {"ok": True, "status": "started", "revision": revision_idx,
            "task": task.get_name()}


@router.get("/projects/{pid}/events")
async def project_events(pid: str, request: Request,
                         limit: int = 200) -> list[dict[str, Any]]:
    evs = await request.app.state.bus.replay(project_id=pid, limit=limit)
    return [e.model_dump(mode="json") for e in evs]


@router.get("/events")
async def recent_events(request: Request, limit: int = 200) -> list[dict[str, Any]]:
    evs = await request.app.state.bus.replay(limit=limit)
    return [e.model_dump(mode="json") for e in evs]


# ----------- reverse proxy so generated apps embed under /apps/{pid}/ -----

@router.get("/__proxy_marker")
async def _proxy_marker() -> dict[str, bool]:
    return {"ok": True}


async def _proxy(pid: str, path: str, request: Request) -> Response:
    p = await request.app.state.db.get_project(pid)
    if not p:
        return JSONResponse({"error": "project not found"}, status_code=404)
    rt_path = Path(p.workspace_path) / ".ai_studio_runtime.json"
    if not rt_path.exists():
        return JSONResponse(
            {"error": "app not running", "pid": pid,
             "hint": "POST /api/projects/{pid}/relaunch to start it"},
            status_code=503,
        )
    try:
        port = int(json.loads(rt_path.read_text()).get("port"))
    except Exception:
        return JSONResponse({"error": "runtime file unreadable"}, status_code=503)

    if not _port_alive(port):
        # Stale pointer: process died. Nuke it so the UI notices.
        try: rt_path.unlink()
        except Exception: pass
        return JSONResponse(
            {"error": "app process is dead", "pid": pid,
             "hint": "POST /api/projects/{pid}/relaunch to restart it"},
            status_code=503,
        )

    url = f"http://127.0.0.1:{port}/{path}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(url)
    except (httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout) as e:
        return JSONResponse(
            {"error": "app unreachable", "detail": str(e)}, status_code=502,
        )
    # Strip hop-by-hop headers. Forward content-type as-is.
    ct = r.headers.get("content-type", "application/octet-stream")
    return Response(content=r.content, status_code=r.status_code, media_type=ct)
