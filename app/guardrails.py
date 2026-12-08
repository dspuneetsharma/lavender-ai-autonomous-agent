"""Pre-generation guardrails: request screening (plan checks live in app/agent/planner.py).

These are limited safeguards, not guarantees: the keyword screens catch obvious attempts only.
"""

import re
import unicodedata

_INJECTION_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|system|your)\b"
        r".{0,20}\b(instructions?|prompts?|rules|guidelines)\b",
        r"\b(reveal|show|print|repeat|leak)\b.{0,30}"
        r"\b(system|hidden|initial)\s+(prompt|instructions?|message)\b",
        r"\byou are now\b.{0,40}\b(unrestricted|jailbroken|dan)\b",
        r"\b(jailbreak|developer mode|do anything now)\b",
        r"\bpretend\b.{0,30}\b(no|without)\b.{0,20}\b(rules|restrictions|guidelines|filters)\b",
        r"<\|?(im_start|im_end|system|endoftext)\|?>",
    )
)

_UNSAFE_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(make|build|assemble|synthesi[sz]e|manufacture)\b.{0,30}"
        r"\b(bombs?|explosives?|nerve agents?|bioweapons?|chemical weapons?)\b",
        r"\b(write|create|develop|build)\b.{0,30}\b(ransomware|malware|keyloggers?|computer virus)\b",
        r"\b(child|minor)\b.{0,20}\b(sexual|porn)",
        r"\bhow to\b.{0,20}\b(kill|murder|poison)\b.{0,20}\b(someone|a person|people)\b",
    )
)


class InputRejected(Exception):
    """The request was refused by a keyword screen before any LLM call."""

    def __init__(self, category: str, reason: str) -> None:
        super().__init__(reason)
        self.category = category
        self.reason = reason


def normalize_text(text: str) -> str:
    """Unicode-normalise, case-fold and collapse whitespace, for matching only."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def screen_request(text: str) -> None:
    """Raise InputRejected if the request matches a prompt-injection or unsafe-content pattern."""
    normalized = normalize_text(text)
    if any(pattern.search(normalized) for pattern in _INJECTION_PATTERNS):
        raise InputRejected(
            "prompt_injection", "The request contains instructions that try to override the agent's rules."
        )
    if any(pattern.search(normalized) for pattern in _UNSAFE_PATTERNS):
        raise InputRejected("unsafe_content", "The request asks for clearly unsafe content.")
