"""The days on which a join without a stated start applies.

A transformation joins rules of the corpus. When its spec states no
``effective_from``, the join applies on the days on which every rule and
parameter that its formula names has a version. A later start would lose days
for which all inputs answer. An earlier one would let the join answer from some
of its inputs while another has no rule yet: ``old_route or new_route`` would
hold because of the old route alone.

Facts that the caller supplies and data relations have no versions, so they set
no limit. A join that names only such facts renames or combines what the caller
gives, so it applies on every day (``0001-01-01``, as the corpus writes a rule
without a start). A join of joins takes the days of the joins that it reads.
Every other date is one that a corpus rule or the spec states.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from .coverage import FORMULA_KEYWORDS

_IDENTIFIER_RE = re.compile(r"\b([a-z][a-z0-9_]*)\b")
# Text values and comments can hold a rule's name without reading the rule. A
# comment follows whitespace; the "#" of a qualified reference does not.
_NOT_READ_RE = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'|(?:^|(?<=\s))#[^\n]*", re.MULTILINE)

#: First and last day, both included. ``None`` is a version without an end.
Days = tuple[date, date | None]
#: The corpus writes "no start" as 0001-01-01.
ALWAYS: list[Days] = [(date.min, None)]


class JoinDateError(ValueError):
    """The days of a join cannot be found from its inputs."""


def date_undated_joins(
    rules: Sequence[Mapping[str, Any]], rules_by_name: Mapping[str, Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Date each version in ``rules`` that states no start.

    ``rules_by_name`` holds every rule in the program's scope, ``rules``
    included. Rules whose versions all state a start are returned unchanged.
    """
    undated = {
        rule["name"]: rule
        for rule in rules
        if any("effective_from" not in version for version in rule.get("versions", ()))
    }
    if not undated:
        return list(rules)

    found: dict[str, list[Days]] = {}
    open_joins: list[str] = []

    def days_of(name: str) -> list[Days] | None:
        """The days of one named rule; ``None`` when it sets no limit."""
        if name in undated:
            return join_days(name)
        rule = rules_by_name.get(name)
        return None if rule is None else _stated_days(name, rule)

    def join_days(name: str) -> list[Days]:
        if name in found:
            return found[name]
        if name in open_joins:
            cycle = ", ".join(open_joins[open_joins.index(name) :])
            raise JoinDateError(
                f"joins without effective_from read each other: {cycle}"
            )
        open_joins.append(name)
        limits = {
            item: days
            for item in _names_read(undated[name])
            if (days := days_of(item)) is not None
        }
        open_joins.pop()
        common = _common_days([ALWAYS, *limits.values()])
        if not common:
            stated = "; ".join(f"{item} ({_text(d)})" for item, d in limits.items())
            raise JoinDateError(
                f"join {name!r} has no day on which every rule that it names "
                f"has a version: {stated}"
            )
        found[name] = common
        return common

    return [
        {**rule, "versions": _dated(rule["versions"][0], join_days(rule["name"]))}
        if rule["name"] in undated
        else rule
        for rule in rules
    ]


def _dated(version: Mapping[str, Any], days: list[Days]) -> list[dict[str, Any]]:
    return [
        {
            "effective_from": start.isoformat(),
            **({} if end is None else {"effective_to": end.isoformat()}),
            **version,
        }
        for start, end in days
    ]


def _names_read(rule: Mapping[str, Any]) -> list[str]:
    """The names in a join's formula, and the relation that it filters."""
    texts = [str(version.get("formula", "")) for version in rule["versions"]]
    names = [
        name
        for text in texts
        for name in _IDENTIFIER_RE.findall(_NOT_READ_RE.sub(" ", text))
        if name not in FORMULA_KEYWORDS
    ]
    source = (rule.get("derived_relation") or {}).get("source_relation")
    if source is not None:
        # "member_of_household" or "us:statutes/…#relation.member_of_household".
        names.append(re.split(r"[#.]", source)[-1])
    return list(dict.fromkeys(names))


def _stated_days(name: str, rule: Mapping[str, Any]) -> list[Days] | None:
    if rule.get("kind") == "data_relation":
        return None
    versions = rule.get("versions")
    if not isinstance(versions, list) or not versions:
        # The engine also reads one version from the rule itself.
        if rule.get("effective_from") is None and rule.get("from") is None:
            return None
        versions = [rule]
    days: list[Days] = []
    for version in versions:
        start = _day(name, version, "effective_from", "from")
        if start is None:
            raise JoinDateError(f"rule {name!r} has a version without effective_from")
        days.append((start, _day(name, version, "effective_to", "to")))
    return _merged(days)


def _day(name: str, version: Mapping[str, Any], *keys: str) -> date | None:
    value = next((version[key] for key in keys if version.get(key) is not None), None)
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise JoinDateError(
            f"rule {name!r} has an unreadable {keys[0]}: {value!r}"
        ) from exc


def _merged(days: list[Days]) -> list[Days]:
    """The same days without overlaps and without borders between neighbours."""
    merged: list[Days] = []
    for start, end in sorted(days, key=lambda item: item[0]):
        if merged:
            first, last = merged[-1]
            if last is None:
                break
            if start - last <= timedelta(days=1):
                merged[-1] = (first, None if end is None else max(last, end))
                continue
        merged.append((start, end))
    return merged


def _common_days(limits: list[list[Days]]) -> list[Days]:
    common = limits[0]
    for days in limits[1:]:
        common = [
            (start, end)
            for first in common
            for second in days
            for start, end in [
                (max(first[0], second[0]), _earlier_end(first[1], second[1]))
            ]
            if end is None or start <= end
        ]
    return common


def _earlier_end(first: date | None, second: date | None) -> date | None:
    ends = [end for end in (first, second) if end is not None]
    return min(ends) if ends else None


def _text(days: list[Days]) -> str:
    return ", ".join(
        f"from {start}" if end is None else f"{start} to {end}" for start, end in days
    )
