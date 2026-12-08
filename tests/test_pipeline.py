"""End-to-end pipeline behaviour with FakeLLM: analyze → draft → review and revise → code checks → render.

Offline tests prove the control flow, the prompts sent and the code rules. Whether the model writes good
content, and how long a real run takes, only live runs can show.
"""

import logging
import re
from typing import get_args

from docx import Document

from app.agent.prompting import STYLE_GUIDE, SYSTEM_PROMPT
from app.docx_builder import DocxRenderer, RenderError
from app.llm import RateLimited
from app.schemas import ProposalLabel
from sample_data import (
    ANALYSIS,
    DRAFT,
    INJECTION,
    MINUTES_REQUEST,
    NO_CHANGES,
    OFF_TOPIC,
    SUMMARY,
    TABLE,
    revision,
)

BAD = "not json"


def _step(run, step_id: str):
    return next(report for report in run.result.response.plan if report.id == step_id)


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


# --------------------------------------------------------------------------- screening


def test_injection_is_refused_with_zero_llm_calls(run_pipeline) -> None:
    run = run_pipeline([], request=INJECTION)

    assert run.result.http_status == 400
    assert run.fake.requests == []
    assert run.result.document_name is None


def test_off_topic_request_makes_exactly_one_call_and_no_document(run_pipeline) -> None:
    run = run_pipeline([OFF_TOPIC], request="What is the best way to cook pasta?")

    assert run.result.http_status == 422
    assert run.result.response.message == "Not a document request: This is a cooking question."
    assert len(run.fake.requests) == 1
    assert run.rendered == []


# --------------------------------------------------------------------------- success path


def test_success_makes_three_calls_analyze_draft_and_revise(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES])

    assert run.result.http_status == 200
    assert run.result.response.status == "success"
    assert run.result.response.usage.llm_calls == 3
    # The code-built Assumptions section comes last, after the planned sections.
    assert [s.heading for s in run.rendered[0]] == ["Summary", "Action Items", "Assumptions"]
    assert [(r.id, r.status) for r in run.result.response.plan] == [
        ("S1", "done"), ("S2", "done"), ("draft", "done"), ("revise", "done"), ("check", "done"),
        ("render", "done")]
    assert run.result.response.warnings == []


def test_every_call_starts_with_the_same_system_prompt_and_request(run_pipeline) -> None:
    """The shared prefix lets the provider's prompt cache serve it on the second and third call."""
    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES])

    prefixes = [request[:2] for request in run.fake.requests]
    assert prefixes[0] == prefixes[1] == prefixes[2]
    assert prefixes[0][0]["content"] == SYSTEM_PROMPT
    assert MINUTES_REQUEST in prefixes[0][1]["content"]
    steps = [request[2]["content"][:11] for request in run.fake.requests]
    assert steps == ["Step 1 of 3", "Step 2 of 3", "Step 3 of 3"]


def test_the_draft_call_sees_the_whole_outline(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES])
    prompt = run.fake.requests[1][-1]["content"]

    assert "Write every section of the outline in one JSON reply" in prompt
    assert '"outline":[{"id":"S1","title":"Summary","covers":["R1"],"table":false},' in prompt
    assert '{"id":"S2","title":"Action Items","covers":["R2"],"table":true}' in prompt


def test_style_guide_has_at_most_ten_rules_and_names_exactly_the_schema_labels() -> None:
    rules = re.findall(r"^\d+\. ", STYLE_GUIDE, flags=re.MULTILINE)
    named = set(re.findall(r'"(Proposed|Recommended|Potential|Illustrative|[A-Z][a-z]+)"', STYLE_GUIDE))

    assert len(rules) <= 10
    assert set(get_args(ProposalLabel)) <= named


# --------------------------------------------------------------------------- review and revise


def test_revise_gets_the_draft_and_code_notes_and_replaces_only_changed_sections(run_pipeline) -> None:
    invented = {**SUMMARY, "paragraphs": ["The launch slipped because the vendor missed three deliveries."]}
    fixed = {**SUMMARY, "paragraphs": ["Priya and Omar attended Monday's product sync."]}

    run = run_pipeline([ANALYSIS, {"sections": [invented, TABLE]}, revision(fixed)])
    prompt = run.fake.requests[2][-1]["content"]

    assert "Draft:\n" in prompt and "vendor missed three deliveries" in prompt
    assert '- S1: "The launch slipped because the vendor missed three deliveries." is mostly not in the ' \
           "request" in prompt  # a code note: advisory, nothing removed by code
    assert 'never mentions "Omar"' in prompt  # the request fact the draft dropped
    assert run.rendered[0][0].paragraphs == ["Priya and Omar attended Monday's product sync."]
    assert run.rendered[0][1].table.rows[0].owner == "Priya"  # untouched section kept as drafted
    assert _step(run, "revise").detail.endswith("sections changed: S1")


def test_a_failed_review_keeps_the_draft_and_makes_the_run_partial(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, BAD, BAD])

    assert run.result.http_status == 200
    assert run.result.response.status == "partial"
    assert run.rendered[0][0].paragraphs == SUMMARY["paragraphs"]
    assert any("review step could not run" in w for w in run.result.response.warnings)
    assert _step(run, "revise").status == "failed"


def test_a_section_id_the_draft_does_not_have_is_ignored(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, revision({"id": "S9", "paragraphs": ["Stray"]})])

    assert run.result.response.status == "success"
    assert "The review returned an unknown section S9; it was ignored." in run.result.response.warnings


def test_a_section_missing_from_the_draft_is_asked_for_once(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, {"sections": [SUMMARY]}, DRAFT, NO_CHANGES])

    assert "sections missing from the reply: S2" in run.fake.requests[2][-1]["content"]
    assert run.result.response.status == "success"


# --------------------------------------------------------------------------- hard rules end to end


def test_an_invented_date_in_an_unlabelled_item_is_marked_not_removed(run_pipeline) -> None:
    invented = {**SUMMARY, "items": [{"text": "Delay the launch to March 3"},
                                     {"text": "Hold a retrospective on 12 March"}]}

    run = run_pipeline([ANALYSIS, {"sections": [invented, TABLE]}, NO_CHANGES])
    items = run.rendered[0][0].items

    assert [(item.text, item.label) for item in items] == [
        ("Delay the launch to March 3", None),
        ("Hold a retrospective on 12 March (to be confirmed)", "Proposed")]
    assert run.result.response.status == "success"
    assert any("'12 March', which the request doesn't; marked to be confirmed" in w
               for w in run.result.response.warnings)


def test_a_required_section_still_empty_after_review_fails_with_no_link(run_pipeline) -> None:
    empty = {"id": "S2", "paragraphs": []}

    run = run_pipeline([ANALYSIS, {"sections": [SUMMARY, empty]}, NO_CHANGES])

    assert run.result.http_status == 502
    assert run.result.response.status == "failed"
    assert "R2 ('Action items table') is still missing after review" in run.result.response.message
    assert run.rendered == []


def test_an_empty_required_section_with_no_source_facts_gets_a_note_and_is_partial(run_pipeline) -> None:
    analysis = {**ANALYSIS, "missing_info": [{"item_id": "R2", "detail": "No actions were given"}]}

    run = run_pipeline([analysis, {"sections": [SUMMARY, {"id": "S2"}]}, NO_CHANGES])

    assert run.result.response.status == "partial"
    assert run.rendered[0][1].missing_source_note.startswith("No information for 'Action Items'")


def test_an_empty_optional_section_is_dropped_and_the_run_is_partial(run_pipeline) -> None:
    analysis = {**ANALYSIS, "outline": [*ANALYSIS["outline"], {"title": "Attendees"}]}

    run = run_pipeline([analysis, {"sections": [SUMMARY, TABLE, {"id": "S3"}]}, NO_CHANGES])

    assert run.result.response.status == "partial"
    assert [s.heading for s in run.rendered[0]] == ["Summary", "Action Items", "Assumptions"]
    assert _step(run, "S3").status == "skipped"


def test_a_planned_assumptions_section_is_not_rendered_twice(run_pipeline, settings) -> None:
    analysis = {**ANALYSIS, "requested_items": [*ANALYSIS["requested_items"],
                                                {"id": "R3", "description": "Assumptions"}],
                "outline": [*ANALYSIS["outline"], {"title": "Assumptions", "covers": ["R3"]}]}

    run = run_pipeline([analysis, DRAFT, NO_CHANGES], renderer=DocxRenderer(settings.output_dir))
    headings = [line for line in _lines(settings.output_dir / run.result.document_name)
                if line.startswith("[Heading 1]")]

    assert headings == ["[Heading 1] Summary", "[Heading 1] Action Items", "[Heading 1] Assumptions"]


# --------------------------------------------------------------------------- failures


def test_a_draft_that_cannot_be_produced_fails_the_run_with_no_link(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, BAD, BAD])

    assert run.result.http_status == 502
    assert run.result.response.message.startswith("Could not draft the document")
    assert _step(run, "draft").status == "failed"
    assert run.rendered == []


def test_daily_limit_mid_run_stops_with_429_and_a_clear_message(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, RateLimited(842.5, daily=True)])

    assert run.result.http_status == 429
    assert run.result.response.message.startswith("Today's free usage limit")
    assert run.rendered == []


def test_render_failure_returns_no_link(run_pipeline) -> None:
    def broken_renderer(*_args) -> str:
        raise RenderError("disk full")

    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES], renderer=broken_renderer)

    assert run.result.http_status == 502
    assert run.result.response.message == "Rendering the document failed: disk full"
    assert run.result.document_name is None


# --------------------------------------------------------------------------- 8 Dec live N1: Summary emptied by the review


def test_a_section_the_review_returns_empty_keeps_its_draft(run_pipeline, caplog) -> None:
    emptied = revision({"id": "S1"}, changes=("Removed the summary to avoid repetition",))

    with caplog.at_level(logging.INFO, logger="app.agent"):
        run = run_pipeline([ANALYSIS, DRAFT, emptied])

    assert run.result.response.status == "success"
    assert run.rendered[-1][0].items[0].text == "Delay the launch to March 3"  # the drafted Summary
    assert "The review returned 'Summary' empty; the drafted version was kept." in run.result.response.warnings
    messages = [record.getMessage() for record in caplog.records]
    assert "Revise: Removed the summary to avoid repetition" in messages


def test_the_review_is_told_never_to_empty_a_requested_section(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES])

    assert "Never empty or remove a requested section; a summary may briefly restate the key decisions." in (
        run.fake.requests[2][-1]["content"])


def test_code_notes_are_written_to_the_app_log(run_pipeline, caplog) -> None:
    invented = {"sections": [{**SUMMARY, "items": [{"text": "Omar will hire 4 contractors by 9 May"}]}, TABLE]}

    with caplog.at_level(logging.INFO, logger="app.agent"):
        run_pipeline([ANALYSIS, invented, NO_CHANGES])

    assert any(record.getMessage().startswith("Code note for S1: ") for record in caplog.records)
