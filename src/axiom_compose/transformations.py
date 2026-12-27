"""Generic RuleSpec transformation patterns.

Patterns in this module must be program-agnostic. They may accept declarative
parameters, but they must not name or branch on a benefit, tax, jurisdiction,
or program family.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any


class TransformationError(ValueError):
    """Raised when a transformation invocation is invalid."""


Rule = dict[str, Any]
Builder = Callable[[Mapping[str, Any]], Rule]


def build_transformation(pattern: str, parameters: Mapping[str, Any]) -> Rule:
    """Build one RuleSpec rule from a named generic pattern."""

    try:
        builder = PATTERNS[pattern]
    except KeyError as exc:
        available = ", ".join(sorted(PATTERNS))
        raise TransformationError(
            f"unknown transformation pattern {pattern!r}; available: {available}"
        ) from exc
    unknown = sorted(
        str(key) for key in parameters if key not in PATTERN_FIELDS[pattern]
    )
    if unknown:
        raise TransformationError(f"{pattern} has unknown fields: {', '.join(unknown)}")
    return builder(parameters)


def sum_terms(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived rule that sums declaratively listed terms.

    This is a generic aggregation pattern: taxes, transfers, health programs,
    and eligibility systems all need law-encoded subtotal concepts assembled
    from law-encoded components.
    """

    name = _identifier(parameters, "name")
    terms = _identifiers(parameters, "terms")
    formula = " + ".join(terms) if terms else "0"
    return _base_rule(parameters, name=name, formula=formula)


def all_of(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived judgment requiring every listed condition."""

    name = _identifier(parameters, "name")
    conditions = _identifiers(parameters, "conditions")
    if not conditions:
        # An empty conjunction would compose a vacuously-always-true
        # eligibility output without complaint (#26).
        raise TransformationError("all_of requires at least one condition")
    return _base_rule(
        parameters, name=name, dtype="Judgment", formula=" and ".join(conditions)
    )


def any_of(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived judgment satisfied by any listed condition."""

    name = _identifier(parameters, "name")
    conditions = _identifiers(parameters, "conditions")
    if not conditions:
        raise TransformationError("any_of requires at least one condition")
    return _base_rule(
        parameters, name=name, dtype="Judgment", formula=" or ".join(conditions)
    )


def any_related(parameters: Mapping[str, Any]) -> Rule:
    """Create a judgment that any related entity satisfies a condition."""

    name = _identifier(parameters, "name")
    relation = _identifier(parameters, "relation")
    condition = _identifier(parameters, "condition")
    formula = f"count_where({relation}, {condition}) > 0"
    return _base_rule(parameters, name=name, dtype="Judgment", formula=formula)


def conditional_value(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived value selected by a judgment condition."""

    name = _identifier(parameters, "name")
    condition = _identifier(parameters, "condition")
    when_true = _identifier(parameters, "when_true")
    when_false = parameters.get("when_false", 0)
    if isinstance(when_false, str):
        else_formula = _identifier({"when_false": when_false}, "when_false")
    elif isinstance(when_false, bool):
        # bool is a subclass of int: YAML `when_false: true` would
        # otherwise emit Python's `True`, which is not a RuleSpec
        # literal (#26).
        raise TransformationError("when_false must be an identifier or number")
    elif isinstance(when_false, int | float):
        else_formula = str(when_false)
    else:
        raise TransformationError("when_false must be an identifier or number")
    formula = f"if {condition}:\n    {when_true}\nelse:\n    {else_formula}"
    return _base_rule(parameters, name=name, formula=formula)


def derived_relation(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived_relation rule (filtered membership over a source relation).

    `current_slot` locates the entity whose members are filtered and
    `related_slot` locates each member in the source tuple.
    When neither is supplied the engine uses 1 and 0 respectively.

    The runtime semantics live in axiom-rules-engine: given a source relation
    (e.g. member_of_household) and a per-member judgment, build a filtered
    relation that downstream rules can scope to via `entity:`. The aggregations
    `len`, `sum`, `count_where`, `sum_where` operate over filtered membership.

    This pattern is program-agnostic: it accepts the source relation, the
    filtered entity name, and the membership predicate as declarative
    parameters. Use cases: SnapUnit filtered from member_of_household by a
    SNAP eligibility predicate; qualifying-child set filtered from
    dependents by a CTC predicate; MAGI household; etc.
    """

    name = _identifier(parameters, "name")
    arity = _positive_int(parameters, "arity")
    # source_relation may be a bare identifier (e.g. `member_of_household`) or
    # a fully-qualified target (e.g. `us:statutes/7/2012/j#relation.member_of_household`);
    # axiom-rules-engine resolves both forms — we accept either here.
    source_relation = _string(parameters, "source_relation")
    entity = _string(parameters, "entity")
    member_relation = _identifier(parameters, "member_relation")
    predicate = _identifier(parameters, "predicate")
    slot_entities = _strings(parameters, "slot_entities")

    effective_from = _string(parameters, "effective_from")
    source = _string(
        parameters,
        "source",
        default=f"axiom-compose:{parameters.get('pattern', 'derived_relation')}",
    )

    rule: Rule = {
        "name": name,
        "kind": "derived_relation",
        "derived_relation": {
            "arity": arity,
            "source_relation": source_relation,
            "entity": entity,
            "member_relation": member_relation,
            "slot_entities": list(slot_entities),
            **_slots(parameters, arity, entity, slot_entities),
        },
        "source": source,
        "versions": [
            {
                "effective_from": effective_from,
                "formula": predicate,
            }
        ],
    }
    return rule


def table_lookup_with_extension(parameters: Mapping[str, Any]) -> Rule:
    """Create a table lookup with a repeated additional-member extension."""

    name = _identifier(parameters, "name")
    index = _identifier(parameters, "index")
    table = _identifier(parameters, "table")
    extension = _identifier(parameters, "extension")
    minimum_index = _positive_int(parameters, "minimum_index")
    maximum_index = _positive_int(parameters, "maximum_index")
    if maximum_index < minimum_index:
        raise TransformationError("maximum_index must be >= minimum_index")
    formula = (
        f"if {index} <= 0:\n"
        "    0\n"
        "else:\n"
        f"    {table}[max(min({index}, {maximum_index}), {minimum_index})]\n"
        f"    + (max({index} - {maximum_index}, 0) * {extension})"
    )
    return _base_rule(parameters, name=name, formula=formula)


def derived_formula(parameters: Mapping[str, Any]) -> Rule:
    """Create a derived rule from an explicit formula.

    Use this when a program assembly needs a law-to-law bridge that is too
    specific for the smaller canned arithmetic patterns but is still a plain
    RuleSpec derived output. The pattern is generic: callers provide the source,
    entity, dtype, period, unit, and formula declaratively.
    """

    name = _identifier(parameters, "name")
    formula = _string(parameters, "formula")
    dtype = _string(parameters, "dtype", default="Money")
    return _base_rule(parameters, name=name, dtype=dtype, formula=formula)


def data_relation(parameters: Mapping[str, Any]) -> Rule:
    """Create a data_relation rule for entity membership supplied at runtime.

    ``arguments`` lists the entity kind of each tuple slot, in tuple order
    (e.g. ``[Person, Household]``). axiom-rules-engine refuses to execute an
    aggregation over a relation without slot kinds (``untyped_relation``),
    because a tuple stored in the other orientation would aggregate nothing.
    The pattern alone cannot see whether the relation is aggregated, so
    ``arguments`` is optional here and ``compose`` requires it when a rule in
    the composition aggregates the relation.
    """

    name = _identifier(parameters, "name")
    arity = _positive_int(parameters, "arity")
    source = _string(
        parameters,
        "source",
        default=f"axiom-compose:{parameters.get('pattern', 'data_relation')}",
    )
    relation: dict[str, Any] = {"arity": arity}
    if "arguments" in parameters:
        arguments = _entity_kinds(parameters, "arguments")
        if len(arguments) != arity:
            raise TransformationError(
                f"data_relation {name!r} declares arity {arity} but "
                f"{len(arguments)} arguments; give one entity kind per "
                "tuple slot"
            )
        relation["arguments"] = list(arguments)
    return {
        "name": name,
        "kind": "data_relation",
        "data_relation": relation,
        "source": source,
    }


PATTERNS: dict[str, Builder] = {
    "all_of": all_of,
    "any_of": any_of,
    "any_related": any_related,
    "conditional_value": conditional_value,
    "data_relation": data_relation,
    "derived_formula": derived_formula,
    "derived_relation": derived_relation,
    "sum_terms": sum_terms,
    "table_lookup_with_extension": table_lookup_with_extension,
}


_COMMON = {"pattern", "name", "source"}
# Judgment patterns accept dtype for compatibility but always emit Judgment.
_DATED = _COMMON | {
    "effective_from",
    "effective_to",
    "entity",
    "dtype",
    "period",
    "unit",
}
PATTERN_FIELDS = {
    "all_of": _DATED | {"conditions"},
    "any_of": _DATED | {"conditions"},
    "any_related": _DATED | {"relation", "condition"},
    "conditional_value": _DATED | {"condition", "when_true", "when_false"},
    "derived_formula": _DATED | {"formula"},
    "sum_terms": _DATED | {"terms"},
    "table_lookup_with_extension": _DATED
    | {"index", "table", "extension", "minimum_index", "maximum_index"},
    # The engine does not enforce the end date of a relation filter.
    "derived_relation": _COMMON
    | {
        "effective_from",
        "arity",
        "source_relation",
        "entity",
        "member_relation",
        "predicate",
        "slot_entities",
        "current_slot",
        "related_slot",
    },
    "data_relation": _COMMON | {"arity", "arguments"},
}


def _base_rule(
    parameters: Mapping[str, Any],
    *,
    name: str,
    formula: str,
    dtype: str | None = None,
) -> Rule:
    if "effective_to" in parameters:
        first = _day(parameters, "effective_from")
        last = _day(parameters, "effective_to")
        if last < first:
            raise TransformationError("effective_to must not precede effective_from")
        version = {
            "effective_from": first.isoformat(),
            "effective_to": last.isoformat(),
        }
    else:
        version = {"effective_from": _string(parameters, "effective_from")}
    version["formula"] = formula
    source = _string(
        parameters,
        "source",
        default=f"axiom-compose:{parameters.get('pattern', 'transformation')}",
    )
    rule: Rule = {
        "name": name,
        "kind": "derived",
        "entity": _string(parameters, "entity", default="Household"),
        "dtype": dtype or _string(parameters, "dtype", default="Money"),
        "period": _string(parameters, "period", default="Month"),
        "source": source,
        "versions": [version],
    }
    unit = parameters.get("unit")
    if unit is not None:
        rule["unit"] = _string(parameters, "unit")
    return rule


def _day(parameters: Mapping[str, Any], key: str) -> date:
    value = parameters.get(key)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise TransformationError(f"{key} must be a real date in YYYY-MM-DD string form")


def _string(
    parameters: Mapping[str, Any], key: str, *, default: str | None = None
) -> str:
    value = parameters.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise TransformationError(f"{key} must be a non-empty string")
    return value.strip()


_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _identifier(parameters: Mapping[str, Any], key: str) -> str:
    value = _string(parameters, key)
    # Match the RuleSpec grammar exactly — str.isalnum() accepts mixed
    # case and unicode letters the engine rejects (#26).
    if not _IDENTIFIER_RE.match(value):
        raise TransformationError(f"{key} must be a RuleSpec identifier")
    return value


def _identifiers(parameters: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = parameters.get(key)
    if isinstance(value, str) or not isinstance(value, list | tuple):
        raise TransformationError(f"{key} must be a list of identifiers")
    return tuple(_identifier({key: item}, key) for item in value)


def _strings(parameters: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """List of non-empty strings (e.g. slot_entities = [Person, Household])."""

    value = parameters.get(key)
    if isinstance(value, str) or not isinstance(value, list | tuple):
        raise TransformationError(f"{key} must be a list of strings")
    return tuple(_string({key: item}, key) for item in value)


# The engine's entity-kind label shape: an ASCII uppercase letter, then
# ASCII letters and digits (axiom-rules-engine `is_relation_entity_kind_label`).
_ENTITY_KIND_RE = re.compile(r"[A-Z][A-Za-z0-9]*")


def _entity_kinds(parameters: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """List of UpperCamelCase entity kinds (e.g. arguments = [Person, Household])."""

    value = parameters.get(key)
    if isinstance(value, str) or not isinstance(value, list | tuple) or not value:
        raise TransformationError(f"{key} must be a non-empty list of entity kinds")
    kinds = []
    for item in value:
        # No strip: the emitted label must be exactly what the spec wrote.
        if not isinstance(item, str) or not _ENTITY_KIND_RE.fullmatch(item):
            raise TransformationError(
                f"{key} entries must be UpperCamelCase entity kinds, got {item!r}"
            )
        kinds.append(item)
    return tuple(kinds)


def _slots(
    parameters: Mapping[str, Any],
    arity: int,
    entity: str,
    slot_entities: tuple[str, ...],
) -> dict[str, int]:
    if ("current_slot" in parameters) != ("related_slot" in parameters):
        raise TransformationError(
            "current_slot and related_slot must be given together"
        )

    slots = {}
    if "current_slot" in parameters:
        for key in ("current_slot", "related_slot"):
            value = parameters[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value < arity
            ):
                raise TransformationError(f"{key} must be an integer in [0, {arity})")
            slots[key] = value
        if slots["current_slot"] == slots["related_slot"]:
            raise TransformationError("current_slot and related_slot must differ")
        kinds = [
            slot_entities[slot] for slot in slots.values() if slot < len(slot_entities)
        ]
        if len(kinds) == 2 and kinds[0] == kinds[1]:
            # The engine asks every rule of the holder's kind about the holder.
            raise TransformationError(
                f"current_slot and related_slot both point to {kinds[0]} in "
                f"slot_entities: the engine would ask a {kinds[0]} rule about the "
                "holder, not about each member"
            )

    current = slots.get("current_slot", 1)
    if entity in slot_entities and (
        current >= len(slot_entities) or slot_entities[current] != entity
    ):
        message = f"current_slot {current} must point to {entity} in slot_entities"
        if not slots:
            message += (
                "; 1 is the default, write current_slot and related_slot to change it"
            )
        raise TransformationError(message)
    return slots


def _positive_int(parameters: Mapping[str, Any], key: str) -> int:
    value = parameters.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise TransformationError(f"{key} must be a positive integer")
    return value
