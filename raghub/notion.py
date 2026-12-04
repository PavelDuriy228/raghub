"""Read selected Notion pages through the public API; never follow content URLs."""
import re
from urllib.parse import urlsplit
from uuid import UUID

from .connectors import ConnectorError, MAX_FILE_BYTES, RawDocument, clean_text, get_json, http_link

API = "https://api.notion.com/v1"
API_VERSION = "2025-09-03"


def page_id(value):
    value = value.strip()
    if value.startswith("https://"):
        try:
            url = urlsplit(value)
            host = url.hostname or ""
            if (url.username or url.password or url.port not in {None, 443}
                    or not any(host == domain or host.endswith("." + domain) for domain in ("notion.so", "notion.site"))):
                raise ValueError
            value = url.path.rstrip("/").rsplit("/", 1)[-1]
            match = re.search(r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$", value)
            value = match[0] if match else ""
        except ValueError:
            raise ConnectorError("Укажите ссылку страницы notion.so / notion.site или UUID страницы.") from None
    try:
        return str(UUID(value))
    except ValueError:
        raise ConnectorError("Некорректный ID страницы Notion. Скопируйте ссылку страницы или её UUID.") from None


def rich_text(items):
    parts = []
    for item in items:
        text = item.get("plain_text") or item.get("text", {}).get("content", "")
        parts.append(text)
        link = item.get("href") or (item.get("text", {}).get("link") or {}).get("url")
        if link and http_link(link) and link != text:
            parts.append(f" ({link})")
    return "".join(parts)


class Notion:
    def load(self, client, config, token):
        if not token:
            raise ConnectorError("Укажите токен интеграции Notion и предоставьте ей доступ к выбранным страницам.")
        headers = {"Authorization": f"Bearer {token}", "Notion-Version": API_VERSION}
        documents = []
        for selected in config["document_ids"]:
            uid = page_id(selected)
            page = get_json(client, f"{API}/pages/{uid}", headers=headers)
            if page.get("archived") or page.get("in_trash"):
                continue
            title = next((rich_text(prop.get("title", [])) for prop in page.get("properties", {}).values()
                          if prop.get("type") == "title"), "") or "Страница Notion"
            lines, visited = [], set()
            budget = [0, 0]

            def children(parent, depth=0):
                if depth > 16 or parent in visited:
                    raise ConnectorError("Слишком глубокая или циклическая структура страницы Notion.")
                visited.add(parent)
                cursor, cursors = None, set()
                while True:
                    budget[0] += 1
                    if budget[0] > 200:
                        raise ConnectorError("Страница Notion превышает лимит в 200 запросов блоков.")
                    params = {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}
                    data = get_json(client, f"{API}/blocks/{page_id(parent)}/children", headers=headers, params=params)
                    for block in data["results"]:
                        if block.get("archived") or block.get("in_trash"):
                            continue
                        kind = block["type"]
                        body = block.get(kind, {})
                        text = rich_text(body.get("rich_text", []))
                        if kind == "table_row":
                            text = " | ".join(rich_text(cell) for cell in body.get("cells", []))
                        elif kind == "child_page":
                            text = body.get("title", "") + " (https://www.notion.so/" + page_id(block["id"]).replace("-", "") + ")"
                        elif kind in {"bookmark", "embed", "link_preview"}:
                            text = http_link(body.get("url", "")) or ""
                        elif kind == "equation":
                            text = body.get("expression", "")
                        if text:
                            budget[1] += len(text.encode())
                            if budget[1] > MAX_FILE_BYTES:
                                raise ConnectorError("Текст страницы Notion превышает 5 МБ.")
                            lines.append(text)
                        # Child pages require explicit selection, preserving the selected scope.
                        if block.get("has_children") and kind not in {"child_page", "child_database"}:
                            children(block["id"], depth + 1)
                    if not data.get("has_more"):
                        break
                    cursor = data.get("next_cursor")
                    if not isinstance(cursor, str) or not cursor or cursor in cursors:
                        raise ConnectorError("Notion вернул некорректную пагинацию.")
                    cursors.add(cursor)

            children(uid)
            text = clean_text("\n\n".join(lines))
            documents.append(RawDocument(uid, title, text, f"https://www.notion.so/{uid.replace('-', '')}"))
        return documents
