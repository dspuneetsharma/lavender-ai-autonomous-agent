"""Step 1: analyze the request into an Analysis with a section outline, then build the Plan in code."""

import logging
import re

from app.agent.prompting import derived_facts_block, join_blocks, step_messages
from app.config import Settings
from app.guardrails import normalize_text
from app.llm import LLMClient, RequestBudget, Sampling
from app.schemas import Analysis, Plan, PlannedSection

logger = logging.getLogger(__name__)

ANALYZE_STEP = """Step 1 of 3: analyse the request above. Do not write the document yet.
1. is_document_request: false if the request is not asking for a business document; then give \
refusal_reason and leave the rest empty.
2. title, document_type and category. The title names the subject ("Head Office Move Plan"), \
never just the type ("Project Plan"). Category: "record" documents what happened (minutes, an incident report); \
"planning" proposes what should happen (a plan, proposal, SOP, schedule).
3. requested_items (R1, R2, ...): each thing the user explicitly asks the document to contain (an approach, \
an action plan, risks). If the user lists sections, each listed section is one item. "Group the content into \
three sections" is a layout instruction, not three items. When the request's constraints conflict (a \
deadline shorter than a step that can't be skipped), one item is an honest resolution: extend the timeline, \
or name what has to give.
4. facts: the facts the request states, short.
5. missing_info: requested items that need facts only the user can give (named people, dates, amounts) \
when the request gives none; item_id is that item's id exactly (R1); detail is one short question to the \
user ("What is the approved budget?"). Not for content you can reasonably suggest: a suggested role \
("Survey lead") or a risk is a suggestion, not missing info.
6. assumptions (A1, A2, ...): only planning choices that change the content where the request is silent \
(an approach, a working pattern, a tool). Never a date or figure computed from the request: a computed end \
date belongs in the timeline. Never restate a fact or assume away a stated constraint. Empty if none apply.
7. outline: {min_sections}-{max_sections} sections in document order; every requested item is in some \
section's covers, written as its id exactly (R1, R2, ...), never a name; with no requested items, covers \
are empty. If the user names the sections or how many to use, follow that exactly. Otherwise use the \
standard structure for the type, grouping to stay within the limit: minutes: Meeting Details (date, \
attendees), Discussion, Decisions, Action Items; proposal: Summary, Objectives and Scope, Timeline, Budget, \
Risks, Next Steps; plan: Overview, Phases or Timeline, Roles, Risks. Include a standard section only when \
the request gives its content or it can reasonably be suggested; never invent records (minutes record only \
what the request states). Title a section of suggestions as such ("Proposed Timeline"). Set table=true for \
actions, schedules, budgets, roles with owners or dates, and risks. No title section and no Open Questions \
section. Plan a section titled "Assumptions" only if the user asks for assumptions.
8. schedule: phases the request gives dates or dependencies for, dates copied exactly."""

# A heading that is only an assumptions section, e.g. "Assumptions" or "Planning Assumptions".
_ASSUMPTIONS_TITLE = re.compile(r"(?:[a-z]+ )?assumptions?")


def analyze(request_text: str, client: LLMClient, budget: RequestBudget, settings: Settings) -> Analysis:
    """One LLM call (low temperature, fixed seed): classify the request, extract what was asked and known,
    and outline the sections. Outline problems are sent back for a retry instead of a separate re-plan."""
    step = join_blocks(
        ANALYZE_STEP.format(min_sections=settings.min_sections, max_sections=settings.max_sections),
        derived_facts_block(request_text),  # so the model never calculates the end date itself
    )
    return client.chat_json(
        step_messages(request_text, step),
        Analysis,
        purpose="analyze",
        max_completion_tokens=settings.completion_tokens_analyze,
        budget=budget,
        check=lambda analysis: outline_problems(analysis, settings),
        sampling=Sampling(
            temperature=settings.analyze_temperature, seed=settings.analyze_seed,
            reasoning_effort=settings.groq_reasoning_effort,
        ),
    )


def outline_problems(analysis: Analysis, settings: Settings) -> list[str]:
    """What is wrong with the outline, phrased as feedback for the model. Empty for a non-document."""
    if not analysis.is_document_request:
        return []
    plan = build_plan(analysis, cover_leftovers=False)
    problems: list[str] = []
    count = len(plan.sections)
    if not settings.min_sections <= count <= settings.max_sections:
        problems.append(
            f"the outline must have {settings.min_sections}-{settings.max_sections} sections besides an "
            f"Assumptions section; it has {count}"
        )
    valid = [item.id for item in analysis.requested_items]
    wrong = list(dict.fromkeys(
        [i for s in analysis.outline for i in s.covers if i not in valid]
        + [m.item_id for m in analysis.missing_info if m.item_id not in valid]
    ))
    if wrong:
        allowed = f"the only valid ids are {', '.join(valid)}" if valid else "there are no requested items, so leave them empty"
        problems.append(f"covers and missing_info item_id must be requested_items ids; {', '.join(wrong)} "
                        f"{'is' if len(wrong) == 1 else 'are'} not ({allowed})")
    covered = {item_id for section in plan.sections for item_id in section.covers} | set(plan.assumptions_cover)
    uncovered = [item.id for item in analysis.requested_items if item.id not in covered]
    if uncovered:
        problems.append(f"requested items in no section's covers: {', '.join(uncovered)}")
    if any(_is_assumptions_title(s.title) for s in analysis.outline) and not analysis.assumptions:
        problems.append("an Assumptions section needs at least one entry in assumptions")
    return problems


def build_plan(analysis: Analysis, cover_leftovers: bool = True) -> Plan:
    """Give each outline section an id (S1, S2, ...) and its required flag, set by code.

    A section is required if and only if it covers a requested item. An outline section that is only
    "Assumptions" is folded into the automatic Assumptions section (when assumptions exist), which then
    fulfils the items it covered. With `cover_leftovers`, a requested item that no section covers even
    after the retry gets its own section, so nothing the user asked for is silently dropped.
    """
    sections: list[PlannedSection] = []
    assumptions_cover: list[str] = []
    requested = {item.id for item in analysis.requested_items}
    for outline in analysis.outline:
        covers = [i for i in dict.fromkeys(outline.covers) if i in requested]  # a wrong id left after the retry
        if analysis.assumptions and _is_assumptions_title(outline.title):
            assumptions_cover.extend(covers)
            continue
        sections.append(
            PlannedSection(
                id=f"S{len(sections) + 1}",
                title=outline.title,
                covers=covers,
                table=outline.table,
                required=bool(covers),
            )
        )
    if cover_leftovers:
        covered = {i for section in sections for i in section.covers} | set(assumptions_cover)
        for item in analysis.requested_items:
            if item.id not in covered:
                logger.warning("Requested item %s is in no section; adding one for it", item.id)
                title = item.description[:1].upper() + item.description[1:]
                sections.append(PlannedSection(id=f"S{len(sections) + 1}", title=title, covers=[item.id]))
    return Plan(sections=sections, assumptions_cover=list(dict.fromkeys(assumptions_cover)))


def _is_assumptions_title(title: str) -> bool:
    return _ASSUMPTIONS_TITLE.fullmatch(normalize_text(title)) is not None
