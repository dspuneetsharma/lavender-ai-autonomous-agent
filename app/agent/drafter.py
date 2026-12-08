"""Step 2: write every section in one call, so the model sees the whole document.

If the prompt leaves less than the full draft completion cap under the per-call cap, the outline is written
in two calls: the first half, then the second half with the first half as context. Each half writes about
half the output, so it uses whatever room its prompt leaves (at least MIN_DRAFT_COMPLETION). Never one call
per section.
"""

import logging
import math
from collections.abc import Sequence

from app.agent.prompting import (
    brief_json,
    conflicts_block,
    derived_facts_block,
    join_blocks,
    sections_json,
    step_messages,
)
from app.config import Settings
from app.llm import ContextTooLarge, LLMClient, Message, RequestBudget, Sampling
from app.schemas import Analysis, Draft, DraftSection, Item, Plan, PlannedSection, Section, Table

logger = logging.getLogger(__name__)

# A draft call with less completion room than this would truncate; the run fails instead of sending it.
MIN_DRAFT_COMPLETION = 1_500

DRAFT_STEP = """Step 2 of 3: write the document. The brief has the requested items, the facts the request \
states, missing_info, assumptions and the outline.
Write {which} in one JSON reply, in outline order, each with its outline id. A section with table=true \
puts its rows in "table" (one short paragraph may introduce it); other sections use paragraphs and items. \
Fulfil every requested item a section covers. Every fact in the brief's facts must appear in the document; \
name people with their roles ("Dana Lee, the Facilities lead"), usually in the background or overview. For \
a requested item in missing_info, write "To be confirmed" instead of inventing details. You see the whole \
document: say each thing once and keep it consistent."""

ALL_SECTIONS = "every section of the outline"


def draft(
    plan: Plan,
    analysis: Analysis,
    request_text: str,
    client: LLMClient,
    budget: RequestBudget,
    settings: Settings,
) -> list[Section]:
    """Draft all sections (one call, or two halves if one call would exceed the per-call cap).

    Raises LLMError (or DailyLimitReached) if no draft can be produced: without a draft there is no document.
    """
    planned = plan.sections
    whole = draft_messages(planned, [], plan, analysis, request_text)
    if completion_room(whole, client, settings) >= settings.completion_tokens_draft or len(planned) < 2:
        return _draft_part(planned, [], plan, analysis, request_text, client, budget, settings, "draft")

    half = math.ceil(len(planned) / 2)
    logger.info("Draft too large for one call; writing %d + %d sections", half, len(planned) - half)
    first = _draft_part(planned[:half], [], plan, analysis, request_text, client, budget, settings, "draft 1/2")
    second = _draft_part(
        planned[half:], first, plan, analysis, request_text, client, budget, settings, "draft 2/2"
    )
    return [*first, *second]


def completion_room(messages: Sequence[Message], client: LLMClient, settings: Settings) -> int:
    """Completion tokens a draft call may use: the draft cap, or less if the prompt leaves less room."""
    room = settings.per_call_token_cap - client.worst_case_tokens(messages, Draft, 0)
    return min(settings.completion_tokens_draft, room)


def draft_messages(
    part: Sequence[PlannedSection],
    written: Sequence[Section],
    plan: Plan,
    analysis: Analysis,
    request_text: str,
) -> list[Message]:
    which = ALL_SECTIONS if len(part) == len(plan.sections) else (
        "only sections " + ", ".join(section.id for section in part)
    )
    step = join_blocks(
        DRAFT_STEP.format(which=which),
        f"Brief: {brief_json(analysis, plan)}",
        conflicts_block(analysis, request_text),
        derived_facts_block(request_text),
        f"Sections already written (for consistency; do not repeat them):\n{sections_json(written)}"
        if written else None,
    )
    return step_messages(request_text, step)


def _draft_part(
    part: Sequence[PlannedSection],
    written: Sequence[Section],
    plan: Plan,
    analysis: Analysis,
    request_text: str,
    client: LLMClient,
    budget: RequestBudget,
    settings: Settings,
    purpose: str,
) -> list[Section]:
    wanted = [section.id for section in part]

    def missing_sections(result: Draft) -> list[str]:
        returned = {section.id for section in result.sections}
        missing = [section_id for section_id in wanted if section_id not in returned]
        return [f"sections missing from the reply: {', '.join(missing)}"] if missing else []

    messages = draft_messages(part, written, plan, analysis, request_text)
    room = completion_room(messages, client, settings)
    if room < MIN_DRAFT_COMPLETION:
        raise ContextTooLarge(f"{purpose}: the request leaves too little room to write these sections")
    result = client.chat_json(
        messages, Draft, purpose=purpose, max_completion_tokens=room, budget=budget, check=missing_sections,
        sampling=Sampling(reasoning_effort=settings.reasoning_effort_draft),
    )
    by_id = {section.id: section for section in result.sections}
    return [to_section(planned, by_id.get(planned.id)) for planned in part]


def to_section(planned: PlannedSection, content: DraftSection | None) -> Section:
    """Combine the planned heading, covers and required flag with the drafted content (empty if absent)."""
    section = Section(id=planned.id, heading=planned.title, required=planned.required, covers=planned.covers)
    return with_content(section, content) if content is not None else section


def with_content(section: Section, content: DraftSection) -> Section:
    """The section with its paragraphs, bullets and table replaced by `content`."""
    table = Table(columns=content.table.columns, rows=content.table.rows) if content.table else None
    items = [Item(text=bullet.text, label=bullet.label) for bullet in content.items]
    return section.model_copy(
        update={"paragraphs": list(content.paragraphs), "items": items, "table": table, "missing_source_note": None}
    )
