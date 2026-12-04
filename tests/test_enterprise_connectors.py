import base64
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.connectors import ConnectorError, connector_config, load_remote
from raghub.db import Database
from raghub.enterprise_connectors import adf_text
from raghub.models import SourceInput

TOKEN = "synthetic-enterprise-credential"
ADMIN = {"X-API-Key": "bootstrap-" + "x" * 40}
ORIGINS = ("https://gitlab.example.invalid", "https://dc.example.invalid", "https://api.example.invalid")
CASES = [
    {"kind": "jira", "base_url": "https://test.atlassian.net", "username": "owner@example.invalid", "jql": "project = ORBIT ORDER BY key"},
    {"kind": "jira", "base_url": "https://dc.example.invalid/jira", "edition": "server", "jql": "project = ORBIT ORDER BY key"},
    {"kind": "confluence", "base_url": "https://test.atlassian.net/wiki", "username": "owner@example.invalid", "space": "DOC"},
    {"kind": "confluence", "base_url": "https://dc.example.invalid/confluence", "edition": "server", "space": "DOC"},
    {"kind": "gitlab", "base_url": "https://gitlab.example.invalid/gitlab", "repository": "group/subgroup/repo", "ref": "release/test"},
    {"kind": "internal_api", "base_url": "https://api.example.invalid/knowledge?limit=1"},
]


class EnterpriseFixture:
    def __init__(self):
        self.phase = 0
        self.fail_late = False
        self.calls = []

    def text(self, number):
        return f"Орбитальная политика {number}: согласование запуска занимает {10 + min(self.phase, 1)} рабочих дней. Контакт reader@example.invalid."

    def issue(self, number):
        return {"key": f"ORBIT-{number}", "fields": {"summary": f"Орбитальная политика {number}",
            "description": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": self.text(number)}]}]},
            "status": {"name": "Открыто"}, "priority": {"name": "Высокий"}, "labels": ["orbit"]}}

    def page(self, number):
        return {"id": str(number), "title": f"Орбитальная политика {number}",
                "body": {"storage": {"value": f"<h1>Порядок запуска</h1><p>{self.text(number)}</p><table><tr><td>Согласование</td><td>Обязательно</td></tr></table>"}}}

    def document(self, number):
        return {"id": str(number), "title": f"Орбитальная политика {number}", "text": self.text(number),
                "url": f"https://portal.example.invalid/knowledge/{number}"}

    def __call__(self, request):
        self.calls.append(request)
        path = request.url.path
        if request.url.host == "test.atlassian.net":
            expected = "Basic " + base64.b64encode(("owner@example.invalid:" + TOKEN).encode()).decode()
            assert request.headers["Authorization"] == expected
        elif request.url.host == "gitlab.example.invalid":
            assert request.headers["PRIVATE-TOKEN"] == TOKEN
        else:
            assert request.headers["Authorization"] == "Bearer " + TOKEN
        second = request.url.params.get("nextPageToken") == "two" or request.url.params.get("cursor") == "two" or request.url.params.get("startAt") == "1" or request.url.params.get("start") == "1"
        late_file = path.endswith("/repository/files/docs/runbook.md")
        if self.fail_late and (second or late_file):
            return httpx.Response(403, json={"upstream_secret": TOKEN})
        if path.endswith("/search/jql"):
            return httpx.Response(200, json={"issues": [] if second and self.phase == 2 else [self.issue(2 if second else 1)],
                                            "isLast": second, **({} if second else {"nextPageToken": "two"})})
        if path.endswith("/rest/api/2/search"):
            return httpx.Response(200, json={"issues": [self.issue(2 if second else 1)], "total": 1 if self.phase == 2 else 2})
        if path.endswith("/api/v2/spaces"):
            return httpx.Response(200, json={"results": [{"id": "77"}]})
        if path.endswith("/api/v2/pages") or path.endswith("/rest/api/content"):
            next_link = ("/wiki/api/v2/pages?cursor=two" if "/wiki/" in path else "/rest/api/content?start=1")
            return httpx.Response(200, json={"results": [self.page(2 if second else 1)],
                                            "_links": {} if second or self.phase == 2 else {"next": next_link}})
        if "/api/v2/pages/" in path or "/rest/api/content/" in path:
            return httpx.Response(200, json=self.page(int(path.rsplit("/", 1)[1])))
        if path.endswith("/projects/group/subgroup/repo"):
            return httpx.Response(200, json={"web_url": "https://gitlab.example.invalid/gitlab/group/subgroup/repo", "default_branch": "main"})
        if "/repository/commits/" in path:
            return httpx.Response(200, json={"id": "a" * 40})
        if path.endswith("/repository/tree"):
            assert request.url.params["ref"] == "a" * 40
            names = ["README.md"] if self.phase == 2 else ["README.md", "docs/runbook.md"]
            return httpx.Response(200, json=[{"type": "blob", "mode": "100644", "path": name} for name in names])
        if "/repository/files/" in path:
            assert request.url.params["ref"] == "a" * 40
            content = self.text(1 if path.endswith("README.md") else 2).encode()
            if request.method == "HEAD":
                return httpx.Response(200, headers={"X-Gitlab-Size": str(len(content))})
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(content).decode(), "size": len(content)})
        if path == "/knowledge":
            return httpx.Response(200, json={"items": [self.document(2 if second else 1)],
                                            "next": None if second or self.phase == 2 else "/knowledge?cursor=two"})
        raise AssertionError(str(request.url))


class EnterpriseAPITests(unittest.TestCase):
    def make_client(self, case):
        work = self.enterContext(tempfile.TemporaryDirectory())
        fixture = EnterpriseFixture()
        settings = Settings(database=Path(work)/"hub.sqlite3", admin_key=ADMIN["X-API-Key"], connector_origins=ORIGINS)
        app = create_app(settings, connector_transport=httpx.MockTransport(fixture))
        client = self.enterContext(TestClient(app))
        data = {"name": "Орбитальная политика", **case}
        return client, app.state.hub, fixture, data

    def test_all_connectors_import_policy_masking_versions_and_deletions(self):
        for case in CASES:
            with self.subTest(case=case):
                client, hub, fixture, data = self.make_client(case)
                checked = client.post("/api/v1/admin/sources/check", headers=ADMIN, json={**data, "token": TOKEN})
                self.assertEqual(checked.status_code, 200, checked.text)
                self.assertEqual(checked.json()["documents"], 2)
                created = client.post("/api/v1/admin/sources", headers=ADMIN, json=data)
                self.assertEqual(created.status_code, 201, created.text)
                source = created.json()["id"]
                sync = lambda: client.post(f"/api/v1/admin/sources/{source}/sync", headers=ADMIN, json={"token": TOKEN})
                response = sync()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"indexed": 2, "documents": 2})
                query = {"query": "Орбитальная политика согласование запуска", "source_ids": [source]}
                self.assertEqual(client.post("/api/v1/search", headers=ADMIN, json=query).json()["hits"], [])
                agent = client.post("/api/v1/admin/principals", headers=ADMIN, json={"name": "Агент", "role": "agent"}).json()
                user = client.post("/api/v1/admin/principals", headers=ADMIN, json={"name": "Инженер", "role": "user"}).json()
                guest = client.post("/api/v1/admin/principals", headers=ADMIN, json={"name": "Гость", "role": "user"}).json()
                for person in (agent["id"], user["id"]):
                    self.assertEqual(client.put("/api/v1/admin/access", headers=ADMIN, json={
                        "principal_id": person, "source_id": source, "search": True, "read": True}).status_code, 204)
                auth = {"X-API-Key": agent["api_key"], "X-User-Key": user["api_key"]}
                result = client.post("/api/v1/search", headers=auth, json=query)
                self.assertEqual(result.status_code, 200, result.text)
                hits = result.json()["hits"]
                self.assertTrue(hits)
                self.assertEqual(hits[0]["source_kind"], case["kind"])
                self.assertIn("[EMAIL]", hits[0]["quote"])
                document_id = hits[0]["document_id"]
                self.assertEqual(client.get("/api/v1/documents/"+document_id, headers=auth).status_code, 200)
                auth["X-User-Key"] = guest["api_key"]
                self.assertEqual(client.post("/api/v1/search", headers=auth, json=query).json()["hits"], [])
                self.assertEqual(client.get("/api/v1/documents/"+document_id, headers=auth).status_code, 404)
                self.assertEqual(sync().json(), {"indexed": 0, "documents": 2})
                fixture.phase = 1
                self.assertEqual(sync().json(), {"indexed": 2, "documents": 2})
                with hub.db.connect() as conn:
                    self.assertEqual(conn.execute("SELECT version FROM documents WHERE id=?", (document_id,)).fetchone()[0], 2)
                fixture.phase = 2
                self.assertEqual(sync().json(), {"indexed": 0, "documents": 1})
                with hub.db.connect() as conn:
                    snapshot = "\n".join(conn.iterdump())
                    self.assertNotIn(TOKEN, snapshot)
                    self.assertNotIn("reader@example.invalid", snapshot)
                    self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())

    def test_late_failure_preserves_entire_previous_index(self):
        for case in CASES:
            with self.subTest(case=case):
                client, hub, fixture, data = self.make_client(case)
                source = client.post("/api/v1/admin/sources", headers=ADMIN, json=data).json()["id"]
                def sync():
                    return client.post(f"/api/v1/admin/sources/{source}/sync", headers=ADMIN, json={"token": TOKEN})
                self.assertEqual(sync().status_code, 200)
                with hub.db.connect() as conn:
                    before = [tuple(row) for row in conn.execute("SELECT id,body,version FROM documents ORDER BY id")]
                fixture.phase, fixture.fail_late = 1, True
                response = sync()
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(TOKEN, response.text)
                with hub.db.connect() as conn:
                    self.assertEqual([tuple(row) for row in conn.execute("SELECT id,body,version FROM documents ORDER BY id")], before)
                    row = conn.execute("SELECT status,last_sync FROM sources WHERE id=?", (source,)).fetchone()
                    self.assertEqual(row["status"], "error")
                    self.assertTrue(row["last_sync"])


class EnterpriseUnitTests(unittest.TestCase):
    def test_configuration_rejects_bad_urls_secret_queries_and_unapproved_origins(self):
        for url in ("http://127.0.0.1:8000/admin", "https://169.254.169.254/", "file:///etc/passwd",
                    "https://test.atlassian.net.evil.example", "https://user:password@test.atlassian.net",
                    "https://test.atlassian.net/#fragment", "https://test.atlassian.net:bad", "https://test.atlassian.net?api_key=secret"):
            with self.subTest(url=url), self.assertRaises(ConnectorError):
                connector_config(SourceInput(name="Источник", kind="jira", base_url=url, username="owner", jql="project=X"))
        config = connector_config(SourceInput(name="Источник", kind="confluence", base_url="https://test.atlassian.net",
                                               username="owner", space="DOC"))
        self.assertEqual(config["base_url"], "https://test.atlassian.net/wiki")
        for kwargs in ({"kind":"jira", "jql":""}, {"kind":"confluence", "space":""},
                       {"kind":"gitlab", "repository":"group/../repo"}, {"kind":"internal_api", "items_path":"x[0]"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ConnectorError):
                connector_config(SourceInput(name="Источник", base_url="https://api.example.invalid", username="owner", **kwargs), ORIGINS)

    def test_internal_nested_html_root_arrays_basic_and_no_auth(self):
        for mode, root in (("basic", False), ("none", True)):
            source = SourceInput(name="Источник", kind="internal_api", base_url="https://api.example.invalid/docs/",
                auth_mode=mode, username="reader", items_path="$" if root else "data.documents",
                id_field="record.id", title_field="record.name", text_field="content.html", text_format="html", url_field="", next_field="")
            config = connector_config(source, ORIGINS)
            item = {"record":{"id":0,"name":"Регламент"}, "content":{"html":"<h1>Запуск</h1><p>Порядок <b>проверки</b></p>"}}
            def respond(request):
                self.assertEqual(request.url.path, "/docs/")
                if mode == "basic":
                    self.assertEqual(request.headers["Authorization"], "Basic "+base64.b64encode(b"reader:password").decode())
                else:
                    self.assertNotIn("Authorization",request.headers)
                return httpx.Response(200,json=[item] if root else {"data":{"documents":[item]}})
            docs = load_remote("internal_api",config,"password",httpx.MockTransport(respond),allowed_origins=ORIGINS)
            self.assertEqual(docs[0].key,"0")
            self.assertEqual(docs[0].text,"Запуск\n\nПорядок проверки")

    def test_pagination_never_forwards_credentials_to_another_origin(self):
        for kind, data in (("internal_api",{"items":[{"id":"1","title":"Регламент","text":"Проверка"}],"next":"https://evil.example/steal"}),
                           ("confluence",{"results":[{"id":"1","title":"Регламент","body":{"storage":{"value":"<p>Проверка</p>"}}}],"_links":{"next":"https://evil.example/steal"}})):
            source = SourceInput(name="Источник",kind=kind,base_url="https://api.example.invalid",edition="server",space="DOC")
            config = connector_config(source,ORIGINS)
            calls=[]
            def respond(request):
                calls.append(request)
                return httpx.Response(200,json=data)
            with self.subTest(kind=kind), self.assertRaises(ConnectorError):
                load_remote(kind,config,TOKEN,httpx.MockTransport(respond),allowed_origins=ORIGINS)
            self.assertEqual(len(calls),1)

    def test_limits_loops_and_invalid_json_fail_without_silent_truncation(self):
        config = connector_config(SourceInput(name="Источник",kind="internal_api",base_url="https://api.example.invalid/docs",max_documents=1),ORIGINS)
        items = [{"id":str(i),"title":"Регламент","text":"Проверка"} for i in range(2)]
        for response in (httpx.Response(200,json={"items":items}), httpx.Response(200,text="Not JSON"),
                         httpx.Response(302,headers={"Location":"https://evil.example"}),
                         httpx.Response(429), httpx.Response(200,json={"items":[items[0]],"next":"/docs"}),
                         httpx.Response(200,json={"items":[{"id":"1","title":"Нет текста"}]})):
            with self.subTest(response=response), self.assertRaises(ConnectorError):
                load_remote("internal_api",config,TOKEN,httpx.MockTransport(lambda request: response),allowed_origins=ORIGINS)

    def test_gitlab_tree_pagination_and_commit_pinning(self):
        case=CASES[4]
        config=connector_config(SourceInput(name="Источник",**case),ORIGINS)
        fixture=EnterpriseFixture()
        pages=[]
        def respond(request):
            if request.url.path.endswith("/repository/tree"):
                pages.append(request.url.params["page"])
                if pages[-1]=="1":
                    return httpx.Response(200,json=[{"type":"tree","mode":"040000","path":f"dir{i}"} for i in range(100)])
                return httpx.Response(200,json=[{"type":"blob","mode":"100644","path":"README.md"}])
            return fixture(request)
        docs=load_remote("gitlab",config,TOKEN,httpx.MockTransport(respond),allowed_origins=ORIGINS)
        self.assertEqual(pages,["1","2"])
        self.assertIn("/-/blob/"+"a"*40+"/README.md",docs[0].url)
        self.assertTrue(any(b"release%2Ftest" in request.url.raw_path for request in fixture.calls))

    def test_confluence_explicit_pages_and_adf_table_links(self):
        fixture=EnterpriseFixture()
        config=connector_config(SourceInput(name="Источник",kind="confluence",base_url="https://test.atlassian.net/wiki",
                                               username="owner@example.invalid",document_ids=["12","13"]),ORIGINS)
        docs=load_remote("confluence",config,TOKEN,httpx.MockTransport(fixture),allowed_origins=ORIGINS)
        self.assertEqual([doc.key for doc in docs],["12","13"])
        self.assertTrue(all("/api/v2/pages/" in request.url.path for request in fixture.calls))
        self.assertIn("Согласование | Обязательно",docs[0].text)
        text=adf_text({"type":"paragraph","content":[{"type":"text","text":"Документ","marks":[{"type":"link","attrs":{"href":"https://example.org/doc"}}]}]})
        self.assertIn("Документ (https://example.org/doc)",text)

    def test_existing_database_migrates_all_new_kinds_without_data_loss(self):
        with tempfile.TemporaryDirectory() as work:
            path=Path(work)/"hub.sqlite3"
            schema=(Path(__file__).parents[1]/"raghub/schema.sql").read_text()
            old_schema=schema.replace(", 'gitlab', 'jira', 'confluence', 'internal_api'", "")
            old_schema = old_schema.replace(
                ",\n    refresh_interval_minutes INTEGER NOT NULL DEFAULT 0,\n    next_refresh TEXT", "",
            )
            with closing(sqlite3.connect(path)) as old:
                old.executescript(old_schema)
                old.execute("INSERT INTO principals VALUES ('owner','Владелец','owner','hash',1)")
                old.execute("INSERT INTO sources(id,name,kind,config,owner_id) VALUES ('old','Документы','yandex_disk','{}','owner')")
                old.execute("INSERT INTO grants VALUES ('owner','old',1,1)")
                old.execute("INSERT INTO source_schedules VALUES ('old','owner',60,'','2026-12-05T00:00:00.000+00:00')")
                old.execute("INSERT INTO documents VALUES ('doc','old','key','Заголовок',NULL,'Текст','hash',1,'vector','date')")
                old.execute("INSERT INTO chunks(document_id,position,title,text,vector) VALUES ('doc',1,'Заголовок','Текст',X'')")
                old.commit()
            database=Database(path)
            database.initialize(); database.initialize()
            with database.connect(write=True) as conn:
                for kind in ('jira','confluence','gitlab','internal_api'):
                    conn.execute("INSERT INTO sources(id,name,kind,config,owner_id) VALUES (?,?,?,'{}','owner')",(kind,kind,kind))
                self.assertEqual(conn.execute("SELECT count(*) FROM documents").fetchone()[0],1)
                self.assertEqual(conn.execute("SELECT can_read FROM grants WHERE source_id='old'").fetchone()[0],1)
                schedule = conn.execute("SELECT * FROM source_schedules WHERE source_id='old'").fetchone()
                self.assertEqual(schedule["next_run"], "2026-12-05T00:00:00.000+00:00")
                self.assertEqual(schedule["refresh_interval_minutes"], 0)
                self.assertIsNone(schedule["next_refresh"])
                self.assertEqual(conn.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'текст'").fetchone()[0],1)
                self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())


class EnterpriseBoundaryTests(unittest.TestCase):
    def test_confluence_link_header_pagination(self):
        config = connector_config(SourceInput(name="Источник", kind="confluence", base_url="https://test.atlassian.net/wiki",
                                               username="owner@example.invalid", space="77"))
        fixture = EnterpriseFixture()
        calls = []
        def respond(request):
            calls.append(request)
            second = request.url.params.get("cursor") == "two"
            return httpx.Response(200, json={"results": [fixture.page(2 if second else 1)]},
                                  headers={} if second else {"Link": '</wiki/api/v2/pages?cursor=two>; rel="next"'})
        docs = load_remote("confluence", config, TOKEN, httpx.MockTransport(respond))
        self.assertEqual(len(docs), 2)
        self.assertEqual(len(calls), 2)

    def test_revoked_origin_and_missing_token_never_make_network_requests(self):
        config = connector_config(SourceInput(name="Источник", kind="internal_api", base_url="https://api.example.invalid/docs"), ORIGINS)
        transport = httpx.MockTransport(lambda request: self.fail("Unexpected network request"))
        for origins, token in (((), TOKEN), (ORIGINS, "")):
            with self.subTest(origins=origins), self.assertRaises(ConnectorError):
                load_remote("internal_api", config, token, transport, allowed_origins=origins)

    def test_unprivileged_management_is_rejected_before_upstream_calls(self):
        with tempfile.TemporaryDirectory() as work:
            app = create_app(Settings(database=Path(work)/"hub.sqlite3", admin_key=ADMIN["X-API-Key"]),
                             connector_transport=httpx.MockTransport(lambda request: self.fail("Unauthorized upstream request")))
            with TestClient(app) as client:
                user = client.post("/api/v1/admin/principals", headers=ADMIN, json={"name":"Пользователь","role":"user"}).json()
                for case in CASES:
                    data={"name":"Источник", **case, "token":TOKEN}
                    response=client.post("/api/v1/admin/sources/check",headers={"X-API-Key":user["api_key"]},json=data)
                    self.assertEqual(response.status_code,403,response.text)

    def test_pagination_loop_is_rejected_for_jira(self):
        config=connector_config(SourceInput(name="Источник",**CASES[0]))
        fixture=EnterpriseFixture()
        counter=0
        def respond(request):
            nonlocal counter
            counter += 1
            return httpx.Response(200,json={"issues":[fixture.issue(counter)],"isLast":False,"nextPageToken":"same-token"})
        with self.assertRaises(ConnectorError):
            load_remote("jira",config,TOKEN,httpx.MockTransport(respond))
        self.assertEqual(counter,2)

    def test_public_gitlab_skips_large_files_before_content_download(self):
        config=connector_config(SourceInput(name="Источник",**CASES[4]),ORIGINS)
        fixture=EnterpriseFixture()
        downloaded=[]
        def respond(request):
            self.assertNotIn("PRIVATE-TOKEN",request.headers)
            if "/repository/files/" in request.url.path:
                if request.method=="HEAD" and request.url.path.endswith("runbook.md"):
                    return httpx.Response(200,headers={"X-Gitlab-Size":"1000000000"})
                if request.method=="GET": downloaded.append(request.url.path)
            proxy=httpx.Request(request.method,request.url,headers={**request.headers,"PRIVATE-TOKEN":TOKEN})
            return fixture(proxy)
        docs=load_remote("gitlab",config,"",httpx.MockTransport(respond),allowed_origins=ORIGINS)
        self.assertEqual(len(docs),1)
        self.assertEqual(len(downloaded),1)
        self.assertTrue(downloaded[0].endswith("README.md"))
