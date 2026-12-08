"""Step 3: one review-and-revise call over the whole draft. No repair loop and no second review.

The model gets the draft plus code notes (advisory findings that may be wrong) and returns only the
sections it changed, plus a short change list; code merges them back. If the call fails, the draft is kept
and the run continues with a warning (only a used-up daily quota stops the request).
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from app.agent.drafter import with_content
from app.agent.prompting import (
    brief_json,
    conflicts_block,
    derived_facts_block,
    join_blocks,
    sections_json,
    step_messages,
)
from app.config import Settings
from app.llm import LLMClient, LLMError, Message, RequestBudget, Sampling
from app.schemas import Analysis, Plan, Revision, Section

logger = logging.getLogger(__name__)

REVISE_STEP = """Step 3 of 3: review the draft below against the request and the style guide, and fix it. \
The draft is the whole document as the reader will see it, ending with the Assumptions and Open Questions \
sections code built.
Check:
1. Every item or sentence without a label (decision, action, attendee, owner, date, figure) is stated in \
the request; otherwise label it as a suggestion or remove it.
2. Every fact in the brief's facts appears in the document (people with their roles), nothing is said \
twice across sections, every requested item is fulfilled (requested suggested roles are roles such as \
"Survey lead", not "To be confirmed"), and content sits under the right heading. Never empty or remove a \
requested section; a summary may briefly restate the key decisions.
3. No item repeats the request's instructions as a suggestion; a restated request fact has no label and \
no added claims.
4. Labels: suggestions labelled and worded as suggestions, request facts unlabelled, "Potential" only for \
risks, no label words in the text. A table or list of suggested rows opens with a short line saying they \
are proposed.
5. No sentence about the document or the request. A schedule never puts a step before something it \
depends on has finished, and never claims a conflict is solved when it isn't: say what has to give.
6. Assumptions and Open Questions: each assumption is a planning choice where the request is silent, never \
a date or figure computed from the request, and agrees with the request and the derived dates. Say each \
thing once: remove an open question that another section already lists (a decision management must \
confirm), and an assumption restated in another section (keep it in Assumptions). Return either section \
complete if you change it; return it with an empty items list if every entry was a repeat.
The code notes come from automatic checks: they are hints and may be wrong. A short introductory or linking \
sentence that adds no new facts is fine even if a note says it is mostly not in the request; keep the \
writing natural rather than stiff.
Return only the sections you changed, each complete (all its paragraphs, items and table; write every key, \
using [] or null when empty) with its id, \
and a short list of the changes. If nothing needs changing, return empty lists."""

# Below this many completion tokens a revision of even one section can't fit, so the call is skipped.
MIN_REVISE_COMPLETION = 800


@dataclass
class RevisionOutcome:
    """Sections after the revision, what the model says it changed, and warnings for the user."""

    sections: list[Section]
    ran: bool
    changes: list[str] = field(default_factory=list)
    changed_ids: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def revise(
    sections: Sequence[Section],
    notes: Mapping[str, Sequence[str]],
    plan: Plan,
    analysis: Analysis,
    request_text: str,
    client: LLMClient,
    budget: RequestBudget,
    settings: Settings,
) -> RevisionOutcome:
    """Review and revise the whole draft in one call; never raises LLMError (DailyLimitReached propagates)."""
    messages = revise_messages(sections, notes, plan, analysis, request_text)
    room = settings.per_call_token_cap - client.worst_case_tokens(messages, Revision, 0)
    max_completion = min(settings.completion_tokens_revise, room)
    if max_completion < MIN_REVISE_COMPLETION:
        return RevisionOutcome(
            sections=list(sections),
            ran=False,
            warnings=["The draft was too long to review in one call; it was kept as drafted."],
        )
    try:
        result = client.chat_json(
            messages, Revision, purpose="revise", max_completion_tokens=max_completion, budget=budget,
            sampling=Sampling(reasoning_effort=settings.reasoning_effort_revise),
        )
    except LLMError as exc:
        logger.warning("Revise failed: %s", exc.reason)
        return RevisionOutcome(
            sections=list(sections),
            ran=False,
            warnings=[f"The review step could not run ({exc.reason}); the draft was kept as written."],
        )
    return merge_revision(sections, result)


def merge_revision(sections: Sequence[Section], revision: Revision) -> RevisionOutcome:
    """Replace each changed section's content; ids the draft doesn't have are ignored with a warning.
    A review never empties a drafted or requested section: one returned with no content keeps its draft.
    Only the code-built Assumptions or Open Questions (when not requested) may be emptied, every entry
    having been a repeat; the empty section is then left out."""
    by_id = {section.id: section for section in sections}
    outcome = RevisionOutcome(sections=[], ran=True, changes=list(revision.changes))
    for changed in revision.sections:
        if changed.id not in by_id:
            outcome.warnings.append(f"The review returned an unknown section {changed.id}; it was ignored.")
            continue
        current = by_id[changed.id]
        emptied = not (changed.paragraphs or changed.items or (changed.table is not None and changed.table.rows))
        if emptied and (current.kind == "body" or current.required):
            heading = by_id[changed.id].heading
            logger.warning("Revise returned section %s ('%s') empty; keeping the draft", changed.id, heading)
            outcome.warnings.append(f"The review returned '{heading}' empty; the drafted version was kept.")
            continue
        by_id[changed.id] = with_content(by_id[changed.id], changed)
        outcome.changed_ids.append(changed.id)
    outcome.sections = [by_id[section.id] for section in sections]
    return outcome


def revise_messages(
    sections: Sequence[Section],
    notes: Mapping[str, Sequence[str]],
    plan: Plan,
    analysis: Analysis,
    request_text: str,
) -> list[Message]:
    note_lines = [f"- {section_id}: {note}" for section_id, found in notes.items() for note in found]
    step = join_blocks(
        REVISE_STEP,
        f"Brief: {brief_json(analysis, plan, with_assumptions=False)}",  # they are in the draft
        conflicts_block(analysis, request_text),
        derived_facts_block(request_text),
        f"Draft:\n{sections_json(sections)}",
        "Code notes:\n" + "\n".join(note_lines) if note_lines else "Code notes: none.",
    )
    return step_messages(request_text, step)
