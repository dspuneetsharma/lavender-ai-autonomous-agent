"""Code checks after drafting, split into hard rules and advisory notes.

Hard (code fixes, never by failing the run):
- a name, number, amount or date in unlabelled content (assumptions included) that is in neither the
  request nor a code-derived fact is marked "(to be confirmed)" (bullets and rows are also labelled
  "Proposed" in the data); an unstated owner/due/value on an unlabelled row becomes "To be confirmed".
  Open questions are never marked;
- a required section still empty after revision fails the run (a requested item is missing).

Advisory (sent to the revise call as notes; nothing is deleted because of them): weakly supported
sentences (record documents only), sentences about the document, dates after the derived end,
request facts the document never mentions, and
assumptions that state an unstated date or figure.

Formatting cleanups (label words in the text, "TBC" spellings, bullets that only repeat the heading, a
"(to be confirmed)" on a suggested row the section already presents as a proposal) run on the draft and
again after revision. A date the request states is never an error.
"""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date

from app.facts import (
    FactSource,
    RequestFact,
    content_tokens,
    derived_end_date,
    format_date,
    full_dates,
    missing_facts,
    name_spans,
    parse_date,
    readings_of,
    request_facts,
    split_sentences,
    unsupported_words,
    value_spans,
)
from app.guardrails import normalize_text
from app.schemas import PROPOSAL_LABELS, Analysis, Item, Section

TO_BE_CONFIRMED = "To be confirmed"
_TBC_MARK = " (to be confirmed)"
_DEFAULT_LABEL = "Proposed"
_EDGE_PUNCTUATION = " .,;:!?\"'()[]"
_SNIPPET_CHARS = 60
_MIN_UNSUPPORTED_WORDS = 3  # a short framing sentence ("The phases below are proposed.") is never noted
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
_ROLE_PREFIX = re.compile(r"^[^:]{1,40}:\s*(?=\S)")
_FOLLOWING_YEAR = re.compile(r",?\s+(?:19|20)\d{2}\b")
_SAYS_PROPOSED = re.compile(r"\b(?:propos|recommend|suggest|estimat)\w*", re.IGNORECASE)
# Suggestions whose stated figures need an intro line; "Potential" risks read as possibilities already.
_INTRODUCED_LABELS = frozenset({"Proposed", "Recommended", "Illustrative"})
_TBC_SUFFIX = re.compile(r"\s*\((?:to be confirmed|tbc|tbd)\)", re.IGNORECASE)
_FILLER_MARKERS = ("lorem ipsum", "[insert", "[placeholder", "placeholder text", "<to be written>")
_TBC_SPELLINGS = frozenset({"tbc", "tbd", "to be confirmed", "to be decided", "to be determined"})
_EMPTY_SPELLINGS = frozenset({"n/a", "na", "none", "-", "—", "–", "null"})
# A number right after one of these words numbers a step ("Phase 2", "Week 3"); it is not a stated fact.
_ORDINAL_WORDS = frozenset(
    "phase step week day stage sprint option part item wave round milestone month level tier section v "
    "version risk action goal objective task decision".split()
)
# Capitalised words that are roles, units or document words, not names of people, places or products.
_GENERIC_WORDS = frozenset(
    "lead leads manager managers team teams owner owners coordinator officer director head committee board "
    "staff member members department group stakeholders stakeholder sponsor project plan phase week stage "
    "step sprint the a an and of for to be confirmed tbc proposed recommended potential illustrative "
    "assumption assumptions key".split()
)
_LABEL_PREFIX = re.compile(
    r"^\s*\(?(?P<label>" + "|".join(PROPOSAL_LABELS) + r")\)?\s*[:\-–—]\s*(?=\S)", re.IGNORECASE
)


@dataclass
class CompletenessResult:
    """Sections kept after the completeness check, and the facts the pipeline turns into a status."""

    sections: list[Section]
    warnings: list[str] = field(default_factory=list)
    partial_reasons: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- formatting cleanups


def tidy_sections(sections: Sequence[Section]) -> list[Section]:
    """Formatting only, no meaning change: a label written into the text moves to the label field
    ("Proposed: Book a venue"); an owner loses a role prefix ("Project lead: Anita Rao" -> "Anita Rao");
    "TBC"/"TBD" become "To be confirmed" and "N/A" an empty field; a bullet or row that only repeats the
    section heading is dropped. In a section whose heading or intro presents its rows as a proposal ("We
    propose…", "Proposed …"), a suggested row needs no "(to be confirmed)": the proposal says it already."""
    result: list[Section] = []
    for section in sections:
        heading = _match_key(section.heading)
        proposal = presents_as_proposal(section)
        items = [_tidy_item(item, proposal) for item in section.items if _match_key(item.text) != heading]
        table = section.table
        if table is not None:
            rows = [_tidy_item(row, proposal) for row in table.rows if _match_key(row.text) != heading]
            table = table.model_copy(update={"rows": rows})
        result.append(section.model_copy(update={"items": items, "table": table}))
    return result


def presents_as_proposal(section: Section) -> bool:
    """The heading or a paragraph says its rows are proposed, recommended, suggested or estimated."""
    return bool(_SAYS_PROPOSED.search(section.heading)) or any(_SAYS_PROPOSED.search(p) for p in section.paragraphs)


def _tidy_item(item: Item, in_proposal: bool = False) -> Item:
    updates: dict[str, str | None] = {}
    prefix = _LABEL_PREFIX.match(item.text)
    if prefix:
        updates["text"] = item.text[prefix.end():]
        if item.label is None:
            updates["label"] = prefix.group("label").capitalize()
    if in_proposal and (item.is_proposal or "label" in updates):
        for name in ("text", "owner", "due", "value"):
            value = updates.get(name, getattr(item, name))
            if value and _TBC_SUFFIX.search(value):
                updates[name] = _TBC_SUFFIX.sub("", value).strip() or TO_BE_CONFIRMED
    if item.owner and (name_only := _ROLE_PREFIX.sub("", item.owner)) != item.owner:
        updates["owner"] = name_only  # "Project lead: Anita Rao" -> "Anita Rao"
    for name in ("owner", "due", "value"):
        value = updates.get(name, getattr(item, name))
        if value is None:
            continue
        key = _match_key(value)
        if key in _TBC_SPELLINGS:
            updates[name] = TO_BE_CONFIRMED
        elif key in _EMPTY_SPELLINGS or not key:
            updates[name] = None
    return item.model_copy(update=updates) if updates else item


# --------------------------------------------------------------------------- hard rule: no invented facts


@dataclass(frozen=True)
class _FactContext:
    """What a stated fact may come from: the request and the facts code derived from it."""

    facts: FactSource
    words: frozenset[str]  # every word of the request, headings and title, case-folded

    @classmethod
    def build(cls, request_text: str, sections: Sequence[Section], title: str | None) -> "_FactContext":
        derived = derived_end_date(request_text)
        derived_text = (
            f"{format_date(derived.start)} {format_date(derived.end)} {derived.duration}" if derived else ""
        )
        visible = " ".join([request_text, title or "", *(section.heading for section in sections)])
        words = frozenset(word.casefold() for word in re.findall(r"[^\W_]+", visible))
        return cls(facts=FactSource.from_text(f"{request_text}\n{derived_text}"), words=words)


def invented_spans(text: str, context: _FactContext) -> list[tuple[int, int]]:
    """Positions of names, numbers, amounts and dates in `text` that the request doesn't state.

    Format differences are allowed ("8am" = "8:00 a.m.", "two" = "2"); a number that numbers a step
    ("Phase 2") and number words ("one of the goals") are not treated as stated facts.
    """
    spans: list[tuple[int, int]] = []
    for start, end, tokens in value_spans(text):
        if _numbers_a_step(text, start):
            continue
        if any(not (token & context.facts.readings) for token in tokens if token):
            year = _FOLLOWING_YEAR.match(text, end)  # "9 March 2027" is one date: mark after the year
            spans.append((start, year.end() if year else end))
    offset = 0
    for sentence in split_sentences(text):
        offset = text.find(sentence, offset)
        for start, end in name_spans(sentence):
            if any(_is_new_name_word(word, context) for word in re.findall(r"[^\W_]+", sentence[start:end])):
                spans.append((offset + start, offset + end))
        offset += len(sentence)
    return _merged(spans)


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted spans with overlapping ones joined (a date and its year flagged separately)."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _numbers_a_step(text: str, start: int) -> bool:
    before = re.findall(r"[^\W_]+", text[:start])
    return bool(before) and before[-1].casefold() in _ORDINAL_WORDS


def _is_new_name_word(word: str, context: _FactContext) -> bool:
    folded = word.casefold()
    if folded in context.words or folded in _GENERIC_WORDS:
        return False
    return not (word.isupper() and len(word) <= 4)  # short acronyms (QA, UI, KPI) are not names


def enforce_stated_facts(
    sections: Sequence[Section], request_text: str, title: str | None = None
) -> tuple[list[Section], list[str]]:
    """The hard "no invented facts" rule, applied after revision. Labelled content is a suggestion and is
    left alone. In unlabelled bullets, rows and paragraphs, an unstated name, number or date is marked
    "(to be confirmed)" in the text (bullets and rows are also labelled "Proposed" in the data); an unstated
    owner or due date, or a value with an unstated fact, becomes "To be confirmed". Nothing is deleted.
    Labels are not printed in the document, so the inline mark is what tells the reader."""
    context = _FactContext.build(request_text, sections, title)
    warnings: list[str] = []
    result: list[Section] = []
    for section in sections:
        if section.kind == "questions":  # a question states nothing
            result.append(section)
            continue
        heading = section.heading
        items = [_enforce_item(item, heading, context, warnings) for item in section.items]
        table = section.table
        if table is not None:
            table = table.model_copy(
                update={"rows": [_enforce_item(row, heading, context, warnings) for row in table.rows]}
            )
        paragraphs = [_mark_paragraph(p, heading, context, warnings) for p in section.paragraphs]
        result.append(section.model_copy(update={"items": items, "table": table, "paragraphs": paragraphs}))
    return result, warnings


def _enforce_item(item: Item, heading: str, context: _FactContext, warnings: list[str]) -> Item:
    if item.is_proposal:
        return item
    updates: dict[str, str] = {}
    for name in ("owner", "due", "value"):
        value = getattr(item, name)
        if not value or value == TO_BE_CONFIRMED:
            continue
        # A value may be descriptive (a mitigation, a note); only an unstated fact in it is a problem.
        unstated = invented_spans(value, context) if name == "value" else not context.facts.supports_value(value)
        if unstated:
            updates[name] = TO_BE_CONFIRMED
            warnings.append(f"'{heading}': {name} '{_snippet(value)}' is not in the request; shown as To be confirmed.")
    spans = invented_spans(item.text, context)
    if spans:
        updates["label"] = _DEFAULT_LABEL
        updates["text"] = _with_marks(item.text, spans)
        found = ", ".join(f"'{item.text[s:e]}'" for s, e in spans)
        warnings.append(
            f"'{heading}': '{_snippet(item.text)}' states {found}, which the request doesn't; marked to be confirmed."
        )
    return item.model_copy(update=updates) if updates else item


def _mark_paragraph(paragraph: str, heading: str, context: _FactContext, warnings: list[str]) -> str:
    spans = invented_spans(paragraph, context)
    if not spans:
        return paragraph
    warnings.append(f"'{heading}': a sentence states facts the request doesn't; marked to be confirmed.")
    return _with_marks(paragraph, spans)


def _with_marks(text: str, spans: Sequence[tuple[int, int]]) -> str:
    """`text` with " (to be confirmed)" after each span, unless one is already there."""
    for start, end in reversed(spans):
        if not text[end:].lstrip().casefold().startswith(_TBC_MARK.strip().casefold()):
            text = text[:end] + _TBC_MARK + text[end:]
    return text


# --------------------------------------------------------------------------- suggestions the reader can see


def introduce_suggestions(
    sections: Sequence[Section], request_text: str, title: str | None = None
) -> tuple[list[Section], list[str]]:
    """Fallback after the review: labels are not printed, so a section whose suggested rows state figures,
    dates or names the request doesn't must say they are proposed. If neither its heading nor its text
    does (propose, recommend, suggest, estimate), one short intro line is added. The heading, which the
    user may have chosen, is never renamed."""
    context = _FactContext.build(request_text, sections, title)
    warnings: list[str] = []
    result: list[Section] = []
    for section in sections:
        if section.kind == "body" and _suggestions_need_intro(section, context):
            intro = _intro_line(section)
            section = section.model_copy(update={"paragraphs": [intro, *section.paragraphs]})
            warnings.append(f"'{section.heading}': its suggested figures were not introduced as proposals; "
                            f"added '{intro}'")
        result.append(section)
    return result, warnings


def _suggestions_need_intro(section: Section, context: _FactContext) -> bool:
    if presents_as_proposal(section):
        return False
    return any(
        item.label in _INTRODUCED_LABELS and any(
            invented_spans(value, context) for value in (item.text, item.owner, item.due, item.value) if value
        )
        for item in _all_items(section)
    )


def _intro_line(section: Section) -> str:
    labels = {item.label for item in _all_items(section) if item.label in _INTRODUCED_LABELS}
    if labels == {"Illustrative"}:
        return "Illustrative figures, for discussion:"
    heading = section.heading.strip()
    first = heading.split(maxsplit=1)[0] if heading else ""
    name = heading if first.isupper() else heading[:1].lower() + heading[1:]  # keep "KPI targets" as is
    return f"Proposed {name}, for approval:"


# --------------------------------------------------------------------------- advisory notes


def advisory_notes(
    sections: Sequence[Section], analysis: Analysis, request_text: str, threshold: float
) -> dict[str, list[str]]:
    """Hints for the revise call, per section id. They may be wrong; nothing is changed because of them."""
    notes: dict[str, list[str]] = {}

    def add(section_id: str, note: str) -> None:
        notes.setdefault(section_id, []).append(note)

    context = _FactContext.build(request_text, sections, analysis.title)
    # Only a record (minutes, a report of what happened) must be supported sentence by sentence. A plan or
    # proposal is expected to add approach content; its invented names, numbers and dates are still caught
    # by the hard rule.
    record = analysis.category != "planning"
    source = readings_of(request_text)
    end = derived_end_date(request_text)
    stated = FactSource.from_text(request_text)

    for section in sections:
        sid = section.id
        if section.kind == "questions":
            continue
        if section.kind == "assumptions":  # suggestions by nature: only an unstated date or figure is noted
            for item in section.items:
                spans = invented_spans(item.text, context)
                if spans:
                    found = ", ".join(f"'{item.text[s:e]}'" for s, e in spans)
                    add(sid, f'"{_snippet(item.text)}" states {found}, which neither the request nor the derived '
                             "dates give; an assumption is a planning choice, not a computed date or figure.")
            continue
        for paragraph in section.paragraphs:
            for sentence in split_sentences(paragraph):
                if _is_meta(sentence):
                    add(sid, f'"{sentence}" describes the document or the request, not the subject.')
                elif record and _is_unsupported(sentence, source, threshold):
                    add(sid, f'"{sentence}" is mostly not in the request; keep only stated facts.')
        for text in _texts(section):
            spans = invented_spans(text, context)
            if spans and not _labelled_text(section, text):
                found = ", ".join(f"'{text[s:e]}'" for s, e in spans)
                add(sid, f"{found} is not in the request; label the item as a suggestion or use the request's facts.")
            if end is not None:
                for found_date in full_dates(text):
                    if found_date > end.end and not _date_stated(found_date, stated):
                        add(sid, f'"{_snippet(text)}" gives {format_date(found_date)}, after the end date '
                                 f"{format_date(end.end)} ({format_date(end.start)} plus {end.duration}).")
            if any(marker in normalize_text(text) for marker in _FILLER_MARKERS):
                add(sid, f'"{_snippet(text)}" is placeholder text.')
        if _suggestions_need_intro(section, context):
            add(sid, "its suggested rows state figures, dates or names the request doesn't, and nothing says they "
                     "are proposed; open the section with a short line saying so (keep the heading).")

    missing = missing_request_facts(request_text, analysis.title, sections)
    body = [section for section in sections if section.kind == "body"]
    for fact in missing:
        target = _best_section(fact.sentence, body)
        if target is not None:
            add(target.id, f'The request states "{fact.sentence}" but the document never mentions "{fact.text}".')
    return notes


def _texts(section: Section) -> list[str]:
    return [*section.paragraphs, *(item.text for item in _all_items(section))]


def _labelled_text(section: Section, text: str) -> bool:
    return any(item.text == text and item.is_proposal for item in _all_items(section))


def _date_stated(found: date, stated: FactSource) -> bool:
    """A date the request itself states is never an error, even if it falls after a derived end date."""
    return stated.supports_value(f"{found.day} {found:%B %Y}")


def _is_meta(sentence: str) -> bool:
    return any(pattern.search(normalize_text(sentence)) for pattern in _META_PATTERNS)


def _is_unsupported(sentence: str, source: frozenset[str], threshold: float) -> bool:
    novel, total = unsupported_words(sentence, source)
    return novel >= _MIN_UNSUPPORTED_WORDS and (total - novel) / total < threshold


def _best_section(sentence: str, sections: Sequence[Section]) -> Section | None:
    """The section sharing most content words with the sentence; ties go to the earliest required one."""
    candidates = [s for s in sections if s.missing_source_note is None]
    if not candidates:
        return None
    wanted = content_tokens(sentence)

    def score(section: Section) -> tuple[int, bool]:
        readings = readings_of(document_text(None, [section]))
        return sum(1 for token in wanted if token & readings), section.required

    return max(candidates, key=score)


# --------------------------------------------------------------------------- completeness (hard)


def check_completeness(sections: Sequence[Section], analysis: Analysis) -> CompletenessResult:
    """After revision: keep sections with content; an empty optional section is dropped (partial); an empty
    required section whose items the request gives no facts for gets a "to be confirmed" note (partial);
    any other empty required section means a requested item is missing, which fails the run."""
    missing_ids = {missing.item_id for missing in analysis.missing_info}
    descriptions = {item.id: item.description for item in analysis.requested_items}
    result = CompletenessResult(sections=[])

    for section in sections:
        heading = section.heading
        if is_substantive(section):
            result.sections.append(section)
        elif section.kind != "body" and not section.required:
            continue  # the review removed every assumption or question as a repeat
        elif not section.required:
            result.warnings.append(f"Optional section '{heading}' had no content and was removed.")
            result.partial_reasons.append(f"Optional section '{heading}' was removed.")
        elif missing_ids & set(section.covers):
            result.sections.append(_with_missing_source_note(section))
            result.partial_reasons.append(f"'{heading}' had no source facts in the request.")
        else:
            items = ", ".join(f"{i} ('{_snippet(descriptions.get(i, i))}')" for i in section.covers)
            result.failures.append(f"Requested item {items} is still missing after review: '{heading}' is empty.")

    if not result.failures and not any(s.missing_source_note is None for s in result.sections):
        result.failures.append("No section has content, so the request cannot be met.")
    return result


def is_substantive(section: Section) -> bool:
    if section.missing_source_note is not None:
        return True
    rows = section.table.rows if section.table is not None else []
    return bool(section.paragraphs or section.items or rows)


def _with_missing_source_note(section: Section) -> Section:
    note = f"No information for '{section.heading}' was provided in the request — to be confirmed."
    return section.model_copy(update={"paragraphs": [], "items": [], "table": None, "missing_source_note": note})


# --------------------------------------------------------------------------- request facts safety net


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


# --------------------------------------------------------------------------- helpers


def _all_items(section: Section) -> Iterator[Item]:
    yield from section.items
    if section.table is not None:
        yield from section.table.rows


def _match_key(text: str) -> str:
    return normalize_text(text).strip(_EDGE_PUNCTUATION)


def _snippet(text: str) -> str:
    return text if len(text) <= _SNIPPET_CHARS else f"{text[:_SNIPPET_CHARS]}..."

