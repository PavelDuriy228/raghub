import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


GOOGLE_CALLBACK_PATH = "/api/v1/admin/google/callback"
DEFAULT_GOOGLE_REDIRECT = "http://localhost:8000" + GOOGLE_CALLBACK_PATH


@dataclass(frozen=True)
class Settings:
    database: Path = Path("data/hub.sqlite3")
    demo: bool = False
    admin_key: str = ""
    model_url: str = ""
    model_key: str = ""
    chat_model: str = ""
    embedding_model: str = ""
    model_timeout: float = 180
    reasoning_effort: str = ""
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    google_redirect_uri: str = DEFAULT_GOOGLE_REDIRECT

    @classmethod
    def from_env(cls):
        return cls(
            database=Path(os.getenv("RAGHUB_DATABASE", "data/hub.sqlite3")),
            demo=os.getenv("RAGHUB_DEMO") == "1",
            admin_key=os.getenv("RAGHUB_ADMIN_KEY", ""),
            model_url=os.getenv("RAGHUB_MODEL_URL", "").rstrip("/"),
            model_key=os.getenv("RAGHUB_MODEL_KEY", ""),
            chat_model=os.getenv("RAGHUB_CHAT_MODEL", ""),
            embedding_model=os.getenv("RAGHUB_EMBEDDING_MODEL", ""),
            model_timeout=float(os.getenv("RAGHUB_MODEL_TIMEOUT", "180")),
            reasoning_effort=os.getenv("RAGHUB_REASONING_EFFORT", ""),
            google_client_id=os.getenv("RAGHUB_GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=os.getenv("RAGHUB_GOOGLE_CLIENT_SECRET", "").strip(),
            google_redirect_uri=os.getenv("RAGHUB_GOOGLE_REDIRECT_URI", DEFAULT_GOOGLE_REDIRECT).strip(),
        )

    @property
    def google_configured(self):
        return bool(self.google_client_id and self.google_client_secret)

    def validate(self):
        if not 0 < self.model_timeout <= 600:
            raise RuntimeError("RAGHUB_MODEL_TIMEOUT must be between 0 and 600 seconds.")
        if self.reasoning_effort not in {"", "none", "low", "medium", "high"}:
            raise RuntimeError("Invalid RAGHUB_REASONING_EFFORT.")
        if not self.demo and len(self.admin_key) < 32:
            raise RuntimeError("Set RAGHUB_ADMIN_KEY to a random key of at least 32 characters.")
        if (self.chat_model or self.embedding_model) and not self.model_url:
            raise RuntimeError("Set RAGHUB_MODEL_URL when configuring a model.")
        if bool(self.google_client_id) != bool(self.google_client_secret):
            raise RuntimeError("Set both RAGHUB_GOOGLE_CLIENT_ID and RAGHUB_GOOGLE_CLIENT_SECRET.")
        if self.google_configured:
            uri = urlsplit(self.google_redirect_uri)
            local = uri.hostname in {"localhost", "127.0.0.1", "::1"}
            if (
                (uri.scheme != "https" and not (uri.scheme == "http" and local))
                or not uri.hostname or uri.username is not None
                or uri.path != GOOGLE_CALLBACK_PATH or uri.query or uri.fragment
            ):
                raise RuntimeError("Set a valid Google callback URI for RAG Hub.")
