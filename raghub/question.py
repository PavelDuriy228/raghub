import re
from dataclasses import dataclass
from datetime import date
from typing import Literal


@dataclass(frozen=True)
class Question:
    text: str
    kind: Literal["event_date", "next_event", "quantity", "retention", "winner", "officeholder", "generic"]
    subject: str | None = None
    year: int | None = None
    after: date | None = None
    as_of: date | None = None
    unit: str | None = None
    season: int | None = None
    metric: str | None = None
    scope: str | None = None


@dataclass(frozen=True)
class QuestionPlan:
    parts: tuple[Question, ...]
    clarification: str | None = None


_CLAUSE_BREAK = re.compile(
    r"[?;]\s*(?=\S)|\s+(?:and|и)\s+(?=(?:when|what|who|how|which|когда|како\w*|сколько|кто)\b)",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\b((?:19|20|21)\d{2})\b")
_RELATIVE_YEAR = re.compile(r"\b(?:this year(?:'s)?|current year|этом году|этого года|текущем году)\b")
_MONTHS = (
    "january february march april may june july august september october november december".split(),
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(),
)
_MONTH_NUMBERS = {month: i for months in _MONTHS for i, month in enumerate(months, 1)}
_MONTH_NUMBERS.update({month[:3]: i for i, month in enumerate(_MONTHS[0], 1)})
_MONTH_NUMBERS["sept"] = 9
_MONTH = "|".join(_MONTH_NUMBERS)
_QUERY_DATE = re.compile(
    rf"\b(?:(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})|"
    rf"(?P<month_first>{_MONTH})\.?\s+(?P<day_second>\d{{1,2}})(?:st|nd|rd|th)?[,]?\s+(?P<year_last>\d{{4}})|"
    rf"(?P<day_first>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<month_second>{_MONTH})\.?[,]?\s+(?P<year_end>\d{{4}}))\b"
)
_REFERENCE_PREFIX = re.compile(r"\b(?:as of|по состоянию на|на дату)\s+")
_DENSITY = re.compile(r"\bpopulation densit(?:y|ies)\b|\bплотност\w* населения\b")
_PER_AREA = r"(?:per|на|/)\s*(?:square (?:mi(?:le)?s?|kilo(?:metres?|meters?))|sq\.?\s*(?:mi(?:les?)?|km)|(?:[кk][мm]|mi)[²2]|кв\.?\s*(?:км|мил\w*)|квадрат\w*\s+(?:мил\w*|километр\w*))"
_RETENTION_ITEMS = (
    ("audit logs", re.compile(r"\baudit logs?\b|\bжурнал\w*\s+аудита\b")),
    ("backup archives", re.compile(r"\bbackups?(?:[ -](?:archives?|copies|data|files?))?\b|\bрезервн\w*\s+(?:копи\w*|архив\w*)\b")),
    ("logs", re.compile(r"\blogs?\b|\bжурнал\w*\b")),
)
_RETENTION_INTENT = re.compile(
    r"\bretention\b|\bсрок\w* хранения\b|"
    r"\b(?:how long|how many (?:days|weeks|months|years)|сколько|на какой срок)\b"
    r".*\b(?:keep\w*|kept|retain\w*|stor(?:e|ed|es|age|ing)|хран\w*)\b"
)
_COMPARISON_BREAK = re.compile(r"\s+(?:versus|vs\.?|with|с)\s+")
_SUBJECT_BREAK = re.compile(r"\s+(?:and|и)\s+")
_NEXT_EVENT = re.compile(
    r"^(?:when|what) (?:is|will be) (?:the )?(?:next|first) "
    r"(?P<subject>.+?)(?:\s+(?P<reference>after|in)\s+|[?!]|$)"
)
_SCOPED_EVENT = re.compile(r"^(?P<scope>(?:[A-Z][\w.'’/-]*\s+)+)(?P<category>[a-z].*)$")
_SEASON = re.compile(r"\bseason\s+(\d+)\b")
_COMPETITION = re.compile(
    r"^who (?:won|(?:is|was) (?:the )?(?:(?:latest|current) )?(?:winner|champion) of)"
    r" (?P<subject>.+?)(?:\s+(?:(?:in |of )?season\s+\d+|in\s+\d{4})\b|[?!]|$)"
)
_OFFICE = re.compile(
    r"^who (?:is|was|currently serves as) (?:the )?(?:current )?"
    r"(?P<role>[\w-]+(?: [\w-]+){0,3}) (?:of|at) (?P<subject>.+?)(?:\s+in\s+\d{4}\b|[?!]|$)"
)


def _date(match: re.Match[str] | None) -> date | None:
    if not match:
        return None
    try:
        if match["iso"]:
            return date.fromisoformat(match["iso"])
        month = match["month_first"] or match["month_second"]
        day = match["day_second"] or match["day_first"]
        year = match["year_last"] or match["year_end"]
        return date(int(year), _MONTH_NUMBERS[month], int(day))
    except ValueError:
        return None


def _reference_date(text: str, as_of: date | None) -> tuple[str, date | None]:
    prefix = _REFERENCE_PREFIX.search(text)
    if not prefix:
        return text, as_of
    match = _QUERY_DATE.match(text, prefix.end())
    if match and (explicit := _date(match)):
        return (text[:prefix.start()] + text[match.end():]).strip(" ,"), explicit
    return text, as_of


def _subject(text: str) -> str:
    value = re.sub(r"^(?:the|в|у)\s+", "", text.strip())
    value = value.strip(" ?!,:'\"«»")
    return value.removesuffix(".")


def _subjects(text: str, *, compare: bool) -> list[str]:
    pieces = _COMPARISON_BREAK.split(text)
    if compare and len(pieces) == 1:
        pieces = _SUBJECT_BREAK.split(text)
    return [subject for piece in pieces if (subject := _subject(piece))]


def _population_subjects(text: str) -> list[str]:
    patterns = (
        r"\bpopulation densit(?:y|ies)\s+(?:of|in|for)\s+(?P<subject>.+)",
        r"^(?:what(?:'s| is)\s+|compare\s+)?(?P<subject>.+?)'s\s+population density\b",
        r"^compare\s+(?P<subject>.+?)\s+(?:by|on)\s+population density\b",
        r"\bpeople\s+(?:live\s+)?(?:in|of)\s+(?P<subject>.+?)\s+" + _PER_AREA,
        r"\b(?:people|persons)\s*" + _PER_AREA + r"\s+(?:live\s+)?(?:in|of)\s+(?P<subject>.+)",
        r"\bплотност\w* населения\s+(?P<subject>.+)",
        r"\b(?:человек|людей)\s+" + _PER_AREA + r"\s+(?:жив[её]т\s+)?(?P<subject>.+)",
    )
    for pattern in patterns:
        if match := re.search(pattern, text):
            subject = re.split(
                rf"\s+(?:measured\s+in\s+|in\s+(?:the\s+year\s+)?\d{{4}}\b|as\s+of\b|(?:в|на)\s+\d{{4}}\b|{_PER_AREA}"
                rf"|{_RELATIVE_YEAR.pattern})|[, ]+(?:in\s+)?(?:people|persons|человек|людей|чел\.?)\s*(?:per\b|на\b|/)",
                match["subject"], maxsplit=1,
            )[0]
            return _subjects(subject, compare=bool(re.search(r"\b(?:compare|сравн\w*)\b", text)))
    return []


def _retention_subjects(text: str) -> list[str]:
    subjects = []
    occupied = []
    for name, pattern in _RETENTION_ITEMS:
        for match in pattern.finditer(text):
            if not any(start <= match.start() < end for start, end in occupied):
                occupied.append(match.span())
                subjects.append((match.start(), name))
    if subjects:
        return list(dict.fromkeys(subject for _, subject in sorted(subjects)))
    if match := re.search(r"\bretention (?:period|policy) for (?P<subject>[\w -]+?)(?: in | at |\?|$)", text):
        return [_subject(match["subject"])]
    if match := re.search(r"\b(?:keep|retain|store) (?P<subject>[\w -]+?)(?: (?:under|in|as of) |[?!.]|$)", text):
        return [_subject(match["subject"])]
    return []


def _retention_scope(text: str) -> str | None:
    patterns = (
        r"\bdoes (?P<scope>[\w-]+) (?:keep|retain|store)\b",
        r"\b(?:the|under) (?P<scope>[\w-]+) (?:retention|policy)\b",
        r"\b(?:in|at|under|в) (?P<scope>[\w-]+)\s*[?!.]*$",
    )
    for pattern in patterns:
        if match := re.search(pattern, text):
            if match["scope"] not in {"data", "document", "system", "the", "days", "weeks", "months", "years"}:
                return match["scope"]
    return None


def _clarify(text: str, *, year: bool) -> str:
    if re.search(r"[а-яё]", text):
        return "Уточните, за какой год нужен ответ." if year else "Уточните дату отсчёта для вопроса."
    return "Which year should the answer be for?" if year else "What date should I use as the reference point?"


def _plan_part(text: str, as_of: date | None) -> QuestionPlan:
    normalized, as_of = _reference_date(text.casefold().replace("’", "'"), as_of)
    year_match = _YEAR.search(normalized)
    year = int(year_match[1]) if year_match else None
    relative_year = bool(_RELATIVE_YEAR.search(normalized))
    if relative_year and year is None and as_of:
        year = as_of.year

    if upcoming := _NEXT_EVENT.search(normalized):
        explicit = _date(_QUERY_DATE.search(normalized))
        after = explicit or as_of
        if not after and year and " first " in normalized:
            after = date(year - 1, 12, 31)
        if not after:
            return QuestionPlan((), _clarify(normalized, year=False))
        subject, scope = upcoming["subject"].strip(), None
        subject_text = text[upcoming.start("subject"):upcoming.end("subject")]
        if scoped := _SCOPED_EVENT.fullmatch(subject_text.strip()):
            subject, scope = scoped["category"].casefold(), scoped["scope"].strip().casefold()
        target_year = year if upcoming["reference"] == "in" else None
        return QuestionPlan((Question(text, "next_event", subject, target_year, after=after,
                                      as_of=as_of, scope=scope),))

    season = _SEASON.search(normalized)
    if (competition := _COMPETITION.search(normalized)) and (season or year or "latest winner" in normalized
                                                             or "current winner" in normalized):
        subject = competition["subject"].strip()
        scope = None
        if edition := re.fullmatch(r"(?:the )?(?P<scope>.+?) edition of (?P<subject>.+)", subject):
            scope, subject = edition["scope"], edition["subject"]
        else:
            subject_text = text[competition.start("subject"):competition.end("subject")]
            if suffix := re.search(r"\s+([A-Z]{2,3}|(?:[A-Z]\.){2,3})$", subject_text):
                scope = suffix[1].casefold()
                subject = subject_text[:suffix.start()].casefold()
        return QuestionPlan((Question(
            text, "winner", subject, year=year, as_of=as_of,
            season=int(season[1]) if season else None, scope=scope,
        ),))

    if office := _OFFICE.search(normalized):
        return QuestionPlan((Question(text, "officeholder", _subject(office["subject"]), year,
                                      as_of=as_of, metric=office["role"]),))

    if _DENSITY.search(normalized) or re.search(r"\b(?:people|persons|человек|людей)\b", normalized) and re.search(_PER_AREA, normalized):
        subjects = _population_subjects(normalized)
        if subjects:
            if relative_year and year is None:
                return QuestionPlan((), _clarify(normalized, year=True))
            area = re.search(_PER_AREA, normalized)
            unit = None
            if area:
                unit = "people/sq mi" if re.search(r"\bmi|мил", area[0]) else "people/km²"
            parts = tuple(
                Question(
                    text if len(subjects) == 1 else f"population density {subject} {unit or ''} {year or ''}".strip(),
                    "quantity", subject, year, as_of=as_of, unit=unit, metric="population_density",
                )
                for subject in subjects
            )
            return QuestionPlan(parts)

    if _RETENTION_INTENT.search(normalized):
        subjects = _retention_subjects(normalized)
        if subjects:
            if relative_year and year is None:
                return QuestionPlan((), _clarify(normalized, year=True))
            scope = _retention_scope(normalized)
            parts = tuple(
                Question(
                    text if len(subjects) == 1 else f"retention period {scope or ''} {subject}".strip(),
                    "retention", subject, year, as_of=as_of, metric="retention", scope=scope,
                )
                for subject in subjects
            )
            return QuestionPlan(parts)

    # Product adjectives such as "top end" are not event predicates.
    opening = re.search(r"^when (?:does|will) (?:booking|reservations?) open\b", normalized)
    if opening:
        return QuestionPlan((Question(text, "event_date", "reservations", year, as_of=as_of, metric="start"),))
    event = re.search(
        r"^when (?:did|does|will) (?P<subject>.+?) (?P<verb>begin|start|end|finish)\b",
        normalized,
    )
    if event:
        if relative_year and year is None:
            return QuestionPlan((), _clarify(normalized, year=True))
        subject = _subject(_YEAR.sub("", _RELATIVE_YEAR.sub("", event["subject"])))
        metric = "end" if event["verb"] in {"end", "finish"} else "start"
        return QuestionPlan((Question(text, "event_date", subject, year, as_of=as_of, metric=metric),))
    return QuestionPlan((Question(text, "generic", as_of=as_of),))


def plan_question(text: str, as_of: date | None = None) -> QuestionPlan:
    parts = []
    clarifications = []
    for clause in _CLAUSE_BREAK.split(text):
        clause = clause.strip(" ,;")
        if not clause:
            continue
        plan = _plan_part(clause, as_of)
        parts.extend(plan.parts)
        if plan.clarification and plan.clarification not in clarifications:
            clarifications.append(plan.clarification)
    return QuestionPlan(tuple(parts), " ".join(clarifications) or None)
