"""Per-project workspace: filesystem + git.

Every project lives in its own folder, `workspaces/<slug>/`, which is its own
local git repository (no remote; nothing is pushed). Each agent commits only
the files it wrote, one commit per role, authored as that role, so `git log`
reads like a real team's history:

    docs/01-requirements.md   requirements_analyst
    docs/02-analysis.md       systems_analyst
    docs/03-architecture.md   architect
    data/*, js/store.js, index.html ... the developers
    docs/05-review.md         reviewer
    docs/06-test-report.md    qa
    docs/07-release.md        devops

Runtime files (the app server's pid/port file) are git-ignored.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..util import logging as log

logger = log.get(__name__)

RUNTIME_FILE = ".ai_studio_runtime.json"
GITIGNORE = f"""# AI Studio runtime files — never committed
{RUNTIME_FILE}
__pycache__/
*.pyc
.DS_Store
Thumbs.db
"""

# Human-readable git authors per role.
ROLE_AUTHOR = {
    "requirements_analyst": "Requirements Analyst",
    "systems_analyst": "Systems Analyst",
    "architect": "Architect",
    "frontend_dev": "Frontend Developer",
    "backend_dev": "Backend Developer",
    "db_dev": "Database Developer",
    "reviewer": "Code Reviewer",
    "qa": "QA Engineer",
    "devops": "DevOps Engineer",
    "maintenance": "Maintenance Lead",
}


class ProjectWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def git_available(self) -> bool:
        return shutil.which("git") is not None

    @property
    def has_repo(self) -> bool:
        return self.git_available and (self.root / ".git").exists()

    def init_git(self) -> bool:
        if not self.git_available:
            logger.warning("git not found on PATH; workspace will not be versioned")
            return False
        try:
            if not (self.root / ".git").exists():
                self._run(["git", "init", "-q"])
                self._run(["git", "config", "user.name", "AI Studio"])
                self._run(["git", "config", "user.email", "studio@local"])
            gi = self.root / ".gitignore"
            if not gi.exists() or RUNTIME_FILE not in gi.read_text(encoding="utf-8", errors="ignore"):
                gi.write_text(GITIGNORE, encoding="utf-8")
                # A runtime file committed by an older version must leave the index.
                subprocess.run(["git", "rm", "-q", "--cached", "--ignore-unmatch", RUNTIME_FILE],
                               cwd=self.root, check=False, capture_output=True)
                self._run(["git", "add", ".gitignore"])
                if self._has_staged():
                    self._run(["git", "commit", "-q", "-m", "chore: initialize workspace"])
            return True
        except subprocess.CalledProcessError as e:
            logger.warning("git init failed: %s", e)
            return False

    def write_file(self, rel_path: str, contents: str) -> Path:
        p = self._safe(rel_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(contents, encoding="utf-8")
        return p

    def read_file(self, rel_path: str) -> str | None:
        p = self._safe(rel_path)
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="replace")

    def commit(self, message: str, author_agent: str,
               paths: list[str] | None = None) -> str | None:
        """Commit `paths` (or, when None, every tracked/untracked change that
        is not ignored) as `author_agent`. Empty commits are skipped."""
        if not self.has_repo:
            return None
        try:
            if paths is not None:
                if not paths:
                    return None
                safe = [str(self._safe(p).relative_to(self.root)).replace("\\", "/")
                        for p in paths]
                self._run(["git", "add", "-A", "--", *safe])
            else:
                self._run(["git", "add", "-A"])
            if not self._has_staged():
                return None
            name = ROLE_AUTHOR.get(author_agent, author_agent)
            self._run(["git", "commit", "-q",
                       "--author", f"{name} <{author_agent}@ai-studio.local>",
                       "-m", f"{message}\n\nAgent: {author_agent}"])
            return subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.root, check=True, capture_output=True, text=True,
            ).stdout.strip()
        except subprocess.CalledProcessError as e:
            logger.warning("git commit failed: %s", e.stderr if hasattr(e, "stderr") else e)
            return None

    def log(self, limit: int = 100) -> list[dict[str, object]]:
        """Commit history, newest first."""
        if not self.has_repo:
            return []
        sep = "\x1f"
        r = subprocess.run(
            ["git", "log", f"-{limit}", "--name-only",
             f"--format=\x1e%H{sep}%an{sep}%ae{sep}%aI{sep}%s"],
            cwd=self.root, capture_output=True, text=True, check=False,
        )
        out: list[dict[str, object]] = []
        for chunk in r.stdout.split("\x1e"):
            chunk = chunk.strip("\n")
            if not chunk:
                continue
            head, *files = chunk.split("\n")
            parts = head.split(sep)
            if len(parts) < 5:
                continue
            sha, author, email, when, subject = parts[:5]
            out.append({
                "sha": sha, "short": sha[:7], "author": author,
                "agent": email.split("@")[0] if email.endswith("@ai-studio.local") else None,
                "date": when, "subject": subject,
                "files": [f for f in files if f.strip()],
            })
        return out

    def _has_staged(self) -> bool:
        return subprocess.run(["git", "diff", "--cached", "--quiet"],
                              cwd=self.root, check=False).returncode != 0

    def _safe(self, rel_path: str) -> Path:
        p = (self.root / rel_path).resolve()
        if os.path.commonpath([str(p), str(self.root)]) != str(self.root):
            raise ValueError(f"path escapes workspace: {rel_path}")
        return p

    def _run(self, args: list[str]) -> None:
        subprocess.run(args, cwd=self.root, check=True,
                       capture_output=True, text=True)
