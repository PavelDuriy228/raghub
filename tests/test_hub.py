import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from raghub.api import create_app
from raghub.config import Settings
from raghub.connectors import load_remote, parse_file
from raghub.demo import PEOPLE
from raghub.models import RuleInput
from raghub.redaction import RedactionError, Redactor, Rule, presets

BASE = "/api/v1"
ADMIN = {"X-API-Key": PEOPLE[0][3]}
SECURITY = {"X-API-Key": PEOPLE[2][3]}
ENGINEER = {"X-API-Key": PEOPLE[3][3], "X-User-Key": PEOPLE[4][3]}
GUEST = {"X-API-Key": PEOPLE[3][3], "X-User-Key": PEOPLE[5][3]}


class DemoTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(database=Path(work) / "demo.sqlite3", demo=True)
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))

    def answer(self, question, *, headers=ENGINEER, source=None):
        data = {"query": question, **({"source_ids": [source]} if source else {})}
        response = self.client.post(BASE + "/answer", headers=headers, json=data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def create_uploaded_source(self):
        response = self.client.post(BASE + "/admin/sources", headers=ADMIN, json={"name": "Учебные файлы", "kind": "upload"})
        self.assertEqual(response.status_code, 201, response.text)
        source_id = response.json()["id"]
        for principal in ("demo-guest", "demo-agent"):
            grant = self.client.put(BASE + "/admin/access", headers=SECURITY, json={
                "principal_id": principal, "source_id": source_id, "search": True, "read": True,
            })
            self.assertEqual(grant.status_code, 204, grant.text)
        return source_id

    def test_three_sources_and_useful_citations(self):
        response = self.client.get(BASE + "/sources", headers=ENGINEER)
        self.assertEqual({source["kind"] for source in response.json()}, {"notion", "yandex_disk", "github", "upload", "jira", "confluence", "gitlab", "internal_api"})
        for question, source, expected in (
            ("Какой срок возврата оплаты за подписку?", "demo-docs", "14 календарных дней"),
            ("Каков порядок эскалации инцидентов P1?", "demo-github", "5 минут"),
            ("Когда поддержка принимает обращения?", "demo-files", "18:00"),
        ):
            result = self.answer(question, source=source)
            self.assertEqual(result["status"], "answered")
            self.assertIn(expected, result["answer"])
            self.assertEqual(result["citations"][0]["source_id"], source)
            self.assertGreater(result["citations"][0]["score"], 0.3)
            self.assertTrue(result["citations"][0]["url"].startswith("/#document/"))
        self.assertEqual(self.answer("Базальтовый единорог без кислорода")["status"], "no_answer")

    def test_answer_fills_top_k_with_distinct_documents(self):
        source = self.create_uploaded_source()
        documents = {
            "preview.txt": " ".join(
                f"Update number {number}. The latest River Lantern Contest winner will be revealed "
                "during a live ceremony. The winner will appear on the main stage."
                for number in range(1, 14)
            ),
            "recap.txt": "The latest River Lantern Contest winner will feature in a new special. "
                         "Watch the winner reveal in the official recap.",
            "schedule.txt": "The latest River Lantern Contest winner will attend the annual reception. "
                             "The contest organizers have published the schedule.",
            "finale.txt": "Mira Vale was named the River Lantern Contest winner by the judges.",
        }
        upload = self.client.post(f"{BASE}/admin/sources/{source}/upload", headers=ADMIN, files=[
            ("files", (name, body.encode(), "text/plain")) for name, body in documents.items()
        ])
        self.assertEqual(upload.status_code, 200, upload.text)

        query = {"query": "Who is the latest River Lantern Contest winner?", "source_ids": [source], "top_k": 4}
        search = self.client.post(f"{BASE}/search", headers=GUEST, json=query)
        self.assertEqual(search.status_code, 200, search.text)
        search_titles = [item["title"] for item in search.json()["hits"]]
        self.assertGreater(search_titles.count("preview.txt"), 1)
        self.assertNotIn("finale.txt", search_titles)

        response = self.client.post(f"{BASE}/answer", headers=GUEST, json=query)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertCountEqual([item["title"] for item in result["citations"]], documents)
        citation = next(item for item in result["citations"] if item["title"] == "finale.txt")
        self.assertIn(f"{documents['finale.txt']} [{citation['number']}]", result["answer"])

    def test_policy_intersection_audit_and_immediate_change(self):
        question = "Каков порядок эскалации инцидентов P1?"
        permitted = self.answer(question, source="demo-github")
        document_id = permitted["citations"][0]["document_id"]
        denied = self.answer(question, headers=GUEST, source="demo-github")
        self.assertEqual(denied["status"], "no_answer")
        self.assertEqual(denied["citations"], [])
        for headers in (GUEST, ADMIN, SECURITY):
            self.assertEqual(self.client.get(BASE + "/documents/" + document_id, headers=headers).status_code, 404)
        self.assertEqual(self.client.get(BASE + "/documents/" + document_id, headers=ENGINEER).status_code, 200)
        self.assertEqual(self.client.get(BASE + "/sources", headers={"X-API-Key": ENGINEER["X-API-Key"]}).status_code, 401)
        self.assertEqual(self.client.get(BASE + "/admin/access", headers=ENGINEER).status_code, 403)
        self.assertEqual(
            self.client.post(BASE + "/answer", headers=GUEST, json={"query": question, "user_id": "demo-engineer"}).status_code,
            422,
        )
        audit = self.client.get(BASE + "/admin/audit", headers=SECURITY).json()
        event = next(event for event in audit if event["id"] == denied["request_id"])
        self.assertEqual(event["actor_id"], "demo-agent")
        self.assertEqual(event["user_id"], "demo-guest")
        self.assertEqual({decision["decision"] for decision in event["decisions"]}, {"allow", "deny"})
        self.assertEqual(event["matches"], [])
        response = self.client.put(BASE + "/admin/access", headers=SECURITY, json={
            "principal_id": "demo-guest", "source_id": "demo-github", "search": True, "read": False,
        })
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.answer(question, headers=GUEST, source="demo-github")["status"], "answered")
        self.assertEqual(self.client.get(BASE + "/documents/" + document_id, headers=GUEST).status_code, 404)
        response = self.client.put(BASE + "/admin/access", headers=SECURITY, json={
            "principal_id": "demo-agent", "source_id": "demo-github", "search": False, "read": False,
        })
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.answer(question, headers=ENGINEER, source="demo-github")["status"], "no_answer")

    def test_access_check_uses_real_policy_without_granting_rights(self):
        path = BASE + "/admin/access/check"
        data = {"source_id": "demo-github", "principal_id": "demo-agent", "user_id": "demo-guest"}
        self.assertEqual(self.client.post(path, headers=GUEST, json=data).status_code, 403)
        denials = self.client.get(BASE + "/admin/dashboard", headers=SECURITY).json()["denials"]
        denied = self.client.post(path, headers=SECURITY, json=data)
        self.assertEqual(denied.status_code, 200)
        self.assertFalse(denied.json()["search"])
        self.assertFalse(denied.json()["read"])
        self.assertEqual(
            {(item["principal_id"], item["reason"]) for item in denied.json()["decisions"]},
            {("demo-agent", "explicit_grant"), ("demo-guest", "default_deny")},
        )
        self.assertEqual(self.client.get(BASE + "/admin/dashboard", headers=SECURITY).json()["denials"], denials)
        audit = self.client.get(BASE + "/admin/audit", headers=SECURITY).json()
        entry = next(item for item in audit if item["operation"] == "grant.check")
        self.assertEqual(entry["actor_id"], "demo-security")
        self.assertEqual(entry["decisions"], denied.json()["decisions"])
        self.assertEqual(self.client.post(path, headers=SECURITY, json={**data, "user_id": None}).status_code, 422)
        self.assertIn("demo-files", {s["id"] for s in self.client.get(BASE + "/sources", headers=GUEST).json()})
        response = self.client.put(BASE + "/admin/access", headers=SECURITY, json={
            "principal_id": "demo-guest", "source_id": "demo-github", "search": True, "read": False,
        })
        self.assertEqual(response.status_code, 204)
        checked = self.client.post(path, headers=SECURITY, json=data).json()
        self.assertTrue(checked["search"])
        self.assertFalse(checked["read"])
        direct = self.client.post(path, headers=SECURITY, json={
            "source_id": "demo-github", "principal_id": "demo-engineer",
        }).json()
        self.assertTrue(direct["search"])
        self.assertTrue(direct["read"])

    def test_masking_upload_dedup_versions_and_audit(self):
        source_id = self.create_uploaded_source()
        path = BASE + "/admin/sources/" + source_id + "/upload"
        initial = "Проект Азимутлекс готов. Контакт sample-data@example.invalid, паспорт 12 34 567890."
        content = [("files", ("Контакты.md", initial.encode(), "text/markdown"))]
        self.assertEqual(self.client.post(path, headers=ADMIN, files=content).json()["indexed"], 1)
        self.assertEqual(self.client.post(path, headers=ADMIN, files=content).json()["indexed"], 0)
        result = self.answer("Какой контакт проекта Азимутлекс? query-secret@example.invalid", source=source_id, headers=GUEST)
        self.assertIn("[EMAIL]", result["citations"][0]["quote"])
        self.assertIn("[PASSPORT]", result["citations"][0]["quote"])
        doc_id = result["citations"][0]["document_id"]
        self.assertEqual(self.client.post(path, headers=ADMIN, files=[
            ("files", ("Контакты.md", "Контрольная версия проекта Востоклекс готова.".encode(), "text/markdown"))
        ]).json()["indexed"], 1)
        document = self.client.get(BASE + "/documents/" + doc_id, headers=GUEST).json()
        self.assertEqual([version["version"] for version in document["versions"]], [2, 1])
        self.assertIn("Востоклекс", document["text"])
        with self.app.state.hub.db.connect() as connection:
            data = "\n".join(connection.iterdump())
            old_postings = connection.execute(
                "SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'азимутлекс'"
            ).fetchone()[0]
        self.assertNotIn("sample-data@example.invalid", data)
        self.assertNotIn("query-secret@example.invalid", data)
        self.assertNotIn("12 34 567890", data)
        self.assertIn("[EMAIL]", data)
        self.assertEqual(old_postings, 0)

    def test_new_rule_protects_existing_document_and_tester_is_ephemeral(self):
        source_id = self.create_uploaded_source()
        test_value = "QZ-87-XK-00"
        upload = self.client.post(BASE + "/admin/sources/" + source_id + "/upload", headers=ADMIN, files=[
            ("files", ("Поставка.txt", f"Регистрация учебной поставки. Ключ поставки {test_value}.".encode()))
        ])
        self.assertEqual(upload.status_code, 200)
        definition = RuleInput(name="Код поставки", pattern=r"QZ-[0-9]{2}-[A-Z]{2}-[0-9]{2}", label="DELIVERY_CODE")
        rule = definition.model_dump()
        result = self.client.post(BASE + "/admin/rules/test", headers=SECURITY, json={"rule": rule, "text": "  " + test_value})
        self.assertEqual({key: result.json()[key] for key in ("output", "matches", "count")},
                         {"output": "  [DELIVERY_CODE]", "matches": [[2, 13]], "count": 1})
        self.assertTrue(result.json()["warnings"])
        invalid = self.client.post(BASE + "/admin/rules/test", headers=SECURITY, json={"rule": {**rule, "pattern": "["}, "text": "not-logged"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("not-logged", invalid.text)
        self.assertEqual(self.client.post(BASE + "/admin/rules", headers=SECURITY, json=rule).status_code, 201)
        result = self.answer("Ключ поставки", source=source_id, headers=GUEST)
        self.assertNotIn(test_value, json.dumps(result, ensure_ascii=False))
        self.assertIn("[DELIVERY_CODE]", result["citations"][0]["quote"])
        audit = self.client.get(BASE + "/admin/audit", headers=ADMIN).text
        self.assertNotIn(test_value, audit)
        self.assertNotIn("not-logged", audit)

    def test_citation_stays_on_topic_when_redaction_removes_an_earlier_block(self):
        source_id = self.create_uploaded_source()
        expected = "Координата кристалла называется Северный Меридиан."
        body = "НАЧАЛО_БЛОКА\n" + "Нейтральное описание пробного образца. " * 120 + "\nКОНЕЦ_БЛОКА\n\n" + expected
        upload = self.client.post(BASE + f"/admin/sources/{source_id}/upload", headers=ADMIN, files={
            "files": ("Справочник.txt", body.encode(), "text/plain"),
        })
        self.assertEqual(upload.status_code, 200)
        question = "Как называется координата кристалла Северный Меридиан?"
        original = self.answer(question, source=source_id, headers=GUEST)["citations"][0]
        self.assertGreater(original["position"], 1)
        rule = RuleInput(name="Перед цитатой", pattern=r"НАЧАЛО_БЛОКА[\s\S]+?КОНЕЦ_БЛОКА", action="remove")
        self.assertEqual(self.client.post(BASE + "/admin/rules", headers=SECURITY, json=rule.model_dump()).status_code, 201)
        answer = self.answer(question, source=source_id, headers=GUEST)
        self.assertIn(expected, answer["answer"])
        self.assertNotIn("Нейтральное описание", answer["answer"])
        citation = answer["citations"][0]
        self.assertEqual(citation["chunk_id"], original["chunk_id"])
        self.assertEqual(citation["quote"], expected)
        doc = self.client.get(BASE + "/documents/" + citation["document_id"], headers=GUEST).json()
        self.assertIn(citation["quote"], doc["text"])
        self.assertNotIn("КОНЕЦ_БЛОКА", doc["text"])

    def test_openapi_and_mcp_share_policy(self):
        spec = self.client.get("/openapi.json").json()
        self.assertTrue(spec["openapi"].startswith("3.1."))
        self.assertEqual(spec["components"]["securitySchemes"]["APIKeyHeader"]["name"], "X-API-Key")

        def rpc(method, params=None, headers=GUEST):
            return self.client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
            }).json()["result"]

        self.assertEqual(rpc("initialize", {"protocolVersion": "2025-11-25"})["protocolVersion"], "2025-11-25")
        self.assertEqual(len(rpc("tools/list")["tools"]), 4)
        result = rpc("tools/call", {"name": "search_knowledge", "arguments": {
            "query": "Инциденты P1", "source_ids": ["demo-github"],
        }})
        self.assertEqual(result["structuredContent"]["hits"], [])
        origin = ENGINEER | {"Origin": "https://unrelated.example.invalid"}
        self.assertEqual(self.client.post("/mcp", headers=origin, json={}).status_code, 403)

    def test_dashboard_tracks_answers_feedback_and_denials(self):
        def dashboard():
            response = self.client.get(BASE + "/admin/dashboard?days=1", headers=SECURITY)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        before = dashboard()
        result = self.answer("Срок возврата оплаты", source="demo-docs", headers=GUEST)
        self.assertEqual(result["status"], "answered")
        self.assertEqual(self.answer("Базальтовый единорог без кислорода")["status"], "no_answer")
        self.answer("Инциденты P1", source="demo-github", headers=GUEST)
        path = BASE + "/answers/" + result["request_id"] + "/feedback"
        for useful in (True, False):
            self.assertEqual(self.client.post(path, headers=GUEST, json={"useful": useful}).status_code, 204)
        after = dashboard()
        for field, delta in (("requests", 3), ("answers", 3), ("cited", 1), ("no_answer", 2), ("denials", 1)):
            self.assertEqual(after[field] - before[field], delta, field)
        self.assertEqual(after["feedback"].get("useful", 0), before["feedback"].get("useful", 0))
        self.assertEqual(after["feedback"].get("not_useful", 0), before["feedback"].get("not_useful", 0) + 1)
        self.assertEqual(sum(point["requests"] for point in after["series"]), after["requests"])
        with self.app.state.hub.db.connect() as connection:
            rows = connection.execute("SELECT duration_ms FROM audit WHERE operation IN ('search', 'answer', 'document', 'sources', 'catalog') AND ts >= ?", (after["series"][0]["date"],)).fetchall()
        self.assertEqual(after["avg_ms"], round(sum(row[0] for row in rows) / len(rows)))
        self.assertEqual(after["documents"], before["documents"])
        self.assertEqual(after["chunks"], before["chunks"])

    def test_feedback_and_key_revocation(self):
        result = self.answer("Срок возврата оплаты", source="demo-docs", headers=GUEST)
        path = BASE + "/answers/" + result["request_id"] + "/feedback"
        self.assertEqual(self.client.post(path, headers=ENGINEER, json={"useful": True}).status_code, 404)
        self.assertEqual(self.client.post(path, headers=GUEST, json={
            "useful": True, "comment": "Связаться с feedback-demo@example.invalid",
        }).status_code, 204)
        events = self.client.get(BASE + "/admin/audit", headers=SECURITY).json()
        answer = next(item for item in events if item["id"] == result["request_id"])
        self.assertIn("[EMAIL]", answer["comment"])
        principal = self.client.post(BASE + "/admin/principals", headers=ADMIN, json={"name": "Временный участник", "role": "user"}).json()
        headers = {"X-API-Key": principal["api_key"]}
        self.assertEqual(self.client.get(BASE + "/sources", headers=headers).json(), [])
        self.assertEqual(self.client.delete(BASE + "/admin/principals/" + principal["id"], headers=ADMIN).status_code, 204)
        self.assertEqual(self.client.get(BASE + "/me", headers=headers).status_code, 401)


class PrivateModeTests(unittest.TestCase):
    def test_live_connector_and_model_boundaries(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        remote_calls, model_calls = [], []
        test_contact = "provider-test@example.invalid"
        settings = Settings(
            database=Path(work) / "private.sqlite3", admin_key="admin-" + "x" * 36,
            model_url="https://models.example.invalid/v1", chat_model="sample-chat", embedding_model="sample-embed",
        )
        token = "synthetic-oauth-credential"
        authorized = True

        def connector(request):
            remote_calls.append(request)
            self.assertEqual(request.headers["Authorization"], f"OAuth {token}")
            if not authorized:
                return httpx.Response(401)
            if request.url.host == "downloader.disk.yandex.ru":
                return httpx.Response(200, content=(f"Справочник орбиты. Для проверки используйте контакт {test_contact}.").encode())
            self.assertEqual(request.url.host, "cloud-api.yandex.net")
            if request.url.path.endswith("/download"):
                return httpx.Response(200, json={"href": "https://downloader.disk.yandex.ru/orbit"})
            return httpx.Response(200, json={"name": "Справочник орбиты.txt", "type": "file", "size": 200})

        def model(request):
            raw = request.content.decode()
            self.assertNotIn(test_contact, raw)
            self.assertNotIn(token, raw)
            payload = json.loads(raw)
            model_calls.append(request.url.path)
            if request.url.path.endswith("/embeddings"):
                return httpx.Response(200, json={"data": [
                    {"index": index, "embedding": [0.2, 0.75, 0.4]} for index in range(len(payload["input"]))
                ]})
            self.assertIn("[EMAIL]", raw)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "Контакт для проверки model-output@example.invalid [1]"}}],
                "usage": {"total_tokens": 41},
            })

        client = self.enterContext(TestClient(create_app(
            settings, connector_transport=httpx.MockTransport(connector), model_transport=httpx.MockTransport(model),
        )))
        headers = {"X-API-Key": settings.admin_key}
        self.assertEqual(client.get(BASE + "/demo").json(), {"enabled": False, "presets": []})
        source = client.post(BASE + "/admin/sources", headers=headers, json={
            "kind": "yandex_disk", "name": "Справочник", "document_ids": ["disk:/orbit.txt"],
        }).json()
        path = BASE + "/admin/sources/" + source["id"]
        self.assertEqual(client.post(path + "/sync", headers=headers, json={"token": token}).status_code, 200)
        self.assertEqual(len(remote_calls), 3)
        self.assertEqual(client.get(BASE + "/catalog", headers=headers).json(), [])
        reader = client.post(BASE + "/admin/principals", headers=headers, json={"name": "Reader", "role": "user"}).json()
        reader_headers = {"X-API-Key": reader["api_key"]}
        self.assertEqual(client.put(BASE + "/admin/access", headers=headers, json={
            "source_id": source["id"], "principal_id": reader["id"], "search": True, "read": True,
        }).status_code, 204)
        result = client.post(BASE + "/answer", headers=reader_headers, json={"query": "Контакт орбиты " + test_contact})
        self.assertEqual(result.status_code, 200)
        body = result.json()
        self.assertEqual(body["model"], "sample-chat")
        self.assertIn("[EMAIL]", body["answer"])
        self.assertNotIn("model-output@example.invalid", result.text)
        self.assertEqual(model_calls, ["/v1/embeddings", "/v1/embeddings", "/v1/chat/completions"])
        events = client.get(BASE + "/admin/audit", headers=headers)
        self.assertNotIn(token, events.text)
        self.assertEqual(next(row["tokens"] for row in events.json() if row["id"] == body["request_id"]), 41)
        authorized = False
        self.assertEqual(client.post(path + "/sync", headers=headers, json={"token": token}).status_code, 422)
        sources = client.get(BASE + "/admin/sources", headers=headers).json()
        self.assertEqual(sources[0]["status"], "error")
        self.assertTrue(sources[0]["last_sync"])
        document = client.get(BASE + "/documents/" + body["citations"][0]["document_id"], headers=reader_headers)
        self.assertEqual(document.status_code, 200)
        self.assertIn("[EMAIL]", document.json()["text"])


class ParsingAndMaskingTests(unittest.TestCase):
    def test_large_documents_keep_all_text(self):
        text = "Большой документ. " * 20_000 + "Последняя строка документа."
        self.assertGreater(len(text), 250_000)
        for filename in ("large.txt", "large.md", "large.html"):
            with self.subTest(filename=filename):
                self.assertEqual(parse_file(filename, text.encode()), text)
        def source(request):
            if request.url.host == "downloader.disk.yandex.ru":
                return httpx.Response(200, content=text.encode())
            if request.url.path.endswith("/download"):
                return httpx.Response(200, json={"href": "https://downloader.disk.yandex.ru/large"})
            return httpx.Response(200, json={"name": "large.txt", "type": "file", "size": len(text.encode())})
        documents = load_remote("yandex_disk", {"document_ids": ["disk:/large.txt"]}, "test-token", httpx.MockTransport(source))
        self.assertEqual(documents[0].text, text)

    def test_pdf_docx_html_keep_text_and_structure(self):
        pdf = PdfWriter()
        page = pdf.add_blank_page(450, 450)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 14 Tf 50 350 Td (Sample invoice status) Tj ET")
        page[NameObject("/Contents")] = stream
        buffer = io.BytesIO()
        pdf.write(buffer)
        self.assertIn("Sample invoice status", parse_file("fixture.pdf", buffer.getvalue()))

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body><w:p><w:r><w:t>Статус накладной</w:t></w:r></w:p><w:tbl><w:tr>
                <w:tc><w:p><w:r><w:t>Партия</w:t></w:r></w:p></w:tc>
                <w:tc><w:p><w:r><w:t>Принято</w:t></w:r></w:p></w:tc>
              </w:tr></w:tbl></w:body></w:document>""")
        self.assertIn("Партия | Принято", parse_file("fixture.docx", buffer.getvalue()))
        html = b'<img src="x"><script>ignore_me()</script><a href="https://example.invalid/guide">Guide</a>'
        text = parse_file("fixture.html", html)
        self.assertNotIn("ignore_me", text)
        self.assertIn("Guide (https://example.invalid/guide)", text)

    def test_default_masks_and_actions(self):
        redactor = Redactor(b"key" * 16, [Rule.build(uid, rule) for uid, rule in presets()])
        samples = {
            "PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nOnlySyntheticContent\n-----END PRIVATE KEY-----",
            "URL_TOKEN": "https://example.invalid/?access_token=demo-value",
            "JWT": "eyJabcdefgh.aabbccddeeff.ooddeeaabb",
            "API_SECRET": 'password="syntheticpass"',
            "EMAIL": "faux@example.invalid",
            "PASSPORT": "паспорт 12 34 567890",
            "SNILS": "111-222-333 44",
            "PHONE": "+7 (000) 555-23-23",
            "CARD_NUMBER": "4111 1111 1111 1111",
            "INN": "1234567890",
            "IP_ADDRESS": "192.0.2.45",
        }
        for label, sample in samples.items():
            masked = redactor.apply(sample, "index.text", stage="index").text
            self.assertIn("[" + label + "]", masked)
            self.assertNotIn(sample, masked)
        rule = RuleInput(name="Тестовый код", pattern=r"TEST-\d{4}", exceptions=["TEST-1234"])
        for action, expected in (("hash", "[HMAC:"), ("last4", "••••6789"), ("remove", "")):
            matcher = Rule.build("test", rule.model_copy(update={"action": action}))
            result = Redactor(b"key" * 16, [matcher]).apply("TEST-1234 TEST-6789", "test")
            self.assertTrue(result.text.startswith("TEST-1234 " + expected))
            self.assertNotIn("TEST-6789", result.text)
        slow = Rule.build("test", RuleInput(name="Долгое правило", pattern=r"(?:a|aa)+$"))
        with self.assertRaises(RedactionError):
            Redactor(b"key" * 16, [slow]).apply("a" * 800 + "!", "test")
