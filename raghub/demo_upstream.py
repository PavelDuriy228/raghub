"""Read-only synthetic source APIs used by the offline demonstration."""
import base64
import hashlib
import json
from urllib.parse import parse_qs

ORIGIN = "http://demo-sources:8080"
PROJECT = "/api/v4/projects/42"
README = (
    "# Откат релиза Маяка\n\n"
    "Для отката релиза Маяка дежурный инженер выбирает последний зелёный тег. "
    "После отката инженер наблюдает за долей ошибок в течение 15 минут."
).encode()
COMMIT = hashlib.sha1(README).hexdigest()


def application(environ, start_response):
    path = environ["PATH_INFO"]
    params = parse_qs(environ["QUERY_STRING"])
    method = environ["REQUEST_METHOD"]
    headers = [("Content-Type", "application/json; charset=utf-8")]
    status = "200 OK"
    if method not in {"GET", "HEAD"}:
        status, data = "405 Method Not Allowed", {}
    elif path == "/health":
        data = {"status": "ok"}
    elif path in {"/rest/api/2/search", "/wiki/rest/api/content"} and environ.get("HTTP_AUTHORIZATION") != "Bearer local-demo":
        status, data = "401 Unauthorized", {}
    elif path == "/rest/api/2/search" and params.get("jql") == ["project = BEACON ORDER BY key"]:
        issue = {"key": "BEACON-17", "fields": {
            "summary": "Проверка очереди уведомлений",
            "description": "При задержке уведомлений дежурный проверяет глубину очереди каждые 8 минут. Контакт смены shift@example.invalid.",
            "status": {"name": "В работе"}, "priority": {"name": "Высокий"},
        }}
        data = {"issues": [issue], "total": 1}
    elif path == "/wiki/rest/api/content" and params.get("spaceKey") == ["BEACON"]:
        blog = params.get("type") == ["blogpost"]
        title, html = (
            ("Учения службы поддержки", "<p>Учения по смене дежурства проходят по вторникам.</p>") if blog else
            ("Передача дежурства Маяка", "<p>При передаче дежурства инженер заполняет журнал смены за 20 минут до окончания смены.</p>")
        )
        data = {"results": [{"id": "102" if blog else "101", "title": title, "body": {"storage": {"value": html}}}]}
    elif path == PROJECT:
        data = {"web_url": ORIGIN + "/demo/beacon", "default_branch": "main"}
    elif path == PROJECT + "/repository/commits/main":
        data = {"id": COMMIT}
    elif path == PROJECT + "/repository/tree" and params.get("ref") == [COMMIT]:
        data = [{"path": "README.md", "type": "blob", "mode": "100644"}]
    elif path == PROJECT + "/repository/files/README.md" and params.get("ref") == [COMMIT]:
        headers.append(("X-Gitlab-Size", str(len(README))))
        data = {"size": len(README), "encoding": "base64", "content": base64.b64encode(README).decode()}
    elif path == "/knowledge" and params.get("page", ["1"]) == ["1"]:
        data = {"data": {"documents": [{"id": "approval", "title": "Согласование запуска Маяка",
                 "text": "Перед запуском Маяка владелец сервиса согласует изменения с дежурным инженером."}]},
                "next": "/knowledge?page=2"}
    elif path == "/knowledge" and params.get("page") == ["2"]:
        data = {"data": {"documents": [{"id": "observation", "title": "Контроль доступности Маяка",
                 "text": "После запуска Маяка инженер проверяет доступность каждые 12 минут и записывает результат в журнал."}]},
                "next": None}
    else:
        status, data = "404 Not Found", {}
    body = json.dumps(data, ensure_ascii=False).encode()
    start_response(status, headers + [("Content-Length", str(len(body)))])
    return [b"" if method == "HEAD" else body]


if __name__ == "__main__":
    from wsgiref.simple_server import make_server

    with make_server("0.0.0.0", 8080, application) as server:
        server.serve_forever()
