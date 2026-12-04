import base64
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .connectors import ENTERPRISE_KINDS, connector_config, load_remote, uploaded_document
from .demo_upstream import ORIGIN, application
from .models import Query, SourceInput
from .policy import HubError, Principal, Session, key_hash

FIXTURES = Path(__file__).with_name("fixtures")
SOURCES = (
    ("demo-docs", "Регламенты поддержки", "yandex_disk", {"document_ids": ["disk:/RAG Hub/refunds.md", "disk:/RAG Hub/onboarding.md"]}),
    ("demo-github", "Инженерный runbook", "github", {"repository": "demo-team/ops-runbook", "ref": "main"}),
    ("demo-files", "Документы команды", "upload", {}),
    ("demo-notion", "Публикация знаний · Notion", "notion", {"document_ids": ["01234567-89ab-cdef-0123-456789abcdef"]}),
    ("demo-jira", "Очередь уведомлений", "jira", {"base_url": ORIGIN, "edition": "server", "jql": "project = BEACON ORDER BY key"}),
    ("demo-confluence", "Дежурства Маяка", "confluence", {
        "base_url": ORIGIN + "/wiki", "edition": "server", "space": "BEACON", "include_blogs": True,
    }),
    ("demo-gitlab", "Релизы Маяка", "gitlab", {"base_url": ORIGIN, "repository": "42", "ref": "main"}),
    ("demo-internal-api", "Контроль запуска Маяка", "internal_api", {
        "base_url": ORIGIN + "/knowledge", "auth_mode": "none", "items_path": "data.documents",
    }),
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


def fixture_documents(kind, config, *, use_http=False):
    if kind == "upload":
        samples = FIXTURES.parents[1] / "documents" / "test-import"
        paths = (FIXTURES / "faq.html", FIXTURES / "reports.txt", samples / "04-orbita-rooms.docx", samples / "05-beacon-release.pdf")
        return [uploaded_document(path.name, path.read_bytes()) for path in paths]
    if kind in ENTERPRISE_KINDS:
        transport = None if use_http else httpx.WSGITransport(app=application)
        documents = load_remote(kind, config, "local-demo" if kind in {"jira", "confluence"} else "",
                                transport, allowed_origins=(ORIGIN,))
        return [replace(document, url=None) for document in documents]
    if kind == "notion":
        uid = config["document_ids"][0]

        def notion_response(request):
            if request.url.path == "/v1/pages/" + uid:
                return httpx.Response(200, json={"properties": {"title": {"type": "title", "title": [
                    {"plain_text": "Публикация базы знаний"},
                ]}}})
            if request.url.path == f"/v1/blocks/{uid}/children":
                return httpx.Response(200, json={"results": [{"id": "fixture", "type": "paragraph", "paragraph": {
                    "rich_text": [{"plain_text": "Перед публикацией базы знаний владелец проверяет актуальность документов. "
                                   "Согласование публикации занимает 2 рабочих дня. Контакт: knowledge@example.invalid."}],
                }}], "has_more": False})
            return httpx.Response(404)

        return [replace(doc, url=None) for doc in load_remote("notion", config, "synthetic-notion-token", httpx.MockTransport(notion_response))]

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
        if path == "/v1/disk/resources":
            name = Path(request.url.params["path"]).name
            return httpx.Response(200, json={"name": name, "type": "file", "size": 2000})
        if path == "/v1/disk/resources/download":
            name = Path(request.url.params["path"]).name
            return httpx.Response(200, json={"href": "https://downloader.disk.yandex.ru/" + name})
        if request.url.host == "downloader.disk.yandex.ru":
            return httpx.Response(200, content=(FIXTURES / path.lstrip("/")).read_bytes())
        if path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": commit, "commit": {"tree": {"sha": tree}}})
        if path.endswith(f"/git/trees/{tree}"):
            return httpx.Response(200, json={"tree": items, "truncated": False})
        if sha := blobs.get(path.rsplit("/", 1)[-1]):
            return httpx.Response(200, json={"encoding": "base64", "content": sha})
        return httpx.Response(404)

    documents = load_remote(kind, config, "demo-token" if kind == "yandex_disk" else "", httpx.MockTransport(response))
    if kind == "yandex_disk":
        documents = [replace(doc, key="demo-" + Path(doc.key).stem) for doc in documents]
    return [replace(document, url=None) for document in documents]


def seed(hub):
    # New fixture sources get initial grants once. Upgrades preserve explicitly revoked access.
    pending = []
    with hub.db.connect(write=True) as connection:
        fresh = not connection.execute("SELECT 1 FROM meta WHERE key='demo_seed'").fetchone()
        refresh_files = not connection.execute("SELECT 1 FROM meta WHERE key='demo_office_files'").fetchone()
        if fresh:
            connection.executemany("INSERT OR IGNORE INTO principals(id, name, role, key_hash) VALUES (?, ?, ?, ?)", [
                (uid, name, role, key_hash(key)) for uid, name, role, key in PEOPLE
            ])
        for uid, name, kind, fields in SOURCES:
            config = connector_config(SourceInput(kind=kind, name=name, **fields), (ORIGIN,))
            inserted = connection.execute(
                """INSERT OR IGNORE INTO sources(id, name, kind, config, owner_id)
                   VALUES (?, ?, ?, ?, 'demo-owner')""", (uid, name, kind, json.dumps({**config, "fixture": True})),
            ).rowcount
            if inserted:
                readers = ["demo-owner", "demo-agent", "demo-engineer"]
                if uid in {"demo-files", "demo-docs", "demo-notion"}:
                    readers.append("demo-guest")
                connection.executemany("INSERT INTO grants VALUES (?, ?, 1, 1)", [(person, uid) for person in readers])
            source = connection.execute("SELECT config, last_sync FROM sources WHERE id=?", (uid,)).fetchone()
            if json.loads(source["config"]).get("fixture") and (not source["last_sync"] or (uid == "demo-files" and refresh_files)):
                pending.append(uid)
    # Bootstrap shipped fixtures independently of interactive demo keys and their revocation.
    session = Session(Principal("demo-bootstrap", "Демонстрационные источники", "admin"), client_id="demo-bootstrap")
    for uid in pending:
        try:
            hub.sync(session, uid)
        except HubError:
            # sync records the failure; keep the API available for retry after a service outage.
            continue
        if uid == "demo-files":
            with hub.db.connect(write=True) as connection:
                connection.execute("INSERT OR IGNORE INTO meta VALUES ('demo_office_files', '1')")
    if fresh:
        if not (hub.settings.chat_model or hub.settings.embedding_model):
            seed_history(hub)
        with hub.db.connect(write=True) as connection:
            connection.execute("INSERT OR IGNORE INTO meta VALUES ('demo_seed', '1')")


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

