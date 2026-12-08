"""Regressions from the 8 Dec phase-5 live runs (N2 feedback pilot, S04 document migration plan).

1. Repetition: Open Questions repeated a requested decisions section (S04) and assumptions were restated in
   the approach (N2). The Assumptions and Open Questions sections are now built before the review, which
   sees the whole document and removes repeats; code never re-adds what it removed.
2. Clutter: suggested rows in a section already presented as a proposal carried "(to be confirmed)".
3. N2 roles: the draft wrote "TBC" owners where the request asked for suggested roles.
4. Analyze ids: covers / missing_info item_id that were names, not R ids, cost a retry.
Every LLM reply is scripted, so these tests need no API key.
"""

import logging

from docx import Document

from app.agent.planner import ANALYZE_STEP, build_plan
from app.agent.prompting import STYLE_GUIDE
from app.docx_builder import DocxRenderer
from app.grounding import enforce_stated_facts, tidy_sections
from app.schemas import Analysis, ColumnLabels, Item, Section, Table
from sample_data import NO_CHANGES, revision

S04_REQUEST = (
    "Create a project plan for moving our team's shared documents from personal drives to one common shared "
    "folder. Management wants it finished within two weeks, but IT says a proper access review alone usually "
    "takes three weeks, and the review must not be skipped. There is no extra budget. Abhinav leads the "
    "project; the number of documents, the storage tool and IT's availability are not yet known. Suggest a "
    "realistic way to handle the timeline conflict, propose three phases with suggested owner roles, include "
    "two risks with mitigations, and list the decisions management must confirm. Do not invent confirmed "
    "dates, tool approvals or staff availability."
)
STORAGE_QUESTION = "Which storage tool will be used for the common shared folder?"
COUNT_QUESTION = "What is the total number of documents to be migrated?"
IT_QUESTION = "When is IT available for the access review?"


def _s04_analysis(**updates) -> dict:
    analysis = {
        "is_document_request": True, "title": "Shared Documents Migration Plan", "document_type": "project plan",
        "category": "planning",
        "requested_items": [{"id": "R1", "description": "Three phases with suggested owner roles"},
                            {"id": "R2", "description": "Decisions management must confirm"}],
        "missing_info": [{"item_id": "R2", "detail": STORAGE_QUESTION}, {"item_id": "R2", "detail": COUNT_QUESTION},
                         {"item_id": "R1", "detail": IT_QUESTION}],
        "assumptions": [{"id": "A1", "statement": "Existing storage licences are used",
                         "rationale": "There is no extra budget."}],
        "outline": [{"title": "Proposed Phases", "covers": ["R1"], "table": True},
                    {"title": "Management Decisions", "covers": ["R2"]}],
    }
    return {**analysis, **updates}


S04_DRAFT = {"sections": [
    {"id": "S1", "paragraphs": ["We propose the following three phases:"], "table": {
        "columns": {"text": "Phase", "owner": "Owner", "due": "Timeline"},
        "rows": [{"text": "Inventory and folder setup", "owner": "Abhinav", "due": "Week 1", "label": "Proposed"},
                 {"text": "Access review", "owner": "IT team", "due": "Weeks 1-3", "label": "Proposed"}]}},
    {"id": "S2", "paragraphs": ["Management must confirm:"],
     "items": [{"text": "The storage tool for the shared folder"}, {"text": "The number of documents"}]},
]}


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


def _run(run_pipeline, settings, revised: dict, analysis: dict | None = None, draft: dict = S04_DRAFT):
    run = run_pipeline([analysis or _s04_analysis(), draft, revised], request=S04_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))
    return run, _lines(settings.output_dir / run.result.document_name)


# --------------------------------------------------------------------------- 1: repetition


def test_the_review_sees_assumptions_and_open_questions_as_the_reader_will(run_pipeline, settings) -> None:
    run, _ = _run(run_pipeline, settings, NO_CHANGES)

    revise_prompt = run.fake.requests[2][-1]["content"]
    assert '{"id":"S3","heading":"Assumptions","items":[{"text":"Existing storage licences are used."}]}' in revise_prompt
    assert f'"heading":"Open Questions","items":[{{"text":"{STORAGE_QUESTION}"}}' in revise_prompt
    assert '"assumptions"' not in revise_prompt.split("Draft:")[0]  # not also in the brief


def test_an_open_question_the_review_removes_as_a_repeat_is_not_re_added(run_pipeline, settings) -> None:
    kept = revision({"id": "S4", "items": [{"text": IT_QUESTION}]},
                    changes=("Removed open questions already listed under Management Decisions",))

    run, lines = _run(run_pipeline, settings, kept)

    questions = lines[lines.index("[Heading 1] Open Questions") + 1:]
    assert questions == [f"[List Bullet] {IT_QUESTION}"]
    assert run.result.response.status == "success"


def test_the_review_may_remove_every_open_question_without_a_partial_run(run_pipeline, settings) -> None:
    analysis = _s04_analysis(missing_info=[{"item_id": "R2", "detail": STORAGE_QUESTION}])

    run, lines = _run(run_pipeline, settings, revision({"id": "S4"}), analysis)

    assert "[Heading 1] Open Questions" not in lines
    assert run.result.response.status == "success"
    assert not run.result.response.warnings


def test_a_field_left_to_be_confirmed_after_the_review_still_becomes_a_question(run_pipeline, settings) -> None:
    unowned = revision({"id": "S1", "paragraphs": ["We propose the following three phases:"], "table": {
        "columns": {"text": "Phase", "owner": "Owner"},
        "rows": [{"text": "Inventory and folder setup", "owner": "To be confirmed", "label": "Proposed"}]}})

    _, lines = _run(run_pipeline, settings, unowned, _s04_analysis(missing_info=[]))

    assert lines[-2:] == ["[Heading 1] Open Questions",
                          "[List Bullet] Who will own “Inventory and folder setup”?"]


# --------------------------------------------------------------------------- 2: clutter

PROPOSED_PHASES = Section(id="S1", heading="Phases", paragraphs=["We propose the following phases:"], table=Table(
    columns=ColumnLabels(text="Phase", owner="Owner", due="Timeline"),
    rows=[Item(text="Inventory", owner="Abhinav", due="Week 1 (to be confirmed)", label="Proposed"),
          Item(text="Access review (to be confirmed)", owner="IT team", due="Weeks 1–3 (TBC)", label="Proposed")]))


def test_a_suggested_row_in_a_proposal_section_loses_the_to_be_confirmed_clutter() -> None:
    rows = tidy_sections([PROPOSED_PHASES])[0].table.rows

    assert [(r.text, r.due) for r in rows] == [("Inventory", "Week 1"), ("Access review", "Weeks 1–3")]


def test_unlabelled_rows_and_rows_outside_a_proposal_keep_their_marks() -> None:
    plain = PROPOSED_PHASES.model_copy(update={"paragraphs": ["The phases are:"]})
    unlabelled = PROPOSED_PHASES.model_copy(update={"table": PROPOSED_PHASES.table.model_copy(update={
        "rows": [Item(text="Inventory", due="Week 1 (to be confirmed)")]})})

    assert tidy_sections([plain])[0].table.rows[0].due == "Week 1 (to be confirmed)"
    assert tidy_sections([unlabelled])[0].table.rows[0].due == "Week 1 (to be confirmed)"


def test_open_questions_are_never_marked() -> None:
    questions = Section(id="S3", heading="Open Questions", kind="questions", required=False,
                        items=[Item(text="Should Omar review the 3 vendor quotes?")])

    marked, warnings = enforce_stated_facts([questions], "Plan the vendor review.")

    assert marked[0].items[0].text == "Should Omar review the 3 vendor quotes?" and warnings == []


# --------------------------------------------------------------------------- 3: N2 suggested roles


def test_a_suggested_role_is_a_suggestion_not_missing_info_or_to_be_confirmed() -> None:
    assert 'a suggested role ("Survey lead") or a risk is a suggestion, not missing info' in ANALYZE_STEP
    assert "Only named people may not be invented" in STYLE_GUIDE
    assert "When the request asks for suggested roles or names no owner, suggest a role." in STYLE_GUIDE
    assert 'never add "(to be confirmed)" to it' in STYLE_GUIDE


def test_the_review_is_told_requested_roles_are_roles(run_pipeline, settings) -> None:
    run, _ = _run(run_pipeline, settings, NO_CHANGES)

    assert 'requested suggested roles are roles such as "Survey lead", not "To be confirmed"' in (
        run.fake.requests[2][-1]["content"])


def test_the_analysis_is_written_to_the_app_log(run_pipeline, settings, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="app.agent"):
        _run(run_pipeline, settings, NO_CHANGES)

    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Analysis: ")]
    assert logged and f"R2: {STORAGE_QUESTION}" in logged[0]


# --------------------------------------------------------------------------- 4: analyze ids


def test_wrong_ids_are_sent_back_with_the_valid_ones(run_pipeline, settings) -> None:
    wrong = _s04_analysis(outline=[{"title": "Proposed Phases", "covers": ["Phases"], "table": True},
                                   {"title": "Management Decisions", "covers": ["R2"]}],
                          missing_info=[{"item_id": "storage tool", "detail": STORAGE_QUESTION}])

    run, _ = _run_with_retry(run_pipeline, settings, wrong)

    feedback = run.fake.requests[1][-1]["content"]
    assert "Phases, storage tool are not (the only valid ids are R1, R2)" in feedback
    assert "covers, written as its id exactly (R1, R2, ...), never a name" in run.fake.requests[0][-1]["content"]


def test_with_no_requested_items_the_feedback_says_covers_stay_empty() -> None:
    from app.agent.planner import outline_problems
    from app.config import Settings

    analysis = Analysis.model_validate(_s04_analysis(requested_items=[], missing_info=[], outline=[
        {"title": "Overview", "covers": ["Phase 1"]}, {"title": "Phases", "covers": []}]))

    problems = outline_problems(analysis, Settings(_env_file=None))

    assert any("Phase 1 is not (there are no requested items, so leave them empty)" in p for p in problems)


def test_a_wrong_id_left_after_the_retry_is_dropped_from_the_plan() -> None:
    analysis = Analysis.model_validate(_s04_analysis(outline=[
        {"title": "Proposed Phases", "covers": ["R1", "Phases"]}, {"title": "Management Decisions", "covers": ["R2"]}]))

    assert build_plan(analysis).sections[0].covers == ["R1"]


def _run_with_retry(run_pipeline, settings, wrong: dict):
    run = run_pipeline([wrong, _s04_analysis(), S04_DRAFT, NO_CHANGES], request=S04_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))
    return run, _lines(settings.output_dir / run.result.document_name)


# --------------------------------------------------------------------------- 5: S04 analyze returned "title": null


def test_title_and_document_type_are_required_strings_in_the_strict_schema() -> None:
    import pytest

    from app.llm import strict_json_schema

    schema = strict_json_schema(Analysis)
    for name in ("title", "document_type"):
        assert schema["properties"][name]["type"] == "string" and "anyOf" not in schema["properties"][name]
        assert name in schema["required"]
    with pytest.raises(ValueError, match="document requests must set: title"):
        Analysis.model_validate(_s04_analysis(title=" "))
    assert Analysis.model_validate({"is_document_request": False, "refusal_reason": "Not a document."}).title == ""


def test_a_non_document_request_reports_no_title(run_pipeline) -> None:
    run = run_pipeline([{"is_document_request": False, "refusal_reason": "This is a cooking question.",
                         "title": "", "document_type": ""}], request="How do I bake bread?")

    assert run.result.response.title is None


# --------------------------------------------------------------------------- 6: S04 timeline logic, N2 items


def test_analyze_treats_a_section_count_as_layout_and_a_conflict_as_an_item() -> None:
    assert '"Group the content into three sections" is a layout instruction, not three items.' in ANALYZE_STEP
    assert "one item is an honest resolution: extend the timeline, or name what has to give." in ANALYZE_STEP


def test_the_review_checks_dependencies_and_unsolved_conflicts(run_pipeline, settings) -> None:
    run, _ = _run(run_pipeline, settings, NO_CHANGES)

    revise_prompt = run.fake.requests[2][-1]["content"]
    assert "A schedule never puts a step before something it depends on has finished" in revise_prompt
    assert "never claims a conflict is solved when it isn't: say what has to give." in revise_prompt


# --------------------------------------------------------------------------- 7: review JSON rejected by Groq (S04)


def test_the_worked_example_writes_every_key() -> None:
    import json

    from app.agent.prompting import EXAMPLE
    from app.schemas import Draft

    example = json.loads(EXAMPLE.split("Write every key; use [] or null when empty:\n", 1)[1])
    Draft.model_validate(example)
    for section in example["sections"]:
        assert set(section) == {"id", "paragraphs", "items", "table"}
        if section["table"]:
            assert set(section["table"]["columns"]) == {"text", "owner", "due", "value"}
            assert all(set(row) == {"text", "label", "owner", "due", "value"} for row in section["table"]["rows"])


def test_the_review_asks_for_every_key_and_an_empty_items_list(run_pipeline, settings) -> None:
    run, _ = _run(run_pipeline, settings, NO_CHANGES)

    revise_prompt = run.fake.requests[2][-1]["content"]
    assert "write every key, using [] or null when empty" in revise_prompt
    assert "return it with an empty items list if every entry was a repeat" in revise_prompt


def test_a_review_reply_groq_rejected_but_our_schema_accepts_is_used(run_pipeline, settings) -> None:
    from app.llm import ProviderError

    # Like the 8 Dec S04 rejections: the section leaves out "items" and "table", which have defaults here.
    reply = '{"changes": ["Removed repeats"], "sections": [{"id": "S2", "paragraphs": ["Management must confirm:"]}]}'
    rejected = ProviderError("the model produced invalid JSON", retryable=True, failed_generation=reply)

    run, lines = _run(run_pipeline, settings, rejected)

    usage = run.result.response.usage
    assert run.result.response.status == "success"
    assert (usage.llm_calls, usage.failed_attempts) == (3, 0)
    assert lines[lines.index("[Heading 1] Management Decisions") + 1] == "[Normal] Management must confirm:"
