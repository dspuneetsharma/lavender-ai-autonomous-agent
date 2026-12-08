"""The Assumptions and Open Questions sections, built by code before the review.

The review then sees the whole document as the reader will, so it can remove a repeat (an open question
that a requested decisions section already lists, an assumption restated in the approach). After the review
only questions that did not exist before it are added (fields the hard rule or the review left "To be
confirmed"), so code never re-adds an item the review removed.
"""

from collections.abc import Sequence

from app.docx_builder import (
    ASSUMPTIONS_HEADING,
    OPEN_QUESTIONS_HEADING,
    as_sentence,
    field_questions,
    request_questions,
)
from app.guardrails import normalize_text
from app.schemas import Analysis, Item, Plan, Section

_OPEN_QUESTIONS_TITLES = frozenset({"open questions", "open issues", "open items", "questions"})


def with_closing_sections(
    analysis: Analysis, plan: Plan, sections: Sequence[Section], conflicts: Sequence[str]
) -> list[Section]:
    """The drafted sections plus Assumptions (if any) and Open Questions (if any), with the next ids.

    Assumptions are required when the user asked for them (the plan folds that request into them).
    Open Questions hold the request's conflicts and the facts only the user can give; a drafted section
    titled Open Questions is reused instead of adding a second one.
    """
    result = list(sections)
    if analysis.assumptions:
        result.append(Section(
            id=_next_id(result),
            heading=ASSUMPTIONS_HEADING,
            items=[Item(text=as_sentence(a.statement)) for a in analysis.assumptions],
            covers=plan.assumptions_cover,
            required=bool(plan.assumptions_cover),
            kind="assumptions",
        ))
    questions = request_questions(analysis, conflicts)
    if questions:
        drafted = _drafted_questions_index(result)
        if drafted is None:
            result.append(_questions_section(_next_id(result), questions))
        else:
            section = result[drafted]
            result[drafted] = section.model_copy(
                update={"items": _merge(section.items, questions), "kind": "questions", "required": False}
            )
    return result


def complete_open_questions(sections: Sequence[Section]) -> list[Section]:
    """After the review and the hard rule: add a question for each table field left "To be confirmed".
    These questions are new (the review never saw them), so nothing the review removed comes back."""
    questions = field_questions(sections)
    if not questions:
        return list(sections)
    result = list(sections)
    index = next((i for i, s in enumerate(result) if s.kind == "questions"), None)
    if index is None:
        return [*result, _questions_section(_next_id(result), questions)]
    result[index] = result[index].model_copy(update={"items": _merge(result[index].items, questions)})
    return result


def _questions_section(section_id: str, questions: Sequence[str]) -> Section:
    return Section(
        id=section_id, heading=OPEN_QUESTIONS_HEADING, items=[Item(text=q) for q in questions],
        required=False, kind="questions",
    )


def _merge(items: Sequence[Item], questions: Sequence[str]) -> list[Item]:
    shown = {normalize_text(item.text) for item in items}
    return [*items, *(Item(text=q) for q in questions if normalize_text(q) not in shown)]


def _drafted_questions_index(sections: Sequence[Section]) -> int | None:
    for index, section in enumerate(sections):
        if section.kind == "questions" or normalize_text(section.heading) in _OPEN_QUESTIONS_TITLES:
            return index
    return None


def _next_id(sections: Sequence[Section]) -> str:
    return f"S{max((int(s.id[1:]) for s in sections), default=0) + 1}"
