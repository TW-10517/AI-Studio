"""Entry point: `python -m backend.main` or `python backend/main.py`."""
from __future__ import annotations

import uvicorn

from ai_studio.api import create_app
from ai_studio.config import from_env


def main() -> None:
    cfg = from_env()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_config=None)


if __name__ == "__main__":
    main()
