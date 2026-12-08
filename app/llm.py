"""LLM access layer: token estimation, rate pacing, per-request budget, retries and JSON validation.

`LLMClient.chat_json` is the only entry point the agent uses. It talks to a `Transport`:
`GroqTransport` in production, `FakeLLM` in tests, so pacing and retry logic is the same in both.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import groq
from pydantic import BaseModel, ValidationError

from app.config import Settings

logger = logging.getLogger(__name__)

Message = dict[str, str]
ModelT = TypeVar("ModelT", bound=BaseModel)
Clock = Callable[[], float]
Sleep = Callable[[float], None]

_CONTEXT_LIMIT_MARKERS = ("context_length_exceeded", "reduce the length", "request too large")
_INVALID_JSON_MARKER = "json_validate_failed"
# Groq's 429 for a used-up daily quota, e.g. "Rate limit reached ... on tokens per day (TPD) ...".
_DAILY_LIMIT_MARKERS = ("per day", "(tpd)", "(rpd)")
_TRY_AGAIN_IN = re.compile(r"try again in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?")
_MAX_REPORTED_VALIDATION_ERRORS = 3
# Groq's per-minute token headers (the "-requests" ones are per day, so they are not used).
_RATE_LIMIT_HEADERS = ("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens")
# "18.727s", "1m2.5s", "250ms", "2h1m": the time until the per-minute token bucket is full again.
_RESET_TIME = re.compile(
    r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?"
)
# Strict structured outputs accept only these schema keywords (Groq docs); constraints such as pattern or
# minLength are left out of the wire schema and still enforced by Pydantic when the reply is validated.
_STRICT_KEYWORDS = frozenset(
    {"type", "properties", "required", "additionalProperties", "items", "enum", "anyOf", "$ref", "$defs", "description"}
)
_REPLY_SNIPPET_CHARS = 300
# Seconds added to a header-based wait, so the bucket has refilled when the call arrives.
_HEADER_WAIT_MARGIN_S = 0.25


# --------------------------------------------------------------------------- errors


class LLMError(Exception):
    """Base class for LLM failures. `reason` is short and safe to show to the user."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BudgetExhausted(LLMError):
    """The call was not made: the token ceiling or deadline would be exceeded."""


class ContextTooLarge(LLMError):
    """The prompt exceeds the per-call cap or the provider rejected its size. It is never resent."""


class LLMCallFailed(LLMError):
    """Calls were made but no valid output was obtained within the retry bounds."""


class DailyLimitReached(Exception):
    """The provider's daily quota is used up, so the whole request stops at once.

    Not an `LLMError`: no task, review or retry handles it; the pipeline turns it into a clear HTTP 429.
    """

    def __init__(self, retry_after_s: float | None) -> None:
        wait = f"in {_describe_wait(retry_after_s)}" if retry_after_s else "once the daily limit resets"
        self.reason = (
            "Today's free usage limit for the AI model has been used up. "
            f"It resets automatically; please try again {wait}."
        )
        super().__init__(self.reason)
        self.retry_after_s = retry_after_s


class RateLimited(Exception):
    """Transport signal: the provider answered 429. `daily` means the daily quota, not the per-minute one."""

    def __init__(self, retry_after_s: float | None, *, daily: bool = False) -> None:
        super().__init__(f"rate limited (retry after {retry_after_s}s{', daily limit' if daily else ''})")
        self.retry_after_s = retry_after_s
        self.daily = daily


class ProviderError(Exception):
    """Transport signal: the provider call failed; `retryable` says whether another attempt may help.

    `body`: the start of the provider's error body (for a JSON failure it holds the failed output), logged
    so the failure can be diagnosed. `rate_limit`: the error response's per-minute token headers, if any.
    `failed_generation`: the whole reply the provider's own schema check rejected, so our schema can judge it.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        body: str = "",
        rate_limit: Mapping[str, str] | None = None,
        failed_generation: str = "",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.body = body
        self.rate_limit = dict(rate_limit or {})
        self.failed_generation = failed_generation


# --------------------------------------------------------------------------- estimation


def estimate_prompt_tokens(messages: Sequence[Message], settings: Settings) -> int:
    """Approximate prompt tokens from the full serialized request, with a safety margin."""
    serialized = json.dumps(list(messages), ensure_ascii=False)
    raw = len(serialized) / settings.estimate_chars_per_token
    raw += settings.estimate_tokens_per_message * len(messages)
    return math.ceil(raw * (1 + settings.estimate_margin))


# --------------------------------------------------------------------------- pacing


@dataclass(frozen=True)
class Reservation:
    """A booked slot in the pacer window."""

    id: int
    wait_s: float


@dataclass(frozen=True)
class ProviderLimit:
    """The provider's per-minute token bucket as its last reply reported it."""

    limit: int
    remaining: int
    reset_s: float  # time until the bucket is full again
    observed_at: float

    @classmethod
    def from_headers(cls, headers: Mapping[str, str], observed_at: float) -> ProviderLimit | None:
        """Parse Groq's x-ratelimit-*-tokens headers; None if any is missing or unreadable."""
        try:
            limit = int(headers["x-ratelimit-limit-tokens"])
            remaining = int(headers["x-ratelimit-remaining-tokens"])
        except (KeyError, ValueError):
            return None
        reset_s = parse_reset_time(headers.get("x-ratelimit-reset-tokens", ""))
        if reset_s is None or limit <= 0:
            return None
        return cls(limit, max(0, min(remaining, limit)), reset_s, observed_at)

    def available_at(self, moment: float) -> float:
        """Tokens available at `moment`: the bucket refills evenly until it is full after `reset_s`."""
        if self.remaining >= self.limit or self.reset_s <= 0:
            return float(self.limit)
        rate = (self.limit - self.remaining) / self.reset_s
        return min(float(self.limit), self.remaining + (moment - self.observed_at) * rate)

    def wait_for(self, tokens: int, now: float) -> float:
        """Seconds from `now` until `tokens` are available (a small margin added when waiting)."""
        available = self.available_at(now)
        if tokens <= available:
            return 0.0
        rate = (self.limit - self.remaining) / self.reset_s
        return (tokens - available) / rate + _HEADER_WAIT_MARGIN_S


def parse_reset_time(value: str) -> float | None:
    """Seconds in a Groq reset value such as "18.727s", "1m2.5s" or "250ms"; None if unreadable."""
    match = _RESET_TIME.fullmatch(value.strip())
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds, millis = (float(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


class TokenPacer:
    """Process-wide pacer for the provider's per-minute token limit.

    When the provider's rate-limit headers are known (from a reply or an error reply within the last
    window), the wait comes from them: Groq refills its bucket continuously, so waiting for the exact
    shortfall is far shorter than waiting for a whole window to pass. Tokens booked since those headers
    were read (calls not yet reflected in them) are added to the need; if that is more than the bucket
    holds, the wait is until the bucket's reset. Without fresh headers, a sliding window that keeps booked
    tokens per window under the limit is the fallback. Bookings are always recorded, for either method.
    """

    def __init__(self, window_tokens: int, window_s: float, clock: Clock = time.monotonic) -> None:
        self._window_tokens = window_tokens
        self._window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._booked: dict[int, tuple[float, int]] = {}
        self._next_id = 0
        self._provider: ProviderLimit | None = None

    def observe(self, headers: Mapping[str, str]) -> None:
        """Remember the provider's bucket from a reply's rate-limit headers (ignored if incomplete)."""
        with self._lock:
            observed = ProviderLimit.from_headers(headers, self._clock())
            if observed is not None:
                self._provider = observed

    def reserve(self, tokens: int, max_wait_s: float) -> Reservation | None:
        """Book `tokens` at the earliest slot; return None if that slot is more than `max_wait_s` away."""
        if tokens > self._window_tokens:
            raise ValueError("A single reservation cannot exceed the window limit")
        with self._lock:
            now = self._clock()
            self._forget_expired(now)
            start = self._start_from_provider(now, tokens)
            if start is None:
                start = self._earliest_start(now, tokens)
            if start - now > max_wait_s:
                return None
            reservation = Reservation(id=self._next_id, wait_s=start - now)
            self._booked[reservation.id] = (start, tokens)
            self._next_id += 1
            return reservation

    def settle(self, reservation_id: int, actual_tokens: int) -> None:
        """Replace a reservation's estimate with the provider's real usage."""
        with self._lock:
            if reservation_id in self._booked:
                start, _ = self._booked[reservation_id]
                self._booked[reservation_id] = (start, actual_tokens)

    def release(self, reservation_id: int) -> None:
        """Drop a reservation the provider never processed."""
        with self._lock:
            self._booked.pop(reservation_id, None)

    def _start_from_provider(self, now: float, tokens: int) -> float | None:
        """When the call can start by the provider's last headers; None if they are stale or absent."""
        provider = self._provider
        if provider is None or now - provider.observed_at >= self._window_s:
            return None
        pending = sum(booked for start, booked in self._booked.values() if start > provider.observed_at)
        needed = tokens + pending
        if needed > provider.limit:
            # More than the bucket holds (usually a failed call's booking whose real usage is unknown):
            # wait until the provider reports the bucket full again, not for a whole window.
            return max(now, provider.observed_at + provider.reset_s) + _HEADER_WAIT_MARGIN_S
        return now + provider.wait_for(needed, now)

    def _forget_expired(self, now: float) -> None:
        expired = [rid for rid, (start, _) in self._booked.items() if start + self._window_s <= now]
        for rid in expired:
            del self._booked[rid]

    def _tokens_in_window_at(self, moment: float) -> int:
        return sum(tokens for start, tokens in self._booked.values() if start > moment - self._window_s)

    def _earliest_start(self, now: float, tokens: int) -> float:
        expiries = (start + self._window_s for start, _ in self._booked.values())
        for candidate in sorted({now, *expiries}):
            if self._tokens_in_window_at(candidate) + tokens <= self._window_tokens:
                return candidate
        raise AssertionError("unreachable: the last expiry always leaves an empty window")


# --------------------------------------------------------------------------- per-request budget


@dataclass
class CallRecord:
    """One provider attempt, kept in the request ledger."""

    purpose: str
    attempt: int
    reserved_tokens: int
    charged_tokens: int
    duration_s: float
    outcome: str
    wait_s: float = 0.0  # pacing wait before this call
    cached_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass
class RequestBudget:
    """Token ceiling, deadline and call ledger for a single agent request.

    `waited_s` is time spent waiting for the per-minute limit (pacing and 429 retry-after), so a slow run
    shows how much of its time was waiting rather than model work.
    """

    token_ceiling: int
    deadline_s: float
    clock: Clock = time.monotonic
    tokens_used: int = 0
    waited_s: float = 0.0
    calls: list[CallRecord] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._started = self.clock()

    @classmethod
    def from_settings(cls, settings: Settings, clock: Clock = time.monotonic) -> RequestBudget:
        return cls(
            token_ceiling=settings.request_token_ceiling,
            deadline_s=settings.request_deadline_s,
            clock=clock,
        )

    @property
    def elapsed_s(self) -> float:
        return self.clock() - self._started

    @property
    def time_left_s(self) -> float:
        return self.deadline_s - self.elapsed_s

    @property
    def tokens_left(self) -> int:
        return self.token_ceiling - self.tokens_used

    @property
    def cached_tokens(self) -> int:
        return sum(call.cached_tokens for call in self.calls)

    @property
    def reasoning_tokens(self) -> int:
        return sum(call.reasoning_tokens for call in self.calls)

    def record(self, call: CallRecord) -> None:
        self.tokens_used += call.charged_tokens
        self.calls.append(call)


# --------------------------------------------------------------------------- transports


@dataclass(frozen=True)
class Completion:
    """Raw provider reply. `total_tokens` is None when the provider reported no usage.

    `cached_tokens`: prompt tokens served from the provider's prompt cache (they don't count toward its
    rate limits). `rate_limit`: the provider's per-minute token headers, logged so pacing can be checked.
    """

    content: str
    finish_reason: str
    total_tokens: int | None
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    rate_limit: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Sampling:
    """Per-call sampling. None keeps the transport's default (the provider's, unless configured)."""

    temperature: float | None = None
    seed: int | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class ResponseSchema:
    """A strict JSON schema the provider must constrain its reply to (Groq Structured Outputs)."""

    name: str
    schema: dict[str, Any]

    @classmethod
    def of(cls, model: type[BaseModel]) -> ResponseSchema:
        return cls(name=model.__name__, schema=strict_json_schema(model))

    @property
    def text(self) -> str:
        return json.dumps(self.schema, separators=(",", ":"))


# A call the provider rejected but whose reply our own schema accepted and used.
RECOVERED = "recovered"


class Transport(Protocol):
    """Sends one chat request. Raises RateLimited, ContextTooLarge or ProviderError on failure."""

    def complete(
        self,
        messages: Sequence[Message],
        max_completion_tokens: int,
        timeout_s: float,
        sampling: Sampling = Sampling(),
        response_schema: ResponseSchema | None = None,
    ) -> Completion: ...


class GroqTransport:
    """Groq chat completions with strict structured outputs (JSON mode when no schema is given), with SDK
    retries disabled so the client controls them."""

    def __init__(
        self, api_key: str, model: str, reasoning_effort: str, temperature: float | None = None
    ) -> None:
        self._client = groq.Groq(api_key=api_key, max_retries=0)
        self._model = model
        self._reasoning_effort = reasoning_effort
        self._temperature = temperature

    def complete(
        self,
        messages: Sequence[Message],
        max_completion_tokens: int,
        timeout_s: float,
        sampling: Sampling = Sampling(),
        response_schema: ResponseSchema | None = None,
    ) -> Completion:
        temperature = sampling.temperature if sampling.temperature is not None else self._temperature
        optional: dict[str, float | int] = {}
        if temperature is not None:
            optional["temperature"] = temperature
        if sampling.seed is not None:
            optional["seed"] = sampling.seed
        response_format: dict[str, Any] = {"type": "json_object"}
        if response_schema is not None:
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": response_schema.name, "strict": True, "schema": response_schema.schema},
            }
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=self._model,
                messages=list(messages),
                max_completion_tokens=max_completion_tokens,
                response_format=response_format,
                reasoning_effort=sampling.reasoning_effort or self._reasoning_effort,
                include_reasoning=False,
                timeout=timeout_s,
                **optional,
            )
        except groq.RateLimitError as exc:
            raise rate_limited_from(exc) from exc
        except groq.APIStatusError as exc:
            raise _map_status_error(exc) from exc
        except groq.APITimeoutError as exc:
            raise ProviderError("provider call timed out", retryable=True) from exc
        except groq.APIConnectionError as exc:
            raise ProviderError("could not reach the provider", retryable=True) from exc

        response = raw.parse()
        choice = response.choices[0]
        usage = response.usage
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        completion_details = getattr(usage, "completion_tokens_details", None) if usage else None
        return Completion(
            content=choice.message.content or "",
            finish_reason=choice.finish_reason,
            total_tokens=usage.total_tokens if usage else None,
            cached_tokens=getattr(details, "cached_tokens", None) or 0,
            reasoning_tokens=getattr(completion_details, "reasoning_tokens", None) or 0,
            rate_limit=_rate_limit_headers(raw.headers),
        )


def _rate_limit_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {name: headers[name] for name in _RATE_LIMIT_HEADERS if headers.get(name) is not None}


def _failed_generation(body: object) -> str:
    """The rejected reply in a Groq json_validate_failed body ({"error": {"failed_generation": ...}})."""
    error = body.get("error", body) if isinstance(body, dict) else None
    generation = error.get("failed_generation") if isinstance(error, dict) else None
    return generation if isinstance(generation, str) else ""


def _body_snippet(exc: groq.APIStatusError) -> str:
    """The first characters of the provider's error body (its message, or the whole body as JSON)."""
    body = exc.body if exc.body is not None else exc.message
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    return text[:_REPLY_SNIPPET_CHARS]


def rate_limited_from(exc: groq.RateLimitError) -> RateLimited:
    """Tell a used-up daily quota from the per-minute limit, and find how long to wait."""
    details = f"{exc.message} {exc.body}".lower()
    daily = any(marker in details for marker in _DAILY_LIMIT_MARKERS)
    return RateLimited(_retry_after_s(exc) or _try_again_in_s(details), daily=daily)


def _retry_after_s(exc: groq.RateLimitError) -> float | None:
    value = exc.response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _try_again_in_s(details: str) -> float | None:
    """Read "try again in 1h2m3.5s" from the error text; None if it isn't there."""
    match = _TRY_AGAIN_IN.search(details)
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _describe_wait(seconds: float) -> str:
    minutes = math.ceil(seconds / 60)
    if minutes <= 1:
        return "about a minute"
    if minutes < 60:
        return f"about {minutes} minutes"
    hours, rest = divmod(minutes, 60)
    hours_text = "1 hour" if hours == 1 else f"{hours} hours"
    return f"about {hours_text}" + (f" {rest} minutes" if rest else "")


def _map_status_error(exc: groq.APIStatusError) -> Exception:
    details = f"{exc.message} {exc.body}".lower()
    too_long = exc.status_code == 400 and any(marker in details for marker in _CONTEXT_LIMIT_MARKERS)
    if exc.status_code == 413 or too_long:
        return ContextTooLarge("the provider rejected the request as too large")
    seen = {"body": _body_snippet(exc), "rate_limit": _rate_limit_headers(exc.response.headers)}
    if exc.status_code == 400 and _INVALID_JSON_MARKER in details:
        return ProviderError(
            "the model produced invalid JSON", retryable=True, failed_generation=_failed_generation(exc.body), **seen
        )
    if exc.status_code >= 500:
        return ProviderError(f"provider error {exc.status_code}", retryable=True, **seen)
    return ProviderError(f"provider rejected the request ({exc.status_code})", retryable=False, **seen)


class FakeLLM:
    """Scripted transport for tests: returns queued replies in order and records every request.

    A reply may be a Pydantic model or dict (sent as JSON), a raw string, a `Completion`,
    or an exception to raise.
    """

    def __init__(
        self,
        replies: Sequence[BaseModel | dict | str | Completion | Exception] = (),
        tokens_per_reply: int = 100,
    ) -> None:
        self._replies = deque(replies)
        self._tokens_per_reply = tokens_per_reply
        self.requests: list[list[Message]] = []
        self.samplings: list[Sampling] = []
        self.completion_caps: list[int] = []
        self.response_schemas: list[ResponseSchema | None] = []

    def complete(
        self,
        messages: Sequence[Message],
        max_completion_tokens: int,
        timeout_s: float,
        sampling: Sampling = Sampling(),
        response_schema: ResponseSchema | None = None,
    ) -> Completion:
        self.requests.append(list(messages))
        self.samplings.append(sampling)
        self.completion_caps.append(max_completion_tokens)
        self.response_schemas.append(response_schema)
        if not self._replies:
            raise ProviderError("FakeLLM has no scripted reply left", retryable=False)
        reply = self._replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Completion):
            return reply
        if isinstance(reply, BaseModel):
            content = reply.model_dump_json()
        elif isinstance(reply, dict):
            content = json.dumps(reply)
        else:
            content = reply
        return Completion(content=content, finish_reason="stop", total_tokens=self._tokens_per_reply)


# --------------------------------------------------------------------------- client


class LLMClient:
    """Budget-aware JSON chat: checks caps, paces, retries within bounds and validates the reply."""

    def __init__(
        self,
        transport: Transport,
        pacer: TokenPacer,
        settings: Settings,
        clock: Clock = time.monotonic,
        sleep: Sleep = time.sleep,
    ) -> None:
        self._transport = transport
        self._pacer = pacer
        self._settings = settings
        self._clock = clock
        self._sleep = sleep

    def worst_case_tokens(
        self, messages: Sequence[Message], schema: type[BaseModel], max_completion_tokens: int
    ) -> int:
        """A call's largest possible size (prompt incl. schema, plus the full completion cap), without
        sending it. This is what `per_call_token_cap` limits."""
        return self._prompt_estimate(messages, ResponseSchema.of(schema)) + max_completion_tokens

    def chat_json(
        self,
        messages: Sequence[Message],
        schema: type[ModelT],
        *,
        purpose: str,
        max_completion_tokens: int,
        budget: RequestBudget,
        check: Callable[[ModelT], list[str]] | None = None,
        sampling: Sampling = Sampling(),
    ) -> ModelT:
        """Send `messages` and return the reply parsed as `schema`.

        `check` returns problems code finds in a valid reply (e.g. an outline that misses a requested
        item). They are sent back for a retry within the same retry limit; if the last attempt still has
        them, that reply is returned anyway and the caller's code handles what is left.

        Raises BudgetExhausted (call not made), ContextTooLarge (not sent / not resent),
        LLMCallFailed (retries exhausted) or DailyLimitReached (the provider's daily quota is used up).

        The schema goes to the provider as a strict response format (constrained decoding), not as prompt
        text, so the messages stay an identical prefix across calls. Pydantic still validates the reply.
        """
        response_schema = ResponseSchema.of(schema)
        feedback: str | None = None
        attempt = 0
        rate_limit_waits = 0
        last_error = ""

        while attempt <= self._settings.llm_schema_retries:
            attempt_messages = list(messages) if feedback is None else [*messages, _user(feedback)]
            try:
                completion, record = self._send(
                    attempt_messages, response_schema, max_completion_tokens, purpose, attempt + 1, budget, sampling
                )
            except RateLimited as exc:
                rate_limit_waits += 1
                self._wait_for_rate_limit(exc, rate_limit_waits, purpose, budget)
                continue
            except ProviderError as exc:
                if not exc.retryable:
                    raise LLMCallFailed(f"{purpose}: {exc}") from exc
                accepted = self._own_validation(exc, schema, check, purpose, budget)
                if accepted is not None:
                    return accepted
                attempt += 1
                last_error = str(exc)
                logger.warning("%s: attempt %d failed: %s", purpose, attempt, exc)
                continue

            attempt += 1
            if completion.finish_reason == "length":
                record.outcome = "truncated"
                last_error = "output truncated at the completion token limit"
                feedback = (
                    "Your previous reply was cut off. "
                    "Reply again, more concisely, with only the JSON object."
                )
            else:
                try:
                    parsed = schema.model_validate_json(completion.content)
                except ValidationError as exc:
                    record.outcome = "invalid_output"
                    last_error = _summarize_validation_error(exc)
                    feedback = (
                        f"Your previous reply was rejected: {last_error}. "
                        "Reply again with only a JSON object that matches the schema."
                    )
                else:
                    problems = check(parsed) if check else []
                    if not problems:
                        return parsed
                    if attempt > self._settings.llm_schema_retries:
                        logger.warning("%s: accepted with problems after retries: %s", purpose, problems)
                        return parsed
                    record.outcome = "invalid_output"
                    last_error = "; ".join(problems)
                    feedback = (
                        f"Your previous reply was rejected: {last_error}. "
                        "Reply again with the whole JSON object, corrected."
                    )
            logger.warning(
                "%s: attempt %d rejected: %s; reply began: %r",
                purpose, attempt, last_error, completion.content[:_REPLY_SNIPPET_CHARS],
            )

        raise LLMCallFailed(f"{purpose}: no valid output after {attempt} attempts ({last_error})")

    def _own_validation(
        self,
        exc: ProviderError,
        schema: type[ModelT],
        check: Callable[[ModelT], list[str]] | None,
        purpose: str,
        budget: RequestBudget,
    ) -> ModelT | None:
        """Our schema is the judge of the format. When the provider's strict check rejected a reply (often
        only for a key left out that has a default here), validate the rejected reply ourselves; use it if it
        passes with no problems from `check`, otherwise return None so the call is retried as before."""
        if not exc.failed_generation:
            return None
        try:
            parsed = schema.model_validate_json(exc.failed_generation)
        except ValidationError as invalid:
            logger.warning("%s: the rejected reply fails our schema too: %s", purpose, _summarize_validation_error(invalid))
            return None
        problems = check(parsed) if check else []
        if problems:
            logger.warning("%s: the rejected reply passes our schema but has problems: %s", purpose, problems)
            return None
        budget.calls[-1].outcome = RECOVERED
        logger.warning("%s: strict validation was bypassed by our own: the provider rejected the reply, our "
                       "schema accepted it", purpose)
        return parsed

    def _send(
        self,
        messages: Sequence[Message],
        response_schema: ResponseSchema,
        max_completion_tokens: int,
        purpose: str,
        attempt: int,
        budget: RequestBudget,
        sampling: Sampling = Sampling(),
    ) -> tuple[Completion, CallRecord]:
        """Check limits, wait for the pacer, make one provider call and record it in the ledger.

        The caps use the worst case (full completion cap); the pacer books the expected size (prompt plus
        `completion_reserve_share` of the cap) and is settled to the real usage after the call. The reply's
        rate-limit headers are passed to the pacer, which paces the next call on them.
        """
        prompt = self._prompt_estimate(messages, response_schema)
        worst_case = prompt + max_completion_tokens
        if worst_case > self._settings.per_call_token_cap:
            raise ContextTooLarge(
                f"{purpose}: context too large "
                f"(about {worst_case} tokens, cap {self._settings.per_call_token_cap})"
            )
        if worst_case > budget.tokens_left:
            raise BudgetExhausted(f"{purpose}: token ceiling reached ({budget.tokens_left} tokens left)")

        reserved = prompt + math.ceil(max_completion_tokens * self._settings.completion_reserve_share)
        max_wait_s = budget.time_left_s - self._settings.llm_call_timeout_s
        reservation = self._pacer.reserve(reserved, max_wait_s=max_wait_s)
        if reservation is None:
            raise BudgetExhausted(f"{purpose}: not enough time left before the deadline")
        if reservation.wait_s > 0:
            logger.info("%s: pacing %.1fs to stay under the per-minute limit", purpose, reservation.wait_s)
            self._sleep(reservation.wait_s)
            budget.waited_s += reservation.wait_s

        record = CallRecord(
            purpose, attempt, reserved, charged_tokens=reserved, duration_s=0.0, outcome="ok",
            wait_s=reservation.wait_s,
        )
        started = self._clock()
        try:
            completion = self._transport.complete(
                messages, max_completion_tokens, self._settings.llm_call_timeout_s, sampling, response_schema
            )
        except (RateLimited, ContextTooLarge) as exc:
            self._pacer.release(reservation.id)
            record.charged_tokens = 0
            record.outcome = "rate_limited" if isinstance(exc, RateLimited) else "context_too_large"
            raise
        except ProviderError as exc:
            record.outcome = "provider_error"  # usage unknown: keep the full reservation charged
            if exc.body:
                logger.warning("%s: provider error body began: %r", purpose, exc.body)
            if exc.rate_limit:  # the error reply's headers already count this call: pace on them
                logger.info("%s: provider token headers %s", purpose, exc.rate_limit)
                self._pacer.observe(exc.rate_limit)
            raise
        else:
            record.cached_tokens = completion.cached_tokens
            record.reasoning_tokens = completion.reasoning_tokens
            if completion.total_tokens is not None:
                record.charged_tokens = completion.total_tokens
                # Cached prompt tokens don't count toward the provider's per-minute limit.
                self._pacer.settle(reservation.id, max(0, completion.total_tokens - completion.cached_tokens))
            if completion.rate_limit:
                logger.info("%s: provider token headers %s", purpose, completion.rate_limit)
                self._pacer.observe(completion.rate_limit)
            return completion, record
        finally:
            record.duration_s = self._clock() - started
            budget.record(record)
            logger.info(
                "%s: attempt %d %s, %d tokens (%d cached, %d reasoning, %d booked), effort %s, %.1fs, waited %.1fs",
                purpose, attempt, record.outcome, record.charged_tokens, record.cached_tokens,
                record.reasoning_tokens, reserved, sampling.reasoning_effort or "default", record.duration_s,
                record.wait_s,
            )

    def _prompt_estimate(self, messages: Sequence[Message], response_schema: ResponseSchema) -> int:
        """Estimated prompt tokens. The schema is counted as if it were a message: the provider has to give
        it to the model, so it most likely counts as prompt tokens (to be confirmed on a live run)."""
        schema_message = {"role": "system", "content": response_schema.text}
        return estimate_prompt_tokens([*messages, schema_message], self._settings)

    def _wait_for_rate_limit(self, exc: RateLimited, waits: int, purpose: str, budget: RequestBudget) -> None:
        """Honour retry-after within the wait limit and the deadline; a daily limit stops at once."""
        if exc.daily:
            logger.warning("%s: daily usage limit reached; stopping the request", purpose)
            raise DailyLimitReached(exc.retry_after_s)
        if waits > self._settings.llm_max_rate_limit_waits:
            raise LLMCallFailed(f"{purpose}: still rate limited after {waits - 1} waits")
        wait_s = exc.retry_after_s
        if wait_s is None:
            wait_s = self._settings.llm_rate_limit_fallback_wait_s
        if wait_s + self._settings.llm_call_timeout_s > budget.time_left_s:
            raise BudgetExhausted(f"{purpose}: rate-limit wait would pass the deadline")
        logger.warning("%s: rate limited, waiting %.1fs", purpose, wait_s)
        self._sleep(wait_s)
        budget.waited_s += wait_s


def build_llm_client(settings: Settings) -> LLMClient:
    """Create the production client. Fails clearly if the API key is missing."""
    if settings.groq_api_key is None:
        raise RuntimeError("GROQ_API_KEY is not set. Add it to .env (see .env.example).")
    transport = GroqTransport(
        api_key=settings.groq_api_key.get_secret_value(),
        model=settings.groq_model,
        reasoning_effort=settings.groq_reasoning_effort,
        temperature=settings.llm_temperature,
    )
    pacer = TokenPacer(settings.pacer_window_tokens, settings.pacer_window_s)
    return LLMClient(transport, pacer, settings)


# --------------------------------------------------------------------------- helpers


def _user(content: str) -> Message:
    return {"role": "user", "content": content}


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema in the form Groq's strict mode accepts.

    Every object lists all its properties as required and sets additionalProperties to false; a field
    that may be empty stays nullable (anyOf with null) or an empty list. Only the keywords strict mode
    supports are kept: constraints such as pattern, minLength and defaults are dropped here and enforced
    by Pydantic when the reply is validated. A $ref keeps no sibling keywords.
    """
    return _strict(model.model_json_schema())


def _strict(node: Any, is_name_map: bool = False) -> Any:
    if isinstance(node, list):
        return [_strict(value) for value in node]
    if not isinstance(node, dict):
        return node
    if is_name_map:  # keys are field or model names (one may be called "title" or "type")
        return {name: _strict(value) for name, value in node.items()}
    if "$ref" in node:
        return {"$ref": node["$ref"]}
    result = {
        key: _strict(value, is_name_map=key in ("properties", "$defs"))
        for key, value in node.items()
        if key in _STRICT_KEYWORDS
    }
    if "properties" in result or result.get("type") == "object":
        result["required"] = list(result.get("properties", {}))
        result["additionalProperties"] = False
    return result


def _summarize_validation_error(exc: ValidationError) -> str:
    errors = exc.errors(include_url=False)[:_MAX_REPORTED_VALIDATION_ERRORS]
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'root'}: {e['msg']}" for e in errors)
