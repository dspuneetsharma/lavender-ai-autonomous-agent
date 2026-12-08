"""Typed data contracts: API bodies, LLM outputs (analysis, draft, revision) and document sections.

LLM-facing models are kept small, because their JSON Schema is sent with every call and a small model
fills fewer fields more reliably. A label marks a proposal; an item without a label is a fact from the
request. Owner, due and value exist only on table rows.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.config import get_settings

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
RequestedItemId = Annotated[str, StringConstraints(pattern=r"^R\d+$")]
AssumptionId = Annotated[str, StringConstraints(pattern=r"^A\d+$")]
SectionId = Annotated[str, StringConstraints(pattern=r"^S\d+$")]

DocumentCategory = Literal["record", "planning"]
ProposalLabel = Literal["Proposed", "Recommended", "Potential", "Illustrative"]
PROPOSAL_LABELS: tuple[str, ...] = ("Proposed", "Recommended", "Potential", "Illustrative")
TaskStatus = Literal["done", "failed", "skipped"]
# body: a planned section; assumptions / questions: the closing sections code builds before the review.
SectionKind = Literal["body", "assumptions", "questions"]
RunStatus = Literal["success", "partial", "failed"]


class LLMModel(BaseModel):
    """Base for the analysis: unknown fields are rejected, so a misnamed field is retried, not lost."""

    model_config = ConfigDict(extra="forbid")


class DraftModel(BaseModel):
    """Base for draft and revision content: extra fields (e.g. a repeated heading) are ignored rather than
    costing a whole retry; a dropped field can only lose content, which the coverage checks catch."""

    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------- analysis


class RequestedItem(LLMModel):
    """Something the user explicitly asked the document to contain."""

    id: RequestedItemId
    description: NonEmptyStr


class Assumption(LLMModel):
    """A planning choice the agent made where the request was silent."""

    id: AssumptionId
    statement: NonEmptyStr
    rationale: NonEmptyStr


class MissingInfo(LLMModel):
    """A requested item for which the request supplies no source facts."""

    item_id: NonEmptyStr = Field(description="The requested item's id exactly, e.g. R1")
    detail: NonEmptyStr


class OutlineSection(LLMModel):
    """One planned section, in document order."""

    title: NonEmptyStr
    covers: list[NonEmptyStr] = Field(
        default_factory=list, description="Ids of the requested items it fulfils, exactly as in requested_items (R1, R2)"
    )
    table: bool = Field(False, description="true for rows with owners, dates or amounts")


class SchedulePhase(LLMModel):
    """A dated phase the request states; code checks that a phase starts after those it depends on."""

    name: NonEmptyStr
    start: str | None = Field(None, description="As the request writes it")
    end: str | None = Field(None, description="As the request writes it")
    depends_on: list[str] = Field(default_factory=list, description="Phases that must finish first")


class Analysis(LLMModel):
    """Output of the analyze call: what was asked, what is known, and the section outline."""

    is_document_request: bool
    refusal_reason: str | None = Field(None, description="Only when is_document_request is false")
    # Plain strings, not nullable: strict mode then makes the model write them (a null title failed S04).
    title: str = Field("", description="Names the subject; empty only when is_document_request is false")
    document_type: str = Field(
        "", description="e.g. 'meeting minutes', 'project plan'; empty only when is_document_request is false"
    )
    category: DocumentCategory | None = Field(
        None, description="record = what happened; planning = what should happen"
    )
    requested_items: list[RequestedItem] = Field(default_factory=list)
    facts: list[NonEmptyStr] = Field(default_factory=list, description="Facts the request states, short")
    missing_info: list[MissingInfo] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    outline: list[OutlineSection] = Field(default_factory=list)
    schedule: list[SchedulePhase] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> "Analysis":
        """A document request needs its descriptors. Ids in covers and missing_info that are not requested
        items are checked by the planner instead, so its retry feedback can list the valid ids."""
        if self.is_document_request:
            absent = [name for name in ("title", "document_type", "category") if not str(getattr(self, name) or "").strip()]
            if absent:
                raise ValueError(f"document requests must set: {', '.join(absent)}")
        return self


# --------------------------------------------------------------------------- plan (built by code)


class PlannedSection(BaseModel):
    """An outline section with the id and required flag code gives it."""

    id: SectionId
    title: NonEmptyStr
    covers: list[RequestedItemId] = Field(default_factory=list)
    table: bool = False
    required: bool = True


class Plan(BaseModel):
    """The sections to draft, plus requested items the automatic Assumptions section fulfils."""

    sections: list[PlannedSection]
    assumptions_cover: list[RequestedItemId] = Field(default_factory=list)


# --------------------------------------------------------------------------- draft and revision


def _known_label(value: object) -> object:
    """Accept "proposed" or "Proposed:"; anything else non-empty that isn't a label means a suggestion."""
    if not isinstance(value, str):
        return value
    cleaned = value.strip().strip(":").strip()
    if not cleaned:
        return None
    for label in PROPOSAL_LABELS:
        if cleaned.casefold() == label.casefold():
            return label
    return "Proposed"


class Bullet(DraftModel):
    """A bullet point. A label marks the agent's suggestion; no label means a fact from the request."""

    text: NonEmptyStr
    label: ProposalLabel | None = None

    @field_validator("label", mode="before")
    @classmethod
    def _normalise_label(cls, value: object) -> object:
        return _known_label(value)

    @property
    def is_proposal(self) -> bool:
        return self.label is not None


class Item(Bullet):
    """A table row (or a bullet, with no owner, due or value)."""

    owner: str | None = None
    due: str | None = None
    value: str | None = None


class ColumnLabels(DraftModel):
    """Header text for the table columns."""

    text: NonEmptyStr
    owner: str | None = None
    due: str | None = None
    value: str | None = None


class DraftTable(DraftModel):
    columns: ColumnLabels
    rows: list[Item]


class DraftSection(DraftModel):
    """One section's content; the heading comes from the outline, matched by id."""

    id: SectionId
    paragraphs: list[NonEmptyStr] = Field(default_factory=list)
    items: list[Bullet] = Field(default_factory=list)
    table: DraftTable | None = None

    @field_validator("paragraphs", "items", mode="before")
    @classmethod
    def _drop_empty_entries(cls, value: object) -> object:
        """An empty paragraph or null bullet carries nothing; drop it instead of rejecting the reply."""
        if isinstance(value, list):
            return [entry for entry in value if entry and not (isinstance(entry, str) and not entry.strip())]
        return value


class Draft(DraftModel):
    """Output of a draft call: the sections it was asked to write."""

    sections: list[DraftSection]


class Revision(DraftModel):
    """Output of the revise call: only the sections it changed, and a short list of the changes."""

    changes: list[NonEmptyStr] = Field(default_factory=list)
    sections: list[DraftSection] = Field(default_factory=list)


# --------------------------------------------------------------------------- document content


class Table(BaseModel):
    """A rendered table: column labels plus rows."""

    columns: ColumnLabels
    rows: list[Item]


class Section(BaseModel):
    """One document section after drafting; checked, revised and rendered."""

    id: SectionId
    heading: NonEmptyStr
    paragraphs: list[str] = Field(default_factory=list)
    items: list[Item] = Field(default_factory=list)
    table: Table | None = None
    required: bool = True
    covers: list[RequestedItemId] = Field(default_factory=list)
    missing_source_note: str | None = None
    kind: SectionKind = "body"


# --------------------------------------------------------------------------- API


class AgentRequest(BaseModel):
    """Body of POST /agent."""

    request: NonEmptyStr = Field(examples=["Create meeting minutes for our Monday product sync..."])

    @field_validator("request")
    @classmethod
    def _within_length_limit(cls, value: str) -> str:
        limit = get_settings().max_request_chars
        if len(value) > limit:
            raise ValueError(f"request must be at most {limit} characters")
        return value


class TaskReport(BaseModel):
    """One planned section or pipeline step, as shown to the user."""

    id: str
    title: str
    tool: str
    required: bool
    status: TaskStatus
    detail: str | None = None


class UsageReport(BaseModel):
    """LLM usage for one request."""

    llm_calls: int
    failed_attempts: int
    tokens_used: int
    duration_s: float
    wait_s: float = Field(0.0, description="Seconds spent waiting for the per-minute token limit")
    cached_tokens: int = Field(0, description="Prompt tokens served from the provider's cache")


class AgentResponse(BaseModel):
    """Body returned by POST /agent."""

    status: RunStatus
    message: str
    title: str | None = None
    document_url: str | None = None
    plan: list[TaskReport] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    usage: UsageReport | None = None
