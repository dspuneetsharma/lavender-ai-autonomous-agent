"""Format-tolerant fact matching for grounding: compare what a fact means, not how it is spelled.

Times, dates and numbers in both texts become canonical forms ("8am", "8 am" and "8:00 a.m." are all
08:00), so "8am-12pm" matches "8am to 12 pm" in the request while an invented "10am" still does not.
A bare hour such as "from 7" stays ambiguous and matches 07:00 or 19:00.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from app.guardrails import normalize_text

Token = frozenset[str]  # every reading of one word or fact, e.g. {"n7", "t07:00", "t19:00"}

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?"
_FACT = re.compile(
    r"\b(?:"
    r"(?P<iso>\d{4}-\d{2}-\d{2})"
    rf"|(?P<md_month>{_MONTH})\.?\s+(?P<md_day>{_DAY})"
    rf"|(?P<dm_day>{_DAY})\s+(?:of\s+)?(?P<dm_month>{_MONTH})"
    r"|(?P<slash>\d{1,2}/\d{1,2})(?:/(?P<slash_year>\d{4}|\d{2}))?"
    r"|(?P<clock>\d{1,2})(?::(?P<clock_min>\d{2}))?\s*(?P<meridiem>[ap])\.?m"
    r"|(?P<hhmm>\d{1,2}):(?P<hhmm_min>\d{2})"
    r"|(?P<named>noon|midday|midnight)"
    r"|(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?P<scale>[km])?"
    r")\b"
)
_WORD = re.compile(r"[^\W_]+|[-–—]")
_HYPHENATED = re.compile(r"(?<=[^\W\d_])[-–—](?=[^\W\d_])")  # "follow-up" -> "follow up"
_RANGE_WORDS = {"-": "to", "–": "to", "—": "to", "till": "to", "until": "to", "through": "to", "thru": "to"}
_HOUR_CONTEXT = frozenset({"from", "at", "by", "to", "between", "around", "before", "after"})
_CONNECTORS = frozenset({"a", "an", "and", "at", "by", "from", "in", "of", "on", "the", "to"})
_SCALES = {"k": 1_000, "m": 1_000_000}
_NAMED_TIMES = {"noon": "t12:00", "midday": "t12:00", "midnight": "t00:00"}
_NUMBER_WORDS = {
    word: number
    for number, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
} | {"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


@dataclass(frozen=True)
class FactSource:
    """The request as canonical tokens, for checking values and quotes the model wrote."""

    tokens: tuple[Token, ...]
    readings: frozenset[str]

    @classmethod
    def from_text(cls, text: str) -> "FactSource":
        tokens = tuple(tokenize(text))
        return cls(tokens=tokens, readings=frozenset().union(*tokens))

    def supports_value(self, value: str) -> bool:
        """True if every time, date, number and word in an owner/due/value field is in the request."""
        meaningful = [token for token in tokenize(value) if not (token and token <= _CONNECTORS)]
        return bool(meaningful) and all(token & self.readings for token in meaningful)


def tokenize(text: str) -> list[Token]:
    """Split text into word tokens and canonical fact tokens (t=time, d=date, n=number)."""
    text = _HYPHENATED.sub(" ", normalize_text(text))
    tokens: list[Token] = []
    position = 0
    for match in _FACT.finditer(text):
        tokens.extend(_words(text[position : match.start()]))
        tokens.extend(_fact_tokens(match))
        position = match.end()
    tokens.extend(_words(text[position:]))
    return _with_bare_hours(tokens)


def _words(text: str) -> list[Token]:
    """Word tokens; a number word also reads as its number, so "eight weeks" matches "8 weeks"."""
    tokens: list[Token] = []
    for word in _WORD.findall(text):
        word = _RANGE_WORDS.get(word, word)
        number = _NUMBER_WORDS.get(word)
        tokens.append(frozenset({word, f"n{number}"}) if number is not None else frozenset({word}))
    return tokens


def _fact_tokens(match: re.Match[str]) -> list[Token]:
    """A date with a year gives two tokens, so a year is checked like any other number."""
    groups = match.groupdict()
    if groups["iso"]:
        year, month, day = (int(part) for part in groups["iso"].split("-"))
        return [_date(month, day), _year(year)]
    if groups["slash"]:
        first, second = (int(part) for part in groups["slash"].split("/"))
        dates = _date(first, second) | _date(second, first)  # MM/DD or DD/MM
        year = groups["slash_year"]
        return [dates] if year is None else [dates, _year(int(year))]
    return [_fact_token(groups)]


def _year(year: int) -> Token:
    return frozenset({f"n{year + 2000 if year < 100 else year}"})  # "27" in 31/03/27 means 2027


def _fact_token(groups: dict[str, str | None]) -> Token:
    if groups["md_month"]:
        return _date(_month_number(groups["md_month"]), _day_number(groups["md_day"]))
    if groups["dm_month"]:
        return _date(_month_number(groups["dm_month"]), _day_number(groups["dm_day"]))
    if groups["clock"]:
        hour = int(groups["clock"]) % 12 + (12 if groups["meridiem"] == "p" else 0)
        return _time(hour, int(groups["clock_min"] or 0))
    if groups["hhmm"]:
        return _time(int(groups["hhmm"]), int(groups["hhmm_min"]))
    if groups["named"]:
        return frozenset({_NAMED_TIMES[groups["named"]]})
    amount = Decimal(groups["number"].replace(",", "")) * _SCALES.get(groups["scale"] or "", 1)
    return frozenset({f"n{format(amount.normalize(), 'f')}"})


def _with_bare_hours(tokens: list[Token]) -> list[Token]:
    """A plain 1-12 after "from"/"at"/... or starting a range ("8 to 12pm") may also be a time."""
    result = list(tokens)
    for index, token in enumerate(tokens):
        hour = _plain_hour(token)
        if hour is None:
            continue
        previous = tokens[index - 1] if index > 0 else frozenset()
        starts_range = tokens[index + 1 : index + 2] == [frozenset({"to"})] and index + 2 < len(tokens)
        if previous & _HOUR_CONTEXT or starts_range:
            result[index] = token | _time(hour % 12, 0) | _time(hour % 12 + 12, 0)
    return result


def _plain_hour(token: Token) -> int | None:
    if len(token) != 1:
        return None
    (reading,) = token
    if reading.startswith("n") and reading[1:].isdigit() and 1 <= int(reading[1:]) <= 12:
        return int(reading[1:])
    return None


def _date(month: int, day: int) -> Token:
    return frozenset({f"d{month:02d}-{day:02d}"}) if 1 <= month <= 12 and 1 <= day <= 31 else frozenset()


def _time(hour: int, minute: int) -> Token:
    return frozenset({f"t{hour:02d}:{minute:02d}"}) if hour < 24 and minute < 60 else frozenset()


def _month_number(name: str) -> int:
    return _MONTHS.index(name[:3]) + 1


def _day_number(day: str) -> int:
    return int(day.rstrip("stndrh"))


# --------------------------------------------------------------------------- sentence support

_STOPWORDS = frozenset(
    "a about above after all also an and any are as at be been before being below between both but by "
    "can could did do does during each either for from had has have he her his how i if in into is it "
    "its may might more most must no nor not of on or our out over own per she should so some such than "
    "that the their them then there these they this those through to too under up us very was we were "
    "what when where which while who will with within would you your "
    # framing words that introduce content without adding a claim
    "following outlined overall key proposed propose recommended recommend suggested suggest potential "
    "illustrative section document include includes including below".split()
)


_SUFFIXES = (
    ("ations", "at"), ("ation", "at"), ("ions", ""), ("ion", ""), ("ings", ""), ("ing", ""),
    ("ies", "y"), ("ed", ""), ("es", ""), ("s", ""), ("e", ""),
)


def stem(word: str) -> str:
    """A light, symmetric stem: "students"/"student", "tracking"/"track", "migration"/"migrate"."""
    for suffix, replacement in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not (suffix == "s" and word.endswith("ss")):
            word = word[: -len(suffix)] + replacement
            break
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
        word = word[:-1]  # "planned" -> "plann" -> "plan"
    return word


def _is_canonical(reading: str) -> bool:
    """Canonical fact readings look like n8, d01-05 or t10:00."""
    return len(reading) > 1 and reading[0] in "ndt" and reading[1].isdigit()


def _stemmed(token: Token) -> Token:
    return frozenset(reading if _is_canonical(reading) else stem(reading) for reading in token)


def content_tokens(text: str) -> list[Token]:
    """Tokens that carry meaning: facts and non-stopwords of two or more letters, stemmed."""
    return [
        _stemmed(token)
        for token in tokenize(text)
        if any(_is_canonical(r) for r in token)
        or not any(r in _STOPWORDS or len(r) < 2 or r in _RANGE_WORDS.values() for r in token)
    ]


def readings_of(text: str) -> frozenset[str]:
    """Every stemmed reading in the text, for checking sentences or facts against it."""
    return frozenset().union(*content_tokens(text)) if text else frozenset()


def unsupported_words(sentence: str, source: frozenset[str]) -> tuple[int, int]:
    """(content words not found in the source, all content words) for one sentence."""
    tokens = content_tokens(sentence)
    return sum(1 for token in tokens if not token & source), len(tokens)


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=\S)")


# --------------------------------------------------------------------------- request facts checklist

_NOT_NAMES = frozenset(
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec i".split()
)
_WORD_SPAN = re.compile(r"[^\W_]+")


# Words that label a number ("Phase 1", "Week 3"), so the word after it is not what the number counts.
_NUMBER_LABELS = frozenset("phase week step stage day room level version part section item no number".split())
# The counted noun may follow its number after at most this many words ("3 student volunteers").
_MAX_COUNT_GAP = 1


@dataclass(frozen=True)
class RequestFact:
    """A name, number, date, time or amount the request states, and the sentence it comes from.

    `counted`: a number with the noun it counts ("3 volunteers"); it is only mentioned where the noun
    follows the number, so "Weeks 3-5" or a "volunteer team" elsewhere don't count as "3 volunteers".
    """

    text: str
    sentence: str
    tokens: tuple[Token, ...]
    is_name: bool
    counted: bool = False


def request_facts(request_text: str) -> list[RequestFact]:
    """Explicit facts every document must mention: names (capitalised words not starting a sentence,
    not a month, not a label before a number such as "Phase 1"), and numbers, dates, times and amounts.
    """
    facts: list[RequestFact] = []
    seen: set[tuple[Token, ...]] = set()
    for sentence in split_sentences(request_text):
        found = [(text, True, False) for text, _ in _names(sentence)] + _values(sentence)
        for text, is_name, counted in found:
            tokens = tuple(_stemmed(t) for t in tokenize(text))
            if tokens and tokens not in seen:
                seen.add(tokens)
                facts.append(RequestFact(text, sentence, tokens, is_name=is_name, counted=counted))
    return facts


def missing_facts(facts: list[RequestFact], document_text: str) -> list[RequestFact]:
    """Facts that the document text never mentions (format and number-word differences allowed)."""
    document = [_stemmed(token) for token in tokenize(document_text)]
    readings = frozenset().union(*document) if document else frozenset()
    return [fact for fact in facts if not _mentioned(fact, document, readings)]


def _mentioned(fact: RequestFact, document: list[Token], readings: frozenset[str]) -> bool:
    if fact.counted:
        number, noun = fact.tokens[0], fact.tokens[-1]
        return any(
            number & token and any(noun & later for later in document[index + 1 : index + 2 + _MAX_COUNT_GAP])
            for index, token in enumerate(document)
        )
    if not fact.is_name:
        return all(token & readings for token in fact.tokens)
    size = len(fact.tokens)
    return any(
        all(wanted & found for wanted, found in zip(fact.tokens, document[start : start + size]))
        for start in range(len(document) - size + 1)
    )


def _names(sentence: str) -> list[tuple[str, bool]]:
    return [(sentence[start:end], True) for start, end in name_spans(sentence)]


def name_spans(sentence: str) -> list[tuple[int, int]]:
    """Runs of capitalised words separated only by spaces, skipping the sentence's first word, as
    (start, end) positions. A capitalised word before a number ("Phase 1") is a label, not a name."""
    spans = list(_WORD_SPAN.finditer(sentence))
    names: list[tuple[int, int]] = []
    run: list[re.Match[str]] = []

    def close() -> None:
        if run:
            names.append((run[0].start(), run[-1].end()))
            run.clear()

    for index, span in enumerate(spans):
        word = span.group()
        following = spans[index + 1].group() if index + 1 < len(spans) else ""
        is_name = (
            index > 0
            and word[0].isupper()
            and not word[0].isdigit()
            and word.casefold() not in _NOT_NAMES
            and not following[:1].isdigit()  # "Phase 1", "Week 2": a label for a number
        )
        joined = bool(run) and sentence[run[-1].end() : span.start()].isspace()
        if is_name and (joined or not run):
            run.append(span)
            continue
        close()
        if is_name:
            run.append(span)
    close()
    return names


def _values(sentence: str) -> list[tuple[str, bool, bool]]:
    """(text, is_name=False, counted) for every value; a plain number takes the noun it counts, if any."""
    text = _HYPHENATED.sub(" ", normalize_text(sentence))
    values: list[tuple[str, bool, bool]] = []
    for match in _FACT.finditer(text):
        noun = _counted_noun(text, match) if match.group("number") and not match.group("scale") else None
        values.append((f"{match.group()} {noun}", False, True) if noun else (match.group(), False, False))
    return values


def _counted_noun(text: str, match: re.Match[str]) -> str | None:
    """The word a number counts: "3 volunteers", "8 weeks". None after a label ("Phase 1 runs"), for a
    year, or when the next word is not a noun-like word (a stopword, month, connector or another number)."""
    before = _WORD_SPAN.findall(text[: match.start()])
    if (before and before[-1] in _NUMBER_LABELS) or re.fullmatch(r"(?:19|20)\d{2}", match.group()):
        return None
    following = re.match(r"\s+([^\W\d_]{3,})", text[match.end():])
    if following is None:
        return None
    word = following.group(1)
    if word in _STOPWORDS or word in _CONNECTORS or word in _NOT_NAMES or word in _RANGE_WORDS:
        return None
    return word


def value_spans(text: str) -> list[tuple[int, int, tuple[Token, ...]]]:
    """Every number, date, time or amount in the text: (start, end, canonical tokens).

    Positions refer to the original text, so a caller can mark the exact value.
    """
    lowered = "".join(char.lower() if len(char.lower()) == 1 else char for char in text)
    lowered = _HYPHENATED.sub(" ", lowered)  # same length: one character becomes one space
    return [(m.start(), m.end(), tuple(_fact_tokens(m))) for m in _FACT.finditer(lowered)]


# --------------------------------------------------------------------------- calendar dates and durations

_DURATION = re.compile(
    r"\b(?P<count>\d{1,3}|" + "|".join(_NUMBER_WORDS) + r")[\s-]*(?:(?:working|business|calendar)\s+)?(?P<unit>day|week|month)s?\b"
)
_START_WORDS = ("start", "begin", "commenc", "kick")


@dataclass(frozen=True)
class DerivedEnd:
    """An end date code derived from the request's start date and duration."""

    start: date
    duration: str
    end: date


def full_dates(text: str | None) -> list[date]:
    """Every full calendar date (day, month and year) in text such as "1 February 2027"."""
    if not text:
        return []
    tokens = tokenize(text)
    found: list[date] = []
    for index, token in enumerate(tokens):
        days = sorted(r for r in token if _is_canonical(r) and r.startswith("d"))
        if len(days) != 1:  # not a date, or an ambiguous 01/02
            continue
        for following in tokens[index + 1 : index + 3]:
            years = [int(r[1:]) for r in following if _is_canonical(r) and r.startswith("n")]
            if years and 1900 <= years[0] <= 2100:
                month, day = (int(part) for part in days[0][1:].split("-"))
                try:
                    found.append(date(years[0], month, day))
                except ValueError:
                    pass
                break
    return found


def parse_date(text: str | None) -> date | None:
    """The first full calendar date in the text, or None."""
    dates = full_dates(text)
    return dates[0] if dates else None


def derived_end_date(request_text: str) -> DerivedEnd | None:
    """Start date + duration -> end date, when the request states exactly one of each.

    The start date must be the only full date in a sentence mentioning a start ("Start date: 5 January
    2027", "begins on ..."). "8 weeks" from 5 January 2027 ends on 2 March 2027 (start + 56 days).
    """
    starts = [
        dates[0]
        for sentence in split_sentences(request_text)
        if any(word in normalize_text(sentence) for word in _START_WORDS)
        and len(dates := full_dates(sentence)) == 1
    ]
    durations = list(_DURATION.finditer(_HYPHENATED.sub(" ", normalize_text(request_text))))
    if len(starts) != 1 or len(durations) != 1:
        return None
    count_text, unit = durations[0].group("count"), durations[0].group("unit")
    count = int(count_text) if count_text.isdigit() else _NUMBER_WORDS[count_text]
    start = starts[0]
    if unit == "month":
        end = _add_months(start, count)
    else:
        end = start + timedelta(days=count * (7 if unit == "week" else 1))
    return DerivedEnd(start=start, duration=durations[0].group(), end=end)


def _add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def format_date(value: date) -> str:
    """E.g. "2 March 2027"."""
    return f"{value.day} {value:%B %Y}"
