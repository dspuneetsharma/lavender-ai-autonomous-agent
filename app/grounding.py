"""Post-generation guardrails: record-vs-proposal grounding, completeness re-check and the final gate.

Grounding checks facts against the user's request by meaning, not spelling (see `app/facts.py`):
"8am-12pm" matches "8am to 12 pm", while a time, date, figure or name not in the request becomes
"To be confirmed".
"""

import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date

from app.facts import (
    DerivedEnd,
    FactSource,
    RequestFact,
    content_tokens,
    derived_end_date,
    format_date,
    full_dates,
    missing_facts,
    parse_date,
    readings_of,
    request_facts,
    split_sentences,
    unsupported_words,
)
from app.guardrails import normalize_text
from app.schemas import Analysis, DocumentCategory, Item, ItemKind, Plan, Section

TO_BE_CONFIRMED = "To be confirmed"

_FORCED_RECORD_TYPES = frozenset({"decision", "action", "attendee", "figure", "point", "risk"})
_SUGGESTION_WORDS = ("recommend", "suggest", "propos", "idea", "next step", "improve")
_RISK_LABEL = "Potential"
_MIN_UNSUPPORTED_WORDS = 3  # a short framing sentence ("The phases below are proposed.") is never flagged
_DEFAULT_LABEL = "Proposed"
# A suggestion that restates a request sentence: shares >= 3 of its words. With at most 1 new word it
# becomes a record; covering half the sentence but adding 2+ new words, it is flagged for repair.
_RESTATE_MIN_SHARED = 3
_RESTATE_MAX_NEW_WORDS = 1
_RESTATE_MIN_COVERAGE = 0.5
# Sentences that describe the document, the request or the task instead of the subject.
_META_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(?:this|the) (?:document|proposal|section|report|minutes|request|task)\s+(?:outlines?|describes?|"
        r"captures?|covers?|presents?|lists?|summari[sz]es?|sets? out|provides?|details?|defines?|records?|"
        r"includes?|contains?)\b",
        r"^(?:define|describe|list|outline|identify|provide|summari[sz]e|explain|capture)\b",
        r"\b(?:the|this|your) request\b",
        r"\bas requested\b",
    )
)
_PURPOSE_MATCH = 0.7  # share of a sentence's own (not-in-request) words copied from the task purpose
_MIN_PURPOSE_WORDS = 3
_FACT_FIELDS = ("owner", "due", "value")
_EDGE_PUNCTUATION = " .,;:!?\"'()[]"
_MIN_ORDERED_WORDS = 2
_NEGATION_WORDS = frozenset({"not", "no", "never", "without", "cannot", "nor", "none"})
_CLAUSE_BREAK = re.compile(r"[,;:]|\bbut\b", re.IGNORECASE)
# Fields that don't apply to an item type: an unstated value there is left empty, not "To be confirmed".
_NOT_APPLICABLE = {
    "figure": ("owner", "due"),
    "risk": ("owner", "due"),
    "decision": ("owner", "value"),
    "attendee": ("owner", "due", "value"),
}
_ROLE_PREFIX = re.compile(r"^[^:]{1,40}:\s*(?=\S)")  # "Project lead: Anita Rao" -> "Anita Rao"
_PROPOSED_OWNER = " (Proposed)"
_FILLER_MARKERS = ("lorem ipsum", "[insert", "[placeholder", "placeholder text", "<to be written>")
_SNIPPET_CHARS = 60


@dataclass
class GroundingResult:
    """Grounded sections plus what changed. `emptied_section_ids` lost all their structured items."""

    sections: list[Section]
    warnings: list[str] = field(default_factory=list)
    emptied_section_ids: set[str] = field(default_factory=set)


@dataclass
class CompletenessResult:
    """Sections kept after the completeness re-check, and the facts the pipeline turns into a status."""

    sections: list[Section]
    warnings: list[str] = field(default_factory=list)
    partial_reasons: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _GroundingContext:
    category: DocumentCategory | None
    source: str
    facts: FactSource
    known_assumptions: frozenset[str]
    suggestion_items: frozenset[str]
    readings: frozenset[str]
    sentences: tuple[tuple[str, frozenset[str], int], ...]  # (sentence, its readings, content words)


# --------------------------------------------------------------------------- grounding


def ground_sections(sections: Sequence[Section], analysis: Analysis, request_text: str) -> GroundingResult:
    """Enforce item kinds, then check every record fact against the request."""
    context = _GroundingContext(
        category=analysis.category,
        source=normalize_text(request_text),
        facts=FactSource.from_text(request_text),
        known_assumptions=frozenset(assumption.id for assumption in analysis.assumptions),
        suggestion_items=frozenset(
            item.id for item in analysis.requested_items if _asks_for_suggestions(item.description, item.quote)
        ),
        readings=readings_of(request_text),
        sentences=_request_sentences(request_text),
    )
    result = GroundingResult(sections=[])

    for section in map(_without_heading_echoes, sections):
        items = _ground_items(section.items, section, context, result.warnings)
        table = section.table
        if table is not None:
            table = table.model_copy(
                update={"rows": _ground_items(table.rows, section, context, result.warnings)}
            )

        had_structured = bool(section.items or (section.table and section.table.rows))
        has_structured = bool(items or (table and table.rows))
        if had_structured and not has_structured:
            result.emptied_section_ids.add(section.task_id)

        result.sections.append(section.model_copy(update={"items": items, "table": table}))
    return result


def _without_heading_echoes(section: Section) -> Section:
    """Drop bullets or rows whose whole text only repeats the section heading (e.g. "Background").

    Runs before grounding, so a section is not treated as having lost real content.
    """
    heading = _match_key(section.heading)
    items = [item for item in section.items if _match_key(item.text) != heading]
    table = section.table
    if table is not None:
        table = table.model_copy(update={"rows": [r for r in table.rows if _match_key(r.text) != heading]})
    return section.model_copy(update={"items": items, "table": table})


def _asks_for_suggestions(*texts: str) -> bool:
    return any(word in normalize_text(text) for text in texts for word in _SUGGESTION_WORDS)


def _ground_items(
    items: Sequence[Item], section: Section, context: _GroundingContext, warnings: list[str]
) -> list[Item]:
    """Ground each item, dropping removed ones; warnings are appended to `warnings`."""
    grounded = (_ground_item(item, section, context, warnings) for item in items)
    return [item for item in grounded if item is not None]


def _ground_item(
    item: Item, section: Section, context: _GroundingContext, warnings: list[str]
) -> Item | None:
    """Return the grounded item, or None if it is an unsupported record."""
    heading = section.heading
    asked_for_suggestions = bool(context.suggestion_items & set(section.covers))
    item = item.model_copy(update={"kind": _enforced_kind(item, context.category, asked_for_suggestions)})
    if _is_risk(item, heading):
        if item.label != _RISK_LABEL:
            item = item.model_copy(update={"label": _RISK_LABEL})
    elif item.kind == "proposal" and item.type != "risk":
        match = _restatement(item.text, context.readings, context.sentences)
        if match and match.shared >= _RESTATE_MIN_SHARED and match.new_words <= _RESTATE_MAX_NEW_WORDS:
            warnings.append(f"'{heading}': '{_snippet(item.text)}' restates the request; shown as a record.")
            item = item.model_copy(
                update={"kind": "record", "label": None, "assumption_id": None, "source_quote": match.sentence}
            )

    item = _tidy_fields(item, "risk" if _is_risk(item, heading) else item.type, context)

    if item.assumption_id is not None and item.assumption_id not in context.known_assumptions:
        warnings.append(f"'{heading}': cites unknown assumption {item.assumption_id}; citation removed.")
        item = item.model_copy(update={"assumption_id": None})

    if item.kind == "record" and not (
        _quote_supported(item.source_quote, context) or _quote_supported(item.text, context)
    ):
        warnings.append(f"'{heading}': removed {item.type} not in the request: '{_snippet(item.text)}'.")
        return None

    if item.kind == "record" or context.category == "record":
        updates: dict[str, str] = {}
        for name in _FACT_FIELDS:
            value = getattr(item, name)
            if value and not _is_to_be_confirmed(value) and not _value_supported(value, context):
                updates[name] = TO_BE_CONFIRMED
                warnings.append(f"'{heading}': {name} '{_snippet(value)}' not in the request; marked TBC.")
        owner = item.owner
        if (
            item.kind == "record" and owner and "owner" not in updates
            and not _is_to_be_confirmed(owner) and not _owner_assigned(item, owner, context)
        ):
            updates["owner"] = owner + _PROPOSED_OWNER
            warnings.append(
                f"'{heading}': owner '{_snippet(owner)}' is not assigned to '{_snippet(item.text)}' in the "
                "request; shown as Proposed."
            )
        item = item.model_copy(update=updates)
    return item


def _tidy_fields(item: Item, item_type: str, context: _GroundingContext) -> Item:
    """Owner is the name only ("Project lead: Anita Rao" -> "Anita Rao"); a field that doesn't apply to
    the item's type (owner or due on a budget figure or a risk) is left empty unless the request states it."""
    updates: dict[str, str | None] = {}
    if item.owner and (name := _ROLE_PREFIX.sub("", item.owner)) != item.owner:
        updates["owner"] = name
    for name in _NOT_APPLICABLE.get(item_type, ()):
        value = updates.get(name, getattr(item, name))
        if value and (_is_to_be_confirmed(value) or not _value_supported(value, context)):
            updates[name] = None
    return item.model_copy(update=updates) if updates else item


def _owner_assigned(item: Item, owner: str, context: _GroundingContext) -> bool:
    """The owner is named in the request sentence the record comes from ("Rahul to fix the login bug")."""
    name = re.sub(r"\s*\([^)]*\)", "", owner).strip() or owner  # "Nikita (Engineering Lead)" -> "Nikita"
    for sentence in _source_sentences(item, context):
        if _in_source(name, normalize_text(sentence)) or FactSource.from_text(sentence).supports_value(name):
            return True
    return False


def _source_sentences(item: Item, context: _GroundingContext) -> list[str]:
    """Request sentences holding the record's quote or text; else the sentence it repeats most."""
    texts = [text for text in (item.source_quote, item.text) if text]
    found = [
        sentence
        for sentence, _, _ in context.sentences
        if any(
            _in_source(text, normalize_text(sentence))
            or _in_order_in_one_clause(text, [(sentence, frozenset(), 0)])
            for text in texts
        )
    ]
    if found:
        return found
    match = _restatement(texts[0], context.readings, context.sentences) if texts else None
    return [match.sentence] if match else []


def _enforced_kind(item: Item, category: DocumentCategory | None, asked_for_suggestions: bool) -> ItemKind:
    """In record documents, fact-bearing types are always records, whatever the LLM said.

    That includes discussion points and risks, so minutes never gain invented points; the exception is
    a point or risk in a section covering a requested item that asks for suggestions or recommendations.
    In planning documents the claimed kind is kept: a claimed record (e.g. a user-assigned task)
    must pass grounding and is never downgraded to a proposal; generated content must be a
    labelled proposal, which the gate checks.
    """
    if category != "record" or item.type not in _FORCED_RECORD_TYPES:
        return item.kind
    if item.type in {"point", "risk"} and asked_for_suggestions:
        return item.kind
    return "record"


def _is_risk(item: Item, heading: str) -> bool:
    """A suggested risk: typed "risk", or an untyped point ("point") in a section about risks.

    Its label is always "Potential", never "Proposed": a risk is a possibility, not a plan.
    Mitigations are typed "action" and keep their own label.
    """
    if item.kind != "proposal":
        return False
    return item.type == "risk" or (
        item.type == "point" and "risk" in normalize_text(heading) and item.label in {None, "Proposed"}
    )


def _quote_supported(quote: str | None, context: _GroundingContext) -> bool:
    """A record's quote or text must appear in the request as one run, in any time/date/number format,
    or have all its content words in the same order within one clause of a request sentence."""
    return bool(quote) and (
        _in_source(quote, context.source)
        or context.facts.supports_quote(quote)
        or _in_order_in_one_clause(quote, context.sentences)
    )


def _in_order_in_one_clause(quote: str, sentences: Sequence[tuple[str, frozenset[str], int]]) -> bool:
    """E.g. "Phase 2 depends on Phase 1 being finished" in "Phase 2 starts on 1 March 2027 and depends
    on Phase 1 being finished." The clause must have the same negations ("not", "no", ...), so leaving
    out a "not" never flips the meaning; clauses end at , ; : and "but"."""
    tokens = content_tokens(quote)
    if len(tokens) < _MIN_ORDERED_WORDS:
        return False
    negations = _negations(quote)
    for sentence, _, _ in sentences:
        for clause in _CLAUSE_BREAK.split(sentence):
            if _negations(clause) != negations:
                continue
            matched = 0
            for token in content_tokens(clause):
                if matched < len(tokens) and tokens[matched] & token:
                    matched += 1
            if matched == len(tokens):
                return True
    return False


def _negations(text: str) -> frozenset[str]:
    words = re.findall(r"[a-z]+", normalize_text(text).replace("n't", " not"))
    return frozenset(word for word in words if word in _NEGATION_WORDS)


def _value_supported(value: str, context: _GroundingContext) -> bool:
    """An owner/due/value field must only contain facts and words that are in the request."""
    return _in_source(value, context.source) or context.facts.supports_value(value)


def _in_source(value: str, source: str) -> bool:
    needle = normalize_text(value).strip(_EDGE_PUNCTUATION)
    return bool(needle) and needle in source


def _is_to_be_confirmed(value: str) -> bool:
    return normalize_text(value).strip(_EDGE_PUNCTUATION) in {TO_BE_CONFIRMED.casefold(), "tbc"}


def _snippet(text: str) -> str:
    return text if len(text) <= _SNIPPET_CHARS else f"{text[:_SNIPPET_CHARS]}..."


# --------------------------------------------------------------------------- completeness


def check_completeness(
    sections: Sequence[Section], emptied_section_ids: set[str], analysis: Analysis
) -> CompletenessResult:
    """Re-check each section after grounding: keep, mark as missing-source, drop (optional) or fail."""
    missing_ids = {missing.item_id for missing in analysis.missing_info}
    result = CompletenessResult(sections=[])

    for section in sections:
        heading = section.heading
        if is_substantive(section, emptied_section_ids):
            result.sections.append(section)
        elif not section.required:
            result.warnings.append(f"Optional section '{heading}' had no supported content and was removed.")
            result.partial_reasons.append(f"Optional section '{heading}' was removed.")
        elif missing_ids & set(section.covers):
            result.sections.append(_with_missing_source_note(section))
            result.partial_reasons.append(f"'{heading}' had no source facts in the request.")
        else:
            result.failures.append(f"Required section '{heading}' has no supported content.")

    # With no requested items (so no required task), any section with content meets the request.
    planned_required = any(section.required for section in sections)
    if not any(
        (s.required or not planned_required) and s.missing_source_note is None for s in result.sections
    ):
        result.failures.append("No required section kept substantive content, so the request cannot be met.")
    return result


def is_substantive(section: Section, emptied_section_ids: set[str]) -> bool:
    if section.task_id in emptied_section_ids:
        return False
    if section.table is not None:
        return bool(section.table.rows)
    return bool(section.paragraphs or section.items)


def _with_missing_source_note(section: Section) -> Section:
    note = f"No information for '{section.heading}' was provided in the request — to be confirmed."
    return section.model_copy(
        update={"paragraphs": [], "items": [], "table": None, "missing_source_note": note}
    )


# --------------------------------------------------------------------------- duplicates


def remove_duplicate_records(sections: Sequence[Section]) -> tuple[list[Section], list[str]]:
    """Keep a record repeated in several sections only where its type makes up the largest share.

    E.g. a decision listed under both "Meeting Details" and "Decisions" stays under "Decisions".
    Two records match when they share a type and a source quote, or one text contains the other.
    Ties keep both copies, and a section never loses all of its structured items this way.
    """
    shares = [_type_shares(section) for section in sections]
    result: list[Section] = []
    warnings: list[str] = []
    for index, section in enumerate(sections):
        items = [i for i in section.items if not _belongs_elsewhere(i, index, sections, shares)]
        rows = [r for r in _rows(section) if not _belongs_elsewhere(r, index, sections, shares)]
        removed = len(section.items) + len(_rows(section)) - len(items) - len(rows)
        if removed == 0 or not (items or rows):
            result.append(section)
            continue
        table = section.table.model_copy(update={"rows": rows}) if section.table else None
        result.append(section.model_copy(update={"items": items, "table": table}))
        warnings.append(f"'{section.heading}': removed {removed} item(s) repeated in another section.")
    return result, warnings


def _belongs_elsewhere(
    item: Item, index: int, sections: Sequence[Section], shares: list[dict[str, float]]
) -> bool:
    if item.kind != "record":
        return False
    own_share = shares[index][item.type]
    return any(
        shares[other].get(item.type, 0.0) > own_share
        and any(_same_record(item, candidate) for candidate in _all_items(sections[other]))
        for other in range(len(sections))
        if other != index
    )


def _type_shares(section: Section) -> dict[str, float]:
    items = list(_all_items(section))
    counts = Counter(item.type for item in items)
    return {item_type: count / len(items) for item_type, count in counts.items()}


def _same_record(first: Item, second: Item) -> bool:
    if first.type != second.type or second.kind != "record":
        return False
    if first.source_quote and second.source_quote:
        if _match_key(first.source_quote) == _match_key(second.source_quote):
            return True
    first_text, second_text = _match_key(first.text), _match_key(second.text)
    return bool(first_text and second_text) and (first_text in second_text or second_text in first_text)


def _match_key(text: str) -> str:
    return normalize_text(text).strip(_EDGE_PUNCTUATION)


def _rows(section: Section) -> list[Item]:
    return section.table.rows if section.table is not None else []


# --------------------------------------------------------------------------- final gate


def check_gate(sections: Sequence[Section], analysis: Analysis) -> list[str]:
    """Final checks before rendering; any failure means no document is delivered."""
    failures: list[str] = []
    covered = {item_id for section in sections for item_id in section.covers}
    covered |= analysis.covered_by_assumptions()
    for requested in analysis.requested_items:
        if requested.id not in covered:
            failures.append(
                f"Requested item {requested.id} ('{_snippet(requested.description)}') is not covered."
            )

    for section in sections:
        for item in _all_items(section):
            # An assumption ID explains a proposal's basis; it does not replace the visible label.
            if item.kind == "proposal" and item.label is None:
                failures.append(
                    f"'{section.heading}': proposal '{_snippet(item.text)}' has no label "
                    "(Proposed, Recommended, Potential or Illustrative)."
                )
        if section.required and _contains_filler(section):
            failures.append(f"Required section '{section.heading}' contains placeholder text.")
    return failures


def _all_items(section: Section) -> Iterator[Item]:
    yield from section.items
    if section.table is not None:
        yield from section.table.rows


def _contains_filler(section: Section) -> bool:
    texts = [*section.paragraphs, *(item.text for item in _all_items(section))]
    return any(marker in normalize_text(text) for text in texts for marker in _FILLER_MARKERS)


# --------------------------------------------------------------------------- paragraph support


@dataclass
class SentenceRemoval:
    """Sections after unsupported sentences were removed, and what was removed (heading, sentence)."""

    sections: list[Section]
    removed: list[tuple[str, str]] = field(default_factory=list)
    emptied_headings: list[str] = field(default_factory=list)


def unsupported_sentences(
    sections: Sequence[Section], request_text: str, threshold: float
) -> dict[str, list[str]]:
    """Paragraph sentences whose content words are mostly not in the request, per section id.

    Paragraphs are grounded like records: a sentence is unsupported when fewer than `threshold` of its
    content words (names, numbers, dates and other non-stopwords) appear in the request.
    """
    source = readings_of(request_text)
    found: dict[str, list[str]] = {}
    for section in sections:
        if section.missing_source_note is not None:
            continue
        flagged = [
            sentence
            for paragraph in section.paragraphs
            for sentence in split_sentences(paragraph)
            if _is_unsupported(sentence, source, threshold)
        ]
        if flagged:
            found[section.task_id] = flagged
    return found


def remove_unsupported_sentences(
    sections: Sequence[Section], request_text: str, threshold: float
) -> SentenceRemoval:
    """Remove sentences still unsupported after repair. A section left empty gets the missing-source note."""
    source = readings_of(request_text)
    return _remove_sentences(sections, lambda _section, sentence: _is_unsupported(sentence, source, threshold))


def remove_meta_sentences(sections: Sequence[Section], purposes: dict[str, str], request_text: str) -> SentenceRemoval:
    """Remove sentences that still describe the document, request or task after repair."""
    source = readings_of(request_text)
    return _remove_sentences(
        sections, lambda section, sentence: _is_meta(sentence, purposes.get(section.task_id, ""), source)
    )


def _remove_sentences(sections: Sequence[Section], should_remove) -> SentenceRemoval:
    result = SentenceRemoval(sections=[])
    for section in sections:
        removed: list[str] = []
        paragraphs: list[str] = []
        for paragraph in section.paragraphs:
            sentences = split_sentences(paragraph)
            kept = [s for s in sentences if not should_remove(section, s)]
            removed.extend(s for s in sentences if s not in kept)
            if kept:
                paragraphs.append(paragraph if len(kept) == len(sentences) else " ".join(kept))
        if not removed or section.missing_source_note is not None:
            result.sections.append(section)
            continue
        result.removed.extend((section.heading, sentence) for sentence in removed)
        section = section.model_copy(update={"paragraphs": paragraphs})
        if not is_substantive(section, set()):
            section = _with_missing_source_note(section)
            result.emptied_headings.append(section.heading)
        result.sections.append(section)
    return result


def _is_unsupported(sentence: str, source: frozenset[str], threshold: float) -> bool:
    novel, total = unsupported_words(sentence, source)
    return novel >= _MIN_UNSUPPORTED_WORDS and (total - novel) / total < threshold


def sentence_issues(found: dict[str, list[str]]) -> dict[str, list[str]]:
    """Repair instructions for unsupported sentences, one per section."""
    return {
        section_id: [
            "unsupported_fact: these sentences state things the request does not say: "
            + " ".join(f'"{sentence}"' for sentence in sentences)
            + " Remove them or restate only facts from the request; put any suggestion into a labelled "
            "proposal item."
        ]
        for section_id, sentences in found.items()
    }


# --------------------------------------------------------------------------- request facts


def document_text(title: str | None, sections: Sequence[Section]) -> str:
    """All visible text of the document, for checking that the request's facts appear in it."""
    parts = [title or ""]
    for section in sections:
        parts.extend([section.heading, *section.paragraphs, section.missing_source_note or ""])
        for item in _all_items(section):
            parts.extend(value for value in (item.text, item.owner, item.due, item.value) if value)
    return "\n".join(parts)


def missing_request_facts(request_text: str, title: str | None, sections: Sequence[Section]) -> list[RequestFact]:
    """Names, numbers, dates and amounts the request states that the document never mentions."""
    return missing_facts(request_facts(request_text), document_text(title, sections))


def fact_issues(missing: Sequence[RequestFact], sections: Sequence[Section]) -> dict[str, list[str]]:
    """Repair instructions for missing facts, each sent to the section sharing most words with its sentence."""
    candidates = [s for s in sections if s.missing_source_note is None]
    if not candidates:
        return {}
    by_sentence: dict[str, list[str]] = {}
    for fact in missing:
        by_sentence.setdefault(fact.sentence, []).append(fact.text)
    issues: dict[str, list[str]] = {}
    for sentence, texts in by_sentence.items():
        section = _best_section(sentence, candidates)
        mentions = ", ".join(f'"{text}"' for text in texts)
        issues.setdefault(section.task_id, []).append(
            f'missing_requested_item: the request states "{sentence}" but the document never mentions '
            f"{mentions}. Add it to this section using the request's exact words."
        )
    return issues


def _best_section(sentence: str, sections: Sequence[Section]) -> Section:
    """Most shared content words wins; ties go to the earliest required section."""
    wanted = content_tokens(sentence)

    def score(section: Section) -> tuple[int, bool]:
        readings = readings_of(document_text(None, [section]))
        return sum(1 for token in wanted if token & readings), section.required

    return max(sections, key=score)  # max keeps the first of equal scores


# --------------------------------------------------------------------------- schedule conflicts


def schedule_conflicts(analysis: Analysis, request_text: str) -> list[str]:
    """Dates in the request that cannot all be true: a phase ending before it starts, or starting
    before a phase it depends on has ended. Only dates that appear in the request are used.
    """
    facts = FactSource.from_text(request_text)

    def stated(text: str | None) -> date | None:
        return parse_date(text) if text and facts.supports_value(text) else None

    phases = {_match_key(phase.name): phase for phase in analysis.schedule}
    conflicts: list[str] = []
    for phase in analysis.schedule:
        start, end = stated(phase.start), stated(phase.end)
        if start and end and end < start:
            conflicts.append(f"{phase.name} ends on {phase.end}, before it starts on {phase.start}.")
        for name in phase.depends_on:
            before = phases.get(_match_key(name))
            before_end = stated(before.end) if before else None
            if start and before and before_end and start < before_end:
                conflicts.append(
                    f"{phase.name} starts on {phase.start}, but it depends on {before.name}, "
                    f"which ends on {before.end}."
                )
    return conflicts


# --------------------------------------------------------------------------- restated requests


@dataclass(frozen=True)
class _Restatement:
    sentence: str
    shared: int  # the item's content words found in the sentence
    coverage: float  # share of the sentence's content words the item repeats
    new_words: int  # the item's content words found nowhere in the request


def _request_sentences(request_text: str) -> tuple[tuple[str, frozenset[str], int], ...]:
    return tuple(
        (sentence, readings_of(sentence), len(content_tokens(sentence)))
        for sentence in split_sentences(request_text)
    )


def _restatement(
    text: str, readings: frozenset[str], sentences: tuple[tuple[str, frozenset[str], int], ...]
) -> _Restatement | None:
    """The request sentence an item repeats most, if any."""
    tokens = content_tokens(text)
    if not tokens or not sentences:
        return None
    new_words = sum(1 for token in tokens if not token & readings)
    best: _Restatement | None = None
    for sentence, sentence_readings, size in sentences:
        shared = sum(1 for token in tokens if token & sentence_readings)
        if size and (best is None or shared > best.shared):
            best = _Restatement(sentence, shared, min(1.0, shared / size), new_words)
    return best


def restated_proposal_issues(sections: Sequence[Section], request_text: str) -> dict[str, list[str]]:
    """Suggestions that restate a request sentence but add claims or benefits to it."""
    readings, sentences = readings_of(request_text), _request_sentences(request_text)
    issues: dict[str, list[str]] = {}
    for section in sections:
        for item in _all_items(section):
            if item.kind != "proposal" or item.type == "risk" or _is_risk(item, section.heading):
                continue
            match = _restatement(item.text, readings, sentences)
            if (
                match
                and match.shared >= _RESTATE_MIN_SHARED
                and match.coverage >= _RESTATE_MIN_COVERAGE
                and match.new_words > _RESTATE_MAX_NEW_WORDS
            ):
                issues.setdefault(section.task_id, []).append(
                    f'unsupported_fact: "{item.text}" restates the request ("{match.sentence}") but adds claims. '
                    "Make it a record that copies the request's words into source_quote, and put any "
                    "suggestion in a separate labelled item."
                )
    return issues


# --------------------------------------------------------------------------- meta text


def meta_sentences(
    sections: Sequence[Section], purposes: dict[str, str], request_text: str
) -> dict[str, list[str]]:
    """Paragraph sentences that describe the document, the request or the task, per section id."""
    source = readings_of(request_text)
    found: dict[str, list[str]] = {}
    for section in sections:
        if section.missing_source_note is not None:
            continue
        purpose = purposes.get(section.task_id, "")
        flagged = [
            sentence
            for paragraph in section.paragraphs
            for sentence in split_sentences(paragraph)
            if _is_meta(sentence, purpose, source)
        ]
        if flagged:
            found[section.task_id] = flagged
    return found


def _is_meta(sentence: str, purpose: str, source: frozenset[str]) -> bool:
    """A meta pattern, or most of the sentence's own words (those not in the request) copy the purpose."""
    if any(pattern.search(normalize_text(sentence)) for pattern in _META_PATTERNS):
        return True
    own = [token for token in content_tokens(sentence) if not token & source]
    if len(own) < _MIN_PURPOSE_WORDS or not purpose:
        return False
    purpose_readings = readings_of(purpose)
    return sum(1 for token in own if token & purpose_readings) / len(own) >= _PURPOSE_MATCH


def meta_issues(found: dict[str, list[str]]) -> dict[str, list[str]]:
    return {
        section_id: [
            "quality: these sentences describe the document, the request or the task instead of the subject: "
            + " ".join(f'"{sentence}"' for sentence in sentences)
            + " Remove them and write about the subject itself."
        ]
        for section_id, sentences in found.items()
    }


# --------------------------------------------------------------------------- dates after the derived end


@dataclass(frozen=True)
class LateDate:
    section_id: str
    heading: str
    text: str
    found: date


def late_dates(sections: Sequence[Section], end: DerivedEnd | None) -> list[LateDate]:
    """Dates in items (text and due) or paragraph sentences that fall after the derived end date."""
    if end is None:
        return []
    late: list[LateDate] = []
    for section in sections:
        texts = [value for item in _all_items(section) for value in (item.text, item.due) if value]
        texts += [sentence for paragraph in section.paragraphs for sentence in split_sentences(paragraph)]
        for text in texts:
            late.extend(
                LateDate(section.task_id, section.heading, text, found)
                for found in full_dates(text)
                if found > end.end
            )
    return late


def late_date_issues(late: Sequence[LateDate], end: DerivedEnd | None) -> dict[str, list[str]]:
    issues: dict[str, list[str]] = {}
    for entry in late:
        assert end is not None
        issues.setdefault(entry.section_id, []).append(
            f'contradiction: "{entry.text}" gives {format_date(entry.found)}, after {format_date(end.end)}, '
            f"the end date derived from the request ({format_date(end.start)} plus {end.duration}). Move it "
            f"on or before {format_date(end.end)}."
        )
    return issues


def describe_late_date(entry: LateDate, end: DerivedEnd) -> str:
    return (
        f"'{entry.heading}': '{_snippet(entry.text)}' gives {format_date(entry.found)}, after the end date "
        f"{format_date(end.end)} ({format_date(end.start)} plus {end.duration})."
    )


# --------------------------------------------------------------------------- unlabelled suggestions


def unlabelled_issues(sections: Sequence[Section]) -> dict[str, list[str]]:
    issues: dict[str, list[str]] = {}
    for section in sections:
        for item in _all_items(section):
            if item.kind == "proposal" and item.label is None:
                issues.setdefault(section.task_id, []).append(
                    f'unlabelled_proposal: "{item.text}" is a suggestion without a label; give it exactly one '
                    'of "Proposed", "Recommended", "Potential" or "Illustrative".'
                )
    return issues


def label_unlabelled(sections: Sequence[Section]) -> tuple[list[Section], list[str]]:
    """Last resort before the gate: a suggestion still unlabelled after repair is labelled "Proposed"."""
    result: list[Section] = []
    warnings: list[str] = []

    def labelled(items: Sequence[Item], heading: str) -> list[Item]:
        fixed = []
        for item in items:
            if item.kind == "proposal" and item.label is None:
                warnings.append(f"'{heading}': suggestion '{_snippet(item.text)}' had no label; labelled Proposed.")
                item = item.model_copy(update={"label": _DEFAULT_LABEL})
            fixed.append(item)
        return fixed

    for section in sections:
        table = section.table
        if table is not None:
            table = table.model_copy(update={"rows": labelled(table.rows, section.heading)})
        result.append(section.model_copy(update={"items": labelled(section.items, section.heading), "table": table}))
    return result, warnings


# --------------------------------------------------------------------------- all code findings


@dataclass
class CodeFindings:
    """Everything code found before review; `issues` are repair instructions per section id."""

    unsupported: dict[str, list[str]]
    meta: dict[str, list[str]]
    missing: list[RequestFact]
    restated: dict[str, list[str]]
    late: list[LateDate]
    unlabelled: dict[str, list[str]]
    issues: dict[str, list[str]]

    def summary(self) -> str:
        count = lambda found: sum(len(values) for values in found.values())  # noqa: E731
        return (
            f"code findings: {count(self.unsupported)} unsupported sentence(s), {count(self.meta)} meta "
            f"sentence(s), {len(self.missing)} missing request fact(s), {count(self.restated)} restated "
            f"suggestion(s), {len(self.late)} late date(s), {count(self.unlabelled)} unlabelled suggestion(s)"
        )


def collect_code_findings(
    sections: Sequence[Section], analysis: Analysis, plan: Plan, request_text: str, threshold: float
) -> CodeFindings:
    """Run every deterministic check; the pipeline sends the issues to repair (reviewer-flagged first)."""
    purposes = {task.id: task.purpose for task in plan.tasks}
    meta = meta_sentences(sections, purposes, request_text)
    meta_set = {(sid, sentence) for sid, sentences in meta.items() for sentence in sentences}
    unsupported = {
        sid: kept
        for sid, sentences in unsupported_sentences(sections, request_text, threshold).items()
        if (kept := [sentence for sentence in sentences if (sid, sentence) not in meta_set])
    }
    missing = missing_request_facts(request_text, analysis.title, sections)
    restated = restated_proposal_issues(sections, request_text)
    end = derived_end_date(request_text)
    late = late_dates(sections, end)
    unlabelled = unlabelled_issues(sections)
    issues: dict[str, list[str]] = {}
    for found in (
        meta_issues(meta), sentence_issues(unsupported), fact_issues(missing, sections), restated,
        late_date_issues(late, end), unlabelled,
    ):
        for section_id, problems in found.items():
            issues.setdefault(section_id, []).extend(problems)
    return CodeFindings(unsupported, meta, missing, restated, late, unlabelled, issues)
