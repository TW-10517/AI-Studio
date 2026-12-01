"""FastAPI application factory. Wires together hardware probe, Ollama setup,
event bus, monitor, scheduler scaffold, and HTTP+WS routes."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from fastapi.responses import FileResponse, Response

from ..agents import build_all
from ..config import Config, from_env
from ..hardware import probe
from ..llm import ModelRegistry, OllamaAdapter
from ..monitor import ResourceMonitor
from ..ollama_setup import prepare
from ..orchestrator import EventBus
from ..orchestrator.scheduler import Scheduler
from ..storage import Database, get_db
from ..util import logging as log
from .routes import router as api_router
from .ws import router as ws_router

logger = log.get(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    config: Config = app.state.config
    log.configure(logfile=config.data_dir / "logs" / "ai_studio.log")
    # The resource monitor polls Ollama every second; keep those requests out
    # of the log unless something goes wrong.
    import logging as _logging
    _logging.getLogger("httpx").setLevel(_logging.WARNING)
    logger.info("Starting AI Studio on %s:%d", config.host, config.port)

    # 1. hardware probe + Ollama auto-config
    report = probe(config.ollama.base_url)
    setup = prepare(report, config)
    # Every role runs on a 7B-class model by default (coder model for devs +
    # review, general model for analytic roles). AI_STUDIO_FAST=1 opts every
    # role into the small helper model for quick smoke runs.
    m = config.models
    logger.info("Hardware tier=%s coder=%s general=%s helper=%s fast=%s ctx=%d slots=%d",
                report.tier, m.main_coder, m.general, m.helper, m.fast_mode,
                m.num_ctx, config.schedule.parallel_slots_main)
    if setup.missing:
        logger.warning("Pull required: %s", "  ".join(setup.pull_commands))

    # 2. storage
    db: Database = await get_db(config.data_dir / "ai_studio.sqlite")
    # Runs do not survive a backend restart: anything that was mid-run is now
    # stopped, so the gallery never shows a ghost "running" project.
    interrupted = await db.mark_interrupted_runs()
    if interrupted:
        logger.info("Marked %d interrupted project run(s) as stopped", interrupted)

    # 3. event bus + monitor
    bus = EventBus(db=db)
    monitor = ResourceMonitor(bus, config.ollama.base_url)
    await monitor.start()

    # 4. LLM adapter + registry
    llm = OllamaAdapter(base_url=config.ollama.base_url)
    registry = ModelRegistry(config)

    # 5. Phase-C agents (analytic agents talk to the LLM; dev agents also
    #    write files to the workspace and devops serves it on a free port).
    agents = build_all(llm, registry, bus)
    scheduler = Scheduler(db=db, bus=bus, registry=registry, agents=agents)
    app.state.project_runs = {}

    app.state.db = db
    app.state.bus = bus
    app.state.monitor = monitor
    app.state.llm = llm
    app.state.registry = registry
    app.state.scheduler = scheduler
    app.state.hardware = report
    app.state.setup = setup

    try:
        yield
    finally:
        await monitor.stop()
        await db.close()
        logger.info("AI Studio stopped.")


def create_app(config: Config | None = None) -> FastAPI:
    cfg = config or from_env()
    app = FastAPI(title="AI Studio", version="0.1.0", lifespan=_lifespan)
    app.state.config = cfg
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
    )
    app.include_router(api_router, prefix="/api")
    app.include_router(ws_router)

    # Serve the Phase-D-lite dashboard at /, plus its bundled libraries
    # (three.js, fonts) so the studio works fully offline.
    frontend_dir = Path(__file__).resolve().parents[3] / "frontend"
    vendor_dir = frontend_dir / "vendor"
    if vendor_dir.is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/vendor", StaticFiles(directory=vendor_dir), name="vendor")
    frontend_index = frontend_dir / "index.html"
    if frontend_index.exists():
        @app.get("/", include_in_schema=False)
        async def _root() -> FileResponse:
            return FileResponse(frontend_index)

    # Reverse-proxy generated apps under /apps/{pid}/...
    from .routes import _proxy

    @app.get("/apps/{pid}/", include_in_schema=False)
    @app.get("/apps/{pid}/{path:path}", include_in_schema=False)
    async def _app_proxy(pid: str, request: Request, path: str = "") -> Response:
        return await _proxy(pid, path or "", request)

    return app
