"""Advisory code notes for the revise call, plus the derived end date and two reliability fixes.

Notes are hints: they go to the one review-and-revise call and nothing is removed or failed because of
them. These tests check what is noted and what is not; whether the model acts on a note is live-only.
"""

from datetime import date
from types import SimpleNamespace

from app.agent.prompting import derived_facts_block
from app.config import Settings
from app.facts import derived_end_date, full_dates, parse_date
from app.grounding import advisory_notes
from app.llm import GroqTransport
from app.schemas import Analysis, DraftSection, Item, Section
from test_regressions_dec2026 import T1_REQUEST, T3_REQUEST


def _analysis(category: str = "planning") -> Analysis:
    return Analysis(is_document_request=True, title="Library Book-Tracking App Proposal",
                    document_type="project proposal", category=category)


def _notes(*sections: Section, request: str = T1_REQUEST, category: str = "planning") -> list[str]:
    found = advisory_notes(list(sections), _analysis(category), request, threshold=0.5)
    return [f"{sid}: {note}" for sid, notes in found.items() for note in notes if "never mentions" not in note]


def _paragraphs(*sentences: str) -> Section:
    return Section(id="S1", heading="Background", paragraphs=[" ".join(sentences)])


# --------------------------------------------------------------------------- meta and support


def test_sentences_about_the_document_or_the_request_are_noted() -> None:
    for sentence in ("This proposal outlines the plan for the library app.",
                     "Define the project goals and scope.",
                     "As requested, the budget is ₹40,000."):
        assert _notes(_paragraphs(sentence)) == [
            f'S1: "{sentence}" describes the document or the request, not the subject.'], sentence


def test_intros_and_sentences_about_the_subject_are_not_noted() -> None:
    for sentence in ("The phases below are proposed.",
                     "The following items are proposed for the pilot.",
                     "Green Valley School needs a library book-tracking app."):
        assert _notes(_paragraphs(sentence)) == [], sentence


def test_a_weakly_supported_sentence_in_a_record_is_noted_but_kept() -> None:
    claim = "Staff currently waste hours checking shelves manually every week."
    section = _paragraphs(claim)

    assert _notes(section, category="record") == [
        f'S1: "{claim}" is mostly not in the request; keep only stated facts.']
    assert section.paragraphs == [claim]  # advisory: nothing removed


def test_a_plan_or_proposal_gets_no_support_note_for_new_approach_content() -> None:
    # 8 Dec live N2: the note made the review cut the requested practical approach from a proposal.
    approach = "Run a short survey with existing customers and review the answers together on day five."

    assert _notes(_paragraphs(approach)) == []
    assert _notes(_paragraphs(approach), category="record") != []


# --------------------------------------------------------------------------- labels


def test_a_labelled_item_that_repeats_the_request_gets_no_code_note() -> None:
    # 8 Dec live S04: the word-match "only restates the request" note fired on a proposed phase row, the review
    # removed its label and the hard rule then turned its week into TBC. The review's own checklist (check 3)
    # covers restated requests, so code no longer notes them.
    goal = Item(text="Let students check book availability from their phones", label="Proposed")
    phase = Item(text="Phase 3 – Migration (move documents to shared folder)", label="Proposed")

    notes = _notes(Section(id="S2", heading="Goals", items=[goal, phase]))

    assert not any("restates" in note for note in notes)


def test_an_unlabelled_suggestion_gets_no_word_match_note() -> None:
    # Labels are the review's job (checks 1 and 4); code only notes exact facts the request doesn't state.
    item = Item(text="The school should consider a barcode scanner for returns")

    assert _notes(Section(id="S3", heading="Approach", items=[item])) == []


# --------------------------------------------------------------------------- dates


def test_start_date_plus_duration_gives_the_end_date() -> None:
    derived = derived_end_date(T1_REQUEST)

    assert derived is not None
    assert (derived.start, derived.end) == (date(2027, 1, 5), date(2027, 3, 2))
    assert derived_facts_block(T1_REQUEST) == (
        "Derived from the request by code: 8 weeks from 5 January 2027 ends on 2 March 2027. "
        "Schedule nothing after 2 March 2027 unless the request itself states a later date."
    )  # matches the late-date note, which also exempts dates the request states


def test_no_end_date_without_exactly_one_start_and_one_duration() -> None:
    assert derived_end_date(T3_REQUEST) is None
    assert derived_end_date("Start date: 5 January 2027. Review it within five working days or 2 weeks.") is None
    assert derived_facts_block(T3_REQUEST) is None


def test_only_unstated_dates_after_the_derived_end_are_noted() -> None:
    request = f"{T1_REQUEST} The library closes for inventory on 31 March 2027."
    rows = [Item(text="Launch on 5 March 2027", label="Proposed"),
            Item(text="Final review", due="2 March 2027", label="Proposed"),
            Item(text="Library closes for inventory on 31 March 2027")]  # stated: never an error

    notes = [n for n in _notes(Section(id="S3", heading="Timeline", items=rows), request=request) if "end date" in n]

    assert notes == ['S3: "Launch on 5 March 2027" gives 5 March 2027, after the end date 2 March 2027 '
                     "(5 January 2027 plus 8 weeks)."]


def test_words_starting_with_d_do_not_break_date_parsing() -> None:
    """Regression: "Start date: 5 January 2027" raised ValueError (the word "date" was read as a date)."""
    assert parse_date("Start date: 5 January 2027") == date(2027, 1, 5)
    assert full_dates("Due date: 10 December 2026, decided on 3 December 2026.") == [
        date(2026, 12, 10), date(2026, 12, 3)]
    assert parse_date("Deadline to be decided") is None


# --------------------------------------------------------------------------- reliability


def test_empty_paragraphs_and_null_bullets_are_dropped_instead_of_failing_the_reply() -> None:
    content = DraftSection.model_validate({"id": "S1", "paragraphs": ["", "   ", "Text."], "items": [None]})

    assert content.paragraphs == ["Text."] and content.items == []


def test_extra_fields_in_a_drafted_section_are_ignored_instead_of_retried() -> None:
    content = DraftSection.model_validate({"id": "S1", "heading": "Repeated heading", "paragraphs": ["Text."]})

    assert content.paragraphs == ["Text."]


class _RecordingCompletions:
    """Stands in for the SDK's `chat.completions.with_raw_response` (headers plus a parsed reply)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.with_raw_response = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(content="{}")
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                                   usage=SimpleNamespace(total_tokens=5))
        return SimpleNamespace(headers={}, parse=lambda: response)


def _sent_arguments(temperature: float | None) -> dict:
    transport = GroqTransport("test-key", "test-model", "low", temperature=temperature)
    completions = _RecordingCompletions()
    transport._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    transport.complete([{"role": "user", "content": "hi"}], max_completion_tokens=10, timeout_s=5)
    return completions.calls[0]


def test_temperature_is_unset_by_default_and_sent_only_when_set() -> None:
    assert Settings(_env_file=None).llm_temperature is None
    assert "temperature" not in _sent_arguments(None)
    assert _sent_arguments(0.2)["temperature"] == 0.2
