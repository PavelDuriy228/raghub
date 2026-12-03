from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["admin", "owner", "security", "agent", "user"]
SourceKind = Literal["google_docs", "google_drive", "github", "upload"]
Scope = Literal["index", "response", "both"]
Action = Literal["label", "last4", "remove", "hash"]
MAX_TOP_K = 12


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Query(Input):
    query: str = Field(min_length=2, max_length=1600, description="Вопрос или поисковый запрос")
    top_k: int = Field(default=5, ge=1, le=MAX_TOP_K)
    source_ids: list[str] | None = Field(default=None, max_length=32)


class AnswerQuery(Query):
    as_of: date | None = Field(default=None, description="Дата отсчёта для относительных вопросов")


class Citation(BaseModel):
    number: int
    source_id: str
    source_name: str
    source_kind: SourceKind
    document_id: str
    chunk_id: int
    position: int
    version: int
    title: str
    quote: str
    url: str
    score: float


class SearchResult(BaseModel):
    request_id: str
    strategy: str
    hits: list[Citation]


class AnswerResult(BaseModel):
    request_id: str
    answer: str
    citations: list[Citation]
    model: str
    status: Literal["answered", "no_answer"]


class SourceSummary(BaseModel):
    id: str
    name: str
    kind: SourceKind
    status: str
    documents: int
    chunks: int
    last_sync: str | None
    detail: str | None
    fixture: bool = False
    manageable: bool = False
    config: dict = Field(default_factory=dict)


class DocumentResult(BaseModel):
    id: str
    title: str
    source_id: str
    source_name: str
    url: str
    version: int
    updated_at: str
    text: str
    versions: list[dict]
    entities: list[dict]


class SourceInput(Input):
    name: str = Field(min_length=2, max_length=100)
    kind: SourceKind
    document_ids: list[str] = Field(default_factory=list, max_length=12)
    repository: str = Field(default="", max_length=150)
    ref: str = Field(default="", max_length=150)


class SyncInput(Input):
    token: str = Field(default="", max_length=4096, repr=False)


class SourceCheckInput(SourceInput):
    token: str = Field(default="", max_length=4096, repr=False)


class PrincipalInput(Input):
    name: str = Field(min_length=2, max_length=80)
    role: Role


class GrantInput(Input):
    principal_id: str = Field(max_length=80)
    source_id: str = Field(max_length=80)
    search: bool
    read: bool


class AccessCheckInput(Input):
    principal_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=80)
    user_id: str | None = Field(default=None, min_length=1, max_length=80)


class AccessDecision(BaseModel):
    source_id: str
    principal_id: str | None = None
    action: Literal["search", "read"]
    decision: Literal["allow", "deny"]
    reason: Literal["explicit_grant", "default_deny", "source_unavailable"]
    rule: str


class AccessCheckResult(BaseModel):
    search: bool
    read: bool
    decisions: list[AccessDecision]


class FeedbackInput(Input):
    useful: bool
    comment: str = Field(default="", max_length=800)


class RuleInput(Input):
    name: str = Field(min_length=2, max_length=80)
    pattern: str = Field(min_length=1, max_length=600)
    flags: str = Field(default="i", pattern="^[ims]*$", max_length=3)
    action: Action = "label"
    label: str = Field(default="REDACTED", pattern=r"^[A-Z][A-Z0-9_]{1,39}$")
    scope: Scope = "both"
    priority: int = Field(default=100, ge=0, le=999)
    exceptions: list[str] = Field(default_factory=list, max_length=20)
    enabled: bool = True


class RuleTest(Input):
    model_config = ConfigDict(str_strip_whitespace=False)

    rule: RuleInput
    text: str = Field(max_length=8000)
