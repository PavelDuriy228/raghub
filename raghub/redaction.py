import hashlib
import hmac
import json
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from time import monotonic

import regex

from .models import RuleInput

FLAG_VALUES = {"i": regex.IGNORECASE, "m": regex.MULTILINE, "s": regex.DOTALL}


class RedactionError(Exception):
    """Redaction failed. The caller must discard unprocessed content."""


@dataclass(frozen=True)
class Rule:
    id: str
    data: RuleInput
    compiled: regex.Pattern

    @classmethod
    def build(cls, rule_id: str, definition: RuleInput):
        flags = sum(FLAG_VALUES[flag] for flag in set(definition.flags)) | regex.VERSION1
        if any(len(value) > 160 for value in definition.exceptions):
            raise RedactionError("Исключение должно быть короче 161 символа.")
        try:
            compiled = regex.compile(definition.pattern, flags)
            if compiled.search("", timeout=0.05):
                raise RedactionError("Регулярное выражение допускает пустое совпадение.")
        except regex.error:
            raise RedactionError("Проверьте синтаксис регулярного выражения.") from None
        except (TimeoutError, RecursionError, OverflowError):
            raise RedactionError("Регулярное выражение слишком сложное.") from None
        return cls(rule_id, definition, compiled)


@dataclass(frozen=True)
class Redacted:
    text: str
    hits: list[dict]
    spans: list[tuple[int, int]]


class Redactor:
    def __init__(self, key: bytes, rules: Iterable[Rule]):
        self.key = key
        self.rules = sorted(rules, key=lambda rule: (rule.data.priority, rule.id))

    @classmethod
    def load(cls, connection, key):
        rules = (
            Rule.build(row["id"], RuleInput.model_validate_json(row["definition"]))
            for row in connection.execute("SELECT id, definition FROM rules")
        )
        return cls(key, rules)

    def digest(self, text: str) -> str:
        return hmac.new(self.key, text.encode(), hashlib.sha256).hexdigest()

    def apply(self, text: str, field: str, *, stage: str = "response") -> Redacted:
        hits = []
        spans = []
        deadline = monotonic() + 0.4
        for rule in self.rules:
            data = rule.data
            if not data.enabled or (stage == "index" and data.scope == "response"):
                continue
            count = 0

            def replace(match):
                nonlocal count
                value = match.group()
                if not value or value in data.exceptions:
                    return value
                count += 1
                if field == "test":
                    spans.append(match.span())
                if data.action == "remove":
                    return ""
                if data.action == "last4":
                    return "••••" + (value[-4:] if len(value) > 4 else "")
                if data.action == "hash":
                    return "[HMAC:" + self.digest(value)[:16] + "]"
                return "[" + data.label + "]"

            try:
                timeout = min(0.06, deadline - monotonic())
                if timeout <= 0:
                    raise TimeoutError
                text = rule.compiled.sub(replace, text, timeout=timeout)
            except TimeoutError:
                raise RedactionError("Превышено время проверки текста правилами маскирования.") from None
            if count:
                hits.append({"rule_id": rule.id, "field": field, "action": data.action, "count": count})
        return Redacted(text, hits, spans)


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(
        dict.fromkeys(map(ord, "\x00\u200b\u200c\u200d\ufeff"))
    )


def rule_warnings(definition: RuleInput, *, text="", spans=()):
    """Advisory heuristics; actual execution is bounded by regex timeouts."""
    warnings = []
    if regex.search(r"(?<!\\)\.(?:\*|\+)(?!\?)", definition.pattern):
        warnings.append("Жадный .* или .+ может скрыть несколько значений вместе. Ограничьте длину или используйте нежадный квантификатор.")
    if regex.search(r"\([^)]*[+*][^)]*\)[+*{]", definition.pattern):
        warnings.append("Вложенные повторения могут замедлить проверку. Упростите выражение; действует ограничение времени.")
    if regex.search(r"\\d\{(?:10|12)\}", definition.pattern) and not regex.search(r"ИНН|инн|inn", definition.pattern):
        warnings.append("Числа из 10–12 цифр могут быть идентификаторами, а не ИНН. Проверьте отрицательные примеры и исключения.")
    if text and sum(stop - start for start, stop in spans) / len(text) > 0.6:
        warnings.append("Правило скрывает больше 60% образца. Проверьте возможные ложные срабатывания.")
    return warnings


def presets() -> list[tuple[str, RuleInput]]:
    definitions = [
        ("private_key", "Приватный ключ", r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", "PRIVATE_KEY"),
        ("url_token", "Токен в ссылке", r"""[?&](?:access_token|token|key|api_key|auth|signature|sig|code)=[^&\s#<>"')]+""", "URL_TOKEN"),
        ("jwt", "JWT", r"(?<![\w-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?![\w-])", "JWT"),
        ("api_key", "Ключ API или пароль", r"""\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{12,}|rh_[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|glpat-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16})\b|\b(?:api[_ -]?key|password|passwd|secret|пароль)\s*[:=]\s*['"]?[^\s'"<>;,]{5,}|\bBearer\s+[A-Za-z0-9_.=/-]{12,}""", "API_SECRET"),
        ("email", "Электронная почта", r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,63}", "EMAIL"),
        ("passport", "Паспорт РФ", r"\b(?:паспорт(?:а)?(?:\s+РФ)?\s*[:№]?\s*\d{2}[ -]?\d{2}[ -]?\d{6}|\d{2} \d{2} \d{6})\b", "PASSPORT"),
        ("snils", "СНИЛС", r"(?<!\d)\d{3}-\d{3}-\d{3}[ -]\d{2}(?!\d)", "SNILS"),
        ("phone", "Телефон", r"(?<![\w+])(?:\+7|7|8)[ -]?\(?\d{3}\)?[ -]?\d{3}[ -]?\d{2}[ -]?\d{2}(?!\w)", "PHONE"),
        ("card", "Банковская карта", r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])", "CARD_NUMBER"),
        ("inn", "ИНН", r"(?<!\d)(?:\d{12}|\d{10})(?!\d)", "INN"),
        ("ip", "IPv4 и IPv6", r"(?<![\w.:])(?:\d{1,3}(?:\.\d{1,3}){3}|(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4})(?![\w.:])", "IP_ADDRESS"),
    ]
    return [
        (rule_id, RuleInput(name=name, pattern=pattern, label=label, priority=10 + i * 5))
        for i, (rule_id, name, pattern, label) in enumerate(definitions)
    ]


def rule_version(connection) -> str:
    rules = [json.loads(row[0]) for row in connection.execute("SELECT definition FROM rules ORDER BY id")]
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()
