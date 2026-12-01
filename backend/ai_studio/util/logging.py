"""Structured logging. Stdlib only — stays usable before deps are installed."""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure(level: str | None = None, logfile: Path | None = None) -> None:
    lvl = (level or os.environ.get("AI_STUDIO_LOG", "INFO")).upper()
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(lvl)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    if logfile:
        logfile.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(logfile, maxBytes=2_000_000, backupCount=3,
                                 encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


def get(name: str) -> logging.Logger:
    return logging.getLogger(name)
