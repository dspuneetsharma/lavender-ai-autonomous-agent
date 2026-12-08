"""Completeness after revision: the only content check that can fail the run (a requested item missing)."""

from app.grounding import check_completeness
from app.schemas import Analysis, Item, Section


def _analysis(missing: bool = False, requested: bool = True) -> Analysis:
    return Analysis.model_validate({
        "is_document_request": True, "title": "Plan", "document_type": "project plan", "category": "planning",
        "requested_items": [{"id": "R1", "description": "Budget"}] if requested else [],
        "missing_info": [{"item_id": "R1", "detail": "No budget given"}] if missing else [],
    })


FULL = Section(id="S1", heading="Overview", paragraphs=["Two phases."], required=False)
EMPTY_REQUIRED = Section(id="S2", heading="Budget", covers=["R1"])


def test_an_empty_required_section_with_missing_info_gets_a_note_and_makes_the_run_partial() -> None:
    result = check_completeness([FULL, EMPTY_REQUIRED], _analysis(missing=True))

    assert result.failures == []
    assert result.sections[1].missing_source_note == (
        "No information for 'Budget' was provided in the request — to be confirmed.")
    assert result.partial_reasons == ["'Budget' had no source facts in the request."]


def test_an_empty_required_section_without_missing_info_fails() -> None:
    result = check_completeness([FULL, EMPTY_REQUIRED], _analysis())

    assert result.failures == ["Requested item R1 ('Budget') is still missing after review: 'Budget' is empty."]


def test_an_empty_optional_section_is_dropped_as_partial() -> None:
    result = check_completeness([FULL, Section(id="S2", heading="Notes", required=False),
                                 Section(id="S3", heading="Budget", covers=["R1"], items=[Item(text="₹40,000")])],
                                _analysis())

    assert [s.heading for s in result.sections] == ["Overview", "Budget"]
    assert result.partial_reasons == ["Optional section 'Notes' was removed."]


def test_with_no_requested_items_a_section_with_content_meets_the_request() -> None:
    result = check_completeness([FULL, Section(id="S2", heading="Phases", required=False)],
                                _analysis(requested=False))

    assert result.failures == []


def test_with_no_content_at_all_the_run_fails() -> None:
    result = check_completeness([Section(id="S1", heading="Phases", required=False)], _analysis(requested=False))

    assert result.failures == ["No section has content, so the request cannot be met."]
