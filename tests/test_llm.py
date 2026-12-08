"""LLM wrapper: strict structured outputs, retries with feedback, no resend on 413, pacing (provider headers
first, sliding window as fallback), deadline, token ceiling."""

import json
import logging
import math
from types import SimpleNamespace

import groq
import httpx
import pytest
from pydantic import BaseModel

from app.config import Settings
from app.llm import (
    BudgetExhausted,
    Completion,
    ContextTooLarge,
    DailyLimitReached,
    FakeLLM,
    GroqTransport,
    LLMCallFailed,
    LLMClient,
    ProviderError,
    RateLimited,
    RequestBudget,
    ProviderLimit,
    ResponseSchema,
    Sampling,
    TokenPacer,
    estimate_prompt_tokens,
    parse_reset_time,
    rate_limited_from,
    strict_json_schema,
)
from app.schemas import Analysis, Draft, Revision
from fakes import FakeClock

MESSAGES = [{"role": "system", "content": "You write titles."}, {"role": "user", "content": "Title please"}]
TRUNCATED = Completion(content='{"ti', finish_reason="length", total_tokens=2000)


class Title(BaseModel):
    title: str


def _client(replies: list[object], settings: Settings, clock: FakeClock) -> tuple[LLMClient, FakeLLM]:
    fake = FakeLLM(replies)
    pacer = TokenPacer(settings.pacer_window_tokens, settings.pacer_window_s, clock)
    return LLMClient(fake, pacer, settings, clock=clock, sleep=clock.sleep), fake


def _budget(settings: Settings, clock: FakeClock, deadline_s: float | None = None) -> RequestBudget:
    return RequestBudget(settings.request_token_ceiling, deadline_s or settings.request_deadline_s, clock)


def _ask(client: LLMClient, budget: RequestBudget, max_completion_tokens: int = 2000) -> Title:
    return client.chat_json(
        MESSAGES, Title, purpose="test", max_completion_tokens=max_completion_tokens, budget=budget
    )


def test_bad_json_is_retried_with_feedback_and_counted_in_the_ledger(settings, clock) -> None:
    client, fake = _client(["not json", {"title": "ok"}], settings, clock)
    budget = _budget(settings, clock)

    assert _ask(client, budget).title == "ok"
    assert [call.outcome for call in budget.calls] == ["invalid_output", "ok"]
    assert "rejected" in fake.requests[1][-1]["content"]


def test_truncated_output_is_a_failed_attempt(settings, clock) -> None:
    attempts = settings.llm_schema_retries + 1  # 2 by default: at most one retry per call
    client, _ = _client([TRUNCATED] * attempts, settings, clock)
    budget = _budget(settings, clock)

    with pytest.raises(LLMCallFailed, match="truncated"):
        _ask(client, budget)
    assert [call.outcome for call in budget.calls] == ["truncated"] * attempts


def test_check_problems_are_sent_back_once_then_the_last_reply_is_accepted(settings, clock) -> None:
    client, fake = _client([{"title": "a"}, {"title": "b"}], settings, clock)
    budget = _budget(settings, clock)

    result = client.chat_json(MESSAGES, Title, purpose="test", max_completion_tokens=500, budget=budget,
                              check=lambda reply: [f"title {reply.title} is too short"])

    assert result.title == "b"  # code handles what the retry did not fix
    assert "title a is too short" in fake.requests[1][-1]["content"]
    assert [call.outcome for call in budget.calls] == ["invalid_output", "ok"]  # the used reply is "ok"


def test_sampling_options_reach_the_transport(settings, clock) -> None:
    client, fake = _client([{"title": "a"}], settings, clock)

    client.chat_json(MESSAGES, Title, purpose="test", max_completion_tokens=500,
                     budget=_budget(settings, clock), sampling=Sampling(temperature=0.2, seed=7))

    assert fake.samplings == [Sampling(temperature=0.2, seed=7)]


def test_schema_is_sent_as_a_strict_response_format_not_as_prompt_text(settings, clock) -> None:
    client, fake = _client([{"title": "a"}], settings, clock)

    _ask(client, _budget(settings, clock))

    assert fake.requests[0] == MESSAGES  # the messages are unchanged, so every call shares its prefix
    schema = fake.response_schemas[0]
    assert schema.name == "Title"
    assert schema.schema == {"properties": {"title": {"type": "string"}}, "required": ["title"],
                             "type": "object", "additionalProperties": False}
    # The provider most likely counts the schema as prompt tokens, so the estimate still includes it.
    assert client.worst_case_tokens(MESSAGES, Title, 0) > estimate_prompt_tokens(MESSAGES, settings)


def _walk(node, found):
    """Every schema node (dicts), skipping the name maps under properties and $defs themselves."""
    if isinstance(node, list):
        for value in node:
            _walk(value, found)
    elif isinstance(node, dict):
        found.append(node)
        for key, value in node.items():
            children = value.values() if key in ("properties", "$defs") else [value]
            for child in children:
                _walk(child, found)
    return found


@pytest.mark.parametrize("model", [Analysis, Draft, Revision])
def test_strict_schemas_follow_groqs_strict_mode_rules(model) -> None:
    nodes = _walk(strict_json_schema(model), [])
    objects = [node for node in nodes if node.get("type") == "object"]
    allowed = {"type", "properties", "required", "additionalProperties", "items", "enum", "anyOf", "$ref", "$defs",
               "description"}

    assert objects
    for node in objects:
        assert node["additionalProperties"] is False
        assert node["required"] == list(node["properties"])  # every property required; nullable if optional
    assert all(set(node) <= allowed for node in nodes)
    assert all(set(node) == {"$ref"} for node in nodes if "$ref" in node)


def test_strict_shaped_replies_with_every_field_and_nulls_still_validate() -> None:
    draft = {"sections": [{"id": "S1", "paragraphs": ["Text."], "items": [{"text": "A point", "label": None}],
                           "table": None},
                          {"id": "S2", "paragraphs": [], "items": [],
                           "table": {"columns": {"text": "Risk", "owner": None, "due": None, "value": "Mitigation"},
                                     "rows": [{"text": "Delay", "label": "Potential", "owner": None, "due": None,
                                               "value": "Start early"}]}}]}
    analysis = {"is_document_request": True, "refusal_reason": None, "title": "Plan", "document_type": "plan",
                "category": "planning", "requested_items": [], "facts": [], "missing_info": [], "assumptions": [],
                "outline": [{"title": "Overview", "covers": [], "table": False}], "schedule": []}

    assert Draft.model_validate(draft).sections[1].table.rows[0].value == "Start early"
    assert Analysis.model_validate(analysis).outline[0].title == "Overview"
    assert Revision.model_validate({"changes": [], "sections": []}).sections == []


def test_groq_transport_requests_strict_structured_outputs(monkeypatch) -> None:
    sent = {}
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "a"}'), finish_reason="stop")],
        usage=None,
    )
    raw = SimpleNamespace(headers=httpx.Headers({}), parse=lambda: response)
    transport = GroqTransport(api_key="test-key", model="m", reasoning_effort="low")
    monkeypatch.setattr(transport._client.chat.completions.with_raw_response, "create",
                        lambda **kwargs: sent.update(kwargs) or raw)
    schema = ResponseSchema.of(Title)

    transport.complete(MESSAGES, 100, 5, response_schema=schema)

    assert sent["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "Title", "strict": True, "schema": schema.schema}}


def test_a_rejected_reply_is_logged_with_its_first_300_characters(settings, clock, caplog) -> None:
    client, _ = _client(["[" + "x" * 400, {"title": "ok"}], settings, clock)

    with caplog.at_level(logging.WARNING, logger="app.llm"):
        _ask(client, _budget(settings, clock))

    rejected = [r.getMessage() for r in caplog.records if "rejected" in r.getMessage()]
    assert len(rejected) == 1
    assert "reply began: '[" + "x" * 299 + "'" in rejected[0]


def test_context_too_large_from_the_provider_is_never_resent(settings, clock) -> None:
    client, fake = _client([ContextTooLarge("too large"), {"title": "never"}], settings, clock)
    budget = _budget(settings, clock)

    with pytest.raises(ContextTooLarge):
        _ask(client, budget)
    assert len(fake.requests) == 1
    assert budget.tokens_used == 0


def test_over_cap_call_is_not_sent_and_nothing_is_trimmed(settings, clock) -> None:
    client, fake = _client([{"title": "x"}], settings, clock)

    with pytest.raises(ContextTooLarge, match="context too large"):
        _ask(client, _budget(settings, clock), max_completion_tokens=settings.per_call_token_cap)
    assert fake.requests == []


def test_rate_limit_waits_for_retry_after_without_using_an_attempt(settings, clock) -> None:
    client, _ = _client([RateLimited(2.5), {"title": "ok"}], settings, clock)
    budget = _budget(settings, clock)

    assert _ask(client, budget).title == "ok"
    assert clock.sleeps == [2.5]
    assert budget.waited_s == 2.5  # reported as waiting time, not model time
    assert [call.outcome for call in budget.calls] == ["rate_limited", "ok"]


DAILY_LIMIT_TEXT = (
    "Rate limit reached for model `openai/gpt-oss-120b` in organization `org_x` service tier `on_demand` "
    "on tokens per day (TPD): Limit 200000, Used 199500, Requested 3200. Please try again in 14m2.5s."
)
MINUTE_LIMIT_TEXT = (
    "Rate limit reached for model `openai/gpt-oss-120b` on tokens per minute (TPM): Limit 8000, "
    "Used 7900, Requested 900. Please try again in 6.75s."
)


def _groq_429(message: str, retry_after: str | None = None) -> groq.RateLimitError:
    headers = {"retry-after": retry_after} if retry_after else {}
    response = httpx.Response(429, headers=headers, request=httpx.Request("POST", "https://api.groq.com"))
    return groq.RateLimitError(message, response=response, body={"error": {"message": message}})


def test_daily_limit_stops_at_once_with_a_clear_message(settings, clock) -> None:
    client, fake = _client([RateLimited(842.5, daily=True), {"title": "never"}], settings, clock)

    with pytest.raises(DailyLimitReached) as caught:
        _ask(client, _budget(settings, clock))

    assert clock.sleeps == []
    assert len(fake.requests) == 1
    assert caught.value.reason == (
        "Today's free usage limit for the AI model has been used up. "
        "It resets automatically; please try again in about 15 minutes."
    )


def test_daily_limit_without_a_wait_time_says_it_resets() -> None:
    assert DailyLimitReached(None).reason.endswith("please try again once the daily limit resets.")
    assert "in about 2 hours 5 minutes" in DailyLimitReached(7445).reason


def test_groq_daily_429_is_told_apart_from_the_per_minute_one() -> None:
    daily = rate_limited_from(_groq_429(DAILY_LIMIT_TEXT))
    minute = rate_limited_from(_groq_429(MINUTE_LIMIT_TEXT, retry_after="7"))

    assert (daily.daily, daily.retry_after_s) == (True, 842.5)  # read from "try again in 14m2.5s"
    assert (minute.daily, minute.retry_after_s) == (False, 7.0)  # the header wins when present


def test_pacer_waits_when_the_window_would_overflow(clock) -> None:
    pacer = TokenPacer(window_tokens=7500, window_s=60, clock=clock)

    first = pacer.reserve(5000, max_wait_s=300)
    second = pacer.reserve(5000, max_wait_s=300)
    pacer.settle(first.id, 1000)
    third = pacer.reserve(5000, max_wait_s=300)

    assert (first.wait_s, second.wait_s) == (0, 60)
    assert third.wait_s == 120  # the second booking (at t=60) blocks every window until t=120


def test_estimate_is_four_characters_per_token_plus_ten_percent(settings) -> None:
    serialized = json.dumps(MESSAGES, ensure_ascii=False)
    expected = math.ceil((len(serialized) / 4 + 10 * len(MESSAGES)) * 1.1)

    assert estimate_prompt_tokens(MESSAGES, settings) == expected


def test_pacer_books_half_the_completion_cap_then_settles_to_real_usage(settings, clock) -> None:
    client, fake = _client([{"title": "ok"}], settings, clock)
    budget = _budget(settings, clock)

    _ask(client, budget, max_completion_tokens=2000)

    prompt = client.worst_case_tokens(MESSAGES, Title, 0)  # the messages plus the schema
    assert budget.calls[0].reserved_tokens == prompt + 1000
    assert budget.calls[0].charged_tokens == 100  # FakeLLM's reported usage, not the booking


def test_per_call_cap_still_counts_the_full_completion_cap(settings, clock) -> None:
    """Booking half the cap must not let a call through whose worst case exceeds the per-call cap."""
    client, fake = _client([{"title": "x"}], settings, clock)
    prompt = client.worst_case_tokens(MESSAGES, Title, 0)
    too_big = settings.per_call_token_cap - prompt + 1  # prompt + half of it fits; prompt + all doesn't

    with pytest.raises(ContextTooLarge):
        _ask(client, _budget(settings, clock), max_completion_tokens=too_big)
    assert fake.requests == []


def test_pacing_wait_is_recorded_per_call_and_for_the_request(settings, clock) -> None:
    heavy = Completion(content='{"title": "a"}', finish_reason="stop", total_tokens=7_900)
    client, _ = _client([heavy, {"title": "b"}], settings, clock)
    budget = _budget(settings, clock)

    _ask(client, budget)
    _ask(client, budget)

    assert clock.sleeps == [60]  # the first call used almost the whole 8K window
    assert [call.wait_s for call in budget.calls] == [0, 60]
    assert budget.waited_s == 60


def test_cached_prompt_tokens_are_reported_and_do_not_block_pacing(settings, clock) -> None:
    cached = Completion(content='{"title": "a"}', finish_reason="stop", total_tokens=7_900, cached_tokens=7_000)
    client, _ = _client([cached, {"title": "b"}], settings, clock)
    budget = _budget(settings, clock)

    _ask(client, budget)
    _ask(client, budget)

    assert clock.sleeps == []  # only 900 uncached tokens count toward the per-minute window
    assert budget.cached_tokens == 7_000
    assert budget.tokens_used == 7_900 + 100


def test_groq_transport_reads_cached_tokens_and_rate_limit_headers(monkeypatch) -> None:
    usage = SimpleNamespace(total_tokens=3000, prompt_tokens_details=SimpleNamespace(cached_tokens=1200))
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "a"}'), finish_reason="stop")],
        usage=usage,
    )
    headers = httpx.Headers({"x-ratelimit-remaining-tokens": "4800", "x-ratelimit-reset-tokens": "7.66s"})
    raw = SimpleNamespace(headers=headers, parse=lambda: response)
    transport = GroqTransport(api_key="test-key", model="m", reasoning_effort="low")
    monkeypatch.setattr(transport._client.chat.completions.with_raw_response, "create", lambda **_: raw)

    completion = transport.complete(MESSAGES, 100, 5)

    assert (completion.total_tokens, completion.cached_tokens) == (3000, 1200)
    assert completion.rate_limit == {"x-ratelimit-remaining-tokens": "4800", "x-ratelimit-reset-tokens": "7.66s"}


def test_call_that_cannot_finish_before_the_deadline_is_not_made(settings, clock) -> None:
    client, fake = _client([{"title": "x"}], settings, clock)
    budget = _budget(settings, clock, deadline_s=settings.llm_call_timeout_s - 10)

    with pytest.raises(BudgetExhausted, match="deadline"):
        _ask(client, budget)
    assert fake.requests == []


def test_call_over_the_remaining_token_ceiling_is_not_made(settings, clock) -> None:
    client, fake = _client([{"title": "x"}], settings, clock)
    budget = _budget(settings, clock)
    budget.tokens_used = settings.request_token_ceiling - 1000

    with pytest.raises(BudgetExhausted, match="token ceiling"):
        _ask(client, budget)
    assert fake.requests == []


# --------------------------------------------------------------------------- pacing on the provider's headers

# From the 8 Dec T1 live run: after the first draft attempt Groq reported 3,504 of 8,000 tokens left, full
# again in 33.72 s; the retry needed 4,174. The sliding window made it wait 56 s.
T1_HEADERS = {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "3504",
              "x-ratelimit-reset-tokens": "33.72s"}


@pytest.mark.parametrize(("value", "seconds"), [("18.727s", 18.727), ("1m2.5s", 62.5), ("250ms", 0.25),
                                                ("2h1m", 7260.0), ("7s", 7.0), ("soon", None), ("", None)])
def test_reset_times_are_read_in_every_groq_format(value, seconds) -> None:
    assert parse_reset_time(value) == seconds


def test_the_wait_is_the_shortfall_at_the_refill_rate(clock) -> None:
    pacer = TokenPacer(window_tokens=8000, window_s=60, clock=clock)
    pacer.reserve(4500, max_wait_s=300)  # the call that produced the headers, booked before they arrived
    clock.advance(2)
    pacer.observe(T1_HEADERS)

    retry = pacer.reserve(4174, max_wait_s=300)

    refill_rate = (8000 - 3504) / 33.72  # about 133 tokens per second
    assert retry.wait_s == pytest.approx((4174 - 3504) / refill_rate + 0.25)  # about 5 s, not 56 s


def test_no_wait_when_the_provider_has_room(clock) -> None:
    pacer = TokenPacer(window_tokens=8000, window_s=60, clock=clock)
    pacer.reserve(7000, max_wait_s=300)  # the sliding window alone would wait a minute
    pacer.observe({**T1_HEADERS, "x-ratelimit-remaining-tokens": "6000"})

    assert pacer.reserve(5000, max_wait_s=300).wait_s == 0


def test_bookings_made_after_the_headers_are_added_to_the_need(clock) -> None:
    pacer = TokenPacer(window_tokens=8000, window_s=60, clock=clock)
    pacer.observe({**T1_HEADERS, "x-ratelimit-remaining-tokens": "6000"})
    clock.advance(1)
    pacer.reserve(3000, max_wait_s=300)  # sent after the headers, so not yet in them

    second = pacer.reserve(3500, max_wait_s=300)

    limit = ProviderLimit(8000, 6000, 33.72, observed_at=0)
    assert second.wait_s == pytest.approx(limit.wait_for(6500, 1))


def test_stale_or_incomplete_headers_fall_back_to_the_sliding_window(clock) -> None:
    pacer = TokenPacer(window_tokens=8000, window_s=60, clock=clock)
    pacer.observe({"x-ratelimit-remaining-tokens": "8000"})  # incomplete: ignored
    first = pacer.reserve(5000, max_wait_s=300)
    assert pacer.reserve(5000, max_wait_s=300).wait_s == 60  # sliding window: no headers yet
    pacer.observe(T1_HEADERS)
    clock.advance(61)  # the headers are now older than the window

    assert first.wait_s == 0
    assert pacer.reserve(7000, max_wait_s=300).wait_s == pytest.approx(60 - 1)  # sliding window again


def test_the_client_paces_on_the_headers_of_the_previous_reply(settings, clock) -> None:
    heavy = Completion(content='{"title": "a"}', finish_reason="stop", total_tokens=7_900,
                       rate_limit={**T1_HEADERS, "x-ratelimit-remaining-tokens": "100",
                                   "x-ratelimit-reset-tokens": "59.25s"})
    client, _ = _client([heavy, {"title": "b"}], settings, clock)
    budget = _budget(settings, clock)

    _ask(client, budget)
    _ask(client, budget)

    need = budget.calls[1].reserved_tokens
    assert clock.sleeps == [pytest.approx((need - 100) / ((8000 - 100) / 59.25) + 0.25)]
    assert clock.sleeps[0] < 60  # shorter than the sliding window's full minute
    assert budget.waited_s == clock.sleeps[0]


# --------------------------------------------------------------------------- provider errors (8 Dec T1 run 3)

FAILED_JSON_BODY = {"error": {"message": "Failed to generate JSON. Please adjust your prompt.",
                              "type": "invalid_request_error", "code": "json_validate_failed",
                              "failed_generation": "[{\"title\": \"Summary\"" + "x" * 400}}


def test_a_groq_json_failure_keeps_its_body_snippet_and_rate_limit_headers() -> None:
    from app.llm import _map_status_error

    response = httpx.Response(400, headers=T1_HEADERS, request=httpx.Request("POST", "https://api.groq.com"))
    exc = groq.BadRequestError("json_validate_failed", response=response, body=FAILED_JSON_BODY)

    error = _map_status_error(exc)

    assert isinstance(error, ProviderError) and error.retryable
    assert error.rate_limit == T1_HEADERS
    assert len(error.body) == 300 and "failed_generation" in error.body


def test_a_provider_error_is_logged_and_the_retry_paces_on_its_headers(settings, clock, caplog) -> None:
    failed = ProviderError("the model produced invalid JSON", retryable=True,
                           body='{"error": {"failed_generation": "[1, 2"}}',
                           rate_limit={**T1_HEADERS, "x-ratelimit-remaining-tokens": "100"})
    client, _ = _client([failed, {"title": "ok"}], settings, clock)
    budget = _budget(settings, clock)

    with caplog.at_level(logging.INFO, logger="app.llm"):
        assert _ask(client, budget).title == "ok"

    assert any("provider error body began" in r.getMessage() and "failed_generation" in r.getMessage()
               for r in caplog.records)
    need = budget.calls[1].reserved_tokens  # small: without the error's headers there would be no wait
    assert clock.sleeps == [pytest.approx((need - 100) / ((8000 - 100) / 33.72) + 0.25)]
    assert [call.outcome for call in budget.calls] == ["provider_error", "ok"]  # still one retry


def test_a_need_larger_than_the_bucket_waits_for_the_reset_not_a_window(clock) -> None:
    pacer = TokenPacer(window_tokens=8000, window_s=60, clock=clock)
    pacer.observe(T1_HEADERS)
    clock.advance(1)
    pacer.reserve(4362, max_wait_s=300)  # a failed attempt: its real usage is never known

    retry = pacer.reserve(4362, max_wait_s=300)

    assert retry.wait_s == pytest.approx(33.72 - 1 + 0.25)  # Groq's reset, not the 60 s window


# --------------------------------------------------------------------------- per-call reasoning effort


def test_the_transport_sends_the_calls_reasoning_effort_and_reads_reasoning_tokens(monkeypatch) -> None:
    sent = {}
    usage = SimpleNamespace(total_tokens=3000, prompt_tokens_details=None,
                            completion_tokens_details=SimpleNamespace(reasoning_tokens=850))
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "a"}'), finish_reason="stop")],
        usage=usage,
    )
    raw = SimpleNamespace(headers=httpx.Headers({}), parse=lambda: response)
    transport = GroqTransport(api_key="test-key", model="m", reasoning_effort="low")
    monkeypatch.setattr(transport._client.chat.completions.with_raw_response, "create",
                        lambda **kwargs: sent.update(kwargs) or raw)

    default = transport.complete(MESSAGES, 100, 5)
    assert sent["reasoning_effort"] == "low" and default.reasoning_tokens == 850
    transport.complete(MESSAGES, 100, 5, Sampling(reasoning_effort="medium"))
    assert sent["reasoning_effort"] == "medium"


def test_reasoning_tokens_are_counted_per_call_and_for_the_request(settings, clock, caplog) -> None:
    reply = Completion(content='{"title": "a"}', finish_reason="stop", total_tokens=900, reasoning_tokens=400)
    client, _ = _client([reply], settings, clock)
    budget = _budget(settings, clock)

    with caplog.at_level(logging.INFO, logger="app.llm"):
        client.chat_json(MESSAGES, Title, purpose="draft", max_completion_tokens=2000, budget=budget,
                         sampling=Sampling(reasoning_effort="medium"))

    assert budget.calls[0].reasoning_tokens == 400 and budget.reasoning_tokens == 400
    assert any("400 reasoning" in r.getMessage() and "effort medium" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- our schema judges a reply Groq rejected

GROQ_REJECTED = '{"title": "Kept"}'  # e.g. a key left out that our schema gives a default


def test_the_failed_generation_is_taken_from_groqs_error_body() -> None:
    from app.llm import _failed_generation, _map_status_error

    response = httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com"))
    body = {"error": {"message": "json_validate_failed", "code": "json_validate_failed",
                      "failed_generation": GROQ_REJECTED}}
    error = _map_status_error(groq.BadRequestError("json_validate_failed", response=response, body=body))

    assert error.failed_generation == GROQ_REJECTED
    assert _failed_generation({"failed_generation": "x"}) == "x" and _failed_generation("text") == ""


def test_a_rejected_reply_our_schema_accepts_is_used_without_a_retry(settings, clock, caplog) -> None:
    rejected = ProviderError("the model produced invalid JSON", retryable=True, failed_generation=GROQ_REJECTED)
    client, fake = _client([rejected, {"title": "never"}], settings, clock)
    budget = _budget(settings, clock)

    with caplog.at_level(logging.WARNING, logger="app.llm"):
        assert _ask(client, budget).title == "Kept"

    assert len(fake.requests) == 1 and [c.outcome for c in budget.calls] == ["recovered"]
    assert any("strict validation was bypassed by our own" in r.getMessage() for r in caplog.records)


def test_a_rejected_reply_our_schema_also_rejects_is_retried_as_before(settings, clock) -> None:
    rejected = ProviderError("the model produced invalid JSON", retryable=True, failed_generation='{"name": 1}')
    client, fake = _client([rejected, {"title": "ok"}], settings, clock)
    budget = _budget(settings, clock)

    assert _ask(client, budget).title == "ok"
    assert len(fake.requests) == 2 and [c.outcome for c in budget.calls] == ["provider_error", "ok"]


def test_a_rejected_reply_with_check_problems_is_retried(settings, clock) -> None:
    rejected = ProviderError("the model produced invalid JSON", retryable=True, failed_generation=GROQ_REJECTED)
    client, fake = _client([rejected, {"title": "Better"}], settings, clock)
    budget = _budget(settings, clock)

    result = client.chat_json(MESSAGES, Title, purpose="test", max_completion_tokens=2000, budget=budget,
                              check=lambda t: ["too short"] if t.title == "Kept" else [])

    assert result.title == "Better" and len(fake.requests) == 2
