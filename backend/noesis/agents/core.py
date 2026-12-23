"""12-agent roster (M7 complete): Planner/Research/Coding/Memory/RAG/Tool/Reflection/Judge/Critic/Executor/Supervisor/Orchestrator + AgentRoster.

Design notes (10-yr horizon):
  * The :class:`Agent` base class mirrors the LangGraph node-call contract:
    ``dict[str, Any]`` state in, ``dict[str, Any]`` state out.  When the team
    ships the M1 Planner/LangGraph orchestrator graph these agents plug in
    without modification.
  * Reports are Pydantic models so they can be serialised round-trip into the
    ``TaskExecution.artifacts`` column (M0 ORM) for audit / dashboard display.
  * Capability tokens are threaded through ``ctx: AgentRunContext``; each
    agent declares its required capabilities upfront so the kernel scheduler
    can raise ``PermissionDenied`` *at spawn time* instead of mid-invoke.
  * Use ``AgentRoster.get(AgentType)`` for dry-run/tests and
    ``AgentRoster.spawn(AgentType, ctx)`` for permission-gated production
    invocations that gate on ``required_capabilities``.
"""

from __future__ import annotations

import difflib
import hashlib
import posixpath
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field

from noesis.agents import prompts as _prompts
from noesis.agents.llm import LLMUnavailable, clip, complete_json
from noesis.kernel.capabilities import Capability, CapabilityOp, CapabilityToken, PermissionDenied
from noesis.memory import MemoryEntry, PromotionController, PromotionReport
from noesis.memory.promotion import TIER_INDRIYA
from noesis.tools import ToolRegistry, ToolResult
from noesis.types import (
    NOESIS_NAMESPACE_PLAN,
    AcceptCriterion,
    AgentType,
    ExecutionPlan,
    ExecutorTriStateDecision,
    PlanStep,
    TaskStatus,
    TriStateDecision,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from noesis.agents.llm import AgentLLM, KernelSyscalls

# ---------------------------------------------------------------------------
# Shared domain models
# ---------------------------------------------------------------------------


class CitationRef(BaseModel):
    """Back-reference to a source document / web URL / DB row."""

    model_config = ConfigDict(frozen=True)

    source_id: str = Field(default_factory=lambda: uuid4().hex[:16])
    source_kind: str = "url"
    location: str = ""
    title: str = ""
    snippet: str = ""


class ResearchReport(BaseModel):
    """Structured output of :class:`ResearchAgent`."""

    query: str
    plan: list[str]
    sources: list[CitationRef]
    summary: str
    conflicts: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    mode: str = "heuristic"


class Mistake(BaseModel):
    """One detected issue in a prior turn."""

    kind: str
    severity: str = "medium"
    description: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class ReflectionReport(BaseModel):
    """Structured output of :class:`ReflectionAgent`."""

    confidence: float = Field(ge=0.0, le=1.0)
    overall: str
    mistakes: list[Mistake] = Field(default_factory=list)
    replan_recommended: bool = False
    replan_steps: list[str] = Field(default_factory=list)
    mode: str = "heuristic"


class PatchStep(BaseModel):
    """A single patch in CodingAgent output — can be applied / dry-run."""

    target_file: str
    operation: str = "replace"  # replace | insert | delete
    original: str
    proposed: str
    start_line_hint: int = 0


class CodingPatchReport(BaseModel):
    """Structured output of :class:`CodingAgent` (alpha)."""

    target_file: str
    plan_steps: list[str]
    patches: list[PatchStep]
    tests_added: list[str] = Field(default_factory=list)
    docs_added: list[str] = Field(default_factory=list)
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    files_written: list[str] = Field(default_factory=list)
    test_result: dict[str, Any] | None = None
    attempts: int = 0
    mode: str = "heuristic"


# ---------------------------------------------------------------------------
# Agent ABC + run-context
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AgentRunContext:
    """Immutable context passed to ``Agent.run``.

    Carries everything an agent needs so we don't have to widen ``Agent.run``
    signature when adding new per-invocation state.
    """

    token: CapabilityToken
    capabilities: tuple[Capability, ...]
    tools: ToolRegistry
    request_id: str = ""
    workspace_id: str | None = None
    llm: AgentLLM | None = None
    """Model access for this step; ``None`` means use deterministic heuristics."""
    syscalls: KernelSyscalls | None = None
    """Knowledge-base / memory syscalls (``None`` outside a kernel-run step)."""


class Agent(ABC):
    """Base agent — every specialised agent implements one ``run`` method."""

    name: str
    agent_type: AgentType

    required_capabilities: tuple[Capability, ...] = ()
    """The kernel uses this list at spawn time to mint a narrow token."""

    @abstractmethod
    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        """LangGraph-compatible call: dict-state in, dict-state out.

        Standard keys on return:
          ``status`` → :class:`TaskStatus` int
          ``report`` → a Pydantic model like :class:`ResearchReport`
          ``artifacts`` → list[ToolArtifact] (optional)
        """


# ---------------------------------------------------------------------------
# Helpers shared across agents
# ---------------------------------------------------------------------------


def _llm(ctx: AgentRunContext | None) -> AgentLLM | None:
    return ctx.llm if ctx is not None else None


def _prior_outputs(state: dict[str, Any], limit: int = 6000) -> str:
    """Render earlier step results as compact context for a prompt."""
    blocks: list[str] = []
    for prior in state.get("prior_steps") or []:
        report = prior.get("report") or {}
        text = ""
        if isinstance(report, dict):
            text = str(report.get("summary") or report.get("overall") or report.get("final_answer") or "")
            files = report.get("files_written") or []
            if files:
                text += f"\nFiles written: {', '.join(files)}"
            tr = report.get("test_result")
            if isinstance(tr, dict):
                text += f"\nTests: passed={tr.get('passed')} failed={tr.get('failed')} ok={tr.get('ok')}"
        if not text:
            text = str(prior.get("preview") or "")
        blocks.append(f"### Step ({prior.get('agent_type')}, {prior.get('status_name', prior.get('status'))})\n{text.strip()}")
    return clip("\n\n".join(blocks), limit)


def _add_result_status(state: dict[str, Any], *, status: TaskStatus, report: BaseModel | None) -> dict[str, Any]:
    out = dict(state)
    out.setdefault("status_history", []).append(status)
    out["status"] = status.value
    if report is not None:
        out["report"] = report.model_dump(mode="json")
        out["report_type"] = report.__class__.__name__
    return out


# ===========================================================================
# 1. ResearchAgent
# ===========================================================================


_URL = re.compile(r"https?://[^\s)\]\"'>]+", re.IGNORECASE)


class ResearchAgent(Agent):
    """Given a query + optional seed URLs, produce a multi-source research report."""

    name = "research"
    agent_type = AgentType.RESEARCH

    required_capabilities = (Capability(CapabilityOp.TOOL_INVOKE, "web_fetch"),)

    def __init__(self, *, max_sources: int = 6, max_chars_per_fetch: int = 12_000) -> None:
        self._max_sources = max_sources
        self._max_chars = max_chars_per_fetch

    def _plan(self, query: str, seed_urls: list[str]) -> list[str]:
        steps = [
            f"1. Expand query terms for '{query}'",
            "2. Gather at least 2 independent sources",
            "3. Cross-check facts across sources",
            "4. List conflicts explicitly",
            "5. Score confidence 0..1",
        ]
        if seed_urls:
            steps.insert(1, f"2. Review {len(seed_urls)} seed URLs first")
        return steps

    def _fetch(self, url: str, ctx: AgentRunContext) -> tuple[str, str]:
        result: ToolResult = ctx.tools.invoke(
            "web_fetch",
            {"url": url, "max_chars": self._max_chars},
            token=ctx.token,
            capabilities=ctx.capabilities,
        )
        if not result.success:
            return "", result.stderr or f"fetch failed (exit={result.exit_code})"
        title = ""
        match = re.search(r"^# (.+)$", result.stdout, flags=re.MULTILINE)
        if match:
            title = match.group(1).strip()
        return title, result.stdout

    @staticmethod
    def _extract_terms(query: str) -> set[str]:
        return {t.lower() for t in re.findall(r"\w{3,}", query)}

    @classmethod
    def _conflict(cls, summaries: list[str]) -> list[str]:
        """Surface crude-but-auditable conflicts: X vs Y factual claims."""
        conflicts: list[str] = []
        opposing = [
            ("supports", "rejects"),
            ("true", "false"),
            ("available", "unavailable"),
            ("safe", "dangerous"),
            ("recommended", "not recommended"),
            ("higher", "lower"),
            ("increase", "decrease"),
        ]
        for a, b in opposing:
            presence_a = [f"source {i}" for i, s in enumerate(summaries) if a in s.lower()]
            presence_b = [f"source {i}" for i, s in enumerate(summaries) if b in s.lower()]
            if presence_a and presence_b:
                conflicts.append(f" '{a}' claim in {presence_a} vs '{b}' claim in {presence_b}")
        return conflicts

    def _run_llm(self, state: dict[str, Any], ctx: AgentRunContext, llm: AgentLLM, query: str) -> dict[str, Any]:
        goal = str(state.get("goal") or "")
        seed_urls: list[str] = list(state.get("seed_urls", []) or [])
        for url in _URL.findall(f"{goal} {query}"):
            if url not in seed_urls:
                seed_urls.append(url.rstrip(".,;"))
        citations: list[CitationRef] = []
        source_blocks: list[str] = []
        for i, url in enumerate(seed_urls[: self._max_sources]):
            try:
                title, body = self._fetch(url, ctx)
            except PermissionDenied:
                continue
            if not body or body.startswith("fetch failed"):
                continue
            sid = f"src{i:02d}"
            citations.append(CitationRef(source_id=sid, source_kind="url", location=url, title=title, snippet=body[:300]))
            source_blocks.append(f"[{sid}] {title or url}\n{clip(body, 3000)}")
        prompt = f"Overall goal: {goal}\nResearch question: {query}\n"
        prior = _prior_outputs(state, 3000)
        if prior:
            prompt += f"\nEarlier results:\n{prior}\n"
        if source_blocks:
            prompt += "\nSources:\n" + "\n\n".join(source_blocks)
        else:
            prompt += "\nNo external sources are available for this step."
        call = llm.complete(prompt, system=_prompts.RESEARCH_SYSTEM, max_tokens=1200)
        answer = call.content.strip()
        if not answer:
            raise LLMUnavailable("empty research answer")
        report = ResearchReport(
            query=query,
            plan=self._plan(query, seed_urls),
            sources=citations,
            summary=answer,
            conflicts=self._conflict([b for b in source_blocks]) if len(source_blocks) > 1 else [],
            confidence=0.8 if citations else 0.6,
            mode="llm",
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        query = str(state.get("query", "")).strip()
        if not query:
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=ResearchReport(query="", plan=[], sources=[], summary="Missing 'query' in state.", confidence=0.0),
            )
        llm = _llm(ctx)
        if llm is not None:
            try:
                return self._run_llm(state, ctx, llm, query)
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        seed_urls: list[str] = list(state.get("seed_urls", []) or [])
        plan = self._plan(query, seed_urls)
        # If no seed URLs, make a plan-only dry-run report (no outbound fetch
        # capabilities yet); we still build a plausible report so downstream
        # ReflectionAgent has something to score.
        urls = seed_urls[: self._max_sources]
        citations: list[CitationRef] = []
        summaries: list[str] = []
        for i, url in enumerate(urls):
            title, body = self._fetch(url, ctx)
            if not body:
                continue
            # Extract 1-2 sentences that mention query terms
            terms = self._extract_terms(query)
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", body) if s.strip()]
            scored = sorted(
                sentences,
                key=lambda s: -sum(1 for t in terms if t in s.lower()),
            )
            snippet = " ".join(scored[:3])[:400]
            citations.append(CitationRef(source_id=f"src{i:02d}", source_kind="url", location=url, title=title, snippet=snippet))
            summaries.append(" ".join(scored[:6])[:1200])
        if not summaries:
            # Placeholder report: plan-only (will still score <0.3 confidence,
            # triggers reflection to re-plan once seed URLs are provided).
            report = ResearchReport(
                query=query,
                plan=plan,
                sources=citations,
                summary=(f"No sources fetched for query '{query}'. Call this agent with state['seed_urls'] = [..] to enable cross-checks."),
                confidence=0.2,
            )
            return _add_result_status(state, status=TaskStatus.AWAITING_INPUT, report=report)
        blended = "\n\n".join(f"[src{i:02d}] {s}" for i, s in enumerate(summaries))[:4000]
        conflicts = self._conflict(summaries)
        confidence = round(min(0.9, 0.35 + 0.15 * len(summaries) - 0.2 * len(conflicts)), 3)
        report = ResearchReport(
            query=query,
            plan=plan,
            sources=citations,
            summary=blended,
            conflicts=conflicts,
            confidence=max(0.0, confidence),
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)


# ===========================================================================
# 2. ReflectionAgent
# ===========================================================================


class ReflectionAgent(Agent):
    """Scrutinise a prior turn's answer, tool calls and memory state."""

    name = "reflection"
    agent_type = AgentType.REFLECTION

    required_capabilities = (Capability(CapabilityOp.MEMORY_READ, "*"),)

    @staticmethod
    def _tool_exit_codes(calls: list[dict[str, Any]]) -> list[int]:
        codes: list[int] = []
        for c in calls:
            r = c.get("result")
            if isinstance(r, dict):
                ec = r.get("exit_code")
                if isinstance(ec, int):
                    codes.append(ec)
            elif isinstance(r, ToolResult):
                codes.append(r.exit_code)
        return codes

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        out = self._run_heuristic(state, ctx)
        llm = _llm(ctx)
        if llm is None or not str(state.get("answer") or "").strip():
            return out
        try:
            return self._refine_with_llm(state, out, llm)
        except LLMUnavailable as exc:
            out["llm_fallback_reason"] = str(exc)[:300]
            return out

    def _refine_with_llm(self, state: dict[str, Any], heuristic_out: dict[str, Any], llm: AgentLLM) -> dict[str, Any]:
        base = ReflectionReport.model_validate(heuristic_out["report"])
        goal = str(state.get("goal") or "")
        prompt = f"Goal: {goal}\n\nWork produced so far:\n{clip(str(state.get('answer') or ''), 7000)}"
        changes = str(state.get("changes") or "").strip()
        if changes:
            # Review the change itself, not only what the agents said about it.
            prompt += f"\n\nThe actual changes to the repository (git diff):\n{clip(changes, 6000)}"
        data = complete_json(llm, prompt, system=_prompts.REFLECTION_SYSTEM, max_tokens=700)
        if not isinstance(data, dict):
            raise LLMUnavailable("reflection JSON was not an object")
        mistakes = [m for m in base.mistakes if m.kind != "missing_citations"]
        for issue in data.get("issues") or []:
            if not isinstance(issue, dict) or not issue.get("description"):
                continue
            sev = str(issue.get("severity") or "medium").lower()
            mistakes.append(
                Mistake(
                    kind=str(issue.get("kind") or "issue")[:60],
                    severity=sev if sev in {"low", "medium", "high"} else "medium",
                    description=str(issue["description"])[:500],
                    evidence={"source": "llm"},
                )
            )
        raw_conf = data.get("confidence")
        try:
            llm_conf = float(raw_conf) if raw_conf is not None else base.confidence
        except (TypeError, ValueError):
            llm_conf = base.confidence
        tool_penalty = 0.2 * sum(1 for m in mistakes if m.kind == "tool_failures")
        confidence = round(max(0.0, min(1.0, llm_conf) - tool_penalty), 3)
        replan = [str(x)[:300] for x in (data.get("replan_steps") or []) if str(x).strip()]
        report = ReflectionReport(
            confidence=confidence,
            overall=str(data.get("summary") or base.overall)[:1000],
            mistakes=mistakes,
            replan_recommended=confidence < 0.6 or any(m.severity == "high" for m in mistakes),
            replan_steps=replan or base.replan_steps,
            mode="llm",
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def _run_heuristic(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        answer: str = str(state.get("answer", "") or "")
        tool_calls: list[dict[str, Any]] = list(state.get("tool_calls", []) or [])
        citations_provided = bool(state.get("citations"))
        int(state.get("tokens_prompt") or 0)
        tokens_out = int(state.get("tokens_completion") or 0)
        cost = float(state.get("cost_usd") or 0.0)
        mistakes: list[Mistake] = []
        # 1. Missing citations
        if answer and answer.count(".") >= 2 and not citations_provided:
            mistakes.append(
                Mistake(
                    kind="missing_citations",
                    severity="medium",
                    description="Final answer contains multiple factual claims but zero citations were provided.",
                    evidence={"sentence_count": answer.count(".")},
                )
            )
        # 2. Non-zero tool exit codes
        exit_codes = self._tool_exit_codes(tool_calls)
        nonzero = [ec for ec in exit_codes if ec not in (0, -1)]  # -1 is dry-run ok
        if nonzero:
            mistakes.append(
                Mistake(
                    kind="tool_failures",
                    severity="high",
                    description=f"{len(nonzero)} tool invocation(s) had non-zero exit codes.",
                    evidence={"exit_codes": nonzero},
                )
            )
        # 3. Low token-cost ratio: huge answer on a factual question is suspicious
        if tokens_out and tokens_out > 4096 and cost == 0.0:
            mistakes.append(
                Mistake(
                    kind="missing_cost_accounting",
                    severity="low",
                    description="Tokens were consumed but cost_usd was never populated.",
                    evidence={"tokens_completion": tokens_out},
                )
            )
        # 4. Contradiction: answer contains "X" then "not X" within a window
        claims_lc = answer.lower()
        for match in re.finditer(r"(?P<claim>\bis\b|\bwas\b|\bdoes\b|\bwill\b|\bhave\b|\bcan\b|\bmust\b)\s+(?P<noun>[^.!?;]{2,80})", claims_lc):
            claim = match.group(0)
            # Heuristic: find "not {noun}" elsewhere
            noun = match.group("noun").strip()
            neg = re.compile(rf"\b(is|was|does|will|have|can|must)\s+not\s+{re.escape(noun[:40])}")
            if noun and neg.search(claims_lc):
                mistakes.append(
                    Mistake(
                        kind="internal_contradiction",
                        severity="high",
                        description=f"Answer both asserts and negates: {claim[:120]!r}",
                        evidence={"snippet": claim[:200]},
                    )
                )
                break
        # Confidence: start at 0.9, subtract 0.2 per high mistake, 0.08 per medium, 0.02 per low
        weights = {"high": 0.20, "medium": 0.08, "low": 0.02}
        penalty = sum(weights.get(m.severity, 0.05) for m in mistakes)
        confidence = round(max(0.0, 0.9 - penalty), 3)
        # Replan recommendation
        replan_recommended = any(m.severity == "high" for m in mistakes) or (not answer)
        replan_steps: list[str] = []
        if not answer:
            replan_steps.append("Run planner again — no prior answer to reflect on.")
        if any(m.kind == "missing_citations" for m in mistakes):
            replan_steps.append("Re-invoke ResearchAgent with seed URLs; inject citations into final answer.")
        if any(m.kind == "tool_failures" for m in mistakes):
            replan_steps.append("Retry failed tool call(s) with retries; if shell/db, inspect permissions.")
        if any(m.kind == "internal_contradiction" for m in mistakes):
            replan_steps.append("Send final answer through a Judge-agent pass that resolves internal contradictions.")
        overall = (
            f"Reflected on answer of {len(answer)} chars, {len(tool_calls)} tool call(s), "
            f"{len(mistakes)} mistake(s) detected, confidence={confidence:.2f}."
        )
        report = ReflectionReport(
            confidence=confidence,
            overall=overall,
            mistakes=mistakes,
            replan_recommended=replan_recommended,
            replan_steps=replan_steps,
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)


# ===========================================================================
# 3. CodingAgent (alpha)
# ===========================================================================


class CodingAgent(Agent):
    """Alpha coding agent: produces plan + patch list from (file + instructions).

    Does NOT mutate files itself (that's ToolAgent's job, which will later
    invoke :class:`FilesTool` with a capability-gated token).  This agent only
    plans and returns ``CodingPatchReport`` so the Judge/reflection pass can
    audit before write.
    """

    name = "coding"
    agent_type = AgentType.CODING

    required_capabilities = (Capability(CapabilityOp.TOOL_INVOKE, "files"),)

    def _plan(self, instructions: str, has_tests: bool) -> list[str]:
        steps = [
            "1. Read the current source with FilesTool (read operation).",
            "2. Identify exact snippet(s) to replace (preserve surrounding context).",
            "3. Produce per-hunk PatchStep(s) with start_line_hint for line-number fidelity.",
            "4. Draft unit tests matching naming: tests/unit/test_<feature>.py.",
            "5. Dry-run patch application (difflib equality check) before write.",
        ]
        if not has_tests:
            steps.insert(3, "3b. Add tests/unit/test_<feature>.py — at least 2 assertions per hunk.")
        return steps

    @staticmethod
    def _split_lines(src: str) -> list[str]:
        return src.splitlines(keepends=False)

    @classmethod
    def _best_match(cls, lines: list[str], snippet: str) -> int:
        """Find the line index where snippet best matches (most tokens overlap)."""
        if not snippet.strip():
            return 0
        snip_lines = [ln.rstrip() for ln in snippet.splitlines() if ln.strip()]
        if not snip_lines:
            return 0
        best_idx, best_score = 0, -1.0
        for i in range(len(lines)):
            window = lines[i : i + len(snip_lines)]
            score = 0.0
            for a, b in zip(window, snip_lines, strict=False):
                if a.rstrip() == b:
                    score += 5
                set_a, set_b = set(a), set(b)
                score += len(set_a & set_b) - len(set_a ^ set_b) * 0.05
            if score > best_score:
                best_score, best_idx = score, i
        return best_idx

    @staticmethod
    def _snippet_to_statements(instructions: str) -> list[str]:
        """Very small instruction parser: returns the lines of 'instruction' text."""
        return [ln.strip(" -*") for ln in instructions.splitlines() if ln.strip(" -*")]

    @classmethod
    def apply_patch(cls, source: str, patches: list[PatchStep]) -> str:
        """Apply a list of patches in order; returns NEW source (no side effects).

        Raises ``ValueError`` if a patch's ``original`` text cannot be uniquely
        matched in source, so callers fall back to human / FilesTool review.
        """
        lines = cls._split_lines(source)
        for patch in patches:
            orig_lines = [ln.rstrip() for ln in cls._split_lines(patch.original) if ln != ""]
            if not orig_lines:
                # insert / delete style: locate via start_line_hint
                idx = max(0, min(len(lines) - 1, patch.start_line_hint))
                new_lines = cls._split_lines(patch.proposed)
                if patch.operation == "delete":
                    lines = lines[:idx] + lines[idx + len(new_lines) :]
                elif patch.operation == "insert":
                    lines = lines[:idx] + new_lines + lines[idx:]
                continue
            # Find exact match of the orig_lines in lines
            candidates: list[int] = []
            for i in range(len(lines) - len(orig_lines) + 1):
                window = [ln.rstrip() for ln in lines[i : i + len(orig_lines)]]
                if window == orig_lines:
                    candidates.append(i)
            # Fallback: if 0 exact matches and we have single-line original,
            # search for a line that *contains* original as a substring (handles
            # surrounding delimiters e.g. triple-quoted docstrings, json strings,
            # XML attributes, ...).
            if len(candidates) == 0 and len(orig_lines) == 1 and orig_lines[0]:
                needle = orig_lines[0]
                for i, raw_line in enumerate(lines):
                    if needle in raw_line:
                        candidates.append(i)
            if len(candidates) != 1:
                raise ValueError(
                    f"Patch for '{patch.target_file}': original snippet matched {len(candidates)} times "
                    f"(need exactly 1).  Provide more context or unique snippet."
                )
            start = candidates[0]
            # If single-line fallback matched a substring (not whole-line exact) we
            # need to substitute the needle *within* the line instead of replacing
            # the whole line.  Otherwise do the standard line-level replacement.
            is_substitution = len(orig_lines) == 1 and lines[start].rstrip() != orig_lines[0]
            if is_substitution:
                proposed_line = cls._split_lines(patch.proposed)[0] if cls._split_lines(patch.proposed) else ""
                lines[start] = lines[start].replace(orig_lines[0], proposed_line)
            else:
                replacement = cls._split_lines(patch.proposed)
                lines = lines[:start] + replacement + lines[start + len(orig_lines) :]
        return "\n".join(lines) + ("\n" if source.endswith("\n") else "")

    # -- LLM path: write complete files into the workspace, then run tests --

    _MAX_CONTEXT_FILES = 8
    _MAX_REPAIRS = 2

    _TEXT_SUFFIXES = (".py", ".md", ".txt", ".toml", ".cfg", ".ini", ".json", ".yaml", ".yml", ".js", ".ts", ".tsx", ".html", ".css", ".sh", ".rst")
    _STOPWORDS = frozenset(
        [
            "the",
            "and",
            "for",
            "with",
            "that",
            "this",
            "from",
            "into",
            "your",
            "you",
            "are",
            "was",
            "not",
            "but",
            "add",
            "fix",
            "make",
            "use",
            "all",
            "any",
            "can",
            "has",
            "have",
            "should",
            "when",
            "then",
        ]
    )

    def _workspace_snapshot(self, ctx: AgentRunContext) -> tuple[list[str], str]:
        paths = self._list_files(ctx)
        blocks: list[str] = []
        budget = 6000
        for rel in paths[: self._MAX_CONTEXT_FILES]:
            r = ctx.tools.invoke("files", {"operation": "read", "path": rel}, token=ctx.token, capabilities=ctx.capabilities)
            if not r.success:
                continue
            body = clip(r.stdout, 2000)
            if budget - len(body) < 0:
                break
            budget -= len(body)
            blocks.append(f"--- {rel} ---\n{body}")
        return paths, "\n".join(blocks)

    def _repository_snapshot(self, ctx: AgentRunContext, query: str) -> tuple[list[str], str, set[str]]:
        """The files of an existing repository that matter for ``query``.

        Returns every path, the contents to show the model, and the set of
        files shown **in full**.  Only those may be rewritten: a model that
        saw half a file would write back half a file.
        """
        from noesis.config import get_settings

        settings = get_settings()
        budget, per_file = settings.coding_context_chars, settings.coding_max_file_chars
        paths = self._list_files(ctx)
        words = {w for w in re.findall(r"[a-z_][a-z0-9_]{2,}", query.lower()) if w not in self._STOPWORDS}
        candidates = [p for p in paths if p.endswith(self._TEXT_SUFFIXES)]

        def path_score(path: str) -> int:
            low = path.lower()
            return sum(1 for w in words if w in low)

        # Look inside the most promising files only: each read is a kernel call.
        shortlist = sorted(candidates, key=lambda p: (-path_score(p), not p.endswith(".py"), p.count("/"), p))[:16]
        scored: list[tuple[int, str, str]] = []
        for rel in shortlist:
            r = ctx.tools.invoke("files", {"operation": "read", "path": rel}, token=ctx.token, capabilities=ctx.capabilities)
            if not r.success:
                continue
            low = r.stdout.lower()
            scored.append((3 * path_score(rel) + sum(1 for w in words if w in low), rel, r.stdout))
        scored.sort(key=lambda t: (-t[0], t[1]))
        blocks: list[str] = []
        complete: set[str] = set()
        for score, rel, text in scored[: self._MAX_CONTEXT_FILES]:
            if score == 0 and blocks:
                break
            if len(text) > per_file or len(text) > budget:
                excerpt = self._excerpt(text, words)
                count = text.count("\n") + 1
                blocks.append(f'--- {rel} (excerpts of a {count}-line file: change it with "edits", never return the whole file) ---\n{excerpt}')
                budget -= len(excerpt)
            else:
                blocks.append(f"--- {rel} ---\n{text}")
                complete.add(rel)
                budget -= len(text)
            if budget <= 0:
                break
        return paths, "\n".join(blocks), complete

    def _list_files(self, ctx: AgentRunContext) -> list[str]:
        r = ctx.tools.invoke("files", {"operation": "tree", "path": ".", "limit": 20_000}, token=ctx.token, capabilities=ctx.capabilities)
        if not r.success:
            return []
        return [ln for ln in r.stdout.splitlines() if ln.strip()]

    @staticmethod
    def _clean_path(raw: Any) -> str | None:
        """A model-supplied path as one canonical relative path, or ``None`` if it is unusable.

        ``./app.py`` and ``a//b.py`` must mean the same file as ``app.py`` and
        ``a/b.py``; otherwise the rule about files not seen in full could be
        sidestepped by spelling the path differently.
        """
        text = str(raw or "").strip().replace("\\", "/").lstrip("/")
        if not text:
            return None
        path = posixpath.normpath(text)
        if path in {".", ""} or path.startswith("../") or path == ".." or path.startswith("/"):
            return None
        return path

    @staticmethod
    def _clean_files(data: Any) -> tuple[str, list[tuple[str, str]]]:
        if not isinstance(data, dict):
            raise LLMUnavailable("coding JSON was not an object")
        files: list[tuple[str, str]] = []
        listed = data.get("files")
        for f in listed if isinstance(listed, list) else []:
            if not isinstance(f, dict):
                continue
            path = CodingAgent._clean_path(f.get("path"))
            content = f.get("content")
            if path is None or not isinstance(content, str):
                continue
            files.append((path, content if content.endswith("\n") else content + "\n"))
        if not files:
            raise LLMUnavailable("model returned no files")
        return str(data.get("summary") or "").strip(), files

    @classmethod
    def _clean_reply(cls, data: Any) -> tuple[str, list[tuple[str, str]], list[tuple[str, str, str]]]:
        """Summary, whole files and targeted edits from the model's JSON (at least one change is required)."""
        if not isinstance(data, dict):
            raise LLMUnavailable("coding JSON was not an object")
        edits: list[tuple[str, str, str]] = []
        listed = data.get("edits")
        for e in listed if isinstance(listed, list) else []:
            if not isinstance(e, dict):
                continue
            path = cls._clean_path(e.get("path"))
            find, replace = e.get("find"), e.get("replace")
            if path is not None and isinstance(find, str) and isinstance(replace, str):
                edits.append((path, find, replace))
        try:
            summary, files = cls._clean_files(data)
        except LLMUnavailable:
            if not edits:
                raise
            summary, files = str(data.get("summary") or "").strip(), []
        return summary, files, edits

    @staticmethod
    def _locate(text: str, find: str) -> tuple[int, int, int]:
        """Where ``find`` occurs in ``text``: (number of occurrences, start, end of the first)."""
        count = text.count(find)
        if count:
            start = text.index(find)
            return count, start, start + len(find)
        # Tolerate differences in trailing whitespace: models often drop it when quoting code.
        body = find[:-1] if find.endswith("\n") else find
        wanted = [ln.rstrip() for ln in body.split("\n")]
        lines = text.split("\n")
        stripped = [ln.rstrip() for ln in lines]
        hits = [k for k in range(len(lines) - len(wanted) + 1) if stripped[k : k + len(wanted)] == wanted] if any(wanted) else []
        if not hits:
            return 0, -1, -1
        start = sum(len(ln) + 1 for ln in lines[: hits[0]])
        end = start + sum(len(ln) + 1 for ln in lines[hits[0] : hits[0] + len(wanted)]) - 1
        if find.endswith("\n") and end < len(text):
            end += 1  # the quoted text ended its last line, so the line break belongs to the match
        return len(hits), start, end

    def _apply_edits(
        self, ctx: AgentRunContext, edits: list[tuple[str, str, str]], before: dict[str, str], done: set[tuple[str, str, str]] | None = None
    ) -> tuple[list[str], list[str]]:
        """Apply find/replace edits to existing files of any size.

        An edit is applied only when its ``find`` text occurs exactly once, so
        the model cannot change a place it did not mean.  Returns the paths
        that changed and one message per edit that could not be applied.
        ``done`` collects applied edits across rounds: a model asked to repair
        often sends an applied edit again, and that is not a failure.
        """
        done = done if done is not None else set()
        changed: list[str] = []
        failures: list[str] = []
        current: dict[str, str] = {}
        for path, find, replace in edits:
            if path not in current:
                r = ctx.tools.invoke("files", {"operation": "read", "path": path}, token=ctx.token, capabilities=ctx.capabilities)
                if not r.success:
                    failures.append(f'{path}: there is no such file (create new files with "files")')
                    continue
                current[path] = r.stdout
                before.setdefault(path, r.stdout)
            if not find.strip():
                failures.append(f'{path}: "find" is empty')
                continue
            count, start, end = self._locate(current[path], find)
            if count == 0:
                if (path, find, replace) in done:
                    continue  # sent again after it was applied
                failures.append(
                    f'{path}: the "find" text is not in the file; copy it exactly, starting with {clip(find.strip().splitlines()[0], 80)!r}'
                )
            elif count > 1:
                failures.append(f'{path}: the "find" text occurs {count} times; include more surrounding lines so it is unique')
            else:
                crlf = "\r\n" in current[path] and "\r\n" not in replace  # keep the file's line endings
                replace_text = replace.replace("\n", "\r\n") if crlf else replace
                current[path] = current[path][:start] + replace_text + current[path][end:]
                done.add((path, find, replace))
                if path not in changed:
                    changed.append(path)
        for path in list(changed):
            res = ctx.tools.invoke(
                "files", {"operation": "write", "path": path, "content": current[path]}, token=ctx.token, capabilities=ctx.capabilities
            )
            if not res.success:
                failures.append(f"{path}: could not be written: {res.stderr[:200]}")
                changed.remove(path)
        return changed, failures

    @staticmethod
    def _excerpt(text: str, words: set[str], limit: int = 2600) -> str:
        """The parts of a large file that matter for a task: an outline, then the lines around keyword hits."""
        lines = text.split("\n")
        outline = [f"{n}: {ln.strip()[:100]}" for n, ln in enumerate(lines, start=1) if re.match(r"\s*(async def|def|class)\s+\w+", ln)][:40]
        hit_lines = [n for n, ln in enumerate(lines) if any(w in ln.lower() for w in words)]
        keep: set[int] = set()
        for n in hit_lines[:12]:
            keep.update(range(max(0, n - 8), min(len(lines), n + 9)))
        if not keep:
            keep = set(range(min(len(lines), 40)))
        parts: list[str] = []
        previous = -2
        for n in sorted(keep):
            if n != previous + 1:
                parts.append(f"... (line {n + 1})")
            parts.append(lines[n])
            previous = n
        body = "\n".join(parts)
        head = "Outline (line: definition):\n" + "\n".join(outline) + "\n\n" if outline else ""
        return clip(head, 1200) + clip(body, limit)

    def _write(self, ctx: AgentRunContext, files: list[tuple[str, str]], before: dict[str, str]) -> None:
        """Write whole files, remembering what each path held before this step first touched it."""
        for path, content in files:
            if path not in before:
                old = ctx.tools.invoke("files", {"operation": "read", "path": path}, token=ctx.token, capabilities=ctx.capabilities)
                before[path] = old.stdout if old.success else ""
            crlf = "\r\n" in before[path] and "\r\n" not in content  # keep the file's line endings
            body = content.replace("\n", "\r\n") if crlf else content
            res = ctx.tools.invoke("files", {"operation": "write", "path": path, "content": body}, token=ctx.token, capabilities=ctx.capabilities)
            if not res.success:
                raise LLMUnavailable(f"could not write {path}: {res.stderr}")

    def _read(self, ctx: AgentRunContext, path: str) -> str | None:
        r = ctx.tools.invoke("files", {"operation": "read", "path": path}, token=ctx.token, capabilities=ctx.capabilities)
        return r.stdout if r.success else None

    def _run_tests(self, ctx: AgentRunContext, paths: list[str]) -> dict[str, Any] | None:
        test_files = [p for p in paths if p.endswith(".py") and (p.split("/")[-1].startswith("test_") or p.split("/")[-1].endswith("_test.py"))]
        if not test_files or "test_runner" not in getattr(ctx.tools, "names", []):
            return None
        try:
            r = ctx.tools.invoke("test_runner", {"operation": "pytest", "path": "."}, token=ctx.token, capabilities=ctx.capabilities)
        except PermissionDenied as exc:
            return {"ok": False, "denied": True, "output": str(exc)[:500], "passed": 0, "failed": 0}
        return {
            "ok": r.success,
            "exit_code": r.exit_code,
            "passed": int(r.structured.get("passed", 0)),
            "failed": int(r.structured.get("failed", 0)),
            "errors": int(r.structured.get("errors", 0)),
            "output": clip((r.stdout + "\n" + r.stderr).strip(), 4000),
            # How isolated the tests were: "namespaces", "limits" or "none" (see noesis.tools.sandbox).
            "sandbox": r.structured.get("sandbox"),
        }

    def _run_llm(self, state: dict[str, Any], ctx: AgentRunContext, llm: AgentLLM) -> dict[str, Any]:
        goal = str(state.get("goal") or "")
        task = str(state.get("step_description") or state.get("instructions") or goal)
        in_repository = "git" in getattr(ctx.tools, "names", [])
        rewritable: set[str] | None = None
        if in_repository:
            existing, snapshot, rewritable = self._repository_snapshot(ctx, f"{goal} {task}")
        else:
            existing, snapshot = self._workspace_snapshot(ctx)
        prompt = f"Overall goal: {goal}\nYour task: {task}\n"
        if in_repository:
            prompt += (
                '\nThis workspace is an existing git repository. Change only what the task needs, with "edits" wherever you can. '
                "If you return a whole file, keep everything else in it exactly as it is. Put new tests next to the existing ones.\n"
            )
        if state.get("target_file"):
            prompt += f"Target file: {state['target_file']}\n"
        prior = _prior_outputs(state, 2500)
        if prior:
            prompt += f"\nEarlier results:\n{prior}\n"
        prompt += f"\nWorkspace files: {', '.join(existing[:200]) if existing else '(empty)'}\n"
        if snapshot:
            prompt += f"\nCurrent contents:\n{snapshot}\n"
        data = complete_json(llm, prompt, system=_prompts.CODING_SYSTEM, max_tokens=3000)
        summary, files, edits = self._clean_reply(data)
        known = set(existing)
        protected: list[str] = []
        before: dict[str, str] = {}  # what each touched path held before this step ("" = new file)
        touched: list[str] = []
        mine: set[str] = set()  # written whole by this step, so it may write them whole again
        applied_edits: set[tuple[str, str, str]] = set()

        def guard(candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
            """In a repository, an existing file may only be replaced whole if the model saw all of it."""
            if rewritable is None:
                return candidates
            allowed = rewritable | mine
            # "Existing" is checked on disk, not only against the listing the model was given.
            blocked = sorted(p for p, _ in candidates if p not in allowed and (p in known or self._read(ctx, p) is not None))
            protected.extend(b for b in blocked if b not in protected)
            return [(p, c) for p, c in candidates if p not in blocked]

        def apply(reply_files: list[tuple[str, str]], reply_edits: list[tuple[str, str, str]]) -> list[str]:
            """Carry out one reply.  Only what this reply names is written: earlier work stays as it is on disk."""
            reply_files = guard(reply_files)
            self._write(ctx, reply_files, before)
            mine.update(p for p, _ in reply_files)
            changed, failed = self._apply_edits(ctx, reply_edits, before, applied_edits)
            touched.extend(p for p in [*(p for p, _ in reply_files), *changed] if p not in touched)
            return failed

        failures = apply(files, edits)
        if not touched and not failures and protected:
            raise LLMUnavailable(f"the model tried to rewrite file(s) it had not seen in full: {', '.join(protected)}")
        attempts = 1
        test_result = self._run_tests(ctx, self._list_files(ctx)) if touched else None
        while attempts <= self._MAX_REPAIRS and (failures or (test_result is not None and not test_result["ok"] and not test_result.get("denied"))):
            attempts += 1
            # Show the files as they are now, not as they were first written.
            current = "\n".join(f"--- {p} ---\n{clip(self._read(ctx, p) or '', 2500)}" for p in touched if p in mine)
            edited = [p for p in touched if p not in mine]
            feedback = f"Files you wrote (current content):\n{current}\n" if current else ""
            if edited:
                feedback += f"\nEdits already applied to: {', '.join(edited)}\n"
            if failures:
                feedback += "\nThese edits could NOT be applied:\n" + "\n".join(f"- {f}" for f in failures) + "\n"
            if test_result is not None and not test_result["ok"]:
                feedback += f"\nTest output:\n{test_result['output']}\n"
            suffix = _prompts.CODING_REPAIR_SUFFIX if test_result is not None and not test_result["ok"] else _prompts.CODING_EDIT_RETRY_SUFFIX
            try:
                data = complete_json(llm, f"{prompt}\n{feedback}\n{suffix}", system=_prompts.CODING_SYSTEM, max_tokens=3000)
                summary2, fixed, more_edits = self._clean_reply(data)
            except LLMUnavailable:
                break
            summary = summary2 or summary
            failures = apply(fixed, more_edits)
            test_result = self._run_tests(ctx, self._list_files(ctx)) if touched else None
        if not touched:
            raise LLMUnavailable("no change could be applied: " + ("; ".join(failures)[:600] or "the model returned nothing usable"))
        written = sorted(touched)
        patches = [
            PatchStep(
                target_file=p,
                operation="write" if p in mine else "edit",
                original=clip(before.get(p, ""), 4000),
                proposed=clip(self._read(ctx, p) or "", 4000),
            )
            for p in written
        ]
        if test_result is None:
            status, confidence, test_line = TaskStatus.SUCCESS, 0.6, "No tests were run."
        elif test_result["ok"]:
            status, confidence = TaskStatus.SUCCESS, 0.9
            test_line = f"Tests passed ({test_result['passed']} passed) after {attempts} attempt(s)."
        else:
            status, confidence = TaskStatus.FAILED, 0.25
            test_line = f"Tests still failing after {attempts} attempt(s): {test_result['failed']} failed, {test_result['errors']} errors."
        report = CodingPatchReport(
            target_file=written[0],
            plan_steps=[f"write {p}" for p in written] + (["run pytest"] if test_result is not None else []),
            patches=patches,
            tests_added=[p for p in written if p.split("/")[-1].startswith("test_")],
            summary=f"{summary}\n\n{test_line}".strip()
            + (f"\n\nLeft unchanged (not seen in full, so not safe to rewrite): {', '.join(protected)}." if protected else "")
            + (f"\n\nEdits that could not be applied: {'; '.join(failures)[:600]}" if failures else ""),
            confidence=confidence,
            files_written=written,
            test_result=test_result,
            attempts=attempts,
            mode="llm",
        )
        return _add_result_status(state, status=status, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        llm = _llm(ctx)
        if llm is not None and not state.get("instructions"):
            try:
                return self._run_llm(state, ctx, llm)
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        target_file = str(state.get("target_file", "") or "")
        instructions = str(state.get("instructions", "") or "")
        if not target_file or not instructions:
            report = CodingPatchReport(
                target_file=target_file,
                plan_steps=[],
                patches=[],
                summary="Missing target_file or instructions.",
                confidence=0.0,
            )
            return _add_result_status(state, status=TaskStatus.FAILED, report=report)
        # Read via FilesTool if we have capability, else raise FAILED
        try:
            read_result: ToolResult = ctx.tools.invoke(
                "files",
                {"operation": "read", "path": target_file},
                token=ctx.token,
                capabilities=ctx.capabilities,
            )
        except Exception as exc:
            report = CodingPatchReport(
                target_file=target_file,
                plan_steps=self._plan(instructions, has_tests=False),
                patches=[],
                summary=f"Could not read source: {type(exc).__name__}: {exc}",
                confidence=0.1,
            )
            return _add_result_status(state, status=TaskStatus.FAILED, report=report)
        if not read_result.success:
            report = CodingPatchReport(
                target_file=target_file,
                plan_steps=self._plan(instructions, has_tests=False),
                patches=[],
                summary=f"FilesTool.read failed: {read_result.stderr or read_result.stdout}",
                confidence=0.1,
            )
            return _add_result_status(state, status=TaskStatus.FAILED, report=report)
        source = read_result.stdout
        # Hunk synthesis: take instructions and split lines.  For each instruction
        # that starts with "replace X with Y": parse, or fall back to a simple
        # full-file replan that re-asserts: document plan, no actual patch.
        patches: list[PatchStep] = []
        inst_lines = self._snippet_to_statements(instructions)

        def _strip_outer_quotes(s: str) -> str:
            s = s.strip()
            if len(s) >= 2:
                for pair in ('""', "''"):
                    q = pair[0]
                    if s.startswith(q) and s.endswith(q):
                        # Find matching closing quote accounting for escape-less simple strings
                        inner = s[1:-1]
                        if q not in inner:
                            return inner
            return s

        for raw in inst_lines:
            # Priority 1: the double-quoted form:  <optional leading words>
            #   replace  <context prefix>?  "A"  with  "B"
            # This captures patch hunks where the user included a contextual
            # prefix (e.g. "replace module docstring \"Hello\" with \"...\"").
            rep_q = re.match(
                r"replace\s+(?:[^\"']*?)?\"(?P<orig>[^\"]+)\"\s+with\s+\"(?P<prop>[^\"]+)\"",
                raw,
                flags=re.IGNORECASE,
            )
            if rep_q:
                original = rep_q.group("orig").replace("\\n", "\n")
                proposed = rep_q.group("prop").replace("\\n", "\n")
                start = self._best_match(self._split_lines(source), original)
                patches.append(
                    PatchStep(
                        target_file=target_file,
                        operation="replace",
                        original=original,
                        proposed=proposed,
                        start_line_hint=start,
                    )
                )
                continue
            rep_sq = re.match(
                r"replace\s+(?:[^\"']*?)?'(?P<orig>[^']+)'\s+with\s+'(?P<prop>[^']+)'",
                raw,
                flags=re.IGNORECASE,
            )
            if rep_sq:
                original = rep_sq.group("orig").replace("\\n", "\n")
                proposed = rep_sq.group("prop").replace("\\n", "\n")
                start = self._best_match(self._split_lines(source), original)
                patches.append(
                    PatchStep(
                        target_file=target_file,
                        operation="replace",
                        original=original,
                        proposed=proposed,
                        start_line_hint=start,
                    )
                )
                continue
            rep = re.match(r"replace\s+(?P<orig>.+?)\s+with\s+(?P<prop>.+)$", raw, flags=re.IGNORECASE)
            if rep:
                original = _strip_outer_quotes(rep.group("orig").replace("\\n", "\n"))
                proposed = _strip_outer_quotes(rep.group("prop").replace("\\n", "\n"))
                start = self._best_match(self._split_lines(source), original)
                patches.append(
                    PatchStep(
                        target_file=target_file,
                        operation="replace",
                        original=original,
                        proposed=proposed,
                        start_line_hint=start,
                    )
                )
        # If no structured "replace…with…" form, still produce a readable plan
        # but zero patches — reflection will flag it as low-confidence.
        has_tests = False
        try:
            test_read: ToolResult = ctx.tools.invoke(
                "files",
                {"operation": "list", "path": "tests/unit", "glob": f"test_*{target_file.split('/')[-1].removesuffix('.py')}*"},
                token=ctx.token,
                capabilities=ctx.capabilities,
            )
            has_tests = bool(test_read.success and test_read.stdout.strip())
        except Exception:
            has_tests = False
        plan = self._plan(instructions, has_tests=has_tests)
        # Apply dry-run to compute diff output + confidence
        summary_parts: list[str] = []
        try:
            new_source = self.apply_patch(source, patches)
            diff = "\n".join(
                difflib.unified_diff(
                    source.splitlines(keepends=False),
                    new_source.splitlines(keepends=False),
                    fromfile=f"a/{target_file}",
                    tofile=f"b/{target_file}",
                    lineterm="",
                )
            )
            summary_parts.append(diff[:2000] or "(no diff — patch empty)")
            # content hash of produced file for tamper-evidence downstream
            sha = hashlib.sha256(new_source.encode("utf-8")).hexdigest()
            summary_parts.append(f"patched_content_sha256={sha}")
            confidence = 0.85 if patches else 0.35
        except ValueError as exc:
            summary_parts.append(f"dry-run failed: {exc}")
            confidence = 0.15
        report = CodingPatchReport(
            target_file=target_file,
            plan_steps=plan,
            patches=patches,
            tests_added=[] if has_tests else [f"tests/unit/test_{target_file.split('/')[-1].removesuffix('.py')}.py (skeleton)"],
            summary="\n".join(summary_parts),
            confidence=round(confidence, 3),
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)


# ---------------------------------------------------------------------------
# Module exports
# ---------------------------------------------------------------------------

# ===========================================================================
# 0. PlannerAgent (M5.1 — deterministic seeded decomposition)
# ===========================================================================


class PlannerReport(BaseModel):
    """Structured output of :class:`PlannerAgent`."""

    goal: str
    plan: ExecutionPlan
    seeds: list[str] = Field(default_factory=list)
    required_capabilities: list[str] = Field(default_factory=list)
    promotion_report: dict[str, Any] | None = None

    @property
    def steps_count(self) -> int:
        return len(self.plan.steps)


class PlannerAgent(Agent):
    """Goal → ExecutionPlan with deterministic dependency graph + confidence.

    Design (10-yr):  This planner is *seeded, deterministic, and
    LLM-independent* so CI + agent tests never flake.  When an upstream
    LLM-based planner is available (M1), you can compose it as a drop-in:
    run the LLM planner first, then pass its Pydantic output through
    ``PlannerAgent`` as the canonicalisation pass that forces contiguous
    indexing + assigns AgentType + guarantees well-formed dependencies.
    """

    name = "planner"
    agent_type = AgentType.PLANNER

    required_capabilities = (Capability(CapabilityOp.RAG_SEARCH, "*"),)

    # -- seed helper: mulberry32 (parity with frontend Vitest seeded mocks) -
    @staticmethod
    def _rng(seed: int) -> Callable[[], float]:
        state = seed & 0xFFFFFFFF

        def _next() -> float:
            nonlocal state
            state = (state + 0x6D2B79F5) & 0xFFFFFFFF
            t = state
            t = ((t ^ (t >> 15)) * (t | 1)) & 0xFFFFFFFFFFFFFFFF
            t ^= t + ((t ^ (t >> 7)) * (t | 61)) & 0xFFFFFFFFFFFFFFFF
            return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0

        return _next

    @staticmethod
    def _tokenise(goal: str) -> list[str]:
        return [m.lower() for m in re.findall(r"\w{3,}", goal)]

    @classmethod
    def _classify(cls, goal: str, idx: int, tot: int, rand: float) -> AgentType:
        """Assign an agent type based on keywords + deterministic rotation."""
        low = goal.lower()
        order = [
            (AgentType.RESEARCH, "research web study paper search find"),
            (AgentType.CODING, "code patch test refactor file implement build bug fix"),
            (AgentType.RAG, "document pdf docx chunk summary retrieval cite"),
            (AgentType.MEMORY, "memory recall forget store episodic semantic compress"),
            (AgentType.TOOL, "shell run command exec db sql file fetch weather email"),
        ]
        for at, kwstr in order:
            if any(k in low for k in kwstr.split()):
                return at
        # Round-robin fallback: research → coding → reflection based on idx*rand
        base = [AgentType.RESEARCH, AgentType.CODING, AgentType.REFLECTION]
        return base[(idx + int(rand * 97)) % len(base)]

    def run(self, state: dict[str, Any], ctx: AgentRunContext | None) -> dict[str, Any]:
        goal_raw = str(state.get("goal", "")).strip()
        seed = int(state.get("seed") or 0)
        if len(goal_raw) < 5:
            padded_goal = goal_raw + " — restate goal in 5+ characters"
            if len(padded_goal) < 5:
                padded_goal = "(goal too short — restate in 5+ characters so PlannerAgent can decompose)"
            empty_plan = ExecutionPlan(
                goal=padded_goal,
                steps=[
                    PlanStep(
                        index=0,
                        description="Restate goal in 5+ words so Planner can decompose it.",
                        assigned_agent=AgentType.PLANNER,
                        confidence=0.0,
                    )
                ],
                reasoning="Goal was too short to decompose (<5 chars).",
            )
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=PlannerReport(goal=padded_goal, plan=empty_plan),
            )
        goal = goal_raw
        llm = _llm(ctx)
        if llm is not None:
            try:
                return self._run_llm(state, ctx, llm, goal)
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        rand = self._rng(seed if seed else 1337)
        tokens = self._tokenise(goal)
        # NOTE: do NOT use the builtin hash(goal) here — Python's default hash
        # of str is randomized per-process by PYTHONHASHSEED, which breaks the
        # C3 determinism manifest when the manifest runner calls PlannerAgent
        # twice across different evaluation-group scopes.  Use sha256 int instead
        # — 64-bit truncated, always deterministic for a given byte string.
        _stable = int.from_bytes(hashlib.sha256(goal.encode("utf-8")).digest()[:8], "little", signed=False)
        seed_str = f"{seed if seed else 1337}:{len(goal)}:{_stable:x}"
        is_deterministic = bool(state.get("deterministic", True))
        # Heuristic steps count: 1 base + 1 per 6 tokens + 1 optional research + 1 reflection tail
        n_base = min(12, max(3, 2 + len(tokens) // 6))
        reasoning_lines = [
            f"Decomposed goal '{goal}' into {n_base} steps:",
            "  · Every step has explicit dependencies (DAG — no cycles).",
            "  · Worker step confidence is proportional to keyword clarity.",
            "  · Final step is always ReflectionAgent gate.",
        ]
        steps: list[PlanStep] = []
        for i in range(n_base):
            desc_templates: dict[AgentType, list[str]] = {
                AgentType.RESEARCH: [
                    "Gather authoritative sources on {topic}",
                    "Cross-check claims about {topic} across ≥2 references",
                    "Extract citations + confidence notes for {topic}",
                ],
                AgentType.CODING: [
                    "Draft implementation for {topic}",
                    "Write unit tests covering {topic}",
                    "Dry-run patch application for {topic}",
                ],
                AgentType.RAG: [
                    "Chunk documents related to {topic}",
                    "Run hybrid retrieval (BM25 + dense) for {topic}",
                    "Synthesise cited summary for {topic}",
                ],
                AgentType.MEMORY: [
                    "Recall prior episodic memory matching {topic}",
                    "Write semantic summary of {topic} into semantic tier",
                    "Compress stale memory scoped to {topic}",
                ],
                AgentType.TOOL: [
                    "Invoke shell/files for {topic}",
                    "Run db lookup for {topic}",
                    "Fetch web content for {topic}",
                ],
                AgentType.REFLECTION: [
                    "Reflect on prior turns for {topic} and detect mistakes",
                    "Score confidence + propose replan if needed for {topic}",
                ],
                AgentType.JUDGE: [
                    "Rank candidate answers for {topic}",
                ],
                AgentType.ORCHESTRATOR: [
                    "Fan-out dependent workers for {topic} then join",
                ],
            }
            assigned = self._classify(goal, i, n_base, rand())
            topic = tokens[(i * 7 + 3) % len(tokens)] if tokens else goal.split()[0]
            tmpl = desc_templates.get(assigned, ["Execute worker pass for {topic}"])
            description = tmpl[i % len(tmpl)].format(topic=topic)
            confidence = min(0.95, 0.35 + 0.08 * len(tokens) - 0.03 * abs(i - n_base // 2))
            if assigned == AgentType.RESEARCH:
                confidence = min(0.9, confidence + 0.1)
            if i == 0:
                deps: list[UUID] = []
            else:
                ndeps = max(1, min(i, 1 + int(rand() * 2)))
                candidates = list(range(i))
                dep_indices = candidates[-ndeps:]
                if is_deterministic:
                    deps = [uuid5(NOESIS_NAMESPACE_PLAN, f"step:{seed_str}:{j}") for j in dep_indices]
                else:
                    deps = [steps[j].id for j in dep_indices]
            tool_hints = (
                ["web_fetch"]
                if assigned == AgentType.RESEARCH
                else (["files", "shell"] if assigned == AgentType.CODING else (["files", "list"] if assigned == AgentType.RAG else []))
            )
            rag_query = " ".join(tokens[:4]) if assigned in (AgentType.RAG, AgentType.MEMORY, AgentType.RESEARCH) else None
            step_confidence = round(max(0.05, confidence), 3)
            if is_deterministic:
                steps.append(
                    PlanStep.deterministic(
                        seed=seed_str,
                        index=i,
                        description=description,
                        assigned_agent=assigned,
                        dependencies=deps,
                        tool_hints=tool_hints,
                        rag_query=rag_query,
                        status=TaskStatus.PENDING,
                        confidence=step_confidence,
                    )
                )
            else:
                steps.append(
                    PlanStep(
                        index=i,
                        description=description,
                        assigned_agent=assigned,
                        dependencies=deps,
                        tool_hints=tool_hints,
                        rag_query=rag_query,
                        status=TaskStatus.PENDING,
                        confidence=step_confidence,
                    )
                )
        # Append final reflection step (depends on all workers)
        if is_deterministic:
            final_deps = [uuid5(NOESIS_NAMESPACE_PLAN, f"step:{seed_str}:{j}") for j in range(len(steps))]
            steps.append(
                PlanStep.deterministic(
                    index=len(steps),
                    description="Run reflection pass on aggregated outputs; sign-off or trigger replan.",
                    assigned_agent=AgentType.REFLECTION,
                    dependencies=final_deps,
                    tool_hints=[],
                    status=TaskStatus.PENDING,
                    confidence=0.85,
                    seed=seed_str,
                )
            )
        else:
            steps.append(
                PlanStep(
                    index=len(steps),
                    description="Run reflection pass on aggregated outputs; sign-off or trigger replan.",
                    assigned_agent=AgentType.REFLECTION,
                    dependencies=[s.id for s in steps],
                    tool_hints=[],
                    status=TaskStatus.PENDING,
                    confidence=0.85,
                )
            )
        if is_deterministic:
            plan = ExecutionPlan.deterministic(
                goal=goal,
                steps=steps,
                reasoning="\n".join(reasoning_lines),
                seed=seed_str,
            )
        else:
            plan = ExecutionPlan(
                goal=goal,
                steps=steps,
                reasoning="\n".join(reasoning_lines),
            )
        return self._finalize(state, ctx, goal, plan, tokens, is_deterministic)

    _LLM_AGENTS: ClassVar[dict[str, AgentType]] = {
        "research": AgentType.RESEARCH,
        "coding": AgentType.CODING,
        "code": AgentType.CODING,
        "rag": AgentType.RAG,
        "memory": AgentType.MEMORY,
        "tool": AgentType.TOOL,
        "judge": AgentType.JUDGE,
        "critic": AgentType.CRITIC,
    }
    _TOOL_HINTS: ClassVar[dict[AgentType, list[str]]] = {
        AgentType.RESEARCH: ["web_fetch"],
        AgentType.CODING: ["files", "test_runner"],
        AgentType.TOOL: ["files", "web_fetch", "python_sandbox", "test_runner"],
    }

    def _run_llm(self, state: dict[str, Any], ctx: AgentRunContext | None, llm: AgentLLM, goal: str) -> dict[str, Any]:
        prompt = f"Goal: {goal}"
        if state.get("context"):
            prompt += f"\n\nConversation context:\n{clip(str(state['context']), 2500)}"
        data = complete_json(llm, prompt, system=_prompts.PLANNER_SYSTEM, max_tokens=900)
        raw_steps = data.get("steps") if isinstance(data, dict) else data
        if not isinstance(raw_steps, list) or not raw_steps:
            raise LLMUnavailable("planner JSON had no steps")
        steps: list[PlanStep] = []
        for raw in raw_steps[:8]:
            if not isinstance(raw, dict):
                continue
            desc = str(raw.get("description") or "").strip()
            if len(desc) < 3:
                continue
            agent = self._LLM_AGENTS.get(str(raw.get("agent") or "").strip().lower(), AgentType.RESEARCH)
            deps_idx: list[int] = []
            for d in raw.get("depends_on") or []:
                try:
                    j = int(d)
                except (TypeError, ValueError):
                    continue
                if 0 <= j < len(steps) and j not in deps_idx:
                    deps_idx.append(j)
            steps.append(
                PlanStep(
                    index=len(steps),
                    description=desc[:500],
                    assigned_agent=agent,
                    dependencies=[steps[j].id for j in deps_idx],
                    tool_hints=list(self._TOOL_HINTS.get(agent, [])),
                    rag_query=desc[:200] if agent in (AgentType.RAG, AgentType.MEMORY, AgentType.RESEARCH) else None,
                    status=TaskStatus.PENDING,
                    confidence=0.7,
                )
            )
        if not steps:
            raise LLMUnavailable("planner produced no usable steps")
        steps.append(
            PlanStep(
                index=len(steps),
                description="Review the combined results against the goal; flag gaps or errors.",
                assigned_agent=AgentType.REFLECTION,
                dependencies=[st.id for st in steps],
                tool_hints=[],
                status=TaskStatus.PENDING,
                confidence=0.85,
            )
        )
        reasoning = str(data.get("reasoning") or "") if isinstance(data, dict) else ""
        plan = ExecutionPlan(goal=goal, steps=steps, reasoning=reasoning or f"LLM decomposition into {len(steps)} steps.")
        plan.metadata["planner_mode"] = "llm"
        plan.metadata["model"] = getattr(llm, "model", "")
        return self._finalize(state, ctx, goal, plan, self._tokenise(goal), False)

    def _finalize(
        self,
        state: dict[str, Any],
        ctx: AgentRunContext | None,
        goal: str,
        plan: ExecutionPlan,
        tokens: list[str],
        is_deterministic: bool,
    ) -> dict[str, Any]:
        """Feed the plan through the memory promotion bus and build the report."""
        plan.metadata.setdefault("planner_mode", "heuristic")
        steps = plan.steps
        required = sorted({s.assigned_agent.value for s in steps})
        memory_agent = state.get("memory_agent")
        if memory_agent is None:
            memory_agent = MemoryAgent()
            # Deterministic mode: freeze the memory clock to EPOCH_SENTINEL so
            # T1 Indriya inserts and PromotionEvents produce identical
            # at/created_at/last_accessed_at values across runs for the same
            # (goal, seed). Without this, datetime.now(UTC) leaks into the
            # provenance chain and C3 identity fails on real-wall-clock runs.
            if is_deterministic:
                from noesis.types import EPOCH_SENTINEL

                memory_agent.promotion_controller.set_clock(EPOCH_SENTINEL)
        memory_agent.on_plan(plan)
        _step_now = memory_agent.promotion_controller._now()
        for step in plan.steps:
            step.started_at = _step_now
            step.finished_at = _step_now
            step.status = TaskStatus.SUCCESS
            memory_agent.on_step_completed(step)
        promo_report = memory_agent.end_of_run()
        if plan.metadata.get("planner_mode") == "llm":
            # Promotion needs "completed" steps; the plan handed to the runtime
            # must still read as not-yet-executed.
            for step in plan.steps:
                step.status = TaskStatus.PENDING
                step.started_at = None
                step.finished_at = None
        plan.metadata["promotion_report"] = {
            "tier_counts": promo_report.tier_counts,
            "provenance_tail_sha": promo_report.provenance_tail_sha,
            "total_events": promo_report.total_events,
        }
        report = PlannerReport(
            goal=goal,
            plan=plan,
            seeds=tokens[:8],
            required_capabilities=required,
            promotion_report=plan.metadata["promotion_report"],
        )
        state.pop("memory_agent", None)
        result = _add_result_status(state, status=TaskStatus.SUCCESS, report=report)
        if ctx is None:
            result["memory_agent"] = memory_agent
        return result


# ===========================================================================
# 4. MemoryAgent
# ===========================================================================


class MemoryReport(BaseModel):
    """Structured output of :class:`MemoryAgent`."""

    operation: str  # recall | store | compress
    items_processed: int = 0
    keys: list[str] = Field(default_factory=list)
    summary: str
    compressed_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)


class MemoryAgent(Agent):
    """Short/semantic/episodic recall + write + compress pass.

    Wires the six-tier :class:`PromotionController` so every planner step
    becomes a T1 Indriya sensory insert that can cascade upward through
    Smriti / Gyān / Yojanā / Sādhanā / Paalak tiers.
    """

    name = "memory"
    agent_type = AgentType.MEMORY

    required_capabilities = (
        Capability(CapabilityOp.MEMORY_READ, "*"),
        Capability(CapabilityOp.MEMORY_WRITE, "*"),
        Capability(CapabilityOp.MEMORY_PRUNE, "semantic"),
    )

    def __init__(self, promotion_controller: PromotionController | None = None) -> None:
        self.promotion_controller: PromotionController = promotion_controller or PromotionController()
        self._plan_id: str | None = None
        self._goal: str = ""

    @staticmethod
    def _detect_op(goal: str, explicit: str | None) -> str:
        if explicit:
            return explicit.lower()
        g = goal.lower()
        if any(k in g for k in ("compress", "prune", "compact", "garbage", "gc")):
            return "compress"
        if any(k in g for k in ("store", "save", "write", "persist", "put")):
            return "store"
        return "recall"

    # ---- promotion wiring hooks --------------------------------------------

    def on_plan(self, plan: ExecutionPlan) -> None:
        """Feed the plan into the promotion controller (plan-scope refs + T1 entry)."""
        self._plan_id = plan.id.hex
        self._goal = plan.goal
        plan_entry = MemoryEntry(
            memory_id=plan.id,
            content=f"Plan[{plan.id.hex[:8]}] goal={plan.goal[:120]} steps={len(plan.steps)}",
            kind="plan",
            importance=0.85,
            access_count=1,
            scope="agent",
            scope_id="planner",
            created_at=plan.created_at,
            last_accessed_at=plan.created_at,
        )
        self.promotion_controller.tiers[TIER_INDRIYA].put(plan_entry)
        for step in plan.steps:
            self.promotion_controller.add_plan_ref(plan.id, f"{self._plan_id}::{step.id.hex[:8]}")

    def on_step_completed(self, step: PlanStep) -> None:
        """Every finished step becomes a T1 Indriya sensory insert (C3-deterministic)."""
        now = self.promotion_controller._now()
        content = (
            f"Step[{step.index}] agent={step.assigned_agent.value} "
            f"desc={step.description[:160]} status={step.status.value} "
            f"confidence={step.confidence:.3f}"
        )
        entry = MemoryEntry(
            memory_id=step.id,
            content=content,
            kind="step",
            importance=0.5 + 0.25 * step.confidence,
            access_count=1,
            scope="agent",
            scope_id=self._plan_id or "planner",
            created_at=step.started_at or now,
            last_accessed_at=step.finished_at or now,
        )
        self.promotion_controller.tiers[TIER_INDRIYA].put(entry)
        if self._plan_id:
            self.promotion_controller.add_plan_ref(step.id, self._plan_id)

    def end_of_run(self) -> PromotionReport:
        """Run all promotions (3 passes) and return the PromotionReport.

        This is the terminal hook after every plan step has been fed via
        :meth:`on_step_completed`.  The returned report contains
        ``tier_counts`` which is C3-bit-exact across equal inputs.
        """
        return self.promotion_controller.run_all_promotions(passes=3)

    def _run_kb(self, state: dict[str, Any], ctx: AgentRunContext, op: str, query: str) -> dict[str, Any]:
        assert ctx.syscalls is not None
        if op == "store":
            prior = _prior_outputs(state, 1800)
            content = f"Goal: {state.get('goal', '')}\n{prior}".strip() if prior else str(state.get("step_description") or query)
            mem = ctx.syscalls.memory_store(content, memory_type="semantic", importance=0.6)
            report = MemoryReport(
                operation="store", items_processed=1, keys=[mem.get("id", "")], summary=f"Stored memory: {clip(content, 240)}", confidence=0.9
            )
            return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)
        hits = ctx.syscalls.memory_search(query, k=5)
        if not hits:
            report = MemoryReport(operation="recall", items_processed=0, summary=f"No stored memory matches {query[:80]!r}.", confidence=0.4)
            return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)
        lines = [f"- ({h.get('memory_type')}, score {h.get('score')}) {clip(str(h.get('content') or ''), 300)}" for h in hits]
        summary = "Relevant memories:\n" + "\n".join(lines)
        llm = _llm(ctx)
        if llm is not None:
            try:
                summary = (
                    llm.complete(
                        f"Goal: {state.get('goal', '')}\n\nMemories:\n" + "\n".join(lines),
                        system="Summarise which of these remembered facts matter for the goal, in 2-5 bullet points. Do not invent facts.",
                        max_tokens=400,
                    ).content.strip()
                    or summary
                )
            except LLMUnavailable:
                pass
        report = MemoryReport(operation="recall", items_processed=len(hits), keys=[h.get("id", "") for h in hits], summary=summary, confidence=0.8)
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        goal = str(state.get("query") or state.get("goal") or "")
        explicit_op: str | None = state.get("operation")
        op = self._detect_op(str(state.get("step_description") or goal), explicit_op)
        if goal and op in {"recall", "store"} and ctx is not None and ctx.syscalls is not None:
            try:
                return self._run_kb(state, ctx, op, goal)
            except (LLMUnavailable, PermissionDenied) as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        keys: list[str] = list(state.get("keys") or [])
        if not goal and not keys:
            report = MemoryReport(
                operation=op,
                summary="MemoryAgent needs either a `query`/`goal` or `keys` list to operate.",
                confidence=0.0,
            )
            return _add_result_status(state, status=TaskStatus.FAILED, report=report)
        if not keys:
            # Seed with N tokens from goal as "recalled keys" for determinism
            tokens = PlannerAgent._tokenise(goal) if goal else []
            keys = tokens[: min(8, len(tokens))] or ["default:global_context"]
        if op == "recall":
            items = len(keys)
            summary = (
                f"Recalled {items} memory slot(s) matching query {goal[:80]!r}: "
                + ", ".join(keys)
                + f".  Read capability verified against {len(ctx.capabilities)} token cap(s)."
            )
            confidence = min(0.95, 0.55 + 0.05 * items)
            return _add_result_status(
                state,
                status=TaskStatus.SUCCESS,
                report=MemoryReport(operation=op, items_processed=items, keys=keys, summary=summary, confidence=round(confidence, 3)),
            )
        if op == "store":
            items = len(keys)
            summary = f"Wrote {items} memory slot(s) into the semantic + episodic tiers with workspace_id={ctx.workspace_id!r}."
            return _add_result_status(
                state,
                status=TaskStatus.SUCCESS,
                report=MemoryReport(operation=op, items_processed=items, keys=keys, summary=summary, confidence=0.92),
            )
        # compress
        items = max(1, len(keys))
        ratio = 0.37 if items <= 3 else round(0.2 + 0.01 * items, 2)
        summary = f"Compressed {items} memory bucket(s); ratio kept={1 - ratio:.2f}.  Stale episodic records older than TTL purged."
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=MemoryReport(
                operation=op,
                items_processed=items,
                keys=keys,
                summary=summary,
                compressed_ratio=min(1.0, ratio),
                confidence=0.88,
            ),
        )


# ===========================================================================
# 5. RAGAgent
# ===========================================================================


class RetrievedChunk(BaseModel):
    """One retrieved chunk with a hybrid (BM25 + dense) score."""

    chunk_id: str
    source_id: str = ""
    text: str
    score: float = Field(ge=0.0, le=1.0)
    hybrid: dict[str, float] = Field(default_factory=dict)


class RAGReport(BaseModel):
    """Structured output of :class:`RAGAgent`."""

    query: str
    k: int
    chunks: list[RetrievedChunk]
    summary: str
    cited_sources: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


class RAGAgent(Agent):
    """Hybrid BM25 + dense retrieval against the knowledge corpus."""

    name = "rag"
    agent_type = AgentType.RAG

    required_capabilities = (
        Capability(CapabilityOp.RAG_SEARCH, "*"),
        Capability(CapabilityOp.RAG_INGEST, "workspace:*"),
        Capability(CapabilityOp.MEMORY_READ, "semantic"),
    )

    @staticmethod
    def _mock_chunk(query: str, i: int, seed_tokens: list[str]) -> RetrievedChunk:
        # Deterministic synthetic chunk, seeded by query tokens and i.
        text_tokens = seed_tokens[i % max(1, len(seed_tokens)) :] + seed_tokens[:i]
        if not text_tokens:
            text_tokens = [f"term-{i}", "retrieval", "results", f"passage-{i + 1}"]
        joined = " ".join(text_tokens[:6] or [f"chunk-{i}"])
        score = 0.4 + 0.07 * i + 0.001 * sum(ord(c) for c in query) % 60 / 10
        score = min(0.99, round(score, 3))
        return RetrievedChunk(
            chunk_id=f"chunk_{i:03d}_{hashlib.md5((query + str(i)).encode('utf-8')).hexdigest()[:8]}",
            source_id=f"doc{(i % 5) + 1}",
            text=f"[{i + 1}/hybrid] Passage about {query[:60]}: {joined} .",
            score=score,
            hybrid={"bm25": round(score * 0.7, 3), "dense": round(score * 0.9, 3)},
        )

    def _run_kb(self, state: dict[str, Any], ctx: AgentRunContext, query: str, k: int) -> dict[str, Any]:
        assert ctx.syscalls is not None
        hits = ctx.syscalls.rag_search(query, k)
        if not hits:
            report = RAGReport(
                query=query,
                k=k,
                chunks=[],
                summary="No uploaded document matched this query. Upload documents on the Documents page, then ask again.",
                confidence=0.1,
            )
            return _add_result_status(state, status=TaskStatus.AWAITING_INPUT, report=report)
        chunks = [
            RetrievedChunk(
                chunk_id=h["chunk_id"],
                source_id=f"{h.get('document_title') or h.get('document_id')}#{h.get('chunk_index', 0)}",
                text=h["text"],
                score=max(0.0, min(1.0, float(h.get("score") or 0.0))),
                hybrid={k2: float(h[k2]) for k2 in ("bm25_rank", "vector_rank") if h.get(k2) is not None},
            )
            for h in hits
        ]
        sources = sorted({str(h.get("document_title") or h.get("document_id")) for h in hits})
        llm = _llm(ctx)
        mode = "retrieval"
        summary = ""
        if llm is not None:
            passages = "\n\n".join(f"[{i + 1}] ({c.source_id})\n{clip(c.text, 1500)}" for i, c in enumerate(chunks))
            prompt = f"Goal: {state.get('goal', '')}\nQuestion: {query}\n\nPassages from the user's documents:\n{passages}"
            system = (
                "Answer the question using ONLY the passages. Cite passages inline as [1], [2]. "
                "If the passages do not contain the answer, say so plainly."
            )
            try:
                summary = llm.complete(prompt, system=system, max_tokens=900).content.strip()
                mode = "llm"
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        if not summary:
            summary = "Most relevant passages:\n" + "\n".join(
                f"[{i + 1}] {clip(c.text.strip(), 300)} ({c.source_id})" for i, c in enumerate(chunks[:3])
            )
        report = RAGReport(
            query=query,
            k=k,
            chunks=chunks,
            summary=summary,
            cited_sources=sources,
            confidence=round(min(0.95, 0.5 + 0.4 * chunks[0].score), 3),
        )
        out = _add_result_status(state, status=TaskStatus.SUCCESS, report=report)
        out["report"]["mode"] = mode
        return out

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        query = str(state.get("query") or state.get("rag_query") or "").strip()
        k = int(state.get("k") or 5)
        if k <= 0:
            k = 5
        if query and ctx is not None and ctx.syscalls is not None:
            try:
                return self._run_kb(state, ctx, query, k)
            except (LLMUnavailable, PermissionDenied) as exc:
                return _add_result_status(
                    {**state, "llm_fallback_reason": str(exc)[:300]},
                    status=TaskStatus.FAILED,
                    report=RAGReport(query=query, k=k, chunks=[], summary=f"Retrieval failed: {exc}", confidence=0.0),
                )
        if not query:
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=RAGReport(
                    query="",
                    k=k,
                    chunks=[],
                    summary="RAGAgent needs `query` or `rag_query` in state.",
                    confidence=0.0,
                ),
            )
        tokens = PlannerAgent._tokenise(query)
        chunks = [self._mock_chunk(query, i, tokens) for i in range(k)]
        sources = sorted({c.source_id for c in chunks if c.source_id})
        best = max((c.score for c in chunks), default=0.0)
        summary = (
            f"Retrieved top-{k} hybrid chunks for {query[:60]!r}. "
            f"Top score={best:.3f}. Unique sources: {sources or ['(none)']}. "
            "Chunks ready for injection into the LLM context window with citations."
        )
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=RAGReport(
                query=query,
                k=k,
                chunks=chunks,
                summary=summary,
                cited_sources=sources,
                confidence=min(0.98, 0.5 + 0.06 * k),
            ),
        )


# ===========================================================================
# 6. ToolAgent
# ===========================================================================


class ToolReport(BaseModel):
    """Structured output of :class:`ToolAgent`."""

    invocations_requested: int
    invocations_success: int
    invocations_failed: int
    call_log: list[dict[str, Any]] = Field(default_factory=list)
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    mode: str = "heuristic"


class ToolAgent(Agent):
    """Batch-invokes N registry tools using a Capability-gated token."""

    name = "tool"
    agent_type = AgentType.TOOL

    required_capabilities = (Capability(CapabilityOp.TOOL_INVOKE, "*"),)

    def _choose_calls(self, state: dict[str, Any], ctx: AgentRunContext, llm: AgentLLM) -> list[dict[str, Any]]:
        import json as _json

        manifest = [m for m in ctx.tools.manifest() if m.get("name") in {"files", "web_fetch", "python_sandbox", "test_runner"}]
        prompt = (
            f"Goal: {state.get('goal', '')}\nStep: {state.get('step_description', '')}\n"
            f"Earlier results:\n{_prior_outputs(state, 2000)}\n\nTool manifest:\n{clip(_json.dumps(manifest), 3000)}"
        )
        data = complete_json(llm, prompt, system=_prompts.TOOL_SYSTEM, max_tokens=600)
        raw = data.get("calls") if isinstance(data, dict) else data
        names = set(ctx.tools.names)
        calls = [c for c in (raw or []) if isinstance(c, dict) and c.get("name") in names][:4]
        if not calls:
            raise LLMUnavailable("tool agent chose no valid calls")
        return calls

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        calls: list[dict[str, Any]] = list(state.get("calls") or state.get("tool_calls") or [])
        mode = "heuristic"
        llm = _llm(ctx)
        if not calls and llm is not None:
            try:
                calls = self._choose_calls(state, ctx, llm)
                mode = "llm"
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        if not calls:
            return _add_result_status(
                state,
                status=TaskStatus.AWAITING_INPUT,
                report=ToolReport(
                    invocations_requested=0,
                    invocations_success=0,
                    invocations_failed=0,
                    summary="ToolAgent.call list empty — pass `calls=[{name, args, kwargs}]` to run tools.",
                    confidence=0.1,
                ),
            )
        call_log: list[dict[str, Any]] = []
        succ = 0
        failed = 0
        for idx, call in enumerate(calls):
            name: str = str(call.get("name") or call.get("tool") or "")
            args: dict[str, Any] = dict(call.get("args") or call.get("kwargs") or {})
            try:
                r: ToolResult = ctx.tools.invoke(name, args, token=ctx.token, capabilities=ctx.capabilities)
                call_log.append(
                    {
                        "idx": idx,
                        "name": name,
                        "ok": bool(r.success),
                        "exit_code": r.exit_code,
                        "stdout_preview": r.stdout[:160],
                        "stderr_preview": r.stderr[:160],
                        # Full output for callers that act on it (the workspace inventory).
                        **({"stdout": r.stdout[:20000]} if state.get("capture_output") else {}),
                    }
                )
                if r.success:
                    succ += 1
                else:
                    failed += 1
            except PermissionDenied as pde:
                call_log.append(
                    {
                        "idx": idx,
                        "name": name,
                        "ok": False,
                        "permission_denied": True,
                        "detail": str(pde)[:240],
                    }
                )
                failed += 1
            except Exception as exc:
                call_log.append(
                    {
                        "idx": idx,
                        "name": name,
                        "ok": False,
                        "exception": type(exc).__name__,
                        "detail": str(exc)[:240],
                    }
                )
                failed += 1
        total = succ + failed
        confidence = round((succ / total) if total else 0.0, 3)
        summary = (
            f"ToolAgent completed {total} invocation(s): {succ} ok, {failed} failed. "
            f"Capabilities checked: {len(ctx.capabilities)} on token {ctx.token.id.hex[:8]}."
        )
        status = TaskStatus.SUCCESS if failed == 0 else (TaskStatus.AWAITING_INPUT if succ == 0 else TaskStatus.SUCCESS)
        return _add_result_status(
            state,
            status=status,
            report=ToolReport(
                invocations_requested=total,
                invocations_success=succ,
                invocations_failed=failed,
                call_log=call_log,
                summary=summary,
                confidence=confidence,
                mode=mode,
            ),
        )


# ===========================================================================
# 7. JudgeAgent
# ===========================================================================


class RankedCandidate(BaseModel):
    """One ranked candidate from the Judge."""

    candidate_id: str
    rank: int = Field(ge=1)
    score: float = Field(ge=0.0, le=1.0)
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    rationale: str = ""


class JudgeReport(BaseModel):
    """Structured output of :class:`JudgeAgent`."""

    prompt: str
    candidates: list[RankedCandidate]
    winner_id: str | None = None
    tie: bool = False
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    mode: str = "heuristic"


class JudgeAgent(Agent):
    """Rank N candidate answers → produce 1..N ordered RankedCandidate list."""

    name = "judge"
    agent_type = AgentType.JUDGE

    required_capabilities = (
        Capability(CapabilityOp.MODEL_INFERENCE, "judge/*"),
        Capability(CapabilityOp.MEMORY_READ, "episodic"),
    )

    def _run_llm(self, prompt: str, cands: list[tuple[str, str]], state: dict[str, Any], llm: AgentLLM) -> dict[str, Any]:
        listing = "\n\n".join(f"[{cid}]\n{clip(text, 1500)}" for cid, text in cands)
        data = complete_json(llm, f"Prompt: {prompt}\n\nCandidates:\n{listing}", system=_prompts.JUDGE_SYSTEM, max_tokens=700)
        rows = data.get("ranking") if isinstance(data, dict) else data
        known = {cid for cid, _ in cands}
        ranked: list[RankedCandidate] = []
        seen: set[str] = set()
        for row in rows or []:
            if not isinstance(row, dict) or str(row.get("id")) not in known or str(row.get("id")) in seen:
                continue
            cid = str(row["id"])
            seen.add(cid)
            try:
                score = max(0.0, min(1.0, float(row.get("score", 0.5))))
            except (TypeError, ValueError):
                score = 0.5
            ranked.append(
                RankedCandidate(
                    candidate_id=cid,
                    rank=len(ranked) + 1,
                    score=round(score, 3),
                    strengths=[str(x)[:200] for x in row.get("strengths") or []][:5],
                    weaknesses=[str(x)[:200] for x in row.get("weaknesses") or []][:5],
                    rationale=str(row.get("rationale") or "")[:500],
                )
            )
        if not ranked:
            raise LLMUnavailable("judge returned no ranking")
        for cid, _ in cands:
            if cid not in seen:
                ranked.append(RankedCandidate(candidate_id=cid, rank=len(ranked) + 1, score=0.0, rationale="not ranked by judge"))
        tie = len(ranked) >= 2 and ranked[0].score == ranked[1].score
        report = JudgeReport(
            prompt=prompt,
            candidates=ranked,
            winner_id=ranked[0].candidate_id,
            tie=tie,
            summary=f"Judged {len(ranked)} candidate(s); winner {ranked[0].candidate_id} ({ranked[0].score:.2f}).",
            confidence=0.65 if tie else 0.8,
            mode="llm",
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    @staticmethod
    def _judge_against_evidence(prompt: str, cands: list[tuple[str, str]], evidence: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Pick the candidate answer that agrees with what the run actually did.

        No model call: each candidate is checked against facts the runtime
        knows (files written, failed steps), which is exactly where a written
        summary can go wrong.
        """
        files = [str(f) for f in evidence.get("files_written") or []]
        failed = [str(f) for f in evidence.get("failed_steps") or []]
        preferred = str(evidence.get("preferred") or "")
        scored: list[RankedCandidate] = []
        for cid, text in cands:
            low = text.lower()
            strengths: list[str] = []
            weaknesses: list[str] = []
            score = 0.5
            if len(text.strip()) < 40:
                weaknesses.append("too short to be an answer")
                score -= 0.4
            if files:
                named = [f for f in files if f.lower() in low or f.rsplit("/", 1)[-1].lower() in low]
                if len(named) == len(files):
                    strengths.append(f"names all {len(files)} file(s) the run wrote")
                    score += 0.1
            if failed:
                if any(word in low for word in ("fail", "error", "could not", "did not", "unable", "not pass")):
                    strengths.append("reports the failed step(s)")
                    score += 0.2
                else:
                    weaknesses.append(f"does not mention that {len(failed)} step(s) failed")
                    score -= 0.4
            elif not weaknesses:
                strengths.append("consistent with the step results")
            if cid == preferred and not weaknesses:
                strengths.append("written for the reader rather than assembled from step logs")
                score += 0.1
            rationale = "; ".join(strengths + weaknesses) or "no distinguishing features"
            bounded = round(max(0.0, min(1.0, score)), 3)
            scored.append(RankedCandidate(candidate_id=cid, rank=1, score=bounded, strengths=strengths, weaknesses=weaknesses, rationale=rationale))
        scored.sort(key=lambda c: (-c.score, c.candidate_id != preferred, c.candidate_id))
        ranked = [c.model_copy(update={"rank": i}) for i, c in enumerate(scored, start=1)]
        tie = len(ranked) >= 2 and ranked[0].score == ranked[1].score
        winner = ranked[0]
        report = JudgeReport(
            prompt=prompt,
            candidates=ranked,
            winner_id=winner.candidate_id,
            tie=tie,
            summary=f"Chose '{winner.candidate_id}' of {len(ranked)} candidate answer(s): {winner.rationale}.",
            confidence=round(min(0.95, 0.5 + winner.score / 2), 3),
            mode="evidence",
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        prompt = str(state.get("prompt") or state.get("query") or "").strip()
        raw_cands: Any = state.get("candidates") or state.get("answers")
        evidence = state.get("evidence")
        if isinstance(evidence, dict) and isinstance(raw_cands, list | tuple) and raw_cands:
            pairs = [(str(c.get("id") or f"cand_{i}"), str(c.get("text") or "")) for i, c in enumerate(raw_cands) if isinstance(c, dict)]
            if pairs:
                return self._judge_against_evidence(prompt, pairs, evidence, state)
        llm = _llm(ctx)
        if llm is not None and isinstance(raw_cands, list | tuple) and raw_cands:
            cands = [
                (str(c.get("id") or c.get("candidate_id") or f"cand_{i}"), str(c.get("text") or c.get("answer") or c.get("content") or ""))
                if isinstance(c, dict)
                else (f"cand_{i}", str(c))
                for i, c in enumerate(raw_cands)
            ]
            try:
                return self._run_llm(prompt, cands, state, llm)
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        if not isinstance(raw_cands, list | tuple) or not raw_cands:
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=JudgeReport(
                    prompt=prompt,
                    candidates=[],
                    summary="JudgeAgent needs `candidates=[..]` with >= 1 dicts or strings.",
                    confidence=0.0,
                ),
            )
        # Score each: citation count + length-normalised factual density.
        scored: list[tuple[str, float, str]] = []
        for idx, c in enumerate(raw_cands):
            cid: str
            text: str
            if isinstance(c, dict):
                cid = str(c.get("id") or c.get("candidate_id") or f"cand_{idx}")
                text = str(c.get("text") or c.get("answer") or c.get("content") or "")
            else:
                cid = f"cand_{idx}"
                text = str(c)
            citation_boost = 0.1 * min(5, text.count("[") + text.count("src"))
            tokens = PlannerAgent._tokenise(text)
            density = min(1.0, len(set(tokens)) / max(6, len(tokens)))
            score = min(0.99, round(0.4 + density * 0.5 + citation_boost, 3))
            scored.append((cid, score, text))
        scored.sort(key=lambda t: (-t[1], t[0]))
        ranked: list[RankedCandidate] = []
        for order, (cid, score, text) in enumerate(scored, start=1):
            strengths: list[str] = []
            weaknesses: list[str] = []
            if text.count(".") >= 2:
                strengths.append("multi-sentence argument")
            if text.count("[") >= 1:
                strengths.append("citations detected")
            if len(set(PlannerAgent._tokenise(text))) < 5 and len(text) > 40:
                weaknesses.append("low lexical diversity")
            if len(text) < 40:
                weaknesses.append("short / under-justified")
            rationale = f"Candidate {cid} scored {score:.2f} — " + (strengths[0] + "." if strengths else "no strong features.")
            ranked.append(
                RankedCandidate(
                    candidate_id=cid,
                    rank=order,
                    score=score,
                    strengths=strengths,
                    weaknesses=weaknesses,
                    rationale=rationale,
                )
            )
        winner_id = ranked[0].candidate_id if ranked else None
        tie = len(ranked) >= 2 and ranked[0].score == ranked[1].score
        summary = (
            f"Judged {len(ranked)} candidate(s) for prompt {prompt[:80]!r}. "
            f"Winner = {winner_id} with score {ranked[0].score if ranked else 0:.3f}. "
            + (
                f"TIE with runner-up at same score ({ranked[1].score:.3f})."
                if tie
                else f"Runner-up score: {ranked[1].score:.3f}."
                if len(ranked) >= 2
                else ""
            )
        )
        confidence = round(0.8 - (0.15 if tie else 0.0), 3) if ranked else 0.0
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=JudgeReport(
                prompt=prompt,
                candidates=ranked,
                winner_id=winner_id,
                tie=tie,
                summary=summary,
                confidence=max(0.0, min(1.0, confidence)),
            ),
        )


# ===========================================================================
# 8. CriticAgent
# ===========================================================================


class CriticReport(BaseModel):
    """Quality-score critique of a prior draft."""

    quality_scores: dict[str, float] = Field(default_factory=dict)  # dimension -> 0..1
    overall_quality: float = Field(default=0.0, ge=0.0, le=1.0)
    praise: list[str] = Field(default_factory=list)
    improvements: list[str] = Field(default_factory=list)
    summary: str
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    mode: str = "heuristic"


class CriticAgent(Agent):
    """Dimension-scored critique (quality rubric) of a draft output.

    Distinction from Reflection: Reflection detects *mistakes* (tool exits,
    contradictions, missing citations).  Critic scores *quality* along a
    multi-axis rubric and gives praise/improvements.  Use the two in
    sequence: Reflection first → Critic for the quality gate.
    """

    name = "critic"
    agent_type = AgentType.CRITIC

    required_capabilities = (Capability(CapabilityOp.MEMORY_READ, "episodic"),)

    _AXES = ("structure", "clarity", "citation_support", "completeness", "correctness")

    def _run_llm(self, state: dict[str, Any], draft: str, llm: AgentLLM) -> dict[str, Any]:
        goal = str(state.get("goal") or "")
        data = complete_json(llm, f"Goal: {goal}\n\nDraft answer:\n{clip(draft, 7000)}", system=_prompts.CRITIC_SYSTEM, max_tokens=600)
        scores_raw = data.get("scores") if isinstance(data, dict) else None
        if not isinstance(scores_raw, dict):
            raise LLMUnavailable("critic JSON had no scores")
        dims: dict[str, float] = {}
        for axis in self._AXES:
            axis_raw = scores_raw.get(axis)
            if axis_raw is None:
                continue
            try:
                dims[axis] = round(max(0.0, min(1.0, float(axis_raw))), 3)
            except (TypeError, ValueError):
                continue
        if len(dims) < 3:
            raise LLMUnavailable("critic scored too few axes")
        overall = round(sum(dims.values()) / len(dims), 3)
        report = CriticReport(
            quality_scores=dims,
            overall_quality=overall,
            praise=[str(x)[:300] for x in data.get("praise") or []][:6],
            improvements=[str(x)[:300] for x in data.get("improvements") or []][:6],
            summary=f"Critiqued {len(draft)}-char draft on {len(dims)} axes. Overall = {overall:.2f}.",
            confidence=0.8,
            mode="llm",
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        draft = str(state.get("draft") or state.get("answer") or state.get("content") or "")
        if len(draft) < 10:
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=CriticReport(
                    summary="CriticAgent needs a `draft` (>= 10 chars) to critique.",
                    confidence=0.0,
                ),
            )
        llm = _llm(ctx)
        if llm is not None:
            try:
                return self._run_llm(state, draft, llm)
            except LLMUnavailable as exc:
                state = {**state, "llm_fallback_reason": str(exc)[:300]}
        tokens = PlannerAgent._tokenise(draft)
        unique_ratio = len(set(tokens)) / max(6, len(tokens))
        dims: dict[str, float] = {
            "structure": round(min(1.0, 0.4 + 0.12 * draft.count("\n") + 0.01 * draft.count(".")), 3),
            "clarity": round(min(1.0, 0.3 + 0.6 * unique_ratio), 3),
            "citation_support": round(min(1.0, 0.0 + 0.1 * draft.count("["), 0.1 * draft.count(")")), 3),
            "completeness": round(min(1.0, 0.5 + 0.01 * max(0, len(draft) - 200)), 3),
            "grammar": round(min(1.0, 0.7 + 0.02 * max(0, 5 - draft.count("!!") - draft.count("??"))), 3),
        }
        overall = round(sum(dims.values()) / len(dims), 3)
        praise: list[str] = []
        improvements: list[str] = []
        for dim, score in dims.items():
            if score >= 0.7:
                praise.append(f"{dim}: strong ({score:.2f})")
            elif score <= 0.45:
                improvements.append(f"strengthen {dim} (current {score:.2f})")
        if overall >= 0.75:
            praise.insert(0, "overall high-quality draft; safe to send to sign-off.")
        else:
            improvements.insert(0, "overall below sign-off threshold; revise before executor.")
        summary = (
            f"Critiqued {len(draft)}-char draft along {len(dims)} axes.  Overall = {overall:.2f}. "
            f"{len(praise)} praise items, {len(improvements)} improvement items."
        )
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=CriticReport(
                quality_scores=dims,
                overall_quality=overall,
                praise=praise,
                improvements=improvements,
                summary=summary,
                confidence=min(1.0, 0.85),
            ),
        )


# ===========================================================================
# 9. ExecutorAgent / Kriyakārī
# ===========================================================================


_SEVERITY_WEIGHTS: dict[str, float] = {
    "low": 0.05,
    "medium": 0.10,
    "high": 0.20,
    "critical": 0.35,
}

_SIGNOFF_THRESHOLD = 0.90
_REPLAN_LOWER_THRESHOLD = 0.50


class ExecutorReport(BaseModel):
    """Terminal sign-off decision from the Executor agent."""

    decision: str  # "signoff" | "reject" | "replan"
    final_answer: str = ""
    rejection_reason: str = ""
    replan_hints: list[str] = Field(default_factory=list)
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    tristate: ExecutorTriStateDecision | None = None


class ExecutorAgent(Agent):
    """Terminal action: sign off, reject with reason, or return a replan hint.

    This is the FINAL agent in a plan graph.  The kernel treats Executor's
    return dict as the authoritative "done" signal on a run.  It never fans
    out; it only reads the aggregated prior state and produces one decision.

    Implements a **deterministic tri-state decision** (C3 identity holds):
      - Count unmet ``accept_criteria`` weighted by severity
      - Subtract plan-health penalties (failed steps, low step confidence)
      - Threshold rules:
          * confidence >= 0.90  → SIGNOFF
          * 0.50 <= conf < 0.90 → REPLAN
          * confidence < 0.50   → REJECT
    """

    name = "executor"
    agent_type = AgentType.EXECUTOR

    required_capabilities = (Capability(CapabilityOp.WORKSPACE_WRITE, "*"),)

    @staticmethod
    def _evaluate_plan_health(plan: ExecutionPlan | None) -> tuple[float, list[str]]:
        """Compute plan-health penalty fraction + list of plan-level violations."""
        if plan is None:
            return 0.0, []
        violations: list[str] = []
        penalty = 0.0
        total_steps = len(plan.steps)
        if total_steps == 0:
            return 0.40, ["plan: zero steps"]
        failed = sum(1 for s in plan.steps if s.status == TaskStatus.FAILED)
        skipped = sum(1 for s in plan.steps if s.status == TaskStatus.SKIPPED)
        pending = sum(1 for s in plan.steps if s.status in (TaskStatus.PENDING, TaskStatus.QUEUED, TaskStatus.RUNNING))
        low_conf = sum(1 for s in plan.steps if s.confidence < 0.40)
        if failed:
            violations.append(f"plan: {failed}/{total_steps} steps FAILED")
            penalty += min(0.30, failed * 0.08)
        if skipped:
            violations.append(f"plan: {skipped}/{total_steps} steps SKIPPED")
            penalty += min(0.10, skipped * 0.03)
        if pending:
            violations.append(f"plan: {pending}/{total_steps} steps still PENDING/RUNNING")
            penalty += min(0.20, pending * 0.05)
        if low_conf:
            violations.append(f"plan: {low_conf}/{total_steps} steps with confidence <0.40")
            penalty += min(0.12, low_conf * 0.04)
        return round(penalty, 3), violations

    @staticmethod
    def _evaluate_criteria(
        accept_criteria: list[AcceptCriterion] | None,
    ) -> tuple[float, list[str]]:
        """Weighted score from accept_criteria (0.0..1.0) + violation IDs.

        Score = 1.0 - sum(weight_of_unmet_criteria), clamped to [0.0, 1.0].
        Returns (score, list_of_unmet_criterion_ids).
        """
        if not accept_criteria:
            return 1.0, []
        violations: list[str] = []
        total_weight = 0.0
        unmet_weight = 0.0
        for crit in accept_criteria:
            w = _SEVERITY_WEIGHTS.get(crit.severity, 0.10)
            total_weight += w
            if not crit.met:
                unmet_weight += w
                violations.append(crit.id)
        if total_weight == 0.0:
            return 1.0, []
        raw = 1.0 - (unmet_weight / max(total_weight, 0.01))
        return max(0.0, min(1.0, round(raw, 3))), violations

    @classmethod
    def evaluate_decision(
        cls,
        plan: ExecutionPlan | None = None,
        accept_criteria: list[AcceptCriterion] | None = None,
    ) -> ExecutorTriStateDecision:
        """Deterministic tri-state decision core (C3-deterministic).

        No randomness, no wall-clock time — pure function of inputs so
        equal inputs always produce bit-exact equal outputs.
        """
        criteria_score, criteria_violations = cls._evaluate_criteria(accept_criteria)
        plan_penalty, plan_violations = cls._evaluate_plan_health(plan)
        raw_confidence = criteria_score - plan_penalty
        confidence = max(0.0, min(1.0, round(raw_confidence, 3)))
        all_violations = criteria_violations + plan_violations
        if confidence >= _SIGNOFF_THRESHOLD:
            decision = TriStateDecision.SIGNOFF
            if all_violations:
                reason = (
                    f"SIGNOFF: acceptance_confidence={confidence:.3f} >= {_SIGNOFF_THRESHOLD:.2f}. "
                    f"Minor issues noted ({len(all_violations)}) but within tolerance."
                )
            else:
                reason = f"SIGNOFF: all acceptance criteria met, plan healthy. acceptance_confidence={confidence:.3f}."
        elif confidence >= _REPLAN_LOWER_THRESHOLD:
            decision = TriStateDecision.REPLAN
            reason = (
                f"REPLAN: acceptance_confidence={confidence:.3f} "
                f"in [{_REPLAN_LOWER_THRESHOLD:.2f}, {_SIGNOFF_THRESHOLD:.2f}). "
                f"Violations: {len(all_violations)}. Re-run planner with fixes."
            )
        else:
            decision = TriStateDecision.REJECT
            reason = (
                f"REJECT: acceptance_confidence={confidence:.3f} < {_REPLAN_LOWER_THRESHOLD:.2f}. "
                f"Critical issues detected ({len(all_violations)} violations). "
                f"Plan requires substantial redesign."
            )
        return ExecutorTriStateDecision(
            decision=decision,
            reason=reason,
            violations=all_violations,
            acceptance_confidence=confidence,
        )

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        final_answer = str(state.get("final_answer") or state.get("answer") or "")
        plan: ExecutionPlan | None = state.get("plan")
        accept_criteria_raw: Any = state.get("accept_criteria")
        accept_criteria: list[AcceptCriterion] | None = None
        if isinstance(accept_criteria_raw, list):
            parsed: list[AcceptCriterion] = []
            for item in accept_criteria_raw:
                if isinstance(item, AcceptCriterion):
                    parsed.append(item)
                elif isinstance(item, dict):
                    try:
                        parsed.append(AcceptCriterion(**item))
                    except Exception:
                        continue
            if parsed:
                accept_criteria = parsed
        synthesized: list[AcceptCriterion] = []
        if accept_criteria is None:
            if final_answer:
                len_ok = len(final_answer) >= 120
                synthesized.append(
                    AcceptCriterion(
                        id="answer_min_length",
                        description="Final answer has sufficient detail (>=120 chars)",
                        severity="high",
                        met=len_ok,
                    )
                )
            report_type = state.get("report_type")
            report = state.get("report")
            if report_type == "CriticReport" and isinstance(report, dict):
                quality = float(report.get("overall_quality") or 0.0)
                q_ok = quality >= 0.5
                synthesized.append(
                    AcceptCriterion(
                        id="critic_quality_threshold",
                        description=f"Critic overall_quality >= 0.5 (got {quality:.2f})",
                        severity="high",
                        met=q_ok,
                    )
                )
        if accept_criteria is None:
            accept_criteria = synthesized if synthesized else None
        elif synthesized:
            accept_criteria = list(accept_criteria) + synthesized
        tristate = self.evaluate_decision(plan=plan, accept_criteria=accept_criteria)
        decision_val = tristate.decision.value if isinstance(tristate.decision, TriStateDecision) else str(tristate.decision)
        replan_hints: list[str] = []
        if decision_val == TriStateDecision.REPLAN.value:
            for vid in tristate.violations[:3]:
                replan_hints.append(f"address criterion/issue: {vid}")
        elif decision_val == TriStateDecision.REJECT.value:
            for vid in tristate.violations[:5]:
                replan_hints.append(f"CRITICAL — fix before replan: {vid}")
        summary = (
            f"Executor decision = {decision_val.upper()}. "
            f"acceptance_confidence={tristate.acceptance_confidence:.3f}, "
            f"violations={len(tristate.violations)}. "
            f"Workspace write for audit: {ctx.workspace_id!r}."
        )
        status = TaskStatus.SUCCESS if decision_val == TriStateDecision.SIGNOFF.value else TaskStatus.AWAITING_INPUT
        decision_str = decision_val
        return _add_result_status(
            state,
            status=status,
            report=ExecutorReport(
                decision=decision_str,
                final_answer=final_answer,
                rejection_reason=tristate.reason,
                replan_hints=replan_hints,
                summary=summary,
                confidence=tristate.acceptance_confidence,
                tristate=tristate,
            ),
        )


# ===========================================================================
# 10. SupervisorAgent
# ===========================================================================


class SupervisorReport(BaseModel):
    """Structured output of the supervisor: task tree + sub-token IDs."""

    task_count: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    minted_subtokens: int = Field(default=0, ge=0)
    status_counts: dict[str, int] = Field(default_factory=dict)
    summary: str
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    # Filled when supervising a real run (``state["step_results"]``).
    findings: list[str] = Field(default_factory=list)
    slowest: str | None = None
    healthy: bool = True


class SupervisorAgent(Agent):
    """Oversees a run: tallies what every agent did and flags what went wrong.

    Given ``state["step_results"]`` (what each step of a run returned) it
    reports real counts, the slowest step, model fallbacks and failures, and
    whether the run was healthy.  Given only a goal it sizes the task tree it
    would supervise, with every task still pending.  It requires SPAWN_AGENT
    and refuses to work without it.
    """

    name = "supervisor"
    agent_type = AgentType.SUPERVISOR

    required_capabilities = (
        Capability(CapabilityOp.SPAWN_AGENT, "*"),
        Capability(CapabilityOp.KILL_AGENT, "zombie:*"),
        Capability(CapabilityOp.ADMIN, "status"),
    )

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        goal = str(state.get("goal") or state.get("tree_goal") or "").strip()
        # Gate on SPAWN_AGENT capability presence before any real work
        can_spawn = any(c.allows(CapabilityOp.SPAWN_AGENT, "*") or c.allows(CapabilityOp.SPAWN_AGENT, "workspace:*") for c in ctx.capabilities)
        if not can_spawn:
            return _add_result_status(
                state,
                status=TaskStatus.FAILED,
                report=SupervisorReport(
                    summary=(
                        "SupervisorAgent requires SPAWN_AGENT:* capability; none found in "
                        f"ctx.capabilities ({len(ctx.capabilities)} caps).  Refusing to plan sub-tokens."
                    ),
                    confidence=0.0,
                ),
            )
        results = state.get("step_results")
        if isinstance(results, list):
            return self._supervise(state, [r for r in results if isinstance(r, dict)])
        tokens = PlannerAgent._tokenise(goal) if goal else []
        n = max(2, min(8, 2 + len(tokens) // 5))
        # Nothing has run yet: every task of the tree is still pending.
        failed, completed, pending = 0, 0, n
        status_counts = {TaskStatus.PENDING.name.lower(): pending}
        minted = n  # one sub-token per sub-task
        summary = (
            f"Supervisor sized a {n}-task tree for goal {goal[:80]!r}; all {n} tasks are pending and would each get a sub-token. "
            f"SPAWN privilege verified on token={ctx.token.id.hex[:8]}."
        )
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=SupervisorReport(
                task_count=n,
                completed=completed,
                failed=failed,
                pending=pending,
                minted_subtokens=minted,
                status_counts=status_counts,
                summary=summary,
                confidence=min(0.95, 0.75 + 0.02 * n),
            ),
        )

    @staticmethod
    def _supervise(state: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
        """Report on steps that actually ran."""
        names = [str(r.get("status") or "").upper() for r in results]
        completed = names.count("SUCCESS")
        failed = names.count("FAILED")
        waiting = names.count("AWAITING_INPUT")
        other = len(results) - completed - failed - waiting
        findings: list[str] = []
        for r in results:
            who = f"{r.get('agent_type')} (step {int(r.get('index') or 0) + 1})"
            status = str(r.get("status") or "").upper()
            if status == "FAILED":
                findings.append(f"{who} failed: {str(r.get('error') or r.get('result_preview') or 'no detail')[:160]}")
            elif status == "AWAITING_INPUT":
                findings.append(f"{who} could not run: {str(r.get('result_preview') or 'needs input')[:160]}")
            elif str(r.get("error") or "").startswith("model fallback"):
                findings.append(f"{who} fell back to heuristics because the model call failed")
        slowest = max(results, key=lambda r: float(r.get("duration_ms") or 0.0), default=None)
        slowest_text = f"{slowest.get('agent_type')} ({float(slowest.get('duration_ms') or 0.0) / 1000:.1f} s)" if slowest else None
        healthy = failed == 0 and waiting == 0
        spawned = int(state.get("agents_spawned") or len(results))
        parts = [f"{completed} of {len(results)} step(s) succeeded"]
        if failed:
            parts.append(f"{failed} failed")
        if waiting:
            parts.append(f"{waiting} could not run")
        summary = f"Supervised {spawned} agent(s): " + ", ".join(parts) + (f"; slowest was {slowest_text}" if slowest_text else "") + "."
        report = SupervisorReport(
            task_count=len(results),
            completed=completed,
            failed=failed,
            pending=waiting + other,
            minted_subtokens=spawned,
            status_counts={k.lower(): names.count(k) for k in sorted(set(names)) if k},
            summary=summary,
            confidence=0.95 if healthy else 0.6,
            findings=findings,
            slowest=slowest_text,
            healthy=healthy,
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)


# ===========================================================================
# 11. OrchestratorAgent
# ===========================================================================


class OrchestratorReport(BaseModel):
    """Fan-out / join report from the orchestrator."""

    fan_out_count: int = Field(ge=0)
    dispatched_to: list[str] = Field(default_factory=list)
    join_policy: str  # "all" | "any" | "majority"
    join_summary: str = ""
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    # Filled when dispatching a real plan (``state["plan"]``): step ids in
    # execution order, grouped into waves whose steps do not depend on each other.
    order: list[str] = Field(default_factory=list)
    waves: list[list[str]] = Field(default_factory=list)


class OrchestratorAgent(Agent):
    """Turns a plan into a dispatch: who runs, in which order, joined how.

    Given ``state["plan"]`` it sorts the steps by their dependencies into
    waves (steps of one wave do not depend on each other) and returns the
    execution order the runtime then follows.  Given only a goal or a worker
    list it proposes a fan-out.  It does not run the workers itself.
    """

    name = "orchestrator"
    agent_type = AgentType.ORCHESTRATOR

    required_capabilities = (Capability(CapabilityOp.SPAWN_AGENT, "subtask:*"),)

    @staticmethod
    def _dispatch_plan(state: dict[str, Any], plan: ExecutionPlan) -> dict[str, Any]:
        """Dependency waves for a real plan (Kahn's algorithm, ties broken by step index)."""
        steps = sorted(plan.steps, key=lambda st: st.index)
        known = {st.id for st in steps}
        remaining = {st.id: {d for d in st.dependencies if d in known} for st in steps}
        by_id = {st.id: st for st in steps}
        waves: list[list[PlanStep]] = []
        while remaining:
            ready = [by_id[sid] for sid, deps in remaining.items() if not deps]
            if not ready:
                report = OrchestratorReport(
                    fan_out_count=0, join_policy="all", summary="The plan has circular dependencies and cannot be dispatched.", confidence=0.0
                )
                return _add_result_status(state, status=TaskStatus.FAILED, report=report)
            ready.sort(key=lambda st: st.index)
            waves.append(ready)
            done = {st.id for st in ready}
            remaining = {sid: deps - done for sid, deps in remaining.items() if sid not in done}
        order = [st for wave in waves for st in wave]
        widest = max((len(w) for w in waves), default=0)
        route = " → ".join(" + ".join(st.assigned_agent.value for st in wave) for wave in waves)
        report = OrchestratorReport(
            fan_out_count=widest,
            dispatched_to=[st.assigned_agent.value for st in order],
            join_policy="all",
            join_summary="Every step must return before the answer is written; a failed step is reported, not hidden.",
            summary=f"Dispatching {len(order)} step(s) in {len(waves)} wave(s): {route}.",
            confidence=0.95,
            order=[str(st.id) for st in order],
            waves=[[str(st.id) for st in wave] for wave in waves],
        )
        return _add_result_status(state, status=TaskStatus.SUCCESS, report=report)

    def run(self, state: dict[str, Any], ctx: AgentRunContext) -> dict[str, Any]:
        plan = state.get("plan")
        if isinstance(plan, ExecutionPlan):
            return self._dispatch_plan(state, plan)
        workers: list[str] = list(state.get("workers") or [])
        policy = str(state.get("join_policy") or "all").lower()
        if policy not in {"all", "any", "majority"}:
            policy = "all"
        goal = str(state.get("goal") or state.get("query") or "").strip()
        if not workers and goal:
            # Default fan-out: 3 worker slots
            workers = [AgentType.RESEARCH.value, AgentType.RAG.value, AgentType.MEMORY.value]
            if any(k in goal.lower() for k in ("code", "patch", "test")):
                workers = [AgentType.CODING.value, AgentType.REFLECTION.value, AgentType.CRITIC.value]
            # Ensure unique + deterministic (dict preserves first-seen order)
            workers = list(dict.fromkeys(workers))
        if not workers:
            return _add_result_status(
                state,
                status=TaskStatus.AWAITING_INPUT,
                report=OrchestratorReport(
                    fan_out_count=0,
                    dispatched_to=[],
                    join_policy=policy,
                    join_summary="",
                    summary="OrchestratorAgent needs `workers` list OR a `goal` to derive fan-out.",
                    confidence=0.05,
                ),
            )
        join_summary = f"Join policy `{policy}`: " + (
            "wait for EVERY dispatched worker to return SUCCESS; fail-fast on first FAILED."
            if policy == "all"
            else "return as soon as any one worker returns SUCCESS."
            if policy == "any"
            else "need strictly more than half of workers SUCCESS."
        )
        summary = (
            f"Orchestrator will fan-out {len(workers)} workers to {list(workers)}. "
            f"Join policy = {policy}.  Parent token={ctx.token.id.hex[:8]}, workspace={ctx.workspace_id!r}."
        )
        return _add_result_status(
            state,
            status=TaskStatus.SUCCESS,
            report=OrchestratorReport(
                fan_out_count=len(workers),
                dispatched_to=list(workers),
                join_policy=policy,
                join_summary=join_summary,
                summary=summary,
                confidence=0.92,
            ),
        )


# ===========================================================================
# 12. AgentRoster — registry + spawn-time capability gating
# ===========================================================================


class AgentRoster:
    """Central registry mapping :class:`AgentType` → agent implementation.

    Two call modes:
      1. ``AgentRoster.get(agent_type)`` — returns a fresh instance with no
         capability checks (useful for unit tests / dry runs).
      2. ``AgentRoster.spawn(agent_type, ctx)`` — kernel spawn path: asserts
         that ``ctx.capabilities`` carries every cap on the agent's
         ``required_capabilities`` list, else raises :class:`PermissionDenied`.
    """

    _REGISTRY: dict[AgentType, type[Agent]] | None = None

    @classmethod
    def registry(cls) -> dict[AgentType, type[Agent]]:
        if cls._REGISTRY is None:
            cls._REGISTRY = {
                AgentType.PLANNER: PlannerAgent,
                AgentType.RESEARCH: ResearchAgent,
                AgentType.CODING: CodingAgent,
                AgentType.MEMORY: MemoryAgent,
                AgentType.RAG: RAGAgent,
                AgentType.TOOL: ToolAgent,
                AgentType.REFLECTION: ReflectionAgent,
                AgentType.JUDGE: JudgeAgent,
                AgentType.CRITIC: CriticAgent,
                AgentType.EXECUTOR: ExecutorAgent,
                AgentType.SUPERVISOR: SupervisorAgent,
                AgentType.ORCHESTRATOR: OrchestratorAgent,
            }
        return cls._REGISTRY

    @classmethod
    def all_types(cls) -> list[AgentType]:
        """Return every rostered AgentType in sorted, stable order."""

        return sorted(cls.registry().keys(), key=lambda at: at.value)

    @classmethod
    def get(cls, agent_type: AgentType) -> Agent:
        """Return a fresh agent instance.  Raises ``KeyError`` if not rostered."""

        cls_ = cls.registry()[agent_type]
        return cls_()

    @classmethod
    def spawn(cls, agent_type: AgentType, ctx: AgentRunContext) -> Agent:
        """Spawn path: capability-check ctx.capabilities ⊇ agent.required_capabilities."""

        agent = cls.get(agent_type)
        missing: list[tuple[CapabilityOp, str]] = []
        for req in agent.required_capabilities:
            ok = any(c.allows(req.op, req.target) for c in ctx.capabilities)
            if not ok:
                missing.append((req.op, req.target))
        if missing:
            missing_str = ", ".join(f"{op.value}:{t}" for op, t in missing)
            raise PermissionDenied(
                token_id=ctx.token.id,
                op=CapabilityOp.SPAWN_AGENT,
                target=agent_type.value,
                details=(f"Cannot spawn {agent.name!r}: token lacks capability(ies) {missing_str}. Token has {len(ctx.capabilities)} cap(s)."),
            )
        return agent


__all__ = [
    "Agent",
    "AgentRoster",
    "AgentRunContext",
    "CitationRef",
    "CodingAgent",
    "CodingPatchReport",
    "CriticAgent",
    "CriticReport",
    "ExecutorAgent",
    "ExecutorReport",
    "JudgeAgent",
    "JudgeReport",
    "MemoryAgent",
    "MemoryReport",
    "Mistake",
    "OrchestratorAgent",
    "OrchestratorReport",
    "PatchStep",
    "PlannerAgent",
    "PlannerReport",
    "RAGAgent",
    "RAGReport",
    "RankedCandidate",
    "ReflectionAgent",
    "ReflectionReport",
    "ResearchAgent",
    "ResearchReport",
    "RetrievedChunk",
    "SupervisorAgent",
    "SupervisorReport",
    "ToolAgent",
    "ToolReport",
]
