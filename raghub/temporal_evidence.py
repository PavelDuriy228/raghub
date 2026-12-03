import re
from dataclasses import dataclass
from datetime import date

from .evidence import Fact
from .models import Citation
from .question import Question


YEAR = r"(?:19|20|21)\d{2}"
YEAR_RE = re.compile(rf"\b{YEAR}\b")
MONTH_NAMES = (
    "january jan января", "february feb февраля", "march mar марта",
    "april apr апреля", "may мая", "june jun июня", "july jul июля",
    "august aug августа", "september sep sept сентября", "october oct октября",
    "november nov ноября", "december dec декабря",
)
MONTHS = {
    name: number for number, names in enumerate(MONTH_NAMES, 1) for name in names.split()
}
MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
DAY = r"(?P<day>[0-3]?\d)(?:st|nd|rd|th)?"
DATE_YEAR = rf"(?:(?:[ \t]*,[ \t]*|[ \t]+)(?P<year>{YEAR}))?"
DATE_PATTERNS = (
    re.compile(rf"(?<!\d)(?P<year>{YEAR})-(?P<month>\d{{2}})-(?P<day>\d{{2}})(?!\d)"),
    re.compile(rf"\b(?P<month>{MONTH})\.?[ \t]+{DAY}\b{DATE_YEAR}", re.I),
    re.compile(rf"\b{DAY}[ \t]+(?P<month>{MONTH})\b\.?{DATE_YEAR}", re.I),
)
LINE_RE = re.compile(r"(?m)^[ \t]*(\S[^\n]*?)\s*$")
SENTENCES = re.compile(r"(?<=[!?])\s+|(?<=[.!?])\s+(?=[A-ZА-ЯЁ])")
START = re.compile(r"\b(?:start\w*|begin\w*|began|commenc\w*|open\w*|нач\w*|старту\w*|открыва\w*)\b", re.I)
END = re.compile(r"\b(?:end\w*|through|until|conclud\w*|заканчива\w*|оконч\w*|заверша\w*)\b", re.I)
OBSERVED_FROM = re.compile(r"\b(?:observed|celebrated|held|takes place|runs)\s+from\b", re.I)
TIME_OF_DAY = re.compile(
    r"\b(?:(at|before|after) (sundown|sunset|nightfall)|"
    r"(с заходом солнца|до заката|на закате|после захода солнца|с наступлением темноты))\b", re.I,
)
NAME_WORD = r"[A-ZА-ЯЁÀ-ÖØ-Þ][^\W\d_]*(?:[-’'][^\W\d_]+)*"
NAME = rf"(?P<name>{NAME_WORD}(?:[ \t]+{NAME_WORD}){{1,3}})"
WINNER_PATTERNS = (
    re.compile(rf"{NAME}\s+(?i:(?:was|is|became) (?:the )?(?:winner|champion) of (?:the )?season)\s+(?P<season>\d{{1,3}})"),
    re.compile(rf"{NAME}\s+(?i:(?:won|wins)(?: (?P<competition>[^.!?\n]{{1,80}}?))? season)\s+(?P<season>\d{{1,3}})"),
    re.compile(rf"(?i:season)\s+(?P<season>\d{{1,3}})\s+(?i:(?:winner|champion)\s+(?:is|was))[\s:.…]+{NAME}"),
    re.compile(rf"(?i:(?:winner|champion) of (?:the )?season)\s+(?P<season>\d{{1,3}})\s+(?i:(?:is|was))\s+{NAME}"),
)
CALENDAR_ROW = re.compile(r"^\s*[|*·-]?\s*(?P<label>[^:|\n]{2,100}?)\s*(?:[:|–—]|\s-\s)")
SCHEDULED = re.compile(
    rf"^(?P<label>{NAME_WORD}(?:\s+{NAME_WORD}){{0,7}})\s+"
    r"(?i:(?:is\s+\d+\s+days? away and\s+)?(?:will be (?:observed|held)|is (?:observed|scheduled)|"
    r"falls|occurs|takes place|starts|begins)\s+(?:on\s+|for\s+)?)"
)
DATE_PREFIX = re.compile(r"^\s*(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*[,.]?\s+)?$", re.I)
PUBLICATION_DATE = re.compile(r"(?im)^[ \t]*(?:published(?: on| at)?|publication date|source date)\s*:\s*([^\n]+)")
APPOINTMENT = re.compile(
    rf"{NAME}\s+(?i:(?:became|was sworn in as|took office as|began serving as)\s+(?:the\s+)?"
    r"(?:(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|\d+(?:st|nd|rd|th))\s+)?)"
)
HYPOTHETICAL = re.compile(r"\b(?:what if|might|could|would|rumou?r\w*|unconfirmed)\b", re.I)
NEGATED_EVENT = re.compile(
    r"\b(?:not|never|doesn[’']t|didn[’']t|won[’']t|не)\s+"
    r"(?:\w+\s+){0,2}(?:start\w*|begin\w*|end\w*|нач\w*|заканчива\w*)\b", re.I,
)


@dataclass(frozen=True)
class DateMatch:
    value: date
    start: int
    end: int
    has_year: bool


def _one_year(text: str) -> int | None:
    years = set(YEAR_RE.findall(text))
    return int(years.pop()) if len(years) == 1 else None


def _dates(text: str, year: int | None = None) -> list[DateMatch]:
    matches = []
    for pattern in DATE_PATTERNS:
        for match in pattern.finditer(text):
            explicit_year = match["year"]
            if explicit_year is None and year is None:
                continue
            month = match["month"].lower()
            month_number = int(month) if month.isdigit() else MONTHS[month]
            try:
                value = date(int(explicit_year or year), month_number, int(match["day"]))
            except ValueError:
                continue
            matches.append(DateMatch(value, match.start(), match.end(), explicit_year is not None))
    return sorted(matches, key=lambda match: match.start)


def _lines(text: str) -> list[re.Match]:
    return [
        match for match in LINE_RE.finditer(text)
        if not match[1].casefold().startswith(("source date:", "source url:", "http://", "https://"))
    ]


def _sentences(text: str):
    start = 0
    for separator in SENTENCES.finditer(text):
        yield start, text[start:separator.start()]
        start = separator.end()
    yield start, text[start:]


def _literal(value: str) -> str:
    return r"\s+".join(map(re.escape, value.split()))


def _subject(value: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){_literal(value)}(?!\w)", re.I)


def _scope(value: str) -> re.Pattern:
    initials = value.replace(".", "")
    if not initials.isalpha() or not 2 <= len(initials) <= 3:
        return _subject(value)
    capitals = r"\.?".join(initials.upper())
    expanded = r"\s+".join(rf"{letter}[^\W\d_]+" for letter in initials.upper())
    return re.compile(rf"(?<!\w)(?:{capitals}\.?|{expanded})(?!\w)")


def _format_date(part: Question, value: date) -> str:
    month_names = MONTH_NAMES[value.month - 1].split()
    if re.search(r"[а-яё]", part.text, re.I):
        return f"{value.day} {month_names[-1]} {value.year} года"
    return f"{month_names[0].capitalize()} {value.day}, {value.year}"


def _date_fact(part: Question, citation: Citation, found: DateMatch, excerpt: str, qualifier: str | None = None):
    if part.year is not None and found.value.year != part.year:
        return None
    display = _format_date(part, found.value)
    clock = re.search(r"\b\d{2}:\d{2}\s*(?:UTC|GMT|[A-Z]{2,4})\b", excerpt)
    if clock:
        display += f", {clock[0]}"
    if part.subject == "reservations":
        # Keep the capacity/region scope from the same chat paragraph as the
        # opening time, rather than returning an unqualified calendar date.
        offset = citation.quote.find(excerpt.strip())
        if offset >= 0:
            start = citation.quote.rfind("\n", 0, offset) + 1
            end = citation.quote.find("\n", offset + len(excerpt.strip()))
            excerpt = citation.quote[start:end if end >= 0 else len(citation.quote)].strip()
            display += f" — {excerpt}"
    if qualifier:
        display += f" ({qualifier.casefold()})"
    return Fact(found.value.isoformat(), excerpt.strip(), citation, period=found.value.year, display=display)


def _event_dates(part: Question, citation: Citation) -> list[Fact]:
    if not part.subject:
        return []
    subject = (re.compile(r"\b(?:booking|reservations?)\b", re.I)
               if part.subject == "reservations" else _subject(part.subject))
    text = citation.quote
    lines = _lines(text)
    facts = []
    heading_year = None
    heading_start = 0
    for index, row in enumerate(lines):
        line = row[1]
        # A year followed by date-only rows under named columns forms a flattened table.
        if YEAR_RE.fullmatch(line) and index + 2 < len(lines):
            columns = lines[max(0, index - 9):index]
            marker = END if part.metric == "end" else START
            heading = next((col for col in reversed(columns) if subject.search(col[1]) and marker.search(col[1])), None)
            if heading:
                date_row = lines[index + (2 if part.metric == "end" else 1)]
                dates = _dates(date_row[1], int(line))
                if dates:
                    qualifier = TIME_OF_DAY.search(heading[1])
                    fact = _date_fact(
                        part, citation, dates[0], text[heading.start(1):date_row.end(1)],
                        qualifier[0] if qualifier else None,
                    )
                    if fact:
                        facts.append(fact)

        for offset, sentence in _sentences(line):
            if not subject.search(sentence):
                continue
            if HYPOTHETICAL.search(sentence) or NEGATED_EVENT.search(sentence):
                continue
            year_here = _one_year(sentence)
            start = row.start(1) + offset
            end = start + len(sentence)
            dates = _dates(sentence, year_here or heading_year)
            # A title or a short dated heading can scope the next prose line.
            if year_here and not dates and len(sentence) < 150:
                heading_year, heading_start = year_here, start
                continue
            if not dates or sentence.casefold().startswith("title:"):
                continue
            used_markers = set()
            for date_index, found in enumerate(dates):
                before = sentence[:found.start]
                markers = [(match.start(), name) for name, pattern in (
                    ("start", START), ("start", OBSERVED_FROM), ("end", END),
                ) for match in pattern.finditer(before)]
                role = max(markers)[1] if markers else None
                if role is None and date_index == 0 and re.fullmatch(r"\s*(?:on\s+)?", before, re.I):
                    suffix = sentence[found.end:]
                    if re.match(r"[ ,:]+", suffix) and START.search(suffix) and not END.search(suffix):
                        role = "start"
                table_row = bool(re.search(rf"\b{YEAR}\s*[:|]\s*$", before))
                if role != (part.metric or "start") and not (table_row and part.metric != "end"):
                    continue
                marker_index = max(markers)[0] if markers else 0
                if marker_index in used_markers:
                    continue
                excerpt_start = start if found.has_year or year_here else heading_start
                if end - excerpt_start > 600:
                    continue
                clause_start = marker_index if markers else max(0, found.start - 45)
                clause_end = dates[date_index + 1].start if date_index + 1 < len(dates) else len(sentence)
                later_marker = END.search(sentence, found.end, clause_end) if role == "start" else None
                if later_marker:
                    clause_end = later_marker.start()
                qualifier = TIME_OF_DAY.search(sentence, clause_start, clause_end)
                if fact := _date_fact(
                    part, citation, found, text[excerpt_start:end], qualifier[0] if qualifier else None,
                ):
                    facts.append(fact)
                used_markers.add(marker_index)
    return facts


def _next_events(part: Question, citation: Citation) -> list[Fact]:
    text = citation.quote
    if not part.subject or part.after is None:
        return []
    category = _subject(part.subject.rstrip("s"))
    context = citation.title + "\n" + text
    category_plural = _subject(part.subject.rstrip("s") + "s")
    if not (category.search(context) or category_plural.search(context)):
        return []
    if part.scope and not _scope(part.scope).search(context):
        return []
    facts = []
    heading_year = None
    heading_start = 0
    for row in _lines(text):
        line = row[1]
        year_here = _one_year(line)
        if year_here and not _dates(line) and (
            YEAR_RE.fullmatch(line) or category.search(line) or category_plural.search(line)
        ):
            heading_year, heading_start = year_here, row.start(1)
        for offset, sentence in _sentences(line):
            if HYPOTHETICAL.search(sentence) or sentence.casefold().startswith("title:"):
                continue
            label = CALENDAR_ROW.match(sentence) or SCHEDULED.match(sentence)
            dates = _dates(sentence, year_here or heading_year)
            if label is None or len(dates) != 1:
                continue
            found = dates[0]
            if found.start < label.end() or not DATE_PREFIX.fullmatch(sentence[label.end():found.start]):
                continue
            if found.value <= part.after or (part.year is not None and found.value.year != part.year):
                continue
            start = row.start(1) + offset
            end = start + len(sentence)
            if not found.has_year and year_here is None:
                start = heading_start
                if end - start > 650:
                    continue
            name = label["label"].strip()
            facts.append(Fact(
                f"{found.value.isoformat()}:{name.casefold()}", text[start:end].strip(), citation,
                period=found.value.year, display=f"{name}, {_format_date(part, found.value)}",
            ))
    return facts


def _winners(part: Question, citation: Citation, scope_evidence: Citation | None) -> list[Fact]:
    if not part.subject:
        return []
    subject = _subject(part.subject)
    scope = _scope(part.scope) if part.scope else None
    text = citation.quote
    edition = re.compile(rf"{subject.pattern}\s+([A-Z]{{2,3}}|(?:[A-Z]\.){{2,3}})(?!\w)")
    published = PUBLICATION_DATE.search(text)
    publication = _dates(published[1]) if published else []
    facts = []
    for pattern in WINNER_PATTERNS:
        for match in pattern.finditer(text):
            season = int(match["season"])
            if part.season is not None and season != part.season:
                continue
            competition = match.groupdict().get("competition")
            if competition and not subject.search(competition):
                continue
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            line_end = len(text) if line_end < 0 else line_end
            boundaries = list(SENTENCES.finditer(text, line_start, line_end))
            start = max((boundary.end() for boundary in boundaries if boundary.end() <= match.start()),
                        default=line_start)
            end = min((boundary.start() for boundary in boundaries if boundary.start() >= match.end()),
                      default=line_end)
            excerpt = text[start:end].strip()
            context = citation.title + "\n" + excerpt
            if not subject.search(context) or HYPOTHETICAL.search(excerpt):
                continue
            if part.year is not None and _one_year(excerpt) != part.year:
                continue
            if part.as_of is not None:
                result_dates = _dates(excerpt) or publication
                if result_dates:
                    if any(item.value > part.as_of for item in result_dates):
                        continue
                elif not (part.year and part.year < part.as_of.year):
                    continue
            supporting = None
            if scope is not None and not scope.search(context):
                if edition.search(context) or scope_evidence is None:
                    continue
                supporting = scope_evidence
            name = match["name"].strip()
            display = f"{name} (season {season})"
            if re.search(r"[а-яё]", part.text, re.I):
                display = f"{name} ({season}-й сезон)"
            facts.append(Fact(f"{season}:{name.casefold()}", excerpt, citation, period=season, display=display,
                              supporting=supporting))
    return facts


def _officeholders(part: Question, citation: Citation) -> list[Fact]:
    if not part.subject or not part.metric:
        return []
    organization = _literal(part.subject)
    role = _literal(part.metric)
    position = re.compile(
        rf"(?:{role} (?:of|at) (?:the )?{organization}|{organization}(?:'s)? {role})(?!\w)", re.I,
    )
    facts = []
    for row in _lines(citation.quote):
        for _, sentence in _sentences(row[1]):
            appointment = APPOINTMENT.search(sentence)
            if appointment is None or HYPOTHETICAL.search(sentence) or not position.match(sentence, appointment.end()):
                continue
            dates = _dates(sentence)
            if len(dates) != 1 or (part.as_of is not None and dates[0].value > part.as_of):
                continue
            appointed = dates[0].value
            if part.year is not None and appointed.year > part.year:
                continue
            name = appointment["name"]
            facts.append(Fact(
                f"{appointed.isoformat()}:{name.casefold()}", sentence.strip(), citation,
                period=appointed.year, display=name,
            ))
    return facts


def _facts_from_period(facts: list[Fact], *, latest: bool) -> list[Fact]:
    if not facts:
        return []
    select = max if latest else min
    chosen = select(fact.value.partition(":")[0] for fact in facts)
    return [fact for fact in facts if fact.value.partition(":")[0] == chosen]


def winner_scope_evidence(part: Question, citations: list[Citation]) -> Citation | None:
    if not part.subject or not part.scope:
        return None
    subject, scope = _subject(part.subject), _scope(part.scope)
    for citation in citations:
        for row in _lines(citation.quote):
            for _, sentence in _sentences(row[1]):
                if (subject.search(sentence) and scope.search(sentence)
                        and re.search(r"\b(?:broadcast|airs?|shown|edition)\b", sentence, re.I)):
                    return citation.model_copy(update={"quote": sentence.strip()})
    return None


def extract_temporal(part: Question, citations: list[Citation], *, winner_scope: Citation | None = None) -> list[Fact]:
    if part.kind == "event_date":
        return [fact for citation in citations for fact in _event_dates(part, citation)]
    if part.kind == "next_event":
        events = [fact for citation in citations for fact in _next_events(part, citation)]
        return _facts_from_period(events, latest=False)
    if part.kind == "officeholder":
        officeholders = [fact for citation in citations for fact in _officeholders(part, citation)]
        return _facts_from_period(officeholders, latest=True)
    if part.kind == "winner":
        winners = [fact for citation in citations for fact in _winners(part, citation, winner_scope)]
        if not winners or part.season is not None:
            return winners
        latest = max(int(fact.value.partition(":")[0]) for fact in winners)
        return [fact for fact in winners if fact.value.partition(":")[0] == str(latest)]
    return []
