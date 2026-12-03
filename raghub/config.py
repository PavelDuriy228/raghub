import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database: Path = Path("data/hub.sqlite3")
    demo: bool = False
    admin_key: str = ""
    model_url: str = ""
    model_key: str = ""
    chat_model: str = ""
    embedding_model: str = ""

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
        )

    def validate(self):
        if not self.demo and len(self.admin_key) < 32:
            raise RuntimeError("Set RAGHUB_ADMIN_KEY to a random key of at least 32 characters.")
        if (self.chat_model or self.embedding_model) and not self.model_url:
            raise RuntimeError("Set RAGHUB_MODEL_URL when configuring a model.")
