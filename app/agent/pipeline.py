"""Orchestrates one request end to end and is the only place that decides success / partial / failed.

screen → analyze (1 call) → draft (1 call, 2 if large) → tidy + Assumptions and Open Questions sections
+ code notes → review and revise the whole document (1 call) → tidy + intro line for unintroduced
suggestions + hard fact rule → questions for fields left To be confirmed → completeness → request facts
still missing (warnings) → render.

The run fails only when: the input is rejected, it is not a document request, the provider fails or the
daily quota is used up, or a requested item is still missing after revision. Everything else is success,
or partial with warnings.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from app.agent.closing import complete_open_questions, with_closing_sections
from app.agent.drafter import draft
from app.agent.planner import analyze, build_plan
from app.agent.review import RevisionOutcome, revise
from app.config import Settings
from app.docx_builder import DocumentNotes, RenderError
from app.grounding import (
    advisory_notes,
    check_completeness,
    enforce_stated_facts,
    introduce_suggestions,
    missing_request_facts,
    schedule_conflicts,
    tidy_sections,
)
from app.guardrails import InputRejected, screen_request
from app.llm import RECOVERED, DailyLimitReached, LLMClient, LLMError, RequestBudget
from app.schemas import (
    AgentResponse,
    Analysis,
    Plan,
    RunStatus,
    Section,
    TaskReport,
    TaskStatus,
    UsageReport,
)

logger = logging.getLogger(__name__)

HTTP_OK = 200
HTTP_REJECTED = 400
HTTP_NOT_A_DOCUMENT = 422
HTTP_DAILY_LIMIT = 429
HTTP_FAILED = 502

STEPS = (
    ("draft", "Draft every section", "llm"),
    ("revise", "Review and revise", "llm"),
    ("check", "Check facts and coverage", "code"),
    ("render", "Render the Word document", "code"),
)


class Renderer(Protocol):
    """Builds the document and returns its file name; raises RenderError if it cannot."""

    def __call__(self, analysis: Analysis, sections: Sequence[Section], notes: DocumentNotes) -> str: ...


@dataclass
class PipelineResult:
    """The API response body, its HTTP status, and the rendered file name (success/partial only)."""

    response: AgentResponse
    http_status: int
    document_name: str | None = None


class _StepFailed(Exception):
    """Internal: stop the run with a failed status."""

    def __init__(self, reason: str, http_status: int = HTTP_FAILED) -> None:
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status


@dataclass
class _Run:
    """Mutable state of one request."""

    budget: RequestBudget
    analysis: Analysis | None = None
    plan: Plan | None = None
    delivered_ids: set[str] = field(default_factory=set)
    step_status: dict[str, TaskStatus] = field(default_factory=dict)
    step_detail: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    partial_reasons: list[str] = field(default_factory=list)

    def step(self, step_id: str, status: TaskStatus, detail: str | None = None) -> None:
        self.step_status[step_id] = status
        if detail:
            self.step_detail[step_id] = detail


class AgentPipeline:
    """analyze → draft → review and revise → code checks → render."""

    def __init__(self, client: LLMClient, renderer: Renderer, settings: Settings) -> None:
        self._client = client
        self._renderer = renderer
        self._settings = settings

    def run(self, request_text: str) -> PipelineResult:
        """Process one request. Never raises for expected failures; they become a failed result."""
        run = _Run(budget=RequestBudget.from_settings(self._settings))
        try:
            screen_request(request_text)
        except InputRejected as exc:
            return self._result(run, "failed", exc.reason, HTTP_REJECTED)

        try:
            document_name, sections = self._execute(run, request_text)
        except _StepFailed as exc:
            logger.warning("Request failed: %s", exc.reason)
            return self._result(run, "failed", exc.reason, exc.http_status)
        except DailyLimitReached as exc:
            logger.warning("Request stopped: %s", exc.reason)
            return self._result(run, "failed", exc.reason, HTTP_DAILY_LIMIT)

        status: RunStatus = "partial" if run.partial_reasons else "success"
        return self._result(run, status, self._summary(run, sections, status), HTTP_OK, document_name)

    def _execute(self, run: _Run, request_text: str) -> tuple[str, list[Section]]:
        client, budget, settings = self._client, run.budget, self._settings
        try:
            analysis = analyze(request_text, client, budget, settings)
        except LLMError as exc:
            raise _StepFailed(f"Could not analyze the request: {exc.reason}") from exc
        run.analysis = analysis
        if not analysis.is_document_request:
            reason = analysis.refusal_reason or "The request is not asking for a document."
            raise _StepFailed(f"Not a document request: {reason}", HTTP_NOT_A_DOCUMENT)
        plan = build_plan(analysis)
        run.plan = plan
        logger.info(
            "Analysis: requested %s; missing_info %s; %d assumption(s)",
            [f"{i.id} {i.description}" for i in analysis.requested_items],
            [f"{m.item_id}: {m.detail}" for m in analysis.missing_info], len(analysis.assumptions),
        )

        conflicts = schedule_conflicts(analysis, request_text)
        for conflict in conflicts:
            run.warnings.append(f"Conflict in the request: {conflict}")
            run.partial_reasons.append(f"The request contradicts itself: {conflict}")

        try:
            sections = draft(plan, analysis, request_text, client, budget, settings)
        except LLMError as exc:
            run.step("draft", "failed", exc.reason)
            raise _StepFailed(f"Could not draft the document: {exc.reason}") from exc
        run.step("draft", "done")

        # The review sees the document as the reader will, closing sections included, and removes repeats.
        sections = with_closing_sections(analysis, plan, tidy_sections(sections), conflicts)
        notes = advisory_notes(sections, analysis, request_text, settings.paragraph_support_threshold)
        for section_id, found in notes.items():
            for note in found:
                logger.info("Code note for %s: %s", section_id, note)
        revision = revise(sections, notes, plan, analysis, request_text, client, budget, settings)
        self._record_revision(run, revision, notes)

        sections, intro_warnings = introduce_suggestions(tidy_sections(revision.sections), request_text, analysis.title)
        run.warnings.extend(intro_warnings)
        sections, fact_warnings = enforce_stated_facts(sections, request_text, analysis.title)
        run.warnings.extend(fact_warnings)
        sections = complete_open_questions(sections)
        completeness = check_completeness(sections, analysis)
        run.warnings.extend(completeness.warnings)
        run.partial_reasons.extend(completeness.partial_reasons)
        sections = completeness.sections
        run.delivered_ids = {section.id for section in sections if section.missing_source_note is None}
        if completeness.failures:
            run.step("check", "failed", completeness.failures[0])
            raise _StepFailed(" ".join(completeness.failures))
        run.step("check", "done", f"{len(fact_warnings)} fact(s) marked to be confirmed")

        # The document reads as the user's own, so code findings stay in the warnings, not in the text.
        for fact in missing_request_facts(request_text, analysis.title, sections):
            run.warnings.append(f"'{fact.text}' from the request is not in the document.")
        notes_for_reader = DocumentNotes(conflicts=tuple(conflicts), closing_built=True)

        try:
            document_name = self._renderer(analysis, sections, notes_for_reader)
        except RenderError as exc:
            logger.warning("Rendering failed: %s", exc)
            run.step("render", "failed", str(exc))
            raise _StepFailed(f"Rendering the document failed: {exc}") from exc
        run.step("render", "done")
        return document_name, sections

    def _record_revision(self, run: _Run, revision: RevisionOutcome, notes: dict[str, list[str]]) -> None:
        run.warnings.extend(revision.warnings)
        noted = sum(len(found) for found in notes.values())
        if not revision.ran:
            run.step("revise", "failed", revision.warnings[0] if revision.warnings else None)
            run.partial_reasons.append("The review step did not run, so the draft was not self-checked.")
            return
        changed = ", ".join(revision.changed_ids) or "none"
        run.step("revise", "done", f"{noted} code note(s); sections changed: {changed}")
        for change in revision.changes:
            logger.info("Revise: %s", change)

    def _summary(self, run: _Run, sections: Sequence[Section], status: RunStatus) -> str:
        title = run.analysis.title if run.analysis and run.analysis.title else "document"
        text = f"Created '{title}' with {len(sections)} sections."
        if status == "partial":
            text += " Some content is incomplete: " + " ".join(run.partial_reasons)
        return text

    def _result(
        self,
        run: _Run,
        status: RunStatus,
        message: str,
        http_status: int,
        document_name: str | None = None,
    ) -> PipelineResult:
        calls = run.budget.calls
        usage = UsageReport(
            llm_calls=len(calls),
            failed_attempts=sum(1 for call in calls if call.outcome not in ("ok", RECOVERED)),
            tokens_used=run.budget.tokens_used,
            duration_s=round(run.budget.elapsed_s, 2),
            wait_s=round(run.budget.waited_s, 2),
            cached_tokens=run.budget.cached_tokens,
        )
        response = AgentResponse(
            status=status,
            message=message,
            title=(run.analysis.title or None) if run.analysis else None,
            plan=self._plan_report(run),
            warnings=list(dict.fromkeys(run.warnings)),
            usage=usage,
        )
        return PipelineResult(response=response, http_status=http_status, document_name=document_name)

    def _plan_report(self, run: _Run) -> list[TaskReport]:
        """The planned sections, then the pipeline steps; steps never reached show as skipped."""
        if run.plan is None:
            return []
        rendered = run.step_status.get("render") == "done"
        sections = [
            TaskReport(
                id=planned.id,
                title=planned.title,
                tool="table" if planned.table else "section",
                required=planned.required,
                status="done" if rendered and planned.id in run.delivered_ids else "skipped",
            )
            for planned in run.plan.sections
        ]
        steps = [
            TaskReport(
                id=step_id,
                title=title,
                tool=tool,
                required=True,
                status=run.step_status.get(step_id, "skipped"),
                detail=run.step_detail.get(step_id),
            )
            for step_id, title, tool in STEPS
        ]
        return [*sections, *steps]
