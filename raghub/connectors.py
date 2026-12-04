import base64
import binascii
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
from defusedxml.ElementTree import fromstring
from pypdf import PdfReader

from .models import SourceInput
from .redaction import normalized

MAX_FILE_BYTES = 5 * 1024 * 1024
UPLOAD_SUFFIXES = {".pdf", ".docx", ".md", ".txt", ".html", ".htm"}
REPO_SUFFIXES = {
    ".md", ".txt", ".html", ".htm", ".rst", ".adoc", ".py", ".ts", ".js", ".go",
    ".java", ".yaml", ".yml", ".json", ".toml", ".sql", ".rs", ".sh", ".ipynb",
}
SHA = re.compile(r"[a-f0-9]{40,64}")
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
    content_hash: str | None = None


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


def notebook_text(data: bytes) -> str:
    """Extract notebook cells and text outputs without executing code or reading images."""
    notebook = json.loads(data.decode("utf-8-sig"))
    if not isinstance(notebook, dict) or notebook.get("nbformat") != 4 or not isinstance(notebook.get("cells"), list):
        raise ConnectorError("Поддерживаются ноутбуки Jupyter формата nbformat 4.")

    def text(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list) and all(isinstance(part, str) for part in value):
            return "".join(value)
        raise ConnectorError("В ноутбуке Jupyter некорректный текст ячейки.")

    parts = []
    for cell in notebook["cells"]:
        if cell.get("cell_type") not in {"markdown", "code", "raw"}:
            continue
        content = text(cell.get("source", ""))
        if content.strip():
            parts.append(content)
        if cell["cell_type"] == "code":
            for output in cell.get("outputs", []):
                if output.get("output_type") == "stream":
                    parts.append(text(output.get("text", "")))
                elif output.get("output_type") in {"execute_result", "display_data"}:
                    values = output.get("data", {})
                    if "text/plain" in values:
                        parts.append(text(values["text/plain"]))
                    elif "text/html" in values:
                        parser = HTMLText()
                        parser.feed(text(values["text/html"]))
                        parser.close()
                        parts.append("".join(parser.parts))
    return "\n\n".join(parts)


def parse_file(filename: str, data: bytes, *, repository=False) -> str:
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix not in (REPO_SUFFIXES if repository else UPLOAD_SUFFIXES):
        raise ConnectorError("Формат файла не поддерживается.")
    if not data or len(data) > MAX_FILE_BYTES:
        raise ConnectorError("Размер файла должен быть от 1 байта до 5 МБ.")
    try:
        if suffix == ".ipynb":
            text = notebook_text(data)
        elif suffix == ".docx":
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
    return text


def uploaded_document(filename: str, data: bytes) -> RawDocument:
    name = PurePosixPath(filename.replace("\\", "/")).name[:240]
    return RawDocument(name, name, parse_file(name, data))


ENTERPRISE_KINDS = {"jira", "confluence", "gitlab", "internal_api"}


def connector_config(source: SourceInput, allowed_origins=()) -> dict:
    if source.kind in ENTERPRISE_KINDS:
        from .enterprise_connectors import enterprise_config
        return enterprise_config(source, allowed_origins)
    if source.kind == "upload":
        return {}
    if source.kind == "notion":
        from .notion import page_id
        ids = list(dict.fromkeys(page_id(value) for value in source.document_ids))
        if not ids:
            raise ConnectorError("Укажите от 1 до 12 ссылок или ID страниц Notion.")
        return {"document_ids": ids}
    if source.kind == "yandex_disk":
        ids = list(dict.fromkeys(disk_reference(value) for value in source.document_ids))
        if not ids:
            raise ConnectorError("Выберите от 1 до 12 файлов Яндекс Диска.")
        return {"document_ids": ids}
    if not REPO.fullmatch(source.repository) or source.repository.split("/")[-1] in {".", ".."}:
        raise ConnectorError("Укажите репозиторий в формате owner/repository.")
    if source.ref and (not REF.fullmatch(source.ref) or ".." in source.ref):
        raise ConnectorError("Укажите корректную ветку, тег или SHA.")
    return {"repository": source.repository, "ref": source.ref}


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


DISK_API = "https://cloud-api.yandex.net/v1/disk"
PUBLIC_HOSTS = {"disk.yandex.ru", "disk.yandex.com", "disk.yandex.net", "yadi.sk"}


def disk_reference(value: str) -> str:
    """Accept paths on the user's Disk or public file links, never arbitrary URLs."""
    value = value.strip()
    if not value or len(value) > 2048 or any(ord(char) < 32 for char in value) or "\\" in value:
        raise ConnectorError("Укажите путь disk:/Папка/файл.txt или публичную ссылку Яндекс Диска.")
    if value.startswith("https://"):
        try:
            url = urlsplit(value)
            port = url.port
        except ValueError:
            raise ConnectorError("Некорректная ссылка Яндекс Диска.") from None
        if url.hostname not in PUBLIC_HOSTS or url.username or url.password or port not in {None, 443}:
            raise ConnectorError("Поддерживаются только ссылки Яндекс Диска.")
        if re.fullmatch(r"/[di]/[A-Za-z0-9_-]+/?", url.path):
            return f"https://{url.hostname}{url.path.rstrip('/')}"
        if url.hostname != "yadi.sk" and url.path.startswith("/client/disk/"):
            value = "disk:" + unquote(url.path[len("/client/disk"):])
        else:
            raise ConnectorError("Укажите публичную ссылку на файл или путь disk:/Папка/файл.txt.")
    if value.startswith("/"):
        value = "disk:" + value
    if (not value.startswith("disk:/") or value == "disk:/"
            or any(part in {".", ".."} for part in value[6:].split("/"))):
        raise ConnectorError("Укажите полный путь к файлу на Диске, например disk:/Документы/план.docx.")
    return value


def disk_headers(token: str) -> dict:
    if not token:
        raise ConnectorError("Войдите через Яндекс или передайте OAuth-токен для чтения личных файлов.")
    return {"Authorization": f"OAuth {token}"}


def disk_filename(item: dict) -> str | None:
    name = item.get("name")
    if not isinstance(name, str) or not name or PurePosixPath(name.lower()).suffix not in UPLOAD_SUFFIXES:
        return None
    return name


def list_disk_files(token: str, term: str, transport=None, offset=0):
    with httpx.Client(transport=transport, timeout=12, trust_env=False, follow_redirects=False) as client:
        data = get_json(client, DISK_API + "/resources/files", headers=disk_headers(token), params={
            "limit": 100, "offset": offset,
            "fields": "items.name,items.path,items.type,items.size,limit,offset",
        })
    items = data.get("items")
    if not isinstance(items, list):
        raise ConnectorError("Яндекс Диск вернул неожиданный список файлов.")
    result = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "file" or not disk_filename(item):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not path.startswith("disk:/"):
            continue
        if term.casefold() in item["name"].casefold():
            result.append({"id": disk_reference(path), "name": item["name"][:240]})
    return {"items": result, "next_offset": offset + len(items) if len(items) == 100 else None}


def disk_download(client: httpx.Client, href: str, headers=None) -> bytes:
    # Only send the Disk token to validated Yandex storage URLs, including redirects.
    for _ in range(5):
        url = urlsplit(href)
        host = url.hostname or ""
        if (url.scheme != "https" or url.username or url.password or url.port not in {None, 443}
                or not any(host == domain or host.endswith("." + domain)
                           for domain in ("yandex.ru", "yandex.net", "yandex.com", "yandexdisk.net"))):
            raise ConnectorError("Яндекс Диск вернул недопустимую ссылку скачивания.")
        try:
            with client.stream("GET", href, headers=headers or {}) as response:
                if response.is_redirect:
                    href = urljoin(href, response.headers.get("location", ""))
                    continue
                if response.status_code in {401, 403, 404}:
                    raise ConnectorError("Ссылка скачивания недоступна. Повторите синхронизацию.")
                response.raise_for_status()
                content = bytearray()
                for part in response.iter_bytes():
                    content.extend(part)
                    if len(content) > MAX_FILE_BYTES:
                        raise ConnectorError("Файл Яндекс Диска превышает 5 МБ.")
                return bytes(content)
        except httpx.HTTPError:
            raise ConnectorError("Не удалось скачать файл Яндекс Диска.") from None
    raise ConnectorError("Слишком много перенаправлений при скачивании файла.")


class YandexDisk:
    def load(self, client: httpx.Client, config: dict, token: str) -> list[RawDocument]:
        result = []
        for value in config["document_ids"]:
            reference = disk_reference(value)
            public = reference.startswith("https://")
            endpoint = DISK_API + ("/public/resources" if public else "/resources")
            params = {"public_key" if public else "path": reference}
            headers = {} if public else disk_headers(token)
            item = get_json(client, endpoint, params=params, headers=headers)
            if item.get("type") != "file":
                raise ConnectorError("Выберите отдельный файл Яндекс Диска. Импорт папок не поддерживается.")
            filename = disk_filename(item)
            if not filename:
                raise ConnectorError("Выберите PDF, DOCX, Markdown, TXT или HTML. Документ редактора сохраните в DOCX или PDF.")
            if int(item.get("size", 0)) > MAX_FILE_BYTES:
                raise ConnectorError("Файл Яндекс Диска превышает 5 МБ.")
            link = get_json(client, endpoint + "/download", params=params, headers=headers)
            href = link["href"]
            if not isinstance(href, str):
                raise ConnectorError("Яндекс Диск вернул неверную ссылку скачивания.")
            content = disk_download(client, href, headers)
            citation_url = reference if public else "https://disk.yandex.ru/client/disk" + quote(reference[5:], safe="/")
            result.append(RawDocument(reference, filename[:240], parse_file(filename, content), citation_url,
                                      hashlib.sha256(content).hexdigest()))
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
            result.append(RawDocument(path, path, text, f"https://github.com/{repo}/blob/{commit_sha}/{quote(path)}",
                                      hashlib.sha256(data).hexdigest()))
        return result

    @staticmethod
    def accepts(item):
        path = PurePosixPath(item["path"])
        return (
            item.get("type") == "blob" and item.get("mode") in {"100644", "100755"}
            and 0 < item.get("size", 0) <= 256 * 1024 and path.suffix.lower() in REPO_SUFFIXES
            and not any(part.startswith(".") or part in {"node_modules", "vendor", "dist", "build"} for part in path.parts)
        )


CONNECTORS = {"yandex_disk": YandexDisk(), "github": GitHub()}


def load_remote(kind: str, config: dict, token: str, transport=None, *, allowed_origins=()) -> list[RawDocument]:
    try:
        with httpx.Client(transport=transport, timeout=12, trust_env=False, follow_redirects=False) as client:
            if kind == "notion":
                from .notion import Notion
                documents = Notion().load(client, config, token)
            elif kind in ENTERPRISE_KINDS:
                from .enterprise_connectors import ENTERPRISE_CONNECTORS
                documents = ENTERPRISE_CONNECTORS[kind].load(client, config, token, allowed_origins)
            else:
                documents = CONNECTORS[kind].load(client, config, token)
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError, binascii.Error):
        raise ConnectorError("Источник вернул неожиданный формат данных.") from None
    return [doc for doc in documents if doc.text]
