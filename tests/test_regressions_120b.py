"""Regressions from the 7 Dec 2026 gpt-oss-120b live runs (T1 library proposal, T3 two-phase plan).

T3: a request with no requested items failed though sections had content, and a record that quoted the
request with words left out was removed. T1: owners written as "Project lead: Anita Rao", "Potential:
Potential ..." labels, "To be confirmed" owner/due on a budget figure, lowercase item text.
Every LLM reply is scripted, so these tests need no API key or network.
"""

from pathlib import Path

from docx import Document

from app.docx_builder import DocxRenderer, build_document
from app.grounding import check_completeness, ground_sections
from app.schemas import Analysis, ColumnLabels, Item, Section, Table
from sample_data import NO_ISSUES
from test_regressions_dec2026 import T1_REQUEST, T2_REQUEST, T3_PHASES, T3_REQUEST

N1_REQUEST = (Path(__file__).parent.parent / "samples/01-meeting-minutes-request.txt").read_text(encoding="utf-8")
CONFLICT = "Phase 2 starts on 1 March 2027, but it depends on Phase 1, which ends on 15 March 2027."
DEPENDS = "Phase 2 depends on Phase 1 being finished."


def _planning(**updates) -> Analysis:
    return Analysis.model_validate({"is_document_request": True, "title": "Plan", "document_type": "project plan",
                                    "category": "planning", **updates})


def _minutes() -> Analysis:
    return Analysis(is_document_request=True, title="Minutes", document_type="meeting minutes", category="record")


def _record(text: str, item_type: str = "milestone", **fields) -> Item:
    return Item(type=item_type, kind="record", text=text, source_quote=fields.pop("source_quote", text), **fields)


def _ground(item: Item, analysis: Analysis, request: str, heading: str = "Plan") -> tuple[list[Item], list[str]]:
    grounded = ground_sections([Section(task_id="T1", heading=heading, items=[item])], analysis, request)
    return grounded.sections[0].items, grounded.warnings


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


# --------------------------------------------------------------------------- T3: no requested items


def test_with_no_requested_items_a_section_with_content_meets_the_request() -> None:
    kept = Section(task_id="T1", heading="Overview", paragraphs=["Two phases."], required=False)
    emptied = Section(task_id="T2", heading="Phases", required=False)

    result = check_completeness([kept, emptied], set(), _planning())

    assert result.failures == []
    assert [section.heading for section in result.sections] == ["Overview"]


def test_with_no_requested_items_and_no_content_the_run_still_fails() -> None:
    emptied = Section(task_id="T1", heading="Phases", required=False)

    result = check_completeness([emptied], set(), _planning())

    assert result.failures == ["No required section kept substantive content, so the request cannot be met."]


def test_t3_live_shape_succeeds_as_partial_with_the_conflict_at_the_top(run_pipeline, settings) -> None:
    """The 120b analyzer listed no requested items, so both tasks were optional; the run failed."""
    analysis = {
        "is_document_request": True, "title": "Two-Phase Project Plan", "document_type": "project plan",
        "category": "planning", "schedule": T3_PHASES, "requested_items": [],
        "tasks": [
            {"id": "T1", "tool": "write_section", "title": "Project Overview", "purpose": "Overview"},
            {"id": "T2", "tool": "write_section", "title": "Phases and Timeline", "purpose": "Phases"},
        ],
    }
    overview = {"paragraphs": ["The project plan has two phases."], "items": []}
    phases = {"paragraphs": ["Phase 2 starts on 1 March 2027."], "items": [
        {"type": "milestone", "kind": "record", "text": "Phase 1 runs from 1 February 2027 to 15 March 2027",
         "source_quote": "Phase 1 runs from 1 February 2027 to 15 March 2027"},
        {"type": "point", "kind": "record", "text": DEPENDS, "source_quote": DEPENDS}]}

    run = run_pipeline([analysis, overview, phases, NO_ISSUES], request=T3_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))

    assert run.result.http_status == 200
    assert run.result.response.status == "partial"
    assert f"Conflict in the request: {CONFLICT}" in run.result.response.warnings
    lines = _lines(settings.output_dir / run.result.document_name)
    first_heading = next(i for i, line in enumerate(lines) if line.startswith("[Heading 1]"))
    assert f"[Normal] Conflict in the request — to be resolved: {CONFLICT}" in lines[:first_heading]
    assert f"[List Bullet] {DEPENDS}" in lines  # kept: its words are in order in one request sentence


# --------------------------------------------------------------------------- T3: quotes with words left out


def test_a_quote_with_words_left_out_in_order_within_one_sentence_is_supported() -> None:
    items, warnings = _ground(_record(DEPENDS), _planning(), T3_REQUEST)

    assert [item.text for item in items] == [DEPENDS]
    assert warnings == []


def test_reordered_negated_or_cross_clause_quotes_are_still_removed() -> None:
    for request, text in (
        (T3_REQUEST, "Phase 1 depends on Phase 2 being finished."),  # order changed
        (T3_REQUEST, "Phase 2 does not depend on Phase 1 being finished."),  # negation added
        (N1_REQUEST, "Abhinav deadline agreed"),  # "no deadline was agreed" with "no" left out
        (T3_REQUEST, "Phase 1 runs from 1 February 2027 and depends on Phase 1"),  # two sentences joined
    ):
        items, warnings = _ground(_record(text), _planning(), request)

        assert items == [], text
        assert warnings == [f"'Plan': removed milestone not in the request: '{text}'."], text


# --------------------------------------------------------------------------- T1: owners


def test_proposal_owners_stay_inside_the_labelled_suggestion_with_the_role_prefix_removed() -> None:
    step = Item(type="task", kind="proposal", label="Proposed", text="Week 1 kickoff",
                owner="Project lead: Anita Rao", due="5 January 2027")

    items, warnings = _ground(step, _t1_analysis(), T1_REQUEST, heading="Timeline")

    assert (items[0].kind, items[0].label, items[0].owner) == ("proposal", "Proposed", "Anita Rao")
    assert warnings == []


def test_a_record_owner_the_request_does_not_assign_is_shown_as_proposed() -> None:
    budget = _record("Budget: ₹40,000", "figure", value="₹40,000")
    approval = _record("Budget: ₹40,000", "action", owner="Anita Rao")

    items, warnings = _ground(approval, _t1_analysis(), T1_REQUEST, heading="Budget")

    assert items[0].owner == "Anita Rao (Proposed)"
    assert warnings == [
        "'Budget': owner 'Anita Rao' is not assigned to 'Budget: ₹40,000' in the request; shown as Proposed."
    ]
    assert _ground(budget, _t1_analysis(), T1_REQUEST)[0][0].owner is None


def test_record_owners_named_in_their_own_request_sentence_are_kept() -> None:
    rahul = _record("Rahul to fix the login bug", "action", owner="Rahul", due="10 December 2026")
    nikita = _record("Nikita will complete integration testing", "action", owner="Nikita (Engineering Lead)",
                     due="5 November")

    assert _ground(rahul, _minutes(), T2_REQUEST) == ([rahul], [])
    assert _ground(nikita, _minutes(), N1_REQUEST) == ([nikita], [])


# --------------------------------------------------------------------------- T1: fields that don't apply


def test_unstated_owner_and_due_on_a_budget_figure_or_a_risk_stay_empty() -> None:
    budget = _record("Budget allocated: ₹40,000", "figure", source_quote="Budget: ₹40,000",
                     owner="To be confirmed", due="Finance office")
    risk = Item(type="risk", kind="proposal", label="Potential", text="Volunteers may lack app experience",
                owner="To be confirmed", due="To be confirmed")

    items, warnings = _ground(budget, _t1_analysis(), T1_REQUEST, heading="Budget")
    assert (items[0].owner, items[0].due, warnings) == (None, None, [])
    items, _ = _ground(risk, _t1_analysis(), T1_REQUEST, heading="Risks")
    assert (items[0].owner, items[0].due) == (None, None)


def test_an_unstated_owner_on_an_action_is_still_to_be_confirmed() -> None:
    action = _record("Rahul to fix the login bug", "action", owner="Meera", due="To be confirmed")

    items, _ = _ground(action, _minutes(), T2_REQUEST)

    assert (items[0].owner, items[0].due) == ("Meera (Proposed)", "To be confirmed")


# --------------------------------------------------------------------------- rendering


def test_a_repeated_label_word_is_dropped_and_item_text_is_capitalised() -> None:
    risks = Section(task_id="T1", heading="Risks", items=[
        Item(type="risk", kind="proposal", label="Potential", text="Potential budget overruns if costs rise"),
        Item(type="risk", kind="proposal", label="Potential", text="Potentially slow uptake by students"),
        _record("move the launch to January 2027", "decision"),
        _record("iPhone support for students", "point"),
    ])
    table = Section(task_id="T2", heading="Actions", table=Table(columns=ColumnLabels(text="Action"), rows=[
        _record("fix the login bug", "action", owner="Rahul")]))

    lines = [p.text for p in build_document(_planning(), [risks, table]).paragraphs]
    cells = [cell.text for row in build_document(_planning(), [risks, table]).tables[0].rows for cell in row.cells]

    assert "Potential: Budget overruns if costs rise" in lines
    assert "Potential: Potentially slow uptake by students" in lines
    assert "Move the launch to January 2027" in lines
    assert "iPhone support for students" in lines
    assert "Fix the login bug" in cells


def _t1_analysis() -> Analysis:
    return _planning(title="Library Book-Tracking App Proposal")
