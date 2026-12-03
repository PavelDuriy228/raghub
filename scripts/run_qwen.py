"""Run RAG Hub with the local Qwen2.5 7B Ollama model."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    defaults = {
        "RAGHUB_DEMO": "1",
        "RAGHUB_MODEL_URL": "http://127.0.0.1:11434/v1",
        "RAGHUB_CHAT_MODEL": "qwen2.5:7b-instruct",
        "RAGHUB_EMBEDDING_MODEL": "bge-m3:latest",
        "RAGHUB_MODEL_TIMEOUT": "180",
    }
    for key, value in defaults.items():
        os.environ.setdefault(key, value)
    import uvicorn

    uvicorn.run("raghub.api:app", host="127.0.0.1", port=int(os.getenv("RAGHUB_PORT", "8000")))


if __name__ == "__main__":
    main()
