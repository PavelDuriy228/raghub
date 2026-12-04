"""Read-only enterprise sources. Credentials live only for one check/sync call."""
import base64
from dataclasses import replace
import hashlib
import json
import re
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit

import httpx

from .connectors import ConnectorError, HTMLText, MAX_FILE_BYTES, RawDocument, REPO_SUFFIXES, SHA, clean_text, http_link, parse_file
from .models import SourceInput

MAX_PAGES = 100
PATH_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*")
PROJECT = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+|[0-9]+")
SENSITIVE_QUERY = {"token", "access_token", "api_key", "apikey", "key", "password", "secret", "client_secret"}


def remote_url(value, *, query=False):
    try:
        url = urlsplit(value)
        if (not http_link(value) or url.fragment or (url.query and not query)
                or any(key.casefold() in SENSITIVE_QUERY for key, _ in parse_qsl(url.query))):
            raise ValueError
        port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError
        host = url.hostname.lower()
        origin = (url.scheme, host, port)
        # Normalize the authority so origin comparisons do not depend on default ports or casing.
        authority = ("[" + host + "]") if ":" in host else host
        if port != (443 if url.scheme == "https" else 80):
            authority += ":" + str(port)
        return urlunsplit((url.scheme, authority, url.path, url.query, "")), origin
    except (AttributeError, TypeError, ValueError):
        raise ConnectorError("Укажите URL http(s) без логина, пароля, секретов в параметрах и фрагмента #.") from None


def authorized_base(kind, value, allowed_origins):
    base, origin = remote_url(value, query=kind == "internal_api")
    allowed = {remote_url(value)[1] for value in allowed_origins}
    standard = (kind in {"jira", "confluence"} and origin[0] == "https" and origin[2] == 443
                and origin[1].endswith(".atlassian.net"))
    standard |= kind == "gitlab" and origin == ("https", "gitlab.com", 443)
    if not standard and origin not in allowed:
        raise ConnectorError("Адрес сервера не разрешён. Добавьте его origin (схема, хост и порт) в RAGHUB_CONNECTOR_ORIGINS и перезапустите Hub.")
    return base if kind == "internal_api" else base.rstrip("/")


def same_origin_url(current, value):
    if not isinstance(value, str) or not value:
        raise ConnectorError("Источник вернул неверную ссылку следующей страницы.")
    target, origin = remote_url(urljoin(current, value), query=True)
    if origin != remote_url(current, query=True)[1]:
        raise ConnectorError("Источник попытался перенаправить запрос на другой сервер.")
    return target


def enterprise_config(source: SourceInput, allowed_origins):
    base = authorized_base(source.kind, source.base_url or ("https://gitlab.com" if source.kind == "gitlab" else ""), allowed_origins)
    if any(ord(char) < 32 for char in source.username) or ":" in source.username:
        raise ConnectorError("Логин не должен содержать управляющие символы или двоеточие.")
    if source.kind == "confluence" and source.edition == "cloud" and not urlsplit(base).path:
        base += "/wiki"
    config = {"base_url": base}
    if source.kind == "gitlab":
        if (not PROJECT.fullmatch(source.repository) or any(part in {".", ".."} for part in source.repository.split("/"))
                or (source.ref and (".." in source.ref or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,149}", source.ref)))):
            raise ConnectorError("Укажите GitLab-проект group/subgroup/project или числовой ID и корректную ветку/тег/SHA.")
        return {**config, "repository": source.repository, "ref": source.ref}
    config.update(username=source.username, max_documents=source.max_documents)
    if source.kind in {"jira", "confluence"}:
        if source.edition == "cloud" and not source.username:
            raise ConnectorError("Для Atlassian Cloud укажите e-mail владельца API-токена.")
        config["edition"] = source.edition
        if source.kind == "jira":
            if not source.jql:
                raise ConnectorError("Укажите JQL, например project = SUPPORT ORDER BY key.")
            return {**config, "jql": source.jql}
        if (not source.space and not source.document_ids) or (source.space and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", source.space)):
            raise ConnectorError("Укажите ключ/ID пространства Confluence или ID страниц.")
        if not all(re.fullmatch(r"[1-9][0-9]*", value) for value in source.document_ids):
            raise ConnectorError("ID страниц Confluence должны быть положительными числами.")
        return {**config, "space": source.space, "document_ids": list(dict.fromkeys(source.document_ids)),
                "include_blogs": source.include_blogs, "include_comments": source.include_comments, "include_labels": source.include_labels}
    if source.auth_mode == "basic" and not source.username:
        raise ConnectorError("Для Basic-аутентификации укажите логин.")
    for key in ("items_path", "id_field", "title_field", "text_field", "url_field", "next_field"):
        value = getattr(source, key)
        if not (PATH_FIELD.fullmatch(value) or (key == "items_path" and value == "$")
                or (key in {"url_field", "next_field"} and not value)):
            raise ConnectorError("Поля JSON задаются именами через точку; $ обозначает массив в корне.")
        config[key] = value
    return {**config, "auth_mode": source.auth_mode, "text_format": source.text_format}


def auth_headers(config, token, *, mode=None):
    mode = mode or ("basic" if config.get("username") else "bearer")
    if mode == "none":
        return {"Accept": "application/json"}
    if not token:
        raise ConnectorError("Для этого источника нужен токен доступа на время проверки или синхронизации.")
    if mode == "basic":
        encoded = base64.b64encode((config["username"] + ":" + token).encode()).decode()
        return {"Accept": "application/json", "Authorization": "Basic " + encoded}
    return {"Accept": "application/json", "Authorization": "Bearer " + token}


def fetch_json(client, url, headers, params=None, *, include_next=False):
    try:
        with client.stream("GET", url, headers=headers, params=params) as response:
            if response.status_code in {401, 403, 404}:
                raise ConnectorError("Источник недоступен. Проверьте адрес и права токена.")
            if response.status_code == 429:
                raise ConnectorError("Источник ограничил частоту запросов. Повторите синхронизацию позже.")
            response.raise_for_status()
            raw = bytearray()
            for block in response.iter_bytes():
                raw.extend(block)
                if len(raw) > 12 * 1024 * 1024:
                    raise ConnectorError("Ответ источника превышает 12 МБ.")
            next_link = response.links.get("next", {}).get("url")
    except httpx.HTTPError:
        raise ConnectorError("Не удалось получить данные источника.") from None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ConnectorError("Источник вернул неверный JSON.") from None
    return (data, next_link) if include_next else data


def append_document(documents, document, config):
    if any(doc.key == document.key for doc in documents):
        raise ConnectorError("Источник вернул повторяющиеся документы. Индекс не обновлён.")
    if len(documents) >= config.get("max_documents", 1000):
        raise ConnectorError("Превышено выбранное число документов. Сузьте выборку или увеличьте максимум; прежний индекс сохранён.")
    documents.append(document)


def plain_html(value):
    if not isinstance(value, str):
        raise ConnectorError("Источник вернул неверный текст документа.")
    parser = HTMLText()
    parser.feed(value)
    parser.close()
    return clean_text("".join(parser.parts))


def adf_text(node, depth=0):
    if depth > 48:
        raise ConnectorError("Слишком глубокая вложенность в документе Jira.")
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        raise ConnectorError("Источник вернул неверный документ Jira.")
    kind = node.get("type")
    if kind == "text":
        text = node["text"]
        for mark in node.get("marks", []):
            if mark.get("type") == "link" and (url := http_link(mark.get("attrs", {}).get("href", ""))):
                text += " (" + url + ")"
        return text
    if kind in {"inlineCard", "mention", "emoji", "date"}:
        attrs = node.get("attrs", {})
        return str(attrs.get("text") or attrs.get("url") or attrs.get("shortName") or attrs.get("timestamp") or "")
    if kind == "hardBreak":
        return "\n"
    content = "".join(adf_text(child, depth + 1) for child in node.get("content", []))
    if kind == "tableCell" or kind == "tableHeader":
        return content.strip() + " | "
    return content + ("\n" if kind in {"paragraph", "heading", "listItem", "tableRow", "codeBlock", "blockquote"} else "")


class Jira:
    def load(self, client, config, token, allowed_origins):
        base = authorized_base("jira", config["base_url"], allowed_origins)
        headers = auth_headers(config, token)
        cloud = config["edition"] == "cloud"
        endpoint = base + ("/rest/api/3/search/jql" if cloud else "/rest/api/2/search")
        documents, seen = [], set()
        cursor, start = "", 0
        for _ in range(MAX_PAGES):
            params = {"jql": config["jql"], "maxResults": 100,
                      "fields": "summary,description,status,issuetype,priority,labels,updated"}
            if cloud and cursor:
                params["nextPageToken"] = cursor
            if not cloud:
                params["startAt"] = start
            data = fetch_json(client, endpoint, headers, params)
            issues = data["issues"]
            if not isinstance(issues, list):
                raise ConnectorError("Jira вернула неверный список задач.")
            for issue in issues:
                key, fields = issue["key"], issue["fields"]
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", key):
                    raise ConnectorError("Jira вернула неверный ключ задачи.")
                title = key + ": " + fields["summary"]
                lines = [title, adf_text(fields.get("description"))]
                for name, label in (("status", "Статус"), ("issuetype", "Тип"), ("priority", "Приоритет")):
                    if value := (fields.get(name) or {}).get("name"):
                        lines.append(label + ": " + value)
                if fields.get("labels"):
                    lines.append("Метки: " + ", ".join(fields["labels"]))
                append_document(documents, RawDocument(key, title, clean_text("\n".join(lines)), base + "/browse/" + key), config)
            if cloud:
                cursor = data.get("nextPageToken")
                if data.get("isLast") is True or not cursor and data.get("isLast") is not False:
                    return documents
                if not isinstance(cursor, str) or not cursor or cursor in seen or not issues:
                    raise ConnectorError("Jira вернула некорректную пагинацию.")
                seen.add(cursor)
            else:
                start += len(issues)
                if start >= int(data["total"]):
                    return documents
                if not issues:
                    raise ConnectorError("Jira вернула неполную выборку задач.")
        raise ConnectorError("Слишком много страниц Jira. Сузьте JQL.")


class Confluence:
    @staticmethod
    def listing(client, base, url, headers, params):
        seen = {url}
        for _ in range(MAX_PAGES):
            data, header_next = fetch_json(client, url, headers, params, include_next=True)
            items = data["results"]
            if not isinstance(items, list):
                raise ConnectorError("Confluence вернула неверный список объектов.")
            yield from items
            next_link = data.get("_links", {}).get("next") or header_next
            if not next_link:
                return
            if next_link.startswith("/rest/") or next_link.startswith("/api/"):
                next_link = base + next_link
            next_url = same_origin_url(url, next_link)
            if next_url in seen or not items:
                raise ConnectorError("Confluence вернула некорректную пагинацию.")
            seen.add(next_url)
            url, params = next_url, None
        raise ConnectorError("Слишком много объектов Confluence. Сузьте выборку.")

    def load(self, client, config, token, allowed_origins):
        base = authorized_base("confluence", config["base_url"], allowed_origins)
        headers = auth_headers(config, token)
        cloud = config["edition"] == "cloud"
        api = base + ("/api/v2" if cloud else "/rest/api")
        documents = []

        def add(item, kind):
            document = self.document(item, base)
            additions = []
            uid = document.key
            root = api + (f"/{kind}/{uid}" if cloud else f"/content/{uid}")
            if config.get("include_labels"):
                labels = list(self.listing(client, base, root + ("/labels" if cloud else "/label"), headers, {"limit": 100}))
                if labels:
                    additions.append("Метки: " + ", ".join(label["name"] for label in labels))
            if config.get("include_comments"):
                if cloud:
                    queue = [(root + "/footer-comments", "footer-comments"), (root + "/inline-comments", "inline-comments")]
                else:
                    queue = [(root + "/descendant/comment", "comment")]
                seen_comments = set()
                for url, comment_kind in queue:
                    params = {"limit": 100, **({"body-format": "storage"} if cloud else {"expand": "body.storage"})}
                    for comment in self.listing(client, base, url, headers, params):
                        cid = str(comment["id"])
                        if not cid.isdigit() or cid in seen_comments:
                            raise ConnectorError("Confluence вернула неверную структуру комментариев.")
                        seen_comments.add(cid)
                        if len(seen_comments) > 1000:
                            raise ConnectorError("В документе больше 1000 комментариев. Отключите их импорт или сузьте выборку.")
                        additions.append("Комментарий " + cid + ": " + plain_html(comment["body"]["storage"]["value"]))
                        if cloud:
                            queue.append((api + f"/{comment_kind}/{cid}/children", comment_kind))
                # Queue growth is bounded by the comment limit above.
            if additions:
                document = replace(document, text=clean_text(document.text + "\n\n" + "\n\n".join(additions)))
            if len(document.text.encode()) > MAX_FILE_BYTES:
                raise ConnectorError("Текст документа Confluence вместе с комментариями превышает 5 МБ.")
            append_document(documents, document, config)

        ids = config.get("document_ids", [])
        if ids:
            for uid in ids:
                params = {"body-format": "storage"} if cloud else {"expand": "body.storage,version"}
                item = fetch_json(client, api + ("/pages/" if cloud else "/content/") + uid, headers, params)
                add(item, "pages")
            return documents
        space = config["space"]
        if cloud and not space.isdigit():
            spaces = fetch_json(client, api + "/spaces", headers, {"keys": space, "limit": 2})["results"]
            if len(spaces) != 1:
                raise ConnectorError("Пространство Confluence не найдено или недоступно.")
            space = str(spaces[0]["id"])
            if not space.isdigit():
                raise ConnectorError("Confluence вернула неверный ID пространства.")
        for kind in (["pages", "blogposts"] if config.get("include_blogs") else ["pages"]):
            url = api + (f"/spaces/{space}/blogposts" if cloud and kind == "blogposts" else "/pages" if cloud else "/content")
            params = ({"space-id": space, "body-format": "storage", "status": "current", "limit": 100} if cloud else
                      {"spaceKey": space, "expand": "body.storage,version", "type": "blogpost" if kind == "blogposts" else "page", "status": "current", "limit": 100, "start": 0})
            if cloud and kind == "blogposts":
                params.pop("space-id", None)
            for item in self.listing(client, base, url, headers, params):
                add(item, kind)
        return documents

    @staticmethod
    def document(item, base):
        uid = str(item["id"])
        if not uid.isdigit():
            raise ConnectorError("Confluence вернула неверный ID страницы.")
        title = item["title"]
        body = plain_html(item["body"]["storage"]["value"])
        return RawDocument(uid, title, clean_text(title + "\n\n" + body), base + "/pages/viewpage.action?pageId=" + uid)


class GitLab:
    def load(self, client, config, token, allowed_origins):
        base = authorized_base("gitlab", config["base_url"], allowed_origins)
        project = base + "/api/v4/projects/" + quote(config["repository"], safe="")
        headers = {"Accept": "application/json"}
        if token:
            headers["PRIVATE-TOKEN"] = token
        metadata = fetch_json(client, project, headers)
        project_url = same_origin_url(base + "/", metadata["web_url"])
        ref = config.get("ref") or metadata["default_branch"]
        commit = fetch_json(client, project + "/repository/commits/" + quote(ref, safe=""), headers)["id"]
        if not isinstance(commit, str) or not SHA.fullmatch(commit):
            raise ConnectorError("GitLab вернул неверный коммит.")
        files, paths = [], set()
        for page in range(1, MAX_PAGES + 1):
            entries = fetch_json(client, project + "/repository/tree", headers,
                                 {"ref": commit, "recursive": "true", "per_page": 100, "page": page})
            if not isinstance(entries, list):
                raise ConnectorError("GitLab вернул неверное дерево репозитория.")
            for entry in entries:
                path = entry["path"]
                if (not isinstance(path, str) or path.startswith("/") or any(p in {".", ".."} for p in path.split("/"))):
                    raise ConnectorError("GitLab вернул неверный путь файла.")
                if entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}:
                    continue
                if path in paths:
                    raise ConnectorError("GitLab вернул повторяющуюся страницу дерева.")
                paths.add(path)
                if path.lower().endswith(tuple(REPO_SUFFIXES)) and not any(p.startswith(".") or p in {"node_modules", "vendor", "dist", "build"} for p in path.split("/")):
                    files.append(path)
            if len(entries) < 100:
                break
        else:
            raise ConnectorError("Дерево GitLab слишком велико. Выберите меньший репозиторий.")
        files.sort(key=lambda path: (0 if path.rsplit("/", 1)[-1].lower().startswith("readme") else 1, path))
        documents = []
        for path in files[:30]:
            file_url = project + "/repository/files/" + quote(path, safe="")
            # Tree entries have no size. Check metadata before fetching base64 content of a large file.
            try:
                metadata = client.head(file_url, headers=headers, params={"ref": commit})
                metadata.raise_for_status()
                size = int(metadata.headers["X-Gitlab-Size"])
            except httpx.HTTPError:
                raise ConnectorError("Не удалось получить метаданные файла GitLab. Проверьте права токена.") from None
            if size < 0:
                raise ConnectorError("GitLab вернул неверный размер файла.")
            if size > 256 * 1024:
                continue
            item = fetch_json(client, file_url, headers, {"ref": commit})
            if int(item["size"]) > 256 * 1024:
                continue
            if item.get("encoding") != "base64":
                raise ConnectorError("GitLab вернул неподдерживаемую кодировку файла.")
            content = base64.b64decode(item["content"], validate=True)
            if len(content) > 256 * 1024:
                continue
            try:
                text = parse_file(path, content, repository=True)
            except ConnectorError:
                continue
            documents.append(RawDocument(path, path, text, project_url + "/-/blob/" + commit + "/" + quote(path, safe="/"),
                                         hashlib.sha256(content).hexdigest()))
        return documents


def json_field(data, path):
    if path == "$":
        return data
    if not path:
        return None
    for part in path.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


class InternalAPI:
    def load(self, client, config, token, allowed_origins):
        url = authorized_base("internal_api", config["base_url"], allowed_origins)
        headers = auth_headers(config, token, mode=config["auth_mode"])
        documents, seen = [], {url}
        for _ in range(MAX_PAGES):
            data = fetch_json(client, url, headers)
            items = json_field(data, config["items_path"])
            if not isinstance(items, list):
                raise ConnectorError("В ответе API нет массива документов по указанному пути JSON.")
            for item in items:
                uid = json_field(item, config["id_field"])
                title, text = json_field(item, config["title_field"]), json_field(item, config["text_field"])
                if (type(uid) not in {str, int} or not str(uid).strip() or not isinstance(title, str)
                        or not title.strip() or not isinstance(text, str) or not text.strip()):
                    raise ConnectorError("Каждому документу API нужны непустые id, title и text; проверьте сопоставление полей.")
                citation_url = json_field(item, config["url_field"])
                if citation_url and (not isinstance(citation_url, str) or not http_link(citation_url)):
                    raise ConnectorError("URL документа API должен быть ссылкой http(s).")
                text = plain_html(text) if config["text_format"] == "html" else clean_text(text)
                append_document(documents, RawDocument(str(uid), title, text, citation_url or None), config)
            link = json_field(data, config["next_field"])
            if link is None or link == "":
                return documents
            next_url = same_origin_url(url, link)
            if next_url in seen or not items:
                raise ConnectorError("API вернул повторяющуюся или пустую страницу с продолжением.")
            seen.add(next_url)
            url = next_url
        raise ConnectorError("Слишком много страниц внутреннего API.")


ENTERPRISE_CONNECTORS = {"jira": Jira(), "confluence": Confluence(), "gitlab": GitLab(), "internal_api": InternalAPI()}
