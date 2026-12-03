import base64
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .connectors import load_remote, uploaded_document
from .models import Query
from .policy import key_hash

FIXTURES = Path(__file__).with_name("fixtures")
SOURCES = (
    ("demo-docs", "Регламенты поддержки", "google_docs", {"document_ids": ["demo-refunds", "demo-onboarding"]}),
    ("demo-github", "Инженерный runbook", "github", {"repository": "demo-team/ops-runbook", "ref": "main"}),
    ("demo-files", "Документы команды", "upload", {}),
)
PEOPLE = (
    ("demo-admin", "Администратор", "admin", "rh_demo_admin_local"),
    ("demo-owner", "Владелец знаний", "owner", "rh_demo_owner_local"),
    ("demo-security", "Специалист ИБ", "security", "rh_demo_security_local"),
    ("demo-agent", "Ассистент поддержки", "agent", "rh_demo_agent_local"),
    ("demo-engineer", "Инженер", "user", "rh_demo_engineer_local"),
    ("demo-guest", "Гость", "user", "rh_demo_guest_local"),
)


def public_presets():
    return [{"id": uid, "name": name, "role": role, "key": key} for uid, name, role, key in PEOPLE]


def docs_response(title, markdown):
    blocks = []
    rows = []

    def paragraph(text):
        return {"paragraph": {"elements": [{"textRun": {"content": text + "\n"}}]}}

    for line in markdown.splitlines():
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if not all(cell == "---" for cell in cells):
                rows.append({"tableCells": [{"content": [paragraph(cell)]} for cell in cells]})
            continue
        if rows:
            blocks.append({"table": {"tableRows": rows}})
            rows = []
        if line:
            blocks.append(paragraph(line.removeprefix("# ")))
    if rows:
        blocks.append({"table": {"tableRows": rows}})
    return {"title": title, "tabs": [{"documentTab": {"body": {"content": blocks}}}]}


def fixture_documents(kind, config):
    if kind == "upload":
        return [uploaded_document(name, (FIXTURES / name).read_bytes()) for name in ("faq.html", "reports.txt")]

    commit, tree = "a" * 40, "b" * 40
    blobs = {}
    items = []
    for path, file in (("docs/incidents.md", "incidents.md"), ("README.md", "deployment.md")):
        content = (FIXTURES / file).read_bytes()
        sha = hashlib.sha1(content).hexdigest()
        blobs[sha] = base64.b64encode(content).decode()
        items.append({"path": path, "sha": sha, "type": "blob", "mode": "100644", "size": len(content)})

    def response(request):
        path = request.url.path
        if path.endswith("/demo-refunds"):
            return httpx.Response(200, json=docs_response("Регламент возвратов", (FIXTURES / "refunds.md").read_text()))
        if path.endswith("/demo-onboarding"):
            return httpx.Response(200, json=docs_response("Старт в рабочем кабинете", (FIXTURES / "onboarding.md").read_text()))
        if path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": commit, "commit": {"tree": {"sha": tree}}})
        if path.endswith(f"/git/trees/{tree}"):
            return httpx.Response(200, json={"tree": items, "truncated": False})
        if sha := blobs.get(path.rsplit("/", 1)[-1]):
            return httpx.Response(200, json={"encoding": "base64", "content": sha})
        return httpx.Response(404)

    documents = load_remote(kind, config, "", httpx.MockTransport(response))
    return [replace(document, url=None) for document in documents]


def seed(hub):
    with hub.db.connect(write=True) as connection:
        if connection.execute("SELECT 1 FROM meta WHERE key = 'demo_seed'").fetchone():
            return
        connection.executemany("INSERT OR IGNORE INTO principals(id, name, role, key_hash) VALUES (?, ?, ?, ?)", [
            (uid, name, role, key_hash(key)) for uid, name, role, key in PEOPLE
        ])
        connection.executemany("INSERT OR IGNORE INTO sources(id, name, kind, config, owner_id) VALUES (?, ?, ?, ?, 'demo-owner')", [
            (uid, name, kind, json.dumps({**config, "fixture": True})) for uid, name, kind, config in SOURCES
        ])
        connection.executemany("INSERT OR IGNORE INTO grants VALUES (?, ?, 1, 1)", [
            (uid, source_id)
            for uid in ("demo-owner", "demo-agent", "demo-engineer", "demo-guest")
            for source_id, *_ in SOURCES if uid != "demo-guest" or source_id != "demo-github"
        ])
    admin = hub.login(PEOPLE[0][3], "")
    for source_id, *_ in SOURCES:
        hub.sync(admin, source_id)
    if not (hub.settings.chat_model or hub.settings.embedding_model):
        seed_history(hub)
    with hub.db.connect(write=True) as connection:
        connection.execute("INSERT INTO meta VALUES ('demo_seed', '1')")


def seed_history(hub):
    engineer = hub.login(PEOPLE[3][3], PEOPLE[4][3])
    guest = hub.login(PEOPLE[3][3], PEOPLE[5][3])
    prompts = (
        ("Сколько дней действует возврат оплаты за подписку?", "demo-docs", guest),
        ("Каков порядок эскалации инцидентов P1?", "demo-github", engineer),
        ("Когда поддержка принимает обращения?", "demo-files", guest),
        ("Сколько действует ссылка приглашения?", "demo-docs", engineer),
        ("Каков порядок эскалации инцидентов P1?", "demo-github", guest),
        ("Куда писать по возврату оплаты? qa@example.invalid", "demo-docs", engineer),
    )
    now = datetime.now(timezone.utc)
    for days, total in enumerate((5, 9, 6, 8, 4, 6, 3)):
        for index in range(total):
            question, source, session = prompts[(days + index) % len(prompts)]
            ts = min(now, now - timedelta(days=days) + timedelta(seconds=index)).isoformat(timespec="milliseconds")
            hub.retrieval(session, Query(query=question, source_ids=[source]), answer=True, ts=ts)
