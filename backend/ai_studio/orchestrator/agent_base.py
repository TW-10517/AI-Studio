"""Base class for all SDLC agents.

Implements a human-like think -> check-sufficiency -> (ask questions OR act)
-> self-check loop. When the LLM reports it does not have enough information,
the agent persists the questions, publishes them for the UI, parks itself in
`waiting_user` state, and resumes when the user answers. The loop runs up to
MAX_CLARIFY_ROUNDS before the agent falls back to stated assumptions.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from ..llm import LLMAdapter, ModelRegistry
from ..llm.base import Message
from ..storage import Database
from ..storage.models import AgentState
from ..util import logging as log
from .events import EventBus
from .project import ProjectWorkspace

logger = log.get(__name__)

MAX_CLARIFY_ROUNDS = 3
ANSWER_TIMEOUT_SEC = 900.0   # 15 min — if nobody answers, proceed on assumptions


# Each role is the sole authority over its own domain. If an agent needs
# information from another role's domain, it MUST ask that role (via
# `to_agent`) before escalating to the user. The user is a last resort.
ROLE_DOMAIN: dict[str, str] = {
    "requirements_analyst": (
        "user needs, product goals, business constraints, acceptance criteria, "
        "scope boundaries, user preferences, look-and-feel intent"
    ),
    "systems_analyst": (
        "story-level complexity, risk, priority, scope recommendations, "
        "edge cases derived from the requirements"
    ),
    "architect": (
        "tech stack, file layout, modules, data model, api contracts, "
        "SPA vs multi-page, framework choice, state strategy"
    ),
    "frontend_dev": "frontend file contents, DOM structure, UI event wiring",
    "backend_dev": "backend file contents, API handlers, server-side logic",
    "db_dev": "schema, migrations, seed data, storage choices",
    "reviewer": "code-review verdict and findings against the architecture",
    "qa": "test plan, test cases, pass/fail verdict against acceptance criteria",
    "devops": "run command, port, launch verdict, deployment URL",
    "maintenance": "change classification for incoming requests",
}

# Which upstream role is the first-line authority for a given asker. The
# routing table is ordered — the first role whose output exists is asked.
ROLE_ROUTE: dict[str, list[str]] = {
    "systems_analyst": ["requirements_analyst"],
    "architect":       ["systems_analyst", "requirements_analyst"],
    "frontend_dev":    ["architect", "systems_analyst", "requirements_analyst"],
    "backend_dev":     ["architect", "systems_analyst", "requirements_analyst"],
    "db_dev":          ["architect", "systems_analyst", "requirements_analyst"],
    "reviewer":        ["architect", "requirements_analyst"],
    "qa":              ["requirements_analyst", "systems_analyst", "architect"],
    "devops":          ["architect", "requirements_analyst"],
    "maintenance":     ["requirements_analyst"],
}

# What each role MUST NOT ask the user directly (because somebody upstream
# already owns the answer, or the question is obvious from the brief).
ROLE_FORBIDDEN: dict[str, list[str]] = {
    "systems_analyst": [
        "what the product should do (that's requirements_analyst's domain)",
        "who the user is (ask requirements_analyst)",
        "re-asking acceptance criteria already in the requirements result",
    ],
    "architect": [
        "what the product should do, who uses it, or any requirement detail "
        "(ask requirements_analyst)",
        "story priority or scope (ask systems_analyst)",
        "obvious framework boilerplate the user cannot reasonably know",
    ],
    "frontend_dev": [
        "business rules, user stories, or UX intent (ask requirements_analyst)",
        "stack choice or file layout (ask architect)",
        "low-level CSS/JS questions the dev should decide",
    ],
    "backend_dev": [
        "business rules or user stories (ask requirements_analyst)",
        "stack, routes, or data model (ask architect)",
        "framework-internal defaults the dev should decide",
    ],
    "db_dev": [
        "business rules (ask requirements_analyst)",
        "data model or storage choice (ask architect)",
    ],
    "reviewer": [
        "what the product should do (ask requirements_analyst)",
        "whether a choice matches intent (ask architect)",
        "general opinions on style — judge against the architecture instead",
    ],
    "qa": [
        "what counts as correct (ask requirements_analyst)",
        "which stories matter most (ask systems_analyst)",
    ],
    "devops": [
        "what the app does (ask requirements_analyst)",
        "which stack to run (ask architect)",
        "obvious host/port defaults",
    ],
    "maintenance": [
        "trivia the user cannot know; instead classify from the request text",
    ],
}


# Per-role deliverable checklist used by both the forward prompt and the
# self-review pass. Keep each item single-topic.
ROLE_CHECKLIST: dict[str, list[str]] = {
    "requirements_analyst": [
        "product_goal is one sentence",
        "every story has acceptance in Given/When/Then form",
        "at least one non-functional requirement",
        "out_of_scope is non-empty",
    ],
    "systems_analyst": [
        "every must-have story has an assessment row",
        "risk register has at least one mitigation per high-risk item",
        "at least two edge cases per must-have story",
        "scope_recommendation references specific story ids",
    ],
    "architect": [
        "file_plan contains data/seed.json (db_dev), js/store.js (backend_dev), index.html (frontend_dev)",
        "data_model entities have typed fields",
        "api_contract names each AppStore method",
        "storage_key is set and unique",
    ],
    "reviewer": [
        "verdict is approve or request_changes",
        "every finding has file, severity, summary, fix",
        "findings cover both correctness and the architecture contract",
    ],
    "qa": [
        "tests_added covers every must-have acceptance criterion",
        "run.passed + run.failed accounts for every case",
        "verdict is approve or request_changes",
    ],
    "devops": [
        "run_command is a single shell line",
        "port is numeric",
        "health_path is a URL path",
    ],
}


def _infer_target_role(asker: str, question: str) -> str | None:
    """Pick the upstream role most likely to own this question.

    The LLM is supposed to set `to_agent` itself. When it doesn't, fall back
    to a keyword-weighted match against ROLE_DOMAIN over the asker's
    allowed upstream chain in ROLE_ROUTE. First match wins.
    """
    chain = ROLE_ROUTE.get(asker, [])
    if not chain:
        return None
    q = question.lower()
    keywords = {
        "requirements_analyst": ("user", "story", "goal", "scope", "accept",
                                  "look", "feel", "feature", "requirement",
                                  "persist", "save", "want", "need"),
        "systems_analyst":      ("priority", "risk", "complex", "edge case",
                                  "triage", "assess"),
        "architect":            ("stack", "framework", "file", "module",
                                  "schema", "api", "endpoint", "data model",
                                  "library", "spa", "page", "state"),
    }
    for role in chain:
        kws = keywords.get(role, ())
        if any(k in q for k in kws):
            return role
    # Fallback to the nearest upstream (the role that fed us directly).
    return chain[0]


def _find_upstream_output(upstream: dict[str, Any],
                          role: str | None) -> dict[str, Any] | None:
    """Locate an upstream output for a role. Upstream keys look like
    'phase:role' or just 'role'."""
    if not role:
        return None
    for tid, out in upstream.items():
        tail = tid.split(":")[-1]
        if tail == role:
            return (out or {}).get("result", out)
    return None


@dataclass
class AgentContext:
    project_id: str
    phase: str
    task_id: str
    inputs: dict[str, Any]
    workspace: ProjectWorkspace
    db: Database | None = None


class AgentBase:
    role: str = "base"
    system_prompt: str = "You are a senior specialist agent."
    output_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "status":      {"type": "string",
                            "enum": ["ok", "needs_input", "blocked"]},
            "assumptions": {"type": "array"},
            "questions":   {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text":     {"type": "string"},
                        "to_agent": {"type": "string"},
                    },
                    "required": ["text"],
                },
            },
            "result":      {"type": "object"},
            "handoff":     {"type": "object"},
            "notes":       {"type": "string"},
        },
        "required": ["status", "result"],
    }

    PREAMBLE = (
        "You are a senior specialist inside a local AI software studio.\n"
        "Act like a careful human expert: THINK, then CHECK whether you truly "
        "lack information before asking anything.\n"
        "\n"
        "QUESTION DISCIPLINE — read before you consider asking anything:\n"
        "  1) STAY IN YOUR LANE. Only ask questions that fall inside YOUR "
        "role's domain (listed below as `YOUR DOMAIN`). If the question is "
        "about another role's domain, route it to them by setting "
        "`to_agent` to that role's name — DO NOT ask the user directly.\n"
        "  2) NO OBVIOUS QUESTIONS. Never ask things that are stated in the "
        "project name, project description, upstream outputs, or prior "
        "clarifications. Never ask for 'defaults' a professional would pick. "
        "Never ask the user about framework internals, file paths, host "
        "ports, or boilerplate.\n"
        "  3) CHECK UPSTREAM FIRST. Scan UPSTREAM OUTPUTS and CLARIFICATIONS "
        "SO FAR carefully — if the answer is already there, use it and do "
        "not re-ask it.\n"
        "  4) Each question must be specific, single-topic, and answerable "
        "by whoever `to_agent` targets. Max 5 questions per round.\n"
        "\n"
        "Question item shape (use objects, not bare strings):\n"
        '  {\"text\": \"<the question>\", \"to_agent\": \"<role name>\"}\n'
        "`to_agent` may be any role in YOUR ROUTE (below) or \"user\" ONLY "
        "when the question is truly in your own domain and only the end user "
        "can answer it.\n"
        "\n"
        "Only set status='ok' and fill `result` when you have no outstanding "
        "ambiguity, or when every previously-asked question has been "
        "answered. Every assumption you do make MUST appear in `assumptions`.\n"
        "Respond with ONE JSON object matching the schema — no markdown "
        "fences, no commentary outside the JSON."
    )

    def __init__(self, llm: LLMAdapter, registry: ModelRegistry,
                 bus: EventBus) -> None:
        self.llm = llm
        self.registry = registry
        self.bus = bus

    # ---- hooks for subclasses -------------------------------------------

    def build_messages(self, ctx: AgentContext,
                       qa_history: list[dict[str, str]] | None = None
                       ) -> list[Message]:
        import json as _json
        system = f"{self.PREAMBLE}\n\n{self.system_prompt}"
        upstream = ctx.inputs.get("upstream", {}) or {}
        compact = {}
        for tid, out in upstream.items():
            short = tid.split(":")[-1]
            compact[short] = (out or {}).get("result", out)
        forbidden = ROLE_FORBIDDEN.get(self.role, [])
        route = ROLE_ROUTE.get(self.role, []) + ["user"]
        domain = ROLE_DOMAIN.get(self.role, "(unspecified)")
        parts = [
            f"YOUR ROLE: {self.role}",
            f"YOUR DOMAIN (the ONLY topics you may ask the user about): {domain}",
            f"YOUR ROUTE (allowed `to_agent` values, in priority order): "
            f"{', '.join(route)}",
            "DO NOT ASK:",
            *[f"  - {x}" for x in forbidden],
            "",
            f"PROJECT: {ctx.project_id}",
            f"PHASE: {ctx.phase}",
            f"PROJECT_NAME: {ctx.inputs.get('project_name', '')}",
            f"PROJECT_DESCRIPTION: {ctx.inputs.get('project_description', '')}",
        ]
        rev_msg = ctx.inputs.get("revision_message")
        rev_idx = ctx.inputs.get("revision_index")
        if rev_msg:
            parts.append(
                f"REVISION REQUEST #{rev_idx} FROM USER (authoritative; "
                f"this is a post-ship correction — act on it):\n{rev_msg}"
            )
        parts.append(f"UPSTREAM OUTPUTS:\n{_json.dumps(compact, indent=2)[:14000]}")
        feedback = ctx.inputs.get("review_feedback")
        if feedback:
            parts.append(
                "REVIEW FEEDBACK (authoritative — the reviewer/QA sent these "
                "back to you; address every item in this round):\n"
                + _json.dumps(feedback, indent=2)[:4000]
            )
        checklist = ROLE_CHECKLIST.get(self.role, [])
        if checklist:
            parts.append("QUALITY CHECKLIST — your `result` must satisfy every item:")
            parts.extend(f"  ☐ {c}" for c in checklist)
        if qa_history:
            parts.append("CLARIFICATIONS SO FAR (treat as authoritative):")
            for qa in qa_history:
                parts.append(f"  Q: {qa['q']}")
                parts.append(f"  A: {qa['a']}")
            parts.append(
                "If the user's answers STILL leave gaps for a safe, correct "
                "decision, ask follow-up questions. Otherwise proceed and "
                "fill `result`."
            )
        return [Message("system", system),
                Message("user", "\n".join(parts))]

    async def on_output_ready(self, ctx: AgentContext,
                                parsed: dict[str, Any]) -> None:
        """Hook after task.finished, before self-review and doc render.
        Override to execute real work (tests, launch probe). Mutate
        parsed['result'] in place."""
        return None

    def self_check(self, output: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        if "status" not in output:
            problems.append("missing status")
        if "result" not in output:
            problems.append("missing result")
        return problems

    # ---- driver ---------------------------------------------------------

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        slot = self.registry.for_role(self.role)
        await self._emit(ctx, "agent.state_changed",
                         {"from": AgentState.idle, "to": AgentState.thinking})
        start = time.monotonic()

        qa_history: list[dict[str, str]] = []
        parsed: dict[str, Any] = {}
        result = None

        for round_idx in range(MAX_CLARIFY_ROUNDS + 1):
            await self._emit(ctx, "agent.state_changed",
                             {"from": AgentState.thinking,
                              "to": AgentState.working,
                              "round": round_idx})

            messages = self.build_messages(ctx, qa_history=qa_history)

            if hasattr(self.llm, "chat_json"):
                parsed, result = await self.llm.chat_json(          # type: ignore[attr-defined]
                    messages, model=slot.model, schema=self.output_schema,
                    max_parallel=slot.parallel, on_token=None,
                    num_ctx=self.registry.num_ctx,
                )
            else:
                import json as _json
                result = await self.llm.chat(
                    messages, model=slot.model, schema=self.output_schema,
                    max_parallel=slot.parallel, num_ctx=self.registry.num_ctx,
                )
                try:
                    parsed = _json.loads(result.content)
                except Exception:
                    parsed = {}

            questions = parsed.get("questions") or []
            # Each question may be a bare string OR an object {text, to_agent}.
            # `to_agent` lets the asker route the question to a specific upstream
            # role before it ever reaches the user.
            raw_qs = []
            for q in questions:
                if isinstance(q, str):
                    raw_qs.append({"text": q.strip(), "to_agent": None})
                elif isinstance(q, dict):
                    text = (q.get("text") or q.get("q") or "").strip()
                    if text:
                        raw_qs.append({"text": text,
                                       "to_agent": q.get("to_agent") or q.get("ask_agent")})
            raw_qs = [q for q in raw_qs if q["text"]]

            status = parsed.get("status", "ok")
            needs_input = status == "needs_input" or (raw_qs and status != "ok")

            if round_idx >= MAX_CLARIFY_ROUNDS or not needs_input or ctx.db is None:
                break

            # ---------------------------------------------------------------
            # Role routing: for each question, figure out which upstream agent
            # (if any) owns that knowledge, ask them FIRST. Only questions they
            # can't answer escalate to the user.
            # ---------------------------------------------------------------
            upstream_outputs = ctx.inputs.get("upstream", {}) or {}

            to_user: list[dict[str, str]] = []
            for q in raw_qs:
                target_role = q["to_agent"] or _infer_target_role(self.role, q["text"])
                target_output = _find_upstream_output(upstream_outputs, target_role)
                if target_role and target_output is not None:
                    await self._emit(ctx, "interagent.asked", {
                        "from_agent": self.role, "to_agent": target_role,
                        "question": q["text"],
                    })
                    answer = await self._lookup_from_agent(
                        target_role, target_output, q["text"], slot
                    )
                    if answer:
                        await self._emit(ctx, "interagent.answered", {
                            "from_agent": target_role, "to_agent": self.role,
                            "question": q["text"], "answer": answer,
                        })
                        qa_history.append({
                            "q": q["text"],
                            "a": f"[answered by {target_role}] {answer}",
                        })
                        continue
                    # Upstream couldn't answer — now it's genuinely for the user.
                    await self._emit(ctx, "interagent.escalated", {
                        "from_agent": target_role, "to_agent": "user",
                        "original_asker": self.role, "question": q["text"],
                    })
                to_user.append(q)

            # If every question got answered by a peer agent, loop to re-think
            # with the enriched context — don't touch the user.
            if not to_user:
                await self._emit(ctx, "agent.state_changed",
                                 {"from": AgentState.working,
                                  "to": AgentState.thinking})
                continue

            # Persist the remaining questions for the user.
            qids: list[dict[str, Any]] = []
            for q in to_user:
                row = await ctx.db.create_question(
                    ctx.project_id, self.role, q["text"],
                )
                qids.append({"id": row["id"], "text": q["text"]})

            await self._emit(ctx, "agent.state_changed",
                             {"from": AgentState.working,
                              "to": AgentState.waiting_user})
            await self._emit(ctx, "questions.asked", {
                "round": round_idx,
                "questions": qids,
                "notes": parsed.get("notes", ""),
            })

            answers = await self._await_answers(ctx, [q["id"] for q in qids])
            if answers is None:
                logger.warning("No answers for %s after %.0fs; proceeding on assumptions",
                               self.role, ANSWER_TIMEOUT_SEC)
                break

            qa_history.extend(answers)
            await self._emit(ctx, "answers.received", {
                "round": round_idx, "count": len(answers),
            })
            await self._emit(ctx, "agent.state_changed",
                             {"from": AgentState.waiting_user,
                              "to": AgentState.thinking})

        problems = self.self_check(parsed)
        duration = time.monotonic() - start

        payload = {
            "task_id": ctx.task_id,
            "role": self.role,
            "duration_sec": round(duration, 2),
            "rounds": len(qa_history) // max(1, len(qa_history) or 1) if qa_history else 0,
            "qa_turns": len(qa_history),
            "prompt_tokens": result.prompt_tokens if result else 0,
            "completion_tokens": result.completion_tokens if result else 0,
            "self_check": problems,
        }
        await self._emit(ctx, "task.finished", payload)

        # Hook for roles that need to do real work (execute tests, probe a
        # launch) after the LLM has produced its plan. The hook mutates
        # `parsed["result"]` in place and may emit its own events.
        try:
            await self.on_output_ready(ctx, parsed)
        except Exception as e:
            logger.warning("on_output_ready for %s failed: %s", self.role, e)

        # ---- Self-review + Markdown document render ----------------------
        # For analytic roles with a checklist, do one self-review turn to
        # fix obvious gaps. Devs skip this (their validation is file-shaped).
        if self.role in ROLE_CHECKLIST and self.role not in (
            "frontend_dev", "backend_dev", "db_dev"
        ):
            try:
                parsed = await self._self_review_once(ctx, parsed)
            except Exception as e:
                logger.warning("self-review for %s failed: %s", self.role, e)
        document_md = _render_markdown(self.role, parsed.get("result", {}),
                                        parsed.get("assumptions", []),
                                        parsed.get("notes", ""))
        try:
            rel = f"docs/{_doc_index(self.role):02d}-{self.role}.md"
            ctx.workspace.write_file(rel, document_md)
            ctx.workspace.commit(
                message=f"{self.role}: write {rel}",
                author_agent=self.role,
                paths=[rel],
            )
        except Exception as e:
            logger.warning("doc write for %s failed: %s", self.role, e)

        await self._emit(ctx, "task.result", {
            "role": self.role,
            "phase": ctx.phase,
            "result": parsed.get("result", {}),
            "document_md": document_md,
            "assumptions": parsed.get("assumptions", []),
            "questions_asked": qa_history,
            "notes": parsed.get("notes", ""),
            "duration_sec": round(duration, 2),
        })
        await self._emit(ctx, "agent.state_changed",
                         {"from": AgentState.working, "to": AgentState.done})
        return parsed

    async def _self_review_once(self, ctx: AgentContext,
                                 parsed: dict[str, Any]) -> dict[str, Any]:
        """Ask the model to grade its own result against the role checklist
        and return a revised result if any item fails. One pass only."""
        import json as _json
        slot = self.registry.for_role(self.role)
        checklist = ROLE_CHECKLIST.get(self.role, [])
        if not checklist:
            return parsed
        sys = (
            f"You are the {self.role} reviewing your own output against a "
            "checklist. Return JSON {\"issues\":[str], \"revised_result\":object|null}. "
            "If every item passes, issues must be []. If any fail, write the "
            "revised_result that fixes them. Keep the schema identical."
        )
        user = (
            "CHECKLIST:\n" + "\n".join(f"  - {c}" for c in checklist) +
            "\n\nCURRENT RESULT:\n" +
            _json.dumps(parsed.get("result", {}), indent=2)[:8000]
        )
        schema = {
            "type": "object",
            "properties": {
                "issues":          {"type": "array"},
                "revised_result":  {"type": ["object", "null"]},
            },
            "required": ["issues"],
        }
        if hasattr(self.llm, "chat_json"):
            review, _ = await self.llm.chat_json(      # type: ignore[attr-defined]
                [Message("system", sys), Message("user", user)],
                model=slot.model, schema=schema, max_parallel=slot.parallel,
                on_token=None, num_ctx=self.registry.num_ctx,
            )
        else:
            r = await self.llm.chat(
                [Message("system", sys), Message("user", user)],
                model=slot.model, schema=schema, max_parallel=slot.parallel,
                num_ctx=self.registry.num_ctx,
            )
            review = _json.loads(r.content)
        issues = review.get("issues") or []
        if issues and review.get("revised_result"):
            parsed["result"] = review["revised_result"]
            parsed.setdefault("notes", "")
            parsed["notes"] = (parsed["notes"] + " [self-review fixed: "
                                + "; ".join(issues[:3]) + "]").strip()
        return parsed

    async def _lookup_from_agent(
        self, target_role: str, target_output: dict[str, Any],
        question: str, slot: Any,
    ) -> str | None:
        """Ask a peer agent (via a one-shot LLM pass over their prior output)
        whether they can answer `question`. Returns the answer, or None if
        the target doesn't know — in which case the question will be
        escalated to the user.
        """
        import json as _json
        system = (
            f"You are the {target_role} agent. Your previous output for this "
            f"project is below. A peer agent is asking you a question. "
            f"If your output ALREADY answers the question, OR if you can "
            f"confidently derive the answer from it and the domain you own "
            f"({ROLE_DOMAIN.get(target_role, '(unspecified)')}), reply with "
            '{\"can_answer\": true, \"answer\": \"<concise answer>\"}. '
            "Otherwise reply with {\"can_answer\": false} — do not guess. "
            "Reply with ONE JSON object only."
        )
        user = (
            f"YOUR PRIOR OUTPUT:\n{_json.dumps(target_output, indent=2)[:2200]}"
            f"\n\nPEER QUESTION:\n{question}"
        )
        schema = {
            "type": "object",
            "properties": {
                "can_answer": {"type": "boolean"},
                "answer":     {"type": "string"},
            },
            "required": ["can_answer"],
        }
        try:
            if hasattr(self.llm, "chat_json"):
                parsed, _ = await self.llm.chat_json(          # type: ignore[attr-defined]
                    [Message("system", system), Message("user", user)],
                    model=slot.model, schema=schema, max_parallel=slot.parallel,
                    on_token=None, num_ctx=self.registry.num_ctx,
                )
            else:
                r = await self.llm.chat(
                    [Message("system", system), Message("user", user)],
                    model=slot.model, schema=schema, max_parallel=slot.parallel,
                    num_ctx=self.registry.num_ctx,
                )
                parsed = _json.loads(r.content)
        except Exception as e:
            logger.warning("peer lookup to %s failed: %s", target_role, e)
            return None
        if parsed.get("can_answer") and parsed.get("answer"):
            return str(parsed["answer"])
        return None

    async def _await_answers(self, ctx: AgentContext, qids: list[str]
                             ) -> list[dict[str, str]] | None:
        """Block until every listed question has an answer; return [{q,a}]."""
        assert ctx.db is not None
        deadline = time.monotonic() + ANSWER_TIMEOUT_SEC
        while True:
            all_q = {q["id"]: q for q in await ctx.db.list_questions(ctx.project_id)}
            pending = [qid for qid in qids if not all_q.get(qid, {}).get("answer")]
            if not pending:
                return [{"q": all_q[qid]["text"], "a": all_q[qid]["answer"] or ""}
                        for qid in qids]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ev = self.bus.answer_event(ctx.project_id)
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(remaining, 10.0))
            except asyncio.TimeoutError:
                pass  # re-poll

    async def _emit(self, ctx: AgentContext, type_: str,
                    payload: dict[str, Any]) -> None:
        await self.bus.publish({
            "project_id": ctx.project_id,
            "agent": self.role,
            "phase": ctx.phase,
            "type": type_,
            "payload": payload,
        })


class NoopAgent(AgentBase):
    role = "noop"

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        await self._emit(ctx, "agent.state_changed",
                         {"from": "idle", "to": "working"})
        out = {"status": "ok", "result": {"echo": ctx.inputs}}
        await self._emit(ctx, "task.finished",
                         {"task_id": ctx.task_id, "role": self.role})
        return out


# ----- Markdown rendering for deliverable documents ----------------------

_DOC_INDEX = {
    "requirements_analyst": 1,
    "systems_analyst":      2,
    "architect":            3,
    "db_dev":               4,
    "backend_dev":          5,
    "frontend_dev":         6,
    "reviewer":             7,
    "qa":                   8,
    "devops":               9,
    "maintenance":          10,
}


def _doc_index(role: str) -> int:
    return _DOC_INDEX.get(role, 99)


def _md_list(items, mapper=lambda x: str(x)) -> str:
    if not items: return "_none_\n"
    return "\n".join(f"- {mapper(x)}" for x in items) + "\n"


def _render_markdown(role: str, result: dict, assumptions: list, notes: str) -> str:
    """Deterministic per-role Markdown render. Readable even when result is
    partial. Escaping is left to the UI (we render with marked.js there)."""
    role_title = role.replace("_", " ").title()
    md = [f"# {role_title}\n"]
    if notes:
        md.append(f"> {notes}\n")

    if role == "requirements_analyst":
        md.append("## Product goal\n" + (result.get("product_goal", "_unset_") + "\n"))
        md.append("## Users\n" + _md_list(result.get("users") or [],
            lambda u: f"**{u.get('name','?')}** — {u.get('needs','')}"))
        md.append("## Stories\n")
        for s in result.get("stories") or []:
            md.append(f"### {s.get('id','US')} · As a {s.get('as_a','?')}, I want {s.get('i_want','')}")
            md.append(f"so that {s.get('so_that','')}\n")
            ac = s.get("acceptance") or []
            md.append("**Acceptance**\n" + _md_list(ac))
        md.append("## Non-functional requirements\n" + _md_list(
            result.get("nfr") or [], lambda n: f"*{n.get('category','?')}* — {n.get('requirement','')}"))
        md.append("## Out of scope\n" + _md_list(result.get("out_of_scope") or []))

    elif role == "systems_analyst":
        md.append("## Assessments\n")
        md.append("| Story | Complexity | Risk | Priority |\n|---|---|---|---|")
        for a in result.get("assessments") or []:
            md.append(f"| {a.get('story_id','?')} | {a.get('complexity','?')} | "
                      f"{a.get('risk','?')} | {a.get('priority','?')} |")
        md.append("\n## Edge cases\n" + _md_list(result.get("edge_cases") or []))
        md.append("## Scope recommendation\n" + (result.get("scope_recommendation","_unset_") + "\n"))

    elif role == "architect":
        md.append("## Stack\n")
        md.append("| Layer | Choice | Reason |\n|---|---|---|")
        for s in result.get("stack") or []:
            md.append(f"| {s.get('layer','?')} | {s.get('choice','?')} | {s.get('reason','')} |")
        md.append("\n## File plan\n")
        md.append("| Path | Owner | Purpose |\n|---|---|---|")
        for f in result.get("file_plan") or []:
            md.append(f"| `{f.get('path','?')}` | {f.get('owner','?')} | {f.get('purpose','')} |")
        md.append("\n## Data model\n")
        for d in result.get("data_model") or []:
            md.append(f"### {d.get('entity','?')}")
            for fld in d.get("fields") or []:
                md.append(f"- `{fld.get('name','?')}` : {fld.get('type','?')}")
        md.append(f"\n## Storage key\n`{result.get('storage_key','_unset_')}`\n")
        md.append("## AppStore API\n")
        for a in result.get("api_contract") or []:
            md.append(f"- **{a.get('method','?')}** — {a.get('description','')}")
            if a.get("example"):
                md.append(f"  `{a['example']}`")
        md.append(f"\n## UI wireframe\n```\n{result.get('ui_wireframe','')}\n```\n")

    elif role in ("frontend_dev", "backend_dev", "db_dev"):
        md.append("## Patches\n")
        for p in result.get("patches") or []:
            md.append(f"- `{p.get('path','?')}` — {p.get('purpose','')}")
        if result.get("fallback_paths"):
            md.append("\n> ⚠ Fallback template used for: "
                      + ", ".join(f"`{p}`" for p in result['fallback_paths']))
        md.append(f"\n**Commit** `{result.get('commit_sha','?')[:10]}`\n")

    elif role == "reviewer":
        md.append(f"## Verdict\n**{result.get('verdict','?')}**\n")
        md.append("## Findings\n")
        for f in result.get("findings") or []:
            md.append(f"- **{f.get('severity','?')}** · `{f.get('file','?')}`"
                      f"{':'+str(f['line']) if f.get('line') else ''} — {f.get('summary','')}")
            if f.get("fix"):
                md.append(f"  *fix:* {f['fix']}")

    elif role == "qa":
        md.append(f"## Verdict\n**{result.get('verdict','?')}**\n")
        run = result.get("run") or {}
        md.append(f"## Run\npassed: {run.get('passed',0)} · failed: {run.get('failed',0)}\n")
        md.append("## Failures\n" + _md_list(run.get("failures") or []))
        md.append("## Tests\n")
        for t in result.get("tests_added") or []:
            md.append(f"- `{t.get('path','?')}` ({t.get('runner','?')}, {t.get('cases',0)} cases)")

    elif role == "devops":
        md.append(f"## Run command\n```\n{result.get('run_command','')}\n```\n")
        md.append(f"- **Port**: `{result.get('port','?')}`")
        md.append(f"- **Health path**: `{result.get('health_path','/')}`")
        h = result.get("health") or {}
        if h:
            md.append(f"- **Health check**: {'✓ passed' if h.get('passed') else '✗ failed'}"
                      f" — status {h.get('status','?')} · {h.get('size','?')}B"
                      + (f" · err: {h['error']}" if h.get('error') else ""))
        md.append(f"- **Verdict**: {result.get('verdict','?')}\n")
        if result.get("release_notes"):
            md.append(f"## Release notes\n{result['release_notes']}\n")

    elif role == "maintenance":
        md.append(f"## Classification\n`{result.get('classification','?')}` · "
                  f"restart from **{result.get('restart_from','?')}**\n")
        md.append(f"## Summary\n{result.get('summary','')}\n")
        md.append("## Plan\n" + _md_list(result.get("plan") or []))

    md.append("\n## Assumptions\n" + _md_list(assumptions))
    return "\n".join(md)
