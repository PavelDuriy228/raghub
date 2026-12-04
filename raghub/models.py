from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import MIN_REFRESH_INTERVAL_MINUTES

Role = Literal["admin", "owner", "security", "agent", "user"]
SourceKind = Literal["notion", "yandex_disk", "github", "gitlab", "jira", "confluence", "internal_api", "upload"]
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


class SourceWarning(BaseModel):
    source_id: str
    source_name: str
    message: str


class SearchResult(BaseModel):
    request_id: str
    strategy: str
    hits: list[Citation]
    warnings: list[SourceWarning] = Field(default_factory=list)
    warnings: list[SourceWarning] = Field(default_factory=list)


class AnswerResult(BaseModel):
    request_id: str
    answer: str
    citations: list[Citation]
    model: str
    status: Literal["answered", "no_answer"]
    warnings: list[SourceWarning] = Field(default_factory=list)
    warnings: list[SourceWarning] = Field(default_factory=list)


class SourceSummary(BaseModel):
    id: str
    name: str
    kind: SourceKind
    status: str
    documents: int
    chunks: int
    last_sync: str | None
    detail: str | None
    warning: str | None = None
    fixture: bool = False
    manageable: bool = False
    config: dict = Field(default_factory=dict)
    schedule: dict | None = None
    warning: str | None = None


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
    warning: str | None = None
    warning: str | None = None


class SourceInput(Input):
    name: str = Field(min_length=2, max_length=100)
    kind: SourceKind
    document_ids: list[str] = Field(default_factory=list, max_length=12)
    repository: str = Field(default="", max_length=150)
    ref: str = Field(default="", max_length=150)
    base_url: str = Field(default="", max_length=2048)
    edition: Literal["cloud", "server"] = "cloud"
    username: str = Field(default="", max_length=254)
    jql: str = Field(default="", max_length=2000)
    space: str = Field(default="", max_length=128)
    include_blogs: bool = False
    include_comments: bool = False
    include_labels: bool = False
    max_documents: int = Field(default=200, ge=1, le=1000)
    auth_mode: Literal["none", "bearer", "basic"] = "bearer"
    items_path: str = Field(default="items", max_length=150)
    id_field: str = Field(default="id", max_length=150)
    title_field: str = Field(default="title", max_length=150)
    text_field: str = Field(default="text", max_length=150)
    url_field: str = Field(default="url", max_length=150)
    next_field: str = Field(default="next", max_length=150)
    text_format: Literal["text", "html"] = "text"


class SyncInput(Input):
    token: str = Field(default="", max_length=4096, repr=False)


class ScheduleInput(Input):
    interval_minutes: int = Field(default=0, ge=0, le=43200, description="Интервал проверки в минутах. 0 отключает расписание.")
    refresh_interval_minutes: int = Field(
        default=0, ge=0, le=43200,
        description=f"{MIN_REFRESH_INTERVAL_MINUTES}–43200 минут до обновления индекса после изменений. 0 — в 03:00 МСК.",
        json_schema_extra={"anyOf": [{"const": 0}, {"minimum": MIN_REFRESH_INTERVAL_MINUTES}]},
    )
    token_env: str = Field(default="", pattern=r"^(?:RAGHUB_SOURCE_TOKEN_[A-Z0-9_]+)?$", max_length=100)

    @field_validator("refresh_interval_minutes")
    @classmethod
    def validate_refresh_interval(cls, value):
        if 0 < value < MIN_REFRESH_INTERVAL_MINUTES:
            raise ValueError(f"Укажите 0 для ночного обновления или не менее {MIN_REFRESH_INTERVAL_MINUTES} минут.")
        return value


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
