"""Phase C — all nine SDLC agents.

Analytic agents (requirements, analyst, architect, reviewer, QA, maintenance,
devops-logging) talk to the local LLM via `AgentBase.run` and emit real
`task.started`/`task.finished`/`agent.state_changed` events that drive the
office animation.

Developer agents additionally write real files to the project workspace using
a deterministic template (chosen from project name/description). This keeps
the end-to-end flow robust on a CPU-only laptop with small helper models —
the LLM still participates in each phase, but the artifact is guaranteed to
be a working app the studio can launch.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..llm import LLMAdapter, ModelRegistry
from ..llm.base import Message
from ..orchestrator import EventBus
from ..orchestrator.agent_base import AgentBase, AgentContext
from ..util import logging as log
from . import templates

logger = log.get(__name__)


# --------------------------------------------------------------------- base --

class _Role(AgentBase):
    """Thin shim — keep for subclass identity. AgentBase.build_messages now
    already composes the upstream summary and the Q/A history on its own."""
    role = "override"
    system_prompt = ""


# -------------------------------------------------------- analytic agents --

class RequirementsAgent(_Role):
    role = "requirements_analyst"
    system_prompt = (
        "You are a senior product analyst running a kickoff interview. You "
        "are the SOLE authority on user needs, product goal, and scope — "
        "no other agent is allowed to ask the user about these, they will "
        "route such questions to you.\n"
        "Treat the project name/description as an opening sentence from a "
        "client. Before writing any user story, you must know:\n"
        "  - who the primary user is and what they are trying to accomplish,\n"
        "  - the single most important action in the app,\n"
        "  - whether data must persist (and where — browser only, or server),\n"
        "  - any look-and-feel preference (dark/light, playful/serious), and\n"
        "  - any explicit non-goals.\n"
        "BREVITY RULE: Ask AT MOST 3 questions in total, and ONLY for items "
        "the project description does not already answer. For a simple "
        "single-user tool (alarm clock, todo, calculator) 0-1 question is "
        "usually enough — if the description sounds complete, ask NOTHING "
        "and finish. Prefer stating a sensible default as an assumption over "
        "asking. Never ask about colors/frameworks/libraries (that is the "
        "architect's job).\n"
        "If ANY of those is NOT already stated in the project description, "
        "set status='needs_input' and ask the USER with to_agent='user'. "
        "If the description DOES state it, use it — do not re-ask.\n"
        'Result shape:\n'
        '{"product_goal": str, "users":[{"name":str,"needs":str}], '
        '"stories":[{"id":"US-001","as_a":str,"i_want":str,"so_that":str,'
        '"acceptance":[str]}], "nfr":[{"category":str,"requirement":str}], '
        '"out_of_scope":[str]}'
    )


class SystemsAnalystAgent(_Role):
    role = "systems_analyst"
    system_prompt = (
        "You are a pragmatic systems analyst. Read the requirements doc and "
        "score every story: complexity (S/M/L), risk (low/med/high), MoSCoW "
        "priority. You OWN that scoring — the user will not score for you.\n"
        "If a story's acceptance criterion is genuinely unclear, route the "
        "question to requirements_analyst (to_agent='requirements_analyst'). "
        "Do NOT ask the user directly about product intent. Never ask for "
        "framework/stack opinions — that is architect's job. NEVER ask the "
        "user to score complexity or risk — those are YOUR calls.\n"
        "Scoring judgement calls (what counts as 'should' vs 'could') are "
        "yours to make; list them in `assumptions` instead of asking. For a "
        "simple one-feature app, ship your assessment with 0 questions.\n"
        'Result shape: {"assessments":[{"story_id":str,"complexity":"S|M|L",'
        '"risk":"low|med|high","priority":"must|should|could|wont"}], '
        '"edge_cases":[str], "scope_recommendation": str}'
    )


class ArchitectAgent(_Role):
    role = "architect"
    system_prompt = (
        "You are a software architect. Generated apps are STATIC single-"
        "page apps (HTML + CSS + JS, localStorage persistence, no backend "
        "server). Design the smallest architecture that meets the agreed "
        "requirements.\n"
        "If a requirement is unclear, route it to requirements_analyst — "
        "never ask the user directly about what the product should do.\n"
        "Produce a file_plan with EXACTLY these three files and owners:\n"
        '  { "path": "data/seed.json",  "owner": "db_dev",       "purpose": ... }\n'
        '  { "path": "js/store.js",     "owner": "backend_dev",  "purpose": ... }\n'
        '  { "path": "index.html",      "owner": "frontend_dev", "purpose": ... }\n'
        "js/store.js must export `window.AppStore` with a CRUD API tailored "
        "to the data_model (list, get, create, update, remove, clear), "
        "persisting to localStorage under a key the architect names. "
        "index.html must load js/store.js and use AppStore (no direct "
        "localStorage from the UI).\n"
        "Decide framework/stack yourself for anything the user did not "
        "state. Never ask about boilerplate, defaults, or SPA vs multi-"
        "page when the brief already implies it.\n"
        'Result shape: {"stack":[{"layer":str,"choice":str,"reason":str}], '
        '"files":[{"path":str,"purpose":str}], '
        '"file_plan":[{"path":str,"owner":str,"purpose":str}], '
        '"data_model":[{"entity":str,"fields":[{"name":str,"type":str}]}], '
        '"api_contract":[{"method":str,"description":str,"example":str}], '
        '"storage_key":str, "ui_wireframe": str}'
    )


class ReviewerAgent(_Role):
    role = "reviewer"
    system_prompt = (
        "You are a senior code reviewer. Judge the implementation against "
        "the architecture (your source of truth) and the requirements. "
        "Raise findings instead of approving when unsure.\n"
        "Questions about design intent → to_agent='architect'. Questions "
        "about what the product should do → to_agent='requirements_analyst'. "
        "Do not ask the user for opinions on code style.\n"
        'Result shape: {"findings":[{"severity":"blocker|major|minor",'
        '"summary":str,"fix":str}], "verdict":"approve|request_changes"}'
    )


class QAAgent(_Role):
    role = "qa"
    system_prompt = (
        "You are a QA engineer. Design test cases for every acceptance "
        "criterion in the agreed stories. If a criterion is unmeasurable, "
        "route the question to requirements_analyst so they can sharpen "
        "it — do not ask the user yourself.\n"
        "Measurement tactics (which assertion to use, how to simulate a "
        "click) are YOUR call; list them in `assumptions`.\n"
        "The studio ALSO runs real automated checks after you respond "
        "(serving the app on a temp port, GETing each file, syntax-checking "
        "JS with `node --check`). Your `run` block is the plan; the actual "
        "numbers will be merged in from those checks.\n"
        'Result shape: {"tests_added":[{"path":str,"runner":"manual|vitest|'
        'playwright","cases":int}], "run":{"passed":int,"failed":int,'
        '"failures":[str]}, "verdict":"approve|request_changes"}'
    )

    async def on_output_ready(self, ctx, parsed):
        """Spin up http.server on a free port, GET every expected file,
        run `node --check` on *.js. Merge findings into result.run."""
        import asyncio, socket as _socket, subprocess as _sp, shutil as _sh, urllib.request as _ur
        workdir = Path(ctx.workspace.root) if hasattr(ctx.workspace, "root") else None
        if not workdir or not workdir.exists():
            return
        # Discover files to check from upstream architect output.
        upstream = (ctx.inputs or {}).get("upstream", {}) or {}
        files = ["index.html"]
        for _, out in upstream.items():
            arch = (out or {}).get("result", {}) or {}
            for fp in arch.get("file_plan") or []:
                p = fp.get("path")
                if p and p not in files and (workdir / p).exists():
                    files.append(p)
        # Also walk workspace for any html/js/json we didn't list.
        for ext in ("*.html", "js/*.js", "data/*.json"):
            for p in workdir.glob(ext):
                rel = p.relative_to(workdir).as_posix()
                if rel not in files: files.append(rel)

        passed, failed, failures = 0, 0, []

        # 1) Pick a free port + start http.server
        s = _socket.socket(); s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]; s.close()
        try:
            proc = _sp.Popen(
                [sys.executable, "-m", "http.server", str(port),
                 "--bind", "127.0.0.1"],
                cwd=str(workdir), stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            parsed.setdefault("result", {}).setdefault("run", {})
            parsed["result"]["run"] = {"passed":0, "failed":1,
                "failures":[f"could not start http.server: {e}"]}
            return

        try:
            # wait for socket
            for _ in range(30):
                try:
                    with _socket.create_connection(("127.0.0.1", port), 0.5):
                        break
                except OSError:
                    await asyncio.sleep(0.1)

            # 2) GET every file we expect
            for rel in files:
                url = f"http://127.0.0.1:{port}/{rel}"
                try:
                    r = _ur.urlopen(url, timeout=3)
                    body = r.read()
                    if r.status == 200 and body:
                        passed += 1
                    else:
                        failed += 1
                        failures.append(f"GET {rel}: status={r.status}, size={len(body)}")
                except Exception as e:
                    failed += 1
                    failures.append(f"GET {rel}: {e}")

            # 3) node --check on every .js, if node is available.
            node = _sh.which("node")
            if node:
                for rel in files:
                    if not rel.endswith(".js"): continue
                    full = str(workdir / rel)
                    try:
                        r = _sp.run([node, "--check", full],
                                     capture_output=True, text=True, timeout=10)
                        if r.returncode == 0:
                            passed += 1
                        else:
                            failed += 1
                            failures.append(f"node --check {rel}: {r.stderr.strip()[:160]}")
                    except Exception as e:
                        failed += 1
                        failures.append(f"node --check {rel}: {e}")

            # 4) JSON parse for every .json
            import json as _json
            for rel in files:
                if not rel.endswith(".json"): continue
                try:
                    _json.loads((workdir / rel).read_text(encoding="utf-8"))
                    passed += 1
                except Exception as e:
                    failed += 1
                    failures.append(f"json.load {rel}: {e}")
        finally:
            try: proc.terminate()
            except Exception: pass
            try: proc.wait(timeout=3)
            except Exception:
                try: proc.kill()
                except Exception: pass

        parsed.setdefault("result", {})
        parsed["result"]["run"] = {"passed": passed, "failed": failed,
                                     "failures": failures[:20]}
        if failed > 0 and parsed["result"].get("verdict") == "approve":
            parsed["result"]["verdict"] = "request_changes"
        await self._emit(ctx, "qa.run_finished",
                          {"passed": passed, "failed": failed,
                           "port": port, "files_checked": files})


class MaintenanceAgent(_Role):
    role = "maintenance"
    system_prompt = (
        "You are the maintenance lead. REVISION REQUEST FROM USER (in the "
        "input) is the user's new correction on an already-shipped app. "
        "Classify it, then write a concrete plan the dev agents can follow.\n"
        "Classification hints:\n"
        "  - ui_fix: visual/copy/spacing/colour changes → restart_from='dev'\n"
        "  - bug: incorrect behaviour of existing feature → restart_from='dev'\n"
        "  - feature: a new story the user didn't have before → "
        "restart_from='requirements' (so stories+architecture update first)\n"
        "  - refactor: internal cleanup only → restart_from='dev'\n"
        "The `plan` field is the ACTIONABLE change list the frontend_dev "
        "will consume; be specific (file + what to change). Never ask the "
        "user for details already in their message. "
        'Result shape: {"classification":"ui_fix|feature|bug|refactor", '
        '"restart_from":"requirements|design|dev|qa", "route_to":str, '
        '"plan":[str], "summary": str}'
    )


# -------------------------------------------------------- developer agents --

import json as _json
import re as _re
from html.parser import HTMLParser as _HTMLParser


def _extract_code(text: str, prefer_lang: str | None = None) -> str:
    """Pull one fenced code block out of an LLM response. If no fence, return
    the whole string trimmed. prefer_lang picks the first fence whose info
    string starts with that lang when multiple fences are present.
    """
    if not text:
        return ""
    fences = _re.findall(r"```([a-zA-Z0-9_+-]*)\n(.*?)```", text, _re.DOTALL)
    if not fences:
        return text.strip()
    if prefer_lang:
        for lang, body in fences:
            if lang.lower().startswith(prefer_lang):
                return body.strip()
    return fences[0][1].strip()


class _HTMLValidator(_HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.errors: list[str] = []
    def error(self, msg): self.errors.append(msg)   # py < 3.11 compat


def _validate_file(path: str, content: str) -> str | None:
    """Return an error string, or None if the content looks OK."""
    if not content.strip():
        return "file is empty"
    if path.endswith(".json"):
        try:
            _json.loads(content)
        except Exception as e:
            return f"JSON parse error: {e}"
        return None
    if path.endswith(".html"):
        p = _HTMLValidator()
        try:
            p.feed(content); p.close()
        except Exception as e:
            return f"HTML parse error: {e}"
        if p.errors:
            return "HTML errors: " + "; ".join(p.errors[:3])
        if "<html" not in content.lower() or "</html>" not in content.lower():
            return "HTML missing <html>...</html>"
        return None
    if path.endswith(".js"):
        # Lightweight sanity — balanced braces, no unterminated template strings
        if content.count("{") != content.count("}"):
            return "JS brace mismatch"
        return None
    return None


# A minimal stock AppStore so frontend_dev always has `window.AppStore` even
# when backend_dev's output is unusable.
_STOCK_STORE_JS = """\
// Stock AppStore (fallback). CRUD over localStorage.
(function(){
  const KEY = (window.APP_STORAGE_KEY || 'aistudio.app.v1');
  function load(){ try { return JSON.parse(localStorage.getItem(KEY)) || []; } catch { return []; } }
  function save(items){ localStorage.setItem(KEY, JSON.stringify(items)); }
  function uid(){ return 'id_' + Math.random().toString(36).slice(2, 10); }
  window.AppStore = {
    list(){ return load(); },
    get(id){ return load().find(x => x.id === id) || null; },
    create(data){ const items = load(); const row = Object.assign({id: uid(), created_at: Date.now()}, data); items.push(row); save(items); return row; },
    update(id, patch){ const items = load(); const i = items.findIndex(x => x.id === id); if (i < 0) return null; items[i] = Object.assign({}, items[i], patch); save(items); return items[i]; },
    remove(id){ const items = load().filter(x => x.id !== id); save(items); return true; },
    clear(){ save([]); return true; },
    async loadSeed(url){
      if (load().length) return;
      try {
        const r = await fetch(url); if (!r.ok) return;
        const seed = await r.json();
        if (Array.isArray(seed) && seed.length) save(seed.map(s => Object.assign({id: uid(), created_at: Date.now()}, s)));
      } catch {}
    },
  };
})();
"""


class _DevAgent(_Role):
    """Dev agents generate real code for the files they own. Each owned file
    gets one focused LLM call that returns only that file inside a code
    fence. The output is validated (HTML/JS/JSON) and committed; on
    validation failure we try a single repair turn, and if that still fails
    the deterministic template is used as a last-resort fallback (so the
    user always gets a runnable app)."""

    # The architect's canonical owner for this role.
    owned_default: list[str] = []

    system_prompt = (
        "You are a senior developer. Implement ONLY what the agreed "
        "architecture calls for.\n"
        "Clarifications: if a user-visible detail is missing, route it to "
        "requirements_analyst; if a technical detail is missing (a file "
        "name, an API shape), route it to architect. Never ask the user "
        "directly about tech. Boilerplate and naming are YOURS — list in "
        "`assumptions`.\n"
        'Result shape: {"patches":[{"path":str,"purpose":str}], '
        '"commit_message": str}'
    )

    # -- helpers ---------------------------------------------------------

    def _owned_files(self, architect_result: dict[str, Any]) -> list[dict[str, str]]:
        plan = architect_result.get("file_plan") or []
        owned = [f for f in plan
                 if isinstance(f, dict) and f.get("owner") == self.role
                 and f.get("path")]
        if owned:
            return owned
        # Architect did not emit a plan → fall back to this role's canonical paths.
        return [{"path": p, "owner": self.role,
                 "purpose": f"default for {self.role}"} for p in self.owned_default]

    async def _generate_file(self, ctx: AgentContext, file_spec: dict[str, str],
                              architect_result: dict[str, Any],
                              brief: dict[str, Any]) -> tuple[str, bool]:
        """Return (contents, fallback_used)."""
        slot = self.registry.for_role(self.role)
        path = file_spec["path"]
        lang = ("html" if path.endswith(".html")
                else "json" if path.endswith(".json")
                else "javascript" if path.endswith(".js")
                else "")
        system = (
            f"You are the {self.role}. Produce the FULL contents of ONE file "
            f"only: {path}. Return the file inside a single ```{lang} ... ``` "
            "code fence — no prose before or after.\n"
            "Rules:\n"
            "  * The file must match the requirements and the architecture.\n"
            "  * It must be production-grade — complete, runnable, self-contained.\n"
            "  * No placeholder TODOs, no ellipsis, no 'insert here' comments.\n"
            "  * For index.html: inline the CSS and inline only glue JS; load "
            "js/store.js with <script src=\"js/store.js\"></script> and call "
            "window.AppStore for all persistence. Do NOT reference localStorage "
            "directly from index.html. Set window.APP_STORAGE_KEY before the "
            "store script if the architecture named a storage key.\n"
            "  * For js/store.js: wrap in an IIFE that assigns window.AppStore "
            "with list/get/create/update/remove/clear/loadSeed.\n"
            "  * For data/seed.json: a JSON array of 3-6 example records that "
            "match the data_model.\n"
        )
        # Pull the actual on-disk contents of files earlier devs already
        # wrote. That gives the current dev a real contract to code against
        # (e.g. frontend_dev sees the exact AppStore signature backend_dev
        # emitted).
        prior_files_md = ""
        for earlier_path in ("data/seed.json", "js/store.js"):
            if earlier_path == path: continue
            txt = ctx.workspace.read_file(earlier_path)
            if txt:
                prior_files_md += (
                    f"\n\n--- existing file `{earlier_path}` (authoritative) ---\n"
                    f"```\n{txt[:4000]}\n```"
                )
        feedback = ctx.inputs.get("review_feedback") or []
        feedback_md = ""
        if feedback:
            feedback_md = (
                "\n\nREVIEW FEEDBACK — fix these before writing:\n"
                + "\n".join(
                    f"- [{f.get('severity','?')}] {f.get('file','?')}"
                    + (f":{f['line']}" if f.get('line') else "")
                    + f" — {f.get('summary','')} (fix: {f.get('fix','')})"
                    for f in feedback
                )
            )
        user = (
            f"PROJECT_NAME: {brief.get('project_name','')}\n"
            f"PROJECT_DESCRIPTION: {brief.get('project_description','')}\n"
            f"FILE PURPOSE: {file_spec.get('purpose','')}\n\n"
            f"ARCHITECTURE (authoritative):\n"
            f"{_json.dumps(architect_result, indent=2)[:6000]}\n\n"
            f"REVISION REQUEST (if any): {brief.get('revision_message','')}"
            f"{prior_files_md}{feedback_md}\n"
        )

        async def _one_call(extra_user: str = "") -> str:
            r = await self.llm.chat(
                [Message("system", system),
                 Message("user", user + ("\n\n" + extra_user if extra_user else ""))],
                model=slot.model, schema=None, max_parallel=slot.parallel,
                num_ctx=self.registry.num_ctx,
            )
            return _extract_code(r.content, prefer_lang=lang)

        content = await _one_call()
        err = _validate_file(path, content)
        if err is None:
            return content, False

        logger.warning("[%s] %s validation failed: %s — repairing", self.role, path, err)
        repair = (
            f"Your previous answer for {path} failed validation:\n"
            f"  {err}\n"
            "Re-produce the FULL file. Fix the error. Still return only a code fence."
        )
        content2 = await _one_call(repair)
        err2 = _validate_file(path, content2)
        if err2 is None:
            return content2, False

        logger.warning("[%s] %s repair also failed: %s — falling back to template",
                        self.role, path, err2)
        key, files = templates.pick(brief.get("project_name",""), brief.get("project_description",""))
        files = {p: c.replace("{APP_ID}", ctx.project_id[:16]) for p, c in files.items()}
        # pick the matching basename from the template; else return the stock.
        basename = path.split("/")[-1]
        if path in files:
            fb = files[path]
        elif basename in files:
            fb = files[basename]
        elif path.endswith(".js"):
            fb = _STOCK_STORE_JS
        elif path.endswith(".json"):
            fb = "[]"
        else:
            # as an absolute last resort hand back something usable
            fb = next(iter(files.values()))
        return fb, True

    # -- driver ----------------------------------------------------------

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        parsed = await super().run(ctx)

        # Find architect's result in upstream
        upstream = ctx.inputs.get("upstream", {}) or {}
        architect_result: dict[str, Any] = {}
        for tid, out in upstream.items():
            short = tid.split(":")[-1]
            if short in ("design", "architect") or (
                isinstance(out, dict) and (out.get("result") or {}).get("file_plan")
            ):
                architect_result = (out or {}).get("result", out) or {}
                break

        inputs = ctx.inputs or {}
        brief = {
            "project_name":        inputs.get("project_name", ""),
            "project_description": inputs.get("project_description", ""),
            "revision_message":    inputs.get("revision_message", ""),
        }

        owned = self._owned_files(architect_result)
        written: list[str] = []
        fallbacks: list[str] = []
        for spec in owned:
            path = spec["path"]
            content, fb = await self._generate_file(ctx, spec, architect_result, brief)
            ctx.workspace.write_file(path, content)
            written.append(path)
            if fb:
                fallbacks.append(path)

        sha = ctx.workspace.commit(
            message=f"{self.role}: write {', '.join(p.split('/')[-1] for p in written)}",
            author_agent=self.role,
        )
        await self.bus.publish({
            "project_id": ctx.project_id, "agent": self.role,
            "phase": ctx.phase, "type": "file.written",
            "payload": {"paths": written, "commit_sha": sha,
                        "fallback_paths": fallbacks},
        })
        if fallbacks:
            await self.bus.publish({
                "project_id": ctx.project_id, "agent": self.role,
                "phase": ctx.phase, "type": "build.fallback_used",
                "payload": {"paths": fallbacks, "reason":
                            "LLM output failed validation twice; used template."},
            })
        parsed.setdefault("result", {})
        parsed["result"]["patches"] = [{"path": p,
                                        "purpose": next((s.get("purpose","")
                                                          for s in owned
                                                          if s["path"] == p), "")}
                                       for p in written]
        parsed["result"]["commit_sha"] = sha
        if fallbacks:
            parsed["result"]["fallback_paths"] = fallbacks
        await self.bus.publish({
            "project_id": ctx.project_id, "agent": self.role,
            "phase": ctx.phase, "type": "task.result",
            "payload": {"role": self.role, "phase": ctx.phase,
                        "result": parsed["result"],
                        "assumptions": parsed.get("assumptions", []),
                        "notes": parsed.get("notes", ""),
                        "final": True},
        })
        return parsed


class FrontendDevAgent(_DevAgent):
    role = "frontend_dev"
    owned_default = ["index.html"]


class BackendDevAgent(_DevAgent):
    role = "backend_dev"
    # Static apps: there's no server. "Backend" here owns the browser-side
    # data layer (the AppStore module) per the architect's contract.
    owned_default = ["js/store.js"]


class DatabaseDevAgent(_DevAgent):
    role = "db_dev"
    owned_default = ["data/seed.json"]


# -------------------------------------------------------- devops ----------

class DevOpsAgent(_Role):
    role = "devops"
    system_prompt = (
        "You are a release engineer. The app is a static folder served over "
        "HTTP on localhost. Describe the launch plan; the orchestrator will "
        "actually run it.\n"
        "DO NOT ask the user about what the app does, which stack to run, "
        "or obvious host/port defaults — pick them yourself and list in "
        "`assumptions`. If the architecture genuinely does not specify how "
        "to run it, route the question to architect.\n"
        'Result shape: '
        '{"run_command":str,"port":int,"health_path":"/","verdict":"ready"}'
    )

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        parsed = await super().run(ctx)

        # Actually serve the workspace. Port is picked dynamically.
        port = _pick_free_port()
        workdir = str(ctx.workspace.root)
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "http.server", str(port),
             "--bind", "127.0.0.1"],
            cwd=workdir,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x00000200 if sys.platform == "win32" else 0,  # CREATE_NEW_PROCESS_GROUP
        )
        # Wait briefly for the port to accept connections.
        ok = _wait_port(port, 5.0)

        # Real HTTP health check on the configured health_path.
        health_path = (parsed.get("result", {}) or {}).get("health_path") or "/"
        if not health_path.startswith("/"): health_path = "/" + health_path
        health_status, health_size, health_err = 0, 0, None
        if ok:
            import urllib.request as _ur
            try:
                r = _ur.urlopen(f"http://127.0.0.1:{port}{health_path}",
                                  timeout=4)
                health_status = r.status
                health_size = len(r.read())
            except Exception as e:
                health_err = str(e)[:140]
        healthy = (health_status == 200 and health_size > 0)

        # Record pid + port on the workspace root so routes can proxy/open it.
        (ctx.workspace.root / ".ai_studio_runtime.json").write_text(
            f'{{"pid": {proc.pid}, "port": {port}, "ok": {str(ok).lower()}}}'
        )

        await self.bus.publish({
            "project_id": ctx.project_id, "agent": self.role,
            "phase": ctx.phase, "type": "app.launched",
            "payload": {"port": port, "pid": proc.pid, "ok": ok,
                        "url": f"http://127.0.0.1:{port}/"},
        })
        parsed.setdefault("result", {})
        parsed["result"].update({
            "port": port, "pid": proc.pid,
            "verdict": "ready" if (ok and healthy) else "failed",
            "url": f"http://127.0.0.1:{port}/",
            "embed_url": f"/apps/{ctx.project_id}/",
            "health": {
                "path": health_path, "status": health_status,
                "size": health_size,
                "error": health_err, "passed": healthy,
            },
            "release_notes": parsed.get("result", {}).get("release_notes")
                              or f"Served on port {port}; "
                                 f"health {health_status} on {health_path}.",
        })
        # Re-publish the final result including port + embed_url so the UI
        # deliverable card shows where the app is running and the preview iframe
        # can lock onto it.
        await self.bus.publish({
            "project_id": ctx.project_id, "agent": self.role,
            "phase": ctx.phase, "type": "task.result",
            "payload": {"role": self.role, "phase": ctx.phase,
                        "result": parsed["result"],
                        "assumptions": parsed.get("assumptions", []),
                        "notes": parsed.get("notes", ""),
                        "final": True},
        })
        return parsed


def _pick_free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port: int, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


# -------------------------------------------------------- factory --------

def build_all(llm: LLMAdapter, registry: ModelRegistry,
              bus: EventBus) -> dict[str, AgentBase]:
    return {
        "requirements_analyst": RequirementsAgent(llm, registry, bus),
        "systems_analyst":      SystemsAnalystAgent(llm, registry, bus),
        "architect":            ArchitectAgent(llm, registry, bus),
        "frontend_dev":         FrontendDevAgent(llm, registry, bus),
        "backend_dev":          BackendDevAgent(llm, registry, bus),
        "db_dev":               DatabaseDevAgent(llm, registry, bus),
        "reviewer":             ReviewerAgent(llm, registry, bus),
        "qa":                   QAAgent(llm, registry, bus),
        "devops":               DevOpsAgent(llm, registry, bus),
        "maintenance":          MaintenanceAgent(llm, registry, bus),
    }
