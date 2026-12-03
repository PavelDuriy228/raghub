import base64
import binascii
import io
import json
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from defusedxml.ElementTree import fromstring
from pypdf import PdfReader

from .models import SourceInput
from .redaction import normalized

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 250_000
UPLOAD_SUFFIXES = {".pdf", ".docx", ".md", ".txt", ".html", ".htm"}
REPO_SUFFIXES = {
    ".md", ".txt", ".html", ".htm", ".rst", ".adoc", ".py", ".ts", ".js", ".go",
    ".java", ".yaml", ".yml", ".json", ".toml", ".sql", ".rs", ".sh",
}
SHA = re.compile(r"[a-f0-9]{40,64}")
DOC_ID = re.compile(r"[A-Za-z0-9_-]{4,150}")
DRIVE_PATH = re.compile(r"/(?:file|document)/(?:u/\d+/)?d/([^/]+)(?:/.*)?")
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
GOOGLE_DOCUMENT = "application/vnd.google-apps.document"
DRIVE_SUFFIXES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "text/html": ".html",
}
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,149}")
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


class ConnectorError(Exception):
    """Source failures expressed without upstream data or credentials."""


@dataclass(frozen=True)
class RawDocument:
    key: str
    title: str
    text: str
    url: str | None = None


def http_link(value: str) -> str | None:
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
            if not any(char in value for char in '[]<>"\r\n\t\\') and " " not in value:
                return value
    except ValueError:
        pass
    return None


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str | None] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "noscript"}:
            self.skip += 1
        if self.skip:
            return
        if tag in {"p", "div", "section", "li", "tr", "br", "pre", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag == "a":
            self.links.append(http_link(dict(attrs).get("href") or ""))

    def handle_endtag(self, tag):
        if tag in {"script", "style", "template", "noscript"} and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag == "a" and self.links:
            if url := self.links.pop():
                self.parts.append(f" ({url})")
        elif tag in {"p", "div", "section", "li", "tr", "table", "pre", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_text(text: str) -> str:
    text = normalized(text).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        def find_xml(path):
            entry = archive.getinfo(path)
            if entry.file_size > 8 * MAX_FILE_BYTES:
                raise ConnectorError("Распакованный DOCX превышает лимит.")
            return fromstring(archive.read(entry))

        root = find_xml("word/document.xml")
        links = {}
        if "word/_rels/document.xml.rels" in archive.namelist():
            for entry in find_xml("word/_rels/document.xml.rels"):
                links[entry.get("Id")] = http_link(entry.get("Target", ""))

        def paragraph(node):
            parts = []
            for child in node.iter():
                if child.tag == W + "t":
                    parts.append(child.text or "")
                elif child.tag == W + "tab":
                    parts.append("\t")
                elif child.tag == W + "br":
                    parts.append("\n")
            for link in node.iter(W + "hyperlink"):
                if url := links.get(link.get(R + "id")):
                    parts.append(f" ({url})")
            return "".join(parts)

        lines = []
        for node in root.find(W + "body"):
            if node.tag == W + "p":
                lines.append(paragraph(node))
            elif node.tag == W + "tbl":
                for row in node.findall(W + "tr"):
                    cells = [" ".join(paragraph(p) for p in cell.findall(W + "p")) for cell in row.findall(W + "tc")]
                    lines.append(" | ".join(cells))
        return "\n\n".join(lines)


def parse_file(filename: str, data: bytes, *, repository=False) -> str:
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix not in (REPO_SUFFIXES if repository else UPLOAD_SUFFIXES):
        raise ConnectorError("Формат файла не поддерживается.")
    if not data or len(data) > MAX_FILE_BYTES:
        raise ConnectorError("Размер файла должен быть от 1 байта до 5 МБ.")
    try:
        if suffix == ".docx":
            text = docx_text(data)
        elif suffix == ".pdf":
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted or len(reader.pages) > 80:
                raise ConnectorError("Поддерживаются незашифрованные PDF до 80 страниц.")
            pages = [(page.extract_text(extraction_mode="layout") or "").strip() for page in reader.pages]
            text = "\n\n".join(f"Страница {index}\n{page}" for index, page in enumerate(pages, 1) if page)
        else:
            text = data.decode("utf-8-sig")
            if "\x00" in text:
                raise ConnectorError("Ожидается текстовый файл в UTF-8.")
            if suffix in {".html", ".htm"}:
                parser = HTMLText()
                parser.feed(text)
                parser.close()
                text = "".join(parser.parts)
    except ConnectorError:
        raise
    except Exception:
        raise ConnectorError("Не удалось прочитать файл. Проверьте его формат или кодировку UTF-8.") from None
    text = clean_text(text)
    if not text:
        raise ConnectorError("В документе нет текстового слоя.")
    if len(text) > MAX_TEXT_CHARS:
        raise ConnectorError("Документ превышает лимит в 250 000 символов.")
    return text


def uploaded_document(filename: str, data: bytes) -> RawDocument:
    name = PurePosixPath(filename.replace("\\", "/")).name[:240]
    return RawDocument(name, name, parse_file(name, data))


def connector_config(source: SourceInput) -> dict:
    if source.kind == "upload":
        return {}
    if source.kind == "google_docs":
        ids = list(dict.fromkeys(source.document_ids))
        if not ids or not all(DOC_ID.fullmatch(doc_id) for doc_id in ids):
            raise ConnectorError("Укажите от 1 до 12 идентификаторов Google Docs.")
        return {"document_ids": ids}
    if source.kind == "google_drive":
        ids = list(dict.fromkeys(drive_file_id(value) for value in source.document_ids))
        if not ids:
            raise ConnectorError("Выберите хотя бы один файл или вставьте ссылку Google Drive.")
        return {"document_ids": ids}
    if not REPO.fullmatch(source.repository) or source.repository.split("/")[-1] in {".", ".."}:
        raise ConnectorError("Укажите репозиторий в формате owner/repository.")
    if source.ref and (not REF.fullmatch(source.ref) or ".." in source.ref):
        raise ConnectorError("Укажите корректную ветку, тег или SHA.")
    return {"repository": source.repository, "ref": source.ref}


def drive_file_id(value: str) -> str:
    if len(value) > 1024:
        raise ConnectorError("Ссылка Google Drive слишком длинная.")
    if DOC_ID.fullmatch(value):
        return value
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.netloc in {"drive.google.com", "docs.google.com"}:
            path = DRIVE_PATH.fullmatch(url.path)
            if path:
                file_id = path[1]
            elif url.netloc == "drive.google.com" and url.path == "/open":
                file_id = parse_qs(url.query).get("id", [""])[0]
            else:
                file_id = ""
            if DOC_ID.fullmatch(file_id):
                return file_id
    except ValueError:
        pass
    raise ConnectorError("Укажите ссылку или ID файла Google Drive. Ссылки на папки не поддерживаются.")


def get_body(client: httpx.Client, url: str, limit: int, **kwargs) -> bytes:
    try:
        with client.stream("GET", url, **kwargs) as response:
            if response.status_code in {401, 403, 404}:
                raise ConnectorError("Источник недоступен. Проверьте адрес и права токена.")
            if response.status_code == 429:
                raise ConnectorError("Источник ограничил частоту запросов. Повторите синхронизацию позже.")
            response.raise_for_status()
            payload = bytearray()
            for part in response.iter_bytes():
                payload.extend(part)
                if len(payload) > limit:
                    raise ConnectorError("Ответ источника превышает лимит.")
            return bytes(payload)
    except httpx.HTTPError:
        raise ConnectorError("Не удалось получить данные источника.") from None


def get_json(client: httpx.Client, url: str, **kwargs) -> dict:
    try:
        result = json.loads(get_body(client, url, 12 * 1024 * 1024, **kwargs))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except ValueError:
        raise ConnectorError("Источник вернул неожиданный формат данных.") from None


def google_text(blocks: list, depth=0) -> str:
    if depth > 24:
        raise ConnectorError("Слишком глубокая вложенность в документе.")
    lines = []
    for block in blocks:
        if "paragraph" in block:
            parts = []
            for element in block["paragraph"].get("elements", []):
                run = element.get("textRun", {})
                parts.append(run.get("content", ""))
                if link := http_link(run.get("textStyle", {}).get("link", {}).get("url", "")):
                    parts.append(f" ({link})")
            lines.append("".join(parts).rstrip())
        elif "table" in block:
            for row in block["table"].get("tableRows", []):
                cells = [google_text(cell.get("content", []), depth + 1).replace("\n", " ") for cell in row.get("tableCells", [])]
                lines.append(" | ".join(cells))
        elif "tableOfContents" in block:
            lines.append(google_text(block["tableOfContents"].get("content", []), depth + 1))
    return "\n".join(lines)


def google_tabs(tabs: list, depth=0) -> list[str]:
    if depth > 24:
        raise ConnectorError("Слишком глубокая вложенность вкладок.")
    sections = []
    for tab in tabs:
        title = tab.get("tabProperties", {}).get("title", "")
        text = google_text(tab.get("documentTab", {}).get("body", {}).get("content", []))
        if text.strip():
            sections.append(f"{title}\n{text}" if title else text)
        sections.extend(google_tabs(tab.get("childTabs", []), depth + 1))
    return sections


class GoogleDocs:
    def load(self, client: httpx.Client, config: dict, token: str) -> list[RawDocument]:
        if not token and not config.get("fixture"):
            raise ConnectorError("Для Google Docs нужен OAuth-токен с правом чтения.")
        result = []
        for doc_id in config["document_ids"]:
            raw = get_json(
                client, f"https://docs.googleapis.com/v1/documents/{doc_id}",
                params={"includeTabsContent": "true"},
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            sections = google_tabs(raw.get("tabs", [])) or [google_text(raw.get("body", {}).get("content", []))]
            result.append(RawDocument(
                doc_id, raw.get("title", "Google Docs"), clean_text("\n\n".join(sections)),
                f"https://docs.google.com/document/d/{doc_id}/edit",
            ))
        return result


def drive_filename(name, mime_type):
    if not isinstance(name, str) or not name:
        return None
    if mime_type.startswith("application/vnd.google-apps."):
        return None
    if PurePosixPath(name.lower()).suffix in UPLOAD_SUFFIXES:
        return name
    suffix = DRIVE_SUFFIXES.get(mime_type)
    return name + suffix if suffix else None


def drive_headers(token):
    if not token:
        raise ConnectorError("Войдите через Google, чтобы импортировать файлы с Диска.")
    return {"Authorization": f"Bearer {token}"}


def list_drive_files(token: str, term: str, transport=None):
    supported = [GOOGLE_DOCUMENT, *DRIVE_SUFFIXES, "application/octet-stream"]
    query = "trashed = false and (" + " or ".join(f"mimeType = '{mime}'" for mime in supported) + ")"
    if term:
        escaped = term.replace("\\", "\\\\").replace("'", "\\'")
        query += f" and name contains '{escaped}'"
    with httpx.Client(transport=transport, timeout=12, trust_env=False, follow_redirects=False) as client:
        data = get_json(client, DRIVE_API, headers=drive_headers(token), params={
            "q": query,
            "fields": "files(id,name,mimeType)",
            "orderBy": "modifiedTime desc",
            "pageSize": 40,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        })
    files = data.get("files", [])
    if not isinstance(files, list):
        raise ConnectorError("Google Drive вернул неожиданный список файлов.")
    result = []
    for item in files:
        if not isinstance(item, dict):
            continue
        uid, name, mime_type = item.get("id"), item.get("name"), item.get("mimeType")
        if not isinstance(uid, str) or not DOC_ID.fullmatch(uid) or not isinstance(mime_type, str):
            continue
        if isinstance(name, str) and name and (mime_type == GOOGLE_DOCUMENT or drive_filename(name, mime_type)):
            result.append({"id": uid, "name": name[:240], "google_doc": mime_type == GOOGLE_DOCUMENT})
    return result


class GoogleDrive:
    def load(self, client: httpx.Client, config: dict, token: str) -> list[RawDocument]:
        headers = drive_headers(token)
        result = []
        for file_id in config["document_ids"]:
            url = f"{DRIVE_API}/{file_id}"
            item = get_json(client, url, headers=headers, params={
                "fields": "name,mimeType,size,trashed,capabilities(canDownload)",
                "supportsAllDrives": "true",
            })
            if item.get("trashed"):
                raise ConnectorError("Файл Google Drive находится в корзине.")
            if item["mimeType"] == GOOGLE_DOCUMENT:
                result.extend(GoogleDocs().load(client, {"document_ids": [file_id]}, token))
                continue
            name, mime_type = item["name"][:240], item["mimeType"]
            filename = drive_filename(name, mime_type)
            if not filename:
                raise ConnectorError("Выберите Google Docs, PDF, DOCX, Markdown, TXT или HTML.")
            if item.get("capabilities", {}).get("canDownload") is False:
                raise ConnectorError("Google Drive запретил скачивание содержимого файла.")
            if int(item.get("size", 0)) > MAX_FILE_BYTES:
                raise ConnectorError("Файл Google Drive превышает 5 МБ.")
            data = get_body(client, url, MAX_FILE_BYTES, headers=headers, params={
                "alt": "media",
                "supportsAllDrives": "true",
            })
            result.append(RawDocument(
                file_id, name, parse_file(filename, data), f"https://drive.google.com/file/d/{file_id}/view",
            ))
        return result


class GitHub:
    def load(self, client: httpx.Client, config: dict, token: str) -> list[RawDocument]:
        repo = config["repository"]
        base = f"https://api.github.com/repos/{repo}"
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "raghub"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        ref = config["ref"] or get_json(client, base, headers=headers)["default_branch"]
        commit = get_json(client, f"{base}/commits/{quote(ref, safe='')}", headers=headers)
        commit_sha, tree_sha = commit["sha"], commit["commit"]["tree"]["sha"]
        if not SHA.fullmatch(commit_sha) or not SHA.fullmatch(tree_sha):
            raise ConnectorError("GitHub вернул некорректную версию репозитория.")
        tree = get_json(client, f"{base}/git/trees/{tree_sha}", params={"recursive": "1"}, headers=headers)
        if tree.get("truncated"):
            raise ConnectorError("Дерево репозитория обрезано API GitHub. Выберите меньший репозиторий.")
        items = [item for item in tree.get("tree", []) if self.accepts(item)]
        items.sort(key=lambda item: (
            0 if PurePosixPath(item["path"]).name.lower().startswith("readme") else
            1 if PurePosixPath(item["path"]).suffix.lower() in {".md", ".txt", ".rst", ".adoc"} else 2,
            item["path"],
        ))
        result = []
        for item in items[:30]:
            path, sha = item["path"], item["sha"]
            if not SHA.fullmatch(sha):
                raise ConnectorError("GitHub вернул некорректный идентификатор файла.")
            blob = get_json(client, f"{base}/git/blobs/{sha}", headers=headers)
            if blob.get("encoding") != "base64":
                raise ConnectorError("GitHub вернул неподдерживаемую кодировку файла.")
            data = base64.b64decode(blob["content"])
            try:
                text = parse_file(path, data, repository=True)
            except ConnectorError:
                continue
            result.append(RawDocument(path, path, text, f"https://github.com/{repo}/blob/{commit_sha}/{quote(path)}"))
        return result

    @staticmethod
    def accepts(item):
        path = PurePosixPath(item["path"])
        return (
            item.get("type") == "blob" and item.get("mode") in {"100644", "100755"}
            and 0 < item.get("size", 0) <= 256 * 1024 and path.suffix.lower() in REPO_SUFFIXES
            and not any(part.startswith(".") or part in {"node_modules", "vendor", "dist", "build"} for part in path.parts)
        )


CONNECTORS = {"google_docs": GoogleDocs(), "google_drive": GoogleDrive(), "github": GitHub()}


def load_remote(kind: str, config: dict, token: str, transport=None) -> list[RawDocument]:
    try:
        with httpx.Client(transport=transport, timeout=12, trust_env=False, follow_redirects=False) as client:
            documents = CONNECTORS[kind].load(client, config, token)
    except (TypeError, KeyError, ValueError, binascii.Error):
        raise ConnectorError("Источник вернул неожиданный формат данных.") from None
    if any(len(doc.text) > MAX_TEXT_CHARS for doc in documents):
        raise ConnectorError("Документ источника превышает лимит в 250 000 символов.")
    return [doc for doc in documents if doc.text]
