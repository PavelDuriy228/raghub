import re
from dataclasses import dataclass, replace
from datetime import date

from .models import Citation


@dataclass(frozen=True)
class Fact:
    value: str
    excerpt: str
    citation: Citation
    period: int | None = None
    display: str | None = None
    supporting: Citation | None = None


@dataclass(frozen=True)
class PolicyDates:
    approved: bool | None
    effective_from: date | None
    effective_until: date | None


def policy_dates(text: str) -> PolicyDates | None:
    header = text.split("\n\n", 1)[0][:650]
    status = re.search(r"(?im)^(?:status|статус):[ \t]*([^\n]+)", header)
    approved = None
    if status:
        value = status[1].strip().casefold()
        if re.fullmatch(r"approved|утвержд[её]н[ао]?", value):
            approved = True
        elif re.fullmatch(r"draft|unapproved|rejected|черновик|отклон[её]н[ао]?", value):
            approved = False
    start = re.search(r"(?im)^(?:effective from|действует с):[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*$", header)
    end = re.search(r"(?im)^(?:effective until|действует до):[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*$", header)
    if start is None and end is None and approved is None:
        return None
    try:
        first = date.fromisoformat(start[1]) if start else None
        last = date.fromisoformat(end[1]) if end else None
    except ValueError:
        return PolicyDates(False, None, None) if approved is False else None
    if first is not None and last is not None and last <= first:
        return PolicyDates(False, None, None) if approved is False else None
    return PolicyDates(approved, first, last)


def resolve_facts(facts: list[Fact], *, as_of: date | None = None,
                  policies: dict[str, PolicyDates] | None = None) -> tuple[list[Fact], bool]:
    policies = policies or {}
    verified = [fact for fact in facts if fact.value and fact.excerpt.strip() and fact.excerpt in fact.citation.quote
                and ((policy := policies.get(fact.citation.document_id)) is None or policy.approved is not False)]
    if as_of is not None:
        candidates = []
        for fact in verified:
            policy = policies.get(fact.citation.document_id)
            if policy is None or ((policy.effective_from is None or policy.effective_from <= as_of)
                                  and (policy.effective_until is None or as_of < policy.effective_until)):
                candidates.append(fact)
        approved = [fact for fact in candidates if (policy := policies.get(fact.citation.document_id)) and policy.approved]
        if approved:
            newest = max(policies[fact.citation.document_id].effective_from or date.min for fact in approved)
            candidates = [fact for fact in approved
                          if (policies[fact.citation.document_id].effective_from or date.min) == newest]
        verified = candidates

    unique = {}
    by_period = {}
    for fact in verified:
        period = fact.period
        if (as_of is None and (policy := policies.get(fact.citation.document_id)) is not None
                and policy.effective_from is not None):
            period = (policy.effective_from, policy.effective_until)
            start = fact.citation.quote.find(policy.effective_from.isoformat())
            end = fact.citation.quote.find(fact.excerpt)
            if 0 <= start < end and end - start <= 400:
                # Include the validity label as part of the verbatim citation.
                line_start = fact.citation.quote.rfind("\n", 0, start) + 1
                excerpt = fact.citation.quote[line_start:end + len(fact.excerpt)]
                display = f"{fact.display or fact.excerpt} ({policy.effective_from.isoformat()})"
                fact = replace(fact, excerpt=excerpt, display=display)
        unique.setdefault((period, fact.value), fact)
        by_period.setdefault(period, set()).add(fact.value)
    return list(unique.values()), any(len(values) > 1 for values in by_period.values())
