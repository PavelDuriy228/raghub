import re
from decimal import Decimal

from .evidence import Fact
from .models import Citation
from .question import Question


NUMBER = r"(?:\d{1,3}(?:[ ,\u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?"
DENSITY = re.compile(
    rf"(?P<number>{NUMBER})\s*(?:people|persons?|inhabitants?|residents?|человек[а-я]*|жител[а-я]*|чел\.?)"
    r"\s*(?:per\s+|на\s+|/\s*)"
    r"(?:(?P<miles>(?:square|sq\.?)\s*mi(?:les?)?\b|(?:sq\.?\s*)?mi[²2]|кв\.?\s*мил[а-я]*|"
    r"квадрат[а-я]*\s*мил[а-я]*|мил[а-я]*[²2])|"
    r"(?P<kilometers>(?:square|sq\.?)\s*(?:kilometers?|kilometres?|km)\b|km[²2]|"
    r"кв\.?\s*км|квадрат[а-я]*\s*километр[а-я]*|км[²2]))",
    re.I,
)
DURATION = re.compile(
    rf"(?P<number>{NUMBER})\s*(?P<unit>minutes?|hours?|days?|weeks?|months?|years?|"
    r"минут[а-я]*|час[а-я]*|день|дня|дней|сут[а-я]*|недел[а-я]*|месяц[а-я]*|год[а-я]*|лет)\b",
    re.I,
)
RETENTION = re.compile(
    r"\b(?:retention|retain\w*|keeps?|kept|stor(?:ed|es|age)|preserv\w*|delet(?:e[ds]?|ion)|"
    r"хран[а-я]*|сохран[а-я]*|срок)\b", re.I,
)
COMPARISON = re.compile(r",?\s+(?:whereas|while|compared (?:to|with)|тогда\s+как)\s+|;\s+", re.I)
CONJUNCTION = re.compile(r",?\s+(?:and|и)\s+", re.I)
ABBREVIATION = re.compile(r"\b(?:[A-Za-z]\.){2,}|\b(?:sq|approx|fig|чел|кв|им)\.", re.I)
PERIOD = re.compile(r"\b(?:in|for|as of|в|за|на)\s+((?:19|20|21)\d{2})\b", re.I)
ROW_YEAR = re.compile(r"^\|?\s*((?:19|20|21)\d{2})\s*\|")
METADATA = re.compile(r"^(?:title|source (?:date|url)|название|дата публикации|ссылка)\s*:", re.I)
NEGATION = re.compile(r"\b(?:not|never|doesn't|don't|excluded|except|не|кроме)\b", re.I)
DENSITY_LOCATION = re.compile(r"\b(?:of|in|within)\s+(?:the\s+)?$", re.I)
DENSITY_ATTRIBUTE = re.compile(r"\b(?:density|population|number of (?:people|residents))\s*$", re.I)
RANGE_PREFIX = re.compile(rf"{NUMBER}\s*(?:-|–|—|to|and|до|и)\s*$", re.I)
MODIFIER = re.compile(
    r"\b(roughly|about|approximately|up to|at most|at least|не более|не менее|около|примерно|до)\s*$", re.I,
)
BOUNDS = {"up to": "<=", "at most": "<=", "не более": "<=", "до": "<=", "at least": ">=", "не менее": ">="}

SUBJECT_ALIASES = {
    "audit logs": r"audit[- ]log(?:s| files?)?|журнал[а-я]*\s+аудита|лог[а-я]*\s+аудита",
    "backup archives": r"backup(?:s|[- ](?:archive|cop(?:y|ies)|snapshot|data|file)s?)?|резервн[а-я]*\s+(?:копи|архив)[а-я]*",
    "logs": r"logs?|журнал[а-я]*|лог[а-я]*",
}


def _number(text: str) -> Decimal:
    compact = re.sub(r"\s+", "", text)
    compact = re.sub(r",(?=\d{3}(?:,|\.|$))", "", compact).replace(",", ".")
    return Decimal(compact).normalize()


def _subject_pattern(subject: str) -> re.Pattern:
    pattern = SUBJECT_ALIASES.get(subject, re.escape(subject).replace(r"\ ", r"\s+"))
    return re.compile(rf"(?<!\w)(?:{pattern})(?!\w)", re.I)


def _retention_subject(subject: str, prefix: str) -> bool:
    normalized = prefix.replace("ё", "е")
    mentions = []
    for kind in dict.fromkeys((subject, *SUBJECT_ALIASES)):
        for match in _subject_pattern(kind).finditer(normalized):
            mentions.append((match.end(), len(match[0]), kind))
    if not mentions:
        return False
    end, _, last = max(mentions)
    remainder = normalized[end:]
    return (last == subject or (subject == "logs" and last == "audit logs")) and not (
        re.search(r"\b(?:and|и)\b", remainder) and RETENTION.search(remainder)
    )


def _passages(text: str):
    masked = ABBREVIATION.sub(lambda match: "_" * len(match[0]), text)
    start = 0
    for boundary in re.finditer(r"[.!?](?=\s+|$)|\n+", masked):
        end = boundary.end()
        passage = text[start:end].strip()
        if passage and not METADATA.match(passage):
            yield passage
        start = end
    passage = text[start:].strip()
    if passage and not METADATA.match(passage):
        yield passage


def _clauses(text: str, measurement: re.Pattern):
    for clause in COMPARISON.split(text):
        # Split an ordinary conjunction only if both sides have their own measurement.
        # This preserves entity names such as Trinidad and Tobago.
        for separator in CONJUNCTION.finditer(clause):
            left, right = clause[:separator.start()], clause[separator.end():]
            if measurement.search(left) and measurement.search(right):
                yield left.strip()
                yield from _clauses(right, measurement)
                break
        else:
            yield clause.strip()


def _density_subject(subject: re.Pattern, clause: str, measurement: re.Match) -> bool:
    for mention in subject.finditer(clause):
        if mention.start() >= measurement.end():
            if re.fullmatch(r"\s+(?:in|for)\s+(?:the\s+)?", clause[measurement.end():mention.start()], re.I):
                return True
            continue
        prefix = clause[:mention.start()]
        location = DENSITY_LOCATION.search(prefix)
        if location is None or DENSITY_ATTRIBUTE.search(prefix[:location.start()]):
            return True
    return False


def _period(passage: str, measurement: re.Match) -> int | None:
    years = set(PERIOD.findall(passage[:measurement.start()]))
    if row := ROW_YEAR.match(passage):
        years.add(row[1])
    if following := PERIOD.match(passage[measurement.end():].lstrip()):
        years.add(following[1])
    return int(years.pop()) if len(years) == 1 else None


def _display(passage: str, measurement: re.Match) -> tuple[str, str]:
    modifier = MODIFIER.search(passage[:measurement.start()])
    if modifier is None:
        return "", measurement[0]
    return BOUNDS.get(modifier[1].casefold(), ""), passage[modifier.start():measurement.end()]


def _duration(number: Decimal, unit: str) -> str:
    unit = unit.casefold()
    if unit.startswith(("min", "мин")):
        return f"{number:f} minutes"
    if unit.startswith(("hour", "час")):
        return f"{(number * 60).normalize():f} minutes"
    if unit.startswith(("day", "ден", "дня", "дней", "сут")):
        return f"{(number * 1440).normalize():f} minutes"
    if unit.startswith(("week", "недел")):
        return f"{(number * 10080).normalize():f} minutes"
    if unit.startswith(("year", "год", "лет")):
        return f"{(number * 12).normalize():f} months"
    return f"{number:f} months"


def extract_numeric(part: Question, citations: list[Citation]) -> list[Fact]:
    if not part.subject or part.kind not in {"quantity", "retention"}:
        return []

    facts = []
    unit = part.unit
    subject = _subject_pattern(part.subject)
    scope = _subject_pattern(part.scope) if part.scope else None
    measurement_pattern = DENSITY if part.kind == "quantity" else DURATION
    for citation in citations:
        for passage in _passages(citation.quote):
            for clause in _clauses(passage, measurement_pattern):
                if part.kind == "retention" and not (RETENTION.search(clause) or RETENTION.search(citation.title)):
                    continue
                if scope and not scope.search(clause + " " + citation.title):
                    continue
                for measurement in measurement_pattern.finditer(clause):
                    prefix = clause[:measurement.start()]
                    bound, display = _display(clause, measurement)
                    unqualified_prefix = prefix[:measurement.end() - len(display)] if bound else prefix
                    if NEGATION.search(unqualified_prefix) or RANGE_PREFIX.search(prefix):
                        continue
                    if part.kind == "retention" and not _retention_subject(part.subject, prefix):
                        continue
                    if part.kind == "quantity" and not _density_subject(subject, clause, measurement):
                        continue
                    year = _period(clause, measurement)
                    if (part.year and year != part.year) or (part.as_of and year and year > part.as_of.year):
                        continue
                    number = _number(measurement["number"])
                    if part.kind == "quantity":
                        measured_unit = "people/sq mi" if measurement["miles"] else "people/km²"
                        if unit and measured_unit != unit:
                            continue
                        unit = measured_unit
                        value = f"{number:f} {unit}"
                    else:
                        value = _duration(number, measurement["unit"])
                    facts.append(Fact(f"{bound}{value}", clause, citation, period=year, display=display))
    return facts
