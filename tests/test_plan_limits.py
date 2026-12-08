"""Size limits: every call fits the per-call cap; a large draft is split in two, never one call per section.

These are offline estimates (characters / 4 + 10%); real token counts come only from live runs.
"""

from app.agent.drafter import draft_messages
from app.agent.planner import ANALYZE_STEP, build_plan
from app.agent.prompting import step_messages
from app.agent.review import MIN_REVISE_COMPLETION, revise, revise_messages
from app.config import Settings
from app.llm import RequestBudget, estimate_prompt_tokens
from app.schemas import Analysis, Draft, Revision, Section
from sample_data import ANALYSIS, MINUTES_REQUEST, NO_CHANGES, SUMMARY, TABLE

LONG_REQUEST = "Create a project plan for the office move. " + "The team needs a clear, safe and quiet move. " * 120


def test_defaults_fit_the_free_tier(settings: Settings, make_client) -> None:
    client, _ = make_client([])
    analyze = step_messages(LONG_REQUEST, ANALYZE_STEP.format(min_sections=2, max_sections=6))

    assert settings.per_call_token_cap <= settings.pacer_window_tokens == 8_000
    assert len(LONG_REQUEST) <= settings.max_request_chars
    assert client.worst_case_tokens(analyze, Analysis, settings.completion_tokens_analyze) <= settings.per_call_token_cap


def _six_sections() -> dict:
    return {**ANALYSIS, "outline": [{"title": f"Part {n}", "covers": ["R1", "R2"] if n == 1 else []}
                                    for n in range(1, 7)]}


def _cap_that_forces_a_split(settings: Settings, make_client) -> Settings:
    """A per-call cap with room for about 3,000 completion tokens: too little for the whole draft (4,000)."""
    client, _ = make_client([])
    analysis = Analysis.model_validate(_six_sections())
    whole = draft_messages(build_plan(analysis).sections, [], build_plan(analysis), analysis, MINUTES_REQUEST)
    prompt = client.worst_case_tokens(whole, Draft, 0)
    # The analyze prompt is a little longer than the draft prompt, so its cap shrinks too to fit.
    return settings.model_copy(update={"per_call_token_cap": prompt + 3_000, "completion_tokens_analyze": 2_000})


def test_a_draft_too_large_for_one_call_is_written_in_two_halves(run_pipeline, settings, make_client) -> None:
    small_cap = _cap_that_forces_a_split(settings, make_client)
    first = {"sections": [{"id": f"S{n}", "paragraphs": [f"Priya and Omar met on Monday, part {n}."]}
                          for n in (1, 2, 3)]}
    second = {"sections": [{"id": f"S{n}", "paragraphs": [f"Part {n} notes."]} for n in (4, 5, 6)]}

    run = run_pipeline([_six_sections(), first, second, NO_CHANGES], run_settings=small_cap)

    prompts = [request[-1]["content"] for request in run.fake.requests]
    assert "Write only sections S1, S2, S3 in one JSON reply" in prompts[1]
    assert "Write only sections S4, S5, S6 in one JSON reply" in prompts[2]
    assert "Sections already written" in prompts[2] and "part 1." in prompts[2]
    for request, cap in zip(run.fake.requests[1:3], run.fake.completion_caps[1:3]):
        assert cap < settings.completion_tokens_draft  # each half uses the room its prompt leaves
        assert estimate_prompt_tokens(request, small_cap) + cap <= small_cap.per_call_token_cap
    assert run.result.response.usage.llm_calls == 4
    assert [s.id for s in run.rendered[0]][:6] == ["S1", "S2", "S3", "S4", "S5", "S6"]


def test_a_normal_draft_is_one_call(run_pipeline) -> None:
    run = run_pipeline([ANALYSIS, {"sections": [SUMMARY, TABLE]}, NO_CHANGES])

    assert run.result.response.usage.llm_calls == 3
    assert "Write every section of the outline" in run.fake.requests[1][-1]["content"]


def test_revise_shrinks_its_completion_cap_to_fit_and_skips_when_nothing_fits(settings, make_client) -> None:
    analysis = Analysis.model_validate(ANALYSIS)
    plan = build_plan(analysis)
    long_text = "Priya and Omar met on Monday to review the launch plan in detail. " * 60
    sections = [Section(id="S1", heading="Summary", paragraphs=[long_text], covers=["R1"])]
    client, fake = make_client([NO_CHANGES])
    budget = RequestBudget.from_settings(settings)

    outcome = revise(sections, {}, plan, analysis, MINUTES_REQUEST, client, budget, settings)
    tight = settings.model_copy(update={"per_call_token_cap": 2_000})
    skipped = revise(sections, {}, plan, analysis, MINUTES_REQUEST, client, budget, tight)

    messages = revise_messages(sections, {}, plan, analysis, MINUTES_REQUEST)
    cap = fake.completion_caps[0]
    assert outcome.ran and MIN_REVISE_COMPLETION <= cap <= settings.completion_tokens_revise
    assert client.worst_case_tokens(messages, Revision, cap) <= settings.per_call_token_cap
    assert not skipped.ran and len(fake.requests) == 1  # the skipped review made no call
    assert skipped.warnings == ["The draft was too long to review in one call; it was kept as drafted."]
