"""Regressions from the 7 Dec 2026 gpt-oss-120b live runs (T1 library proposal, T3 two-phase plan).

T3: a request with no requested items failed though sections had content, and a correct record that
quoted the request with words left out was removed. T1: owners written as "Project lead: Anita Rao",
"Potential: Potential ..." labels, lowercase item text. Every LLM reply is scripted (no API key needed).
"""

from pathlib import Path

from docx import Document

from app.docx_builder import DocxRenderer, build_document
from app.grounding import TO_BE_CONFIRMED, enforce_stated_facts, tidy_sections
from app.schemas import Analysis, ColumnLabels, Item, Section, Table
from sample_data import NO_CHANGES
from test_regressions_dec2026 import T2_REQUEST, T3_PHASES, T3_REQUEST

N1_REQUEST = (Path(__file__).parent.parent / "samples/01-meeting-minutes-request.txt").read_text(encoding="utf-8")
CONFLICT = "Phase 2 starts on 1 March 2027, but it depends on Phase 1, which ends on 15 March 2027."
DEPENDS = "Phase 2 depends on Phase 1 being finished."


def _planning() -> Analysis:
    return Analysis(is_document_request=True, title="Plan", document_type="project plan", category="planning")


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


def _rows(*rows: Item) -> Section:
    return Section(id="S1", heading="Actions", table=Table(columns=ColumnLabels(text="Action"), rows=list(rows)))


# --------------------------------------------------------------------------- T3


def test_t3_live_shape_succeeds_as_partial_with_the_conflict_as_an_open_question(run_pipeline, settings) -> None:
    """The 120b analyzer listed no requested items, so every section was optional; the run failed."""
    analysis = {
        "is_document_request": True, "title": "Two-Phase Project Plan", "document_type": "project plan",
        "category": "planning", "schedule": T3_PHASES, "requested_items": [],
        "outline": [{"title": "Project Overview"}, {"title": "Phases and Timeline"}],
    }
    draft = {"sections": [
        {"id": "S1", "paragraphs": ["The project plan has two phases."]},
        {"id": "S2", "paragraphs": ["Phase 2 starts on 1 March 2027."],
         "items": [{"text": "Phase 1 runs from 1 February 2027 to 15 March 2027"}, {"text": DEPENDS}]},
    ]}

    run = run_pipeline([analysis, draft, NO_CHANGES], request=T3_REQUEST, renderer=DocxRenderer(settings.output_dir))

    assert run.result.http_status == 200
    assert run.result.response.status == "partial"
    lines = _lines(settings.output_dir / run.result.document_name)
    assert lines[-2:] == ["[Heading 1] Open Questions", f"[List Bullet] {CONFLICT} Please confirm the dates."]
    assert f"[List Bullet] {DEPENDS}" in lines  # a correct restatement is kept unchanged


def test_correct_restatements_with_words_left_out_are_never_changed() -> None:
    sections, warnings = enforce_stated_facts([Section(id="S1", heading="Plan", items=[Item(text=DEPENDS)])],
                                              T3_REQUEST)

    assert sections[0].items == [Item(text=DEPENDS)] and warnings == []


# --------------------------------------------------------------------------- owners


def test_a_role_prefix_is_removed_from_an_owner() -> None:
    step = Item(text="Week 1 kickoff", owner="Project lead: Anita Rao", due="5 January 2027", label="Proposed")

    tidied = tidy_sections([_rows(step)])[0].table.rows[0]

    assert (tidied.label, tidied.owner) == ("Proposed", "Anita Rao")


def test_owners_named_in_the_request_are_kept() -> None:
    rahul = Item(text="Rahul to fix the login bug", owner="Rahul", due="10 December 2026")
    nikita = Item(text="Nikita will complete integration testing", owner="Nikita (Engineering Lead)",
                  due="5 November")

    assert enforce_stated_facts([_rows(rahul)], T2_REQUEST) == ([_rows(rahul)], [])
    assert enforce_stated_facts([_rows(nikita)], N1_REQUEST) == ([_rows(nikita)], [])


def test_an_owner_the_request_never_names_is_to_be_confirmed() -> None:
    action = Item(text="Rahul to fix the login bug", owner="Karan", due="To be confirmed")

    sections, _ = enforce_stated_facts([_rows(action)], T2_REQUEST)

    assert (sections[0].table.rows[0].owner, sections[0].table.rows[0].due) == (TO_BE_CONFIRMED, TO_BE_CONFIRMED)


# --------------------------------------------------------------------------- rendering


def test_a_repeated_label_word_is_dropped_and_item_text_is_capitalised() -> None:
    risks = Section(id="S1", heading="Risks", items=[
        Item(text="Potential budget overruns if costs rise", label="Potential"),
        Item(text="Potentially slow uptake by students", label="Potential"),
        Item(text="move the launch to January 2027"),
        Item(text="iPhone support for students"),
    ])
    table = _rows(Item(text="fix the login bug", owner="Rahul"))

    document = build_document(_planning(), [risks, table])
    lines = [p.text for p in document.paragraphs]
    cells = [cell.text for row in document.tables[0].rows for cell in row.cells]

    assert "Budget overruns if costs rise" in lines  # the label word is dropped, never printed
    assert "Potentially slow uptake by students" in lines
    assert "Move the launch to January 2027" in lines
    assert "iPhone support for students" in lines
    assert "Fix the login bug" in cells
