"""Word output: a professional document (no labels or audit text), Open Questions, verified save, safe names."""

import pytest
from docx import Document

from app.docx_builder import (
    ASSUMPTIONS_HEADING,
    OPEN_QUESTIONS_HEADING,
    DocumentNotes,
    DocxRenderer,
    RenderError,
    _save_verified,
    build_document,
    is_safe_document_name,
)
from app.schemas import Analysis, ColumnLabels, Item, Section, Table


@pytest.fixture
def plan_analysis() -> Analysis:
    return Analysis(
        is_document_request=True,
        title="CRM Migration Plan",
        document_type="project plan",
        category="planning",
        requested_items=[{"id": "R1", "description": "Risks"}],
        missing_info=[{"item_id": "R1", "detail": "which risks matter most to the sales team?"}],
        assumptions=[{"id": "A1", "statement": "Migration runs over 8 weeks",
                      "rationale": "No timeline was given."}],
    )


@pytest.fixture
def plan_sections() -> list[Section]:
    timeline = Table(
        columns=ColumnLabels(text="Milestone", owner="Owner", due="Target"),
        rows=[
            Item(text="Data migration", owner="Priya", due="March 31"),
            Item(text="Pilot with sales team", due="Week 5", label="Proposed"),
        ],
    )
    return [
        Section(id="S1", heading="Overview", paragraphs=["This plan covers moving to the new CRM."]),
        Section(id="S2", heading="Timeline", table=timeline),
        Section(id="S3", heading="Risks", covers=["R1"],
                missing_source_note="No information for 'Risks' was provided in the request."),
    ]


def _headings(document) -> list[str]:
    return [p.text for p in document.paragraphs if p.style.name.startswith("Heading")]


def test_rendered_file_reads_like_a_professional_document(
    tmp_path, plan_analysis: Analysis, plan_sections: list[Section]
) -> None:
    name = DocxRenderer(tmp_path)(plan_analysis, plan_sections)

    document = Document(str(tmp_path / name))
    texts = [p.text for p in document.paragraphs if p.text]

    assert is_safe_document_name(name)
    assert name.endswith("-crm-migration-plan.docx")
    assert _headings(document) == ["Overview", "Timeline", "Risks", ASSUMPTIONS_HEADING, OPEN_QUESTIONS_HEADING]
    assert texts[0] == "CRM Migration Plan" and texts[1].startswith("Project plan · ")
    # Assumptions are plain sentences; what the user must supply is one short list at the end.
    assert texts[texts.index("Risks") + 1] == "To be confirmed (see Open Questions)."
    assert texts[texts.index(ASSUMPTIONS_HEADING) + 1] == "Migration runs over 8 weeks."
    assert texts[-1] == "Which risks matter most to the sales team?"
    # No label column, no label words, no legend, no audit text, no footer.
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows == [["Milestone", "Owner", "Target"], ["Data migration", "Priya", "March 31"],
                    ["Pilot with sales team", "", "Week 5"]]
    assert not any(word in text for text in texts for word in ("Proposed", "Basis", "Assumption A1", "labelled"))
    assert document.sections[0].footer.paragraphs[0].text == ""


def test_conflicts_join_a_drafted_open_questions_section_instead_of_a_second_one(
    plan_analysis: Analysis, plan_sections: list[Section]
) -> None:
    drafted = Section(id="S4", heading="Open Questions", items=[Item(text="Who signs off the cut-over?")])
    notes = DocumentNotes(conflicts=("Phase 2 starts before Phase 1 ends.",))

    document = build_document(plan_analysis, [*plan_sections, drafted], notes)
    texts = [p.text for p in document.paragraphs if p.text]

    assert _headings(document).count(OPEN_QUESTIONS_HEADING) == 1
    assert _headings(document)[-1] == ASSUMPTIONS_HEADING
    start = texts.index(OPEN_QUESTIONS_HEADING)
    assert texts[start + 1:start + 4] == ["Who signs off the cut-over?",
                                          "Phase 2 starts before Phase 1 ends. Please confirm the dates.",
                                          "Which risks matter most to the sales team?"]


def test_no_assumptions_and_nothing_open_means_neither_section(plan_analysis: Analysis) -> None:
    analysis = plan_analysis.model_copy(update={"assumptions": [], "missing_info": []})

    document = build_document(analysis, [Section(id="S1", heading="Overview", paragraphs=["Move to the new CRM."])])

    assert _headings(document) == ["Overview"]


def test_failed_verification_leaves_no_file_behind(
    tmp_path, plan_analysis: Analysis, plan_sections: list[Section]
) -> None:
    document = build_document(plan_analysis, plan_sections)

    with pytest.raises(RenderError):
        _save_verified(document, tmp_path / "never.docx", plan_analysis.title, expected_headings=["Other"])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", [
    "../secret.docx",
    "..\\x.docx",
    "a.docx",
    f"{'a' * 32}-ok.docx.exe",
    f"{'A' * 32}-x.docx",
])
def test_unsafe_document_names_are_rejected(name: str) -> None:
    assert not is_safe_document_name(name)


def test_value_that_repeats_the_owner_is_not_shown(plan_analysis: Analysis) -> None:
    # Seen live: a phase item rendered "Owner: Abhinav; ...; Value: Owner: Abhinav (Project Lead)".
    phase = Item(label="Proposed", text="Phase 1",
                 owner="Abhinav", value="Owner: Abhinav (Project Lead)")
    table = Table(columns=ColumnLabels(text="Phase"), rows=[phase])
    sections = [Section(id="S1", heading="Phases", items=[phase]),
                Section(id="S2", heading="Phase table", table=table)]

    document = build_document(plan_analysis, sections)

    assert not any("Value" in paragraph.text for paragraph in document.paragraphs)
    assert [cell.text for cell in document.tables[0].rows[0].cells] == ["Phase", "Owner"]


def test_table_hides_unused_columns_and_replaces_field_name_headers(plan_analysis: Analysis) -> None:
    # Seen live: the model labelled columns "text/owner/due/value" and the value column stayed empty.
    table = Table(
        columns=ColumnLabels(text="text", owner="owner", due="Deadline", value="value"),
        rows=[Item(text="Send the client list", owner="Arjun", due="24 Oct")],
    )
    sections = [Section(id="S1", heading="Action Items", table=table)]

    document = build_document(plan_analysis, sections)

    header = [cell.text for cell in document.tables[0].rows[0].cells]
    assert header == ["Item", "Owner", "Deadline"]


def _body(document) -> list[str]:
    """The body in order: paragraph text, or "<table>"."""
    return ["<table>" if child.tag.endswith("}tbl")
            else "".join(node.text or "" for node in child.iter() if node.tag.endswith("}t"))
            for child in document.element.body if not child.tag.endswith("}sectPr")]


def test_a_paragraph_ending_with_a_colon_is_printed_directly_before_its_table(plan_analysis: Analysis) -> None:
    # Seen live (8 Dec T1): "We propose the following timeline:" came before "The project runs for 8 weeks."
    table = Table(columns=ColumnLabels(text="Step", due="Week"), rows=[Item(text="Design", due="Weeks 1-2")])
    sections = [Section(id="S1", heading="Timeline", table=table,
                        paragraphs=["We propose the following timeline:", "The project runs for 8 weeks."])]

    body = _body(build_document(plan_analysis, sections))

    start = body.index("Timeline")
    assert body[start + 1:start + 4] == ["The project runs for 8 weeks.", "We propose the following timeline:",
                                         "<table>"]


def test_a_colon_paragraph_without_a_list_or_table_keeps_its_place(plan_analysis: Analysis) -> None:
    sections = [Section(id="S1", heading="Overview", paragraphs=["Two points matter:", "Speed and cost."])]

    body = _body(build_document(plan_analysis, sections))

    start = body.index("Overview")
    assert body[start + 1:start + 3] == ["Two points matter:", "Speed and cost."]
