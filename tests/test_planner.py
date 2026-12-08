"""Analyze step: outline checks fed back as one retry, code fixes, required flags, Assumptions folding.

Replaces the plan-validation, re-plan and merge tests: there are no tools, dependencies or re-plan call.
"""

import pytest

from app.agent.planner import build_plan, outline_problems
from app.config import Settings
from app.llm import Sampling
from app.schemas import Analysis
from sample_data import ANALYSIS, DRAFT, MINUTES_REQUEST, NO_CHANGES


def _analysis(outline: list[dict], assumptions: bool = False) -> Analysis:
    return Analysis.model_validate({
        **ANALYSIS,
        "outline": outline,
        "assumptions": ANALYSIS["assumptions"] if assumptions else [],
    })


def test_required_is_set_by_code_from_covers() -> None:
    plan = build_plan(_analysis([{"title": "Summary", "covers": ["R1"]},
                                 {"title": "Attendees"},
                                 {"title": "Actions", "covers": ["R2"], "table": True}]))

    assert [(s.id, s.required, s.table) for s in plan.sections] == [
        ("S1", True, False), ("S2", False, False), ("S3", True, True)]


def test_outline_problems_name_the_count_and_uncovered_items(settings: Settings) -> None:
    too_many = [{"title": f"Part {i}", "covers": ["R1"]} for i in range(settings.max_sections + 1)]

    assert outline_problems(_analysis(too_many), settings) == [
        f"the outline must have 2-6 sections besides an Assumptions section; it has 7",
        "requested items in no section's covers: R2",
    ]


def test_unknown_requested_item_ids_are_sent_back_listing_the_valid_ids(settings) -> None:
    analysis = _analysis([{"title": "Summary", "covers": ["R9"]}])  # validates: the planner checks ids

    problems = outline_problems(analysis, settings)

    valid = ", ".join(item.id for item in analysis.requested_items)
    assert f"R9 is not (the only valid ids are {valid})" in " ".join(problems)


def test_an_assumptions_section_is_folded_into_the_automatic_one_when_assumptions_exist() -> None:
    outline = [{"title": "Summary", "covers": ["R1"]}, {"title": "Planning Assumptions", "covers": ["R2"]}]

    folded = build_plan(_analysis(outline, assumptions=True))
    kept = build_plan(_analysis([*outline, {"title": "Risks and Assumptions"}], assumptions=True))

    assert [s.title for s in folded.sections] == ["Summary"] and folded.assumptions_cover == ["R2"]
    assert [s.title for s in kept.sections] == ["Summary", "Risks and Assumptions"]  # mixed title kept


def test_an_assumptions_section_without_assumptions_is_sent_back(settings: Settings) -> None:
    outline = [{"title": "Summary", "covers": ["R1"]}, {"title": "Assumptions", "covers": ["R2"]}]

    assert "an Assumptions section needs at least one entry in assumptions" in outline_problems(
        _analysis(outline), settings)


def test_a_requested_item_the_retry_still_misses_gets_its_own_section() -> None:
    plan = build_plan(_analysis([{"title": "Summary", "covers": ["R1"]}]))

    assert [(s.id, s.title, s.covers, s.required) for s in plan.sections] == [
        ("S1", "Summary", ["R1"], True), ("S2", "Action items table", ["R2"], True)]


def test_a_bad_outline_is_retried_once_with_the_problems(run_pipeline) -> None:
    bad = {**ANALYSIS, "outline": [ANALYSIS["outline"][0]]}  # misses R2

    run = run_pipeline([bad, ANALYSIS, DRAFT, NO_CHANGES])

    assert run.result.response.status == "success"
    assert "requested items in no section's covers: R2" in run.fake.requests[1][-1]["content"]
    assert len(run.fake.requests) == 4  # analyze, analyze retry, draft, revise


def test_analyze_uses_low_temperature_a_fixed_seed_and_low_reasoning(run_pipeline, settings: Settings) -> None:
    run = run_pipeline([ANALYSIS, DRAFT, NO_CHANGES])

    assert run.fake.samplings[0] == Sampling(temperature=0.2, seed=settings.analyze_seed, reasoning_effort="low")
    # Draft and revise keep the default temperature and reason more ("medium", one setting each).
    assert run.fake.samplings[1] == Sampling(reasoning_effort="medium")
    assert run.fake.samplings[2] == Sampling(reasoning_effort="medium")
    assert MINUTES_REQUEST in run.fake.requests[0][1]["content"]
