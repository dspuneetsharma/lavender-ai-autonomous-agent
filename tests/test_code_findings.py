"""Code findings that start repairs, and the checks behind them (second December 2026 round).

1 code findings repair sections on their own (reviewer-flagged first) and never fail the run;
2 suggestions that restate the request become records, or are flagged when they add claims;
3 start date + duration gives an end date, and later dates make the run partial;
4 sentences describing the document or the task are flagged and removed;
5 reliability: empty paragraphs dropped, item types listed, temperature optional;
6 parse_date no longer crashes on words such as "date".
Every LLM reply is scripted, so these tests need no API key or network.
"""

from datetime import date
from types import SimpleNamespace
from typing import get_args

from app.agent.prompting import derived_facts_block
from app.config import Settings
from app.facts import derived_end_date, full_dates, parse_date
from app.grounding import ground_sections, late_dates, meta_sentences, remove_meta_sentences, restated_proposal_issues
from app.llm import GroqTransport
from app.schemas import Analysis, Item, ItemType, Section, SectionContent
from app.tools import CONTENT_RULES, ITEM_TYPES
from sample_data import ANALYSIS, NO_ISSUES, SUMMARY, TABLE, material_issue
from test_regressions_dec2026 import T1_REQUEST, T1_SECTIONS, T3_REQUEST, _proposal, _t1_analysis

BAD = "not json"
INVENTED = "The team reviewed launch readiness and agreed actions."
SUMMARY_WITH_CLAIM = {**SUMMARY, "paragraphs": [f"{SUMMARY['paragraphs'][0]} {INVENTED}"]}


def _t1_planning() -> Analysis:
    return Analysis.model_validate(_t1_analysis())


# --------------------------------------------------------------------------- 1: code findings start repairs


def test_a_code_finding_alone_repairs_the_section(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, SUMMARY_WITH_CLAIM, TABLE, NO_ISSUES, SUMMARY, NO_ISSUES])

    repair_prompt = run.fake.requests[4][-1]["content"]
    assert f'unsupported_fact: these sentences state things the request does not say: "{INVENTED}"' in repair_prompt
    assert run.result.response.status == "success"
    assert run.rendered[0][0].paragraphs == SUMMARY["paragraphs"]
    assert not any("removed a sentence" in warning for warning in run.result.response.warnings)


def test_a_failed_code_only_repair_keeps_the_section_and_code_removes_the_claim(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, SUMMARY_WITH_CLAIM, TABLE, NO_ISSUES, BAD, BAD, BAD])

    warnings = run.result.response.warnings
    assert run.result.http_status == 200
    assert run.result.response.status == "success"
    assert any("could not repair code findings; kept as written" in warning for warning in warnings)
    assert f"'Summary': removed a sentence not supported by the request: '{INVENTED}'" in warnings
    assert run.rendered[0][0].paragraphs == SUMMARY["paragraphs"]


def test_a_code_only_repair_that_the_verification_flags_is_reverted_not_failed(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, SUMMARY_WITH_CLAIM, TABLE, NO_ISSUES, SUMMARY, material_issue("T1")])

    warnings = run.result.response.warnings
    assert run.result.response.status == "success"
    assert "'Summary': repair of code findings caused a new issue; kept as written." in warnings
    assert f"'Summary': removed a sentence not supported by the request: '{INVENTED}'" in warnings


def test_reviewer_flagged_sections_take_the_repair_slots_before_code_only_ones(run_pipeline, settings) -> None:
    one_slot = settings.model_copy(update={"max_repair_sections": 1})

    run = run_pipeline(
        [ANALYSIS, SUMMARY_WITH_CLAIM, TABLE, material_issue("T2"), TABLE, NO_ISSUES], run_settings=one_slot
    )

    assert "Current section T2" in run.fake.requests[4][-1]["content"]
    assert len(run.fake.requests) == 6  # the code-only T1 got no repair slot
    assert run.result.response.status == "success"
    assert run.rendered[0][0].paragraphs == SUMMARY["paragraphs"]  # code's fallback removed the claim


def test_an_unlabelled_suggestion_still_unlabelled_after_repair_is_labelled_proposed(run_pipeline) -> None:
    retro = {"type": "task", "kind": "proposal", "text": "Hold a retrospective"}
    unlabelled = {**SUMMARY, "items": [*SUMMARY["items"], retro]}

    run = run_pipeline([ANALYSIS, unlabelled, TABLE, NO_ISSUES, unlabelled, NO_ISSUES])

    assert run.result.response.status == "success"
    assert "unlabelled_proposal" in run.fake.requests[4][-1]["content"]
    assert "'Summary': suggestion 'Hold a retrospective' had no label; labelled Proposed." in (
        run.result.response.warnings
    )
    assert [item.label for item in run.rendered[0][0].items] == [None, "Proposed"]


# --------------------------------------------------------------------------- 2: stated goals are records


def test_a_suggestion_that_restates_the_request_becomes_a_record() -> None:
    section = Section(task_id="T2", heading="Goals", covers=["R2"], items=[
        Item(type="point", kind="proposal", label="Proposed",
             text="Let students check book availability from their phones")])

    grounded = ground_sections([section], _t1_planning(), T1_REQUEST)

    item = grounded.sections[0].items[0]
    assert (item.kind, item.label) == ("record", None)
    assert item.source_quote == "Goal: let students check book availability from their phones."
    assert any("restates the request; shown as a record" in warning for warning in grounded.warnings)


def test_a_restated_goal_with_added_claims_is_flagged_and_a_real_suggestion_is_not() -> None:
    padded = "Let students check book availability from their phones, cutting staff workload and boosting reading"
    section = Section(task_id="T2", heading="Goals", covers=["R2"], items=[
        Item(type="point", kind="proposal", label="Proposed", text=padded),
        Item(type="action", kind="proposal", label="Proposed",
             text="Arrange a short onboarding workshop for the volunteers")])

    issues = restated_proposal_issues([section], T1_REQUEST)

    assert len(issues["T2"]) == 1
    assert issues["T2"][0].startswith(f'unsupported_fact: "{padded}" restates the request')


# --------------------------------------------------------------------------- 3: derived end date


def test_start_date_plus_duration_gives_the_end_date() -> None:
    derived = derived_end_date(T1_REQUEST)

    assert derived is not None
    assert (derived.start, derived.end) == (date(2027, 1, 5), date(2027, 3, 2))
    assert derived_facts_block(T1_REQUEST) == (
        "Derived from the request by code: 8 weeks from 5 January 2027 ends on 2 March 2027. "
        "Schedule nothing after 2 March 2027."
    )


def test_no_end_date_without_exactly_one_start_and_one_duration() -> None:
    assert derived_end_date(T3_REQUEST) is None
    assert derived_end_date("Start date: 5 January 2027. Review it within five working days or 2 weeks.") is None
    assert derived_facts_block(T3_REQUEST) is None


def test_only_dates_after_the_derived_end_are_late() -> None:
    section = Section(task_id="T3", heading="Timeline", covers=["R3"], items=[
        Item(type="task", kind="proposal", label="Proposed", text="Launch on 5 March 2027"),
        Item(type="task", kind="proposal", label="Proposed", text="Final review", due="2 March 2027")])

    late = late_dates([section], derived_end_date(T1_REQUEST))

    assert [(entry.text, entry.found) for entry in late] == [("Launch on 5 March 2027", date(2027, 3, 5))]


def test_a_date_after_the_end_makes_the_run_partial(run_pipeline, settings) -> None:
    no_repairs = settings.model_copy(update={"max_repair_sections": 0})
    sections = [*T1_SECTIONS]
    sections[2] = {"paragraphs": [], "items": [_proposal("Launch on 5 March 2027", "task")]}

    run = run_pipeline([_t1_analysis(), *sections, NO_ISSUES], request=T1_REQUEST, run_settings=no_repairs)

    response = run.result.response
    assert response.status == "partial"
    assert (
        "Date after the end derived from the request: 'Timeline': 'Launch on 5 March 2027' gives 5 March 2027, "
        "after the end date 2 March 2027 (5 January 2027 plus 8 weeks)." in response.warnings
    )


# --------------------------------------------------------------------------- 4: no meta text


def _paragraph_section(*sentences: str) -> Section:
    return Section(task_id="T1", heading="Background", covers=["R1"], paragraphs=[" ".join(sentences)])


def test_sentences_about_the_document_or_the_task_are_meta() -> None:
    flagged = [
        "This proposal outlines the plan for the library app.",
        "Define the project goals and scope.",
        "As requested, the budget is ₹40,000.",
    ]
    for sentence in flagged:
        assert meta_sentences([_paragraph_section(sentence)], {}, T1_REQUEST) == {"T1": [sentence]}, sentence


def test_a_sentence_mostly_copying_the_task_purpose_is_meta() -> None:
    purposes = {"T1": "Explain the current manual process and its main pain points"}
    sentence = "The current manual process has several pain points."

    assert meta_sentences([_paragraph_section(sentence)], purposes, T1_REQUEST) == {"T1": [sentence]}


def test_intros_and_sentences_about_the_subject_are_not_meta() -> None:
    allowed = [
        "The phases below are proposed.",
        "The following items are proposed for the pilot.",
        "Students define their own reading lists.",
        "Green Valley School needs a library book-tracking app.",
    ]
    purposes = {"T1": "Background"}
    for sentence in allowed:
        assert meta_sentences([_paragraph_section(sentence)], purposes, T1_REQUEST) == {}, sentence


def test_meta_sentences_are_removed_and_the_rest_is_kept() -> None:
    kept = "Green Valley School needs a library book-tracking app."
    meta = "This proposal outlines the plan for the library app."

    removal = remove_meta_sentences([_paragraph_section(meta, kept)], {}, T1_REQUEST)

    assert removal.sections[0].paragraphs == [kept]
    assert removal.removed == [("Background", meta)]


# --------------------------------------------------------------------------- 5: reliability


def test_empty_paragraphs_are_dropped_instead_of_failing_the_reply() -> None:
    content = SectionContent.model_validate({"paragraphs": ["", "   ", "Text."], "items": []})

    assert content.paragraphs == ["Text."]


def test_content_rules_list_exactly_the_schema_item_types() -> None:
    assert ITEM_TYPES.split(", ") == list(get_args(ItemType))
    assert f"Item type must be exactly one of: {ITEM_TYPES}" in CONTENT_RULES


class _RecordingCompletions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(content="{}")
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               usage=SimpleNamespace(total_tokens=5))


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


# --------------------------------------------------------------------------- 6: parse_date bug


def test_words_starting_with_d_do_not_break_date_parsing() -> None:
    """Regression: "Start date: 5 January 2027" raised ValueError (the word "date" was read as a date)."""
    assert parse_date("Start date: 5 January 2027") == date(2027, 1, 5)
    assert full_dates("Due date: 10 December 2026, decided on 3 December 2026.") == [
        date(2026, 12, 10), date(2026, 12, 3)]
    assert parse_date("Deadline to be decided") is None
