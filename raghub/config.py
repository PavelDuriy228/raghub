import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


YANDEX_CALLBACK_PATH = "/api/v1/admin/yandex/callback"
DEFAULT_YANDEX_REDIRECT = "http://localhost:8000" + YANDEX_CALLBACK_PATH
MIN_REFRESH_INTERVAL_MINUTES = 60


@dataclass(frozen=True)
class Settings:
    database: Path = Path("data/hub.sqlite3")
    demo: bool = False
    demo_http: bool = False
    admin_key: str = ""
    model_url: str = ""
    model_key: str = ""
    chat_model: str = ""
    embedding_model: str = ""
    model_timeout: float = 180
    reasoning_effort: str = ""
    connector_origins: tuple[str, ...] = ()
    source_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    yandex_client_id: str = ""
    yandex_client_secret: str = field(default="", repr=False)
    yandex_redirect_uri: str = DEFAULT_YANDEX_REDIRECT

    @classmethod
    def from_env(cls):
        return cls(
            database=Path(os.getenv("RAGHUB_DATABASE", "data/hub.sqlite3")),
            demo=os.getenv("RAGHUB_DEMO") == "1",
            demo_http=os.getenv("RAGHUB_DEMO_HTTP") == "1",
            admin_key=os.getenv("RAGHUB_ADMIN_KEY", ""),
            model_url=os.getenv("RAGHUB_MODEL_URL", "").rstrip("/"),
            model_key=os.getenv("RAGHUB_MODEL_KEY", ""),
            chat_model=os.getenv("RAGHUB_CHAT_MODEL", ""),
            embedding_model=os.getenv("RAGHUB_EMBEDDING_MODEL", ""),
            model_timeout=float(os.getenv("RAGHUB_MODEL_TIMEOUT", "180")),
            reasoning_effort=os.getenv("RAGHUB_REASONING_EFFORT", ""),
            connector_origins=tuple(value.strip().rstrip("/") for value in
                                    os.getenv("RAGHUB_CONNECTOR_ORIGINS", "").split(",") if value.strip()),
            source_tokens={name: value for name, value in os.environ.items()
                           if name.startswith("RAGHUB_SOURCE_TOKEN_") and value},
            yandex_client_id=os.getenv("RAGHUB_YANDEX_CLIENT_ID", "").strip(),
            yandex_client_secret=os.getenv("RAGHUB_YANDEX_CLIENT_SECRET", "").strip(),
            yandex_redirect_uri=os.getenv("RAGHUB_YANDEX_REDIRECT_URI", DEFAULT_YANDEX_REDIRECT).strip(),
        )

    @property
    def yandex_configured(self):
        return bool(self.yandex_client_id and self.yandex_client_secret)

    def validate(self):
        for value in self.connector_origins:
            uri = urlsplit(value)
            if (uri.scheme not in {"http", "https"} or not uri.hostname or uri.username or uri.password
                    or uri.path not in {"", "/"} or uri.query or uri.fragment):
                raise RuntimeError("RAGHUB_CONNECTOR_ORIGINS must contain origins such as https://jira.company.ru.")
            try:
                uri.port
            except ValueError:
                raise RuntimeError("Invalid port in RAGHUB_CONNECTOR_ORIGINS.") from None
        if not 0 < self.model_timeout <= 600:
            raise RuntimeError("RAGHUB_MODEL_TIMEOUT must be between 0 and 600 seconds.")
        if self.reasoning_effort not in {"", "none", "low", "medium", "high"}:
            raise RuntimeError("Invalid RAGHUB_REASONING_EFFORT.")
        if not self.demo and len(self.admin_key) < 32:
            raise RuntimeError("Set RAGHUB_ADMIN_KEY to a random key of at least 32 characters.")
        if (self.chat_model or self.embedding_model) and not self.model_url:
            raise RuntimeError("Set RAGHUB_MODEL_URL when configuring a model.")
        if bool(self.yandex_client_id) != bool(self.yandex_client_secret):
            raise RuntimeError("Set both RAGHUB_YANDEX_CLIENT_ID and RAGHUB_YANDEX_CLIENT_SECRET.")
        if self.yandex_configured:
            uri = urlsplit(self.yandex_redirect_uri)
            local = uri.hostname in {"localhost", "127.0.0.1", "::1"}
            if (
                (uri.scheme != "https" and not (uri.scheme == "http" and local))
                or not uri.hostname or uri.username is not None
                or uri.path != YANDEX_CALLBACK_PATH or uri.query or uri.fragment
            ):
                raise RuntimeError("Set a valid Yandex callback URI for RAG Hub.")
