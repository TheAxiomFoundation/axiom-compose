"""Declarative program spec loading and validation."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

import yaml


class SpecError(ValueError):
    """Raised when a declarative program spec is invalid."""


@dataclass(frozen=True)
class TransformationSpec:
    """A declarative invocation of a generic transformation pattern."""

    pattern: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True)
class ProgramSpec:
    """Program-agnostic composition request."""

    program: str
    period: str
    outputs: tuple[str, ...]
    scope: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    rounding: str | None = None
    transformations: tuple[TransformationSpec, ...] = field(default_factory=tuple)
    # Outputs whose eligibility-coverage check is intentionally disabled.
    # Useful for bootstrap iterations that ship a deliberately partial
    # eligibility chain. Structured data (not a comment) so partiality
    # shows up in audits. Listed by output rule name (matches `outputs`).
    acknowledged_incomplete: tuple[str, ...] = field(default_factory=tuple)
    # Output rules to AND-gate with discovered uncovered eligibility-shaped
    # rules from scope. Compose renames the original `<name>` rule to
    # `<name>_core` and synthesizes a new `<name> = all_of(<name>_core, ...)`
    # wrapping it with the discovered conditions. Removes the need to hand-
    # list household income/resource gates in every state spec.
    auto_gate_outputs: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ProgramSpec":
        required = ("program", "period", "outputs")
        missing = [key for key in required if key not in raw]
        if missing:
            raise SpecError(f"missing required spec keys: {', '.join(missing)}")
        # A misspelled key (`auto_gate_output:`) must not silently disable
        # the feature it meant to enable (#25). Known keys derive from the
        # dataclass fields so the check cannot drift from the schema.
        known = {field.name for field in fields(cls)}
        unknown = sorted(str(key) for key in raw if key not in known)
        if unknown:
            raise SpecError(f"unknown spec keys: {', '.join(unknown)}")

        program = _non_empty_string(raw["program"], "program")
        period = _non_empty_string(raw["period"], "period")
        outputs = _string_tuple(raw["outputs"], "outputs")
        if not outputs:
            raise SpecError("outputs must contain at least one output name")

        scope_raw = raw.get("scope")
        if scope_raw is None:
            scope_raw = {}
        if not isinstance(scope_raw, Mapping):
            raise SpecError("scope must be a mapping")
        # Reserved-but-unimplemented scope filters must not be silently
        # accepted: a spec using `exclude:` would get the module anyway (#25).
        unimplemented = sorted(
            key for key in ("include", "exclude") if key in scope_raw
        )
        if unimplemented:
            raise SpecError(
                "scope keys are reserved but not implemented: "
                + ", ".join(unimplemented)
            )
        scope = {
            _non_empty_string(key, "scope key"): _string_tuple(value, f"scope.{key}")
            for key, value in scope_raw.items()
        }
        transformations = tuple(
            _transformation_from_mapping(item, index)
            for index, item in enumerate(raw.get("transformations") or [])
        )
        rounding = raw.get("rounding")
        if rounding is not None:
            rounding = _non_empty_string(rounding, "rounding")

        acknowledged_incomplete = ()
        if "acknowledged_incomplete" in raw:
            acknowledged_incomplete = _string_tuple(
                raw["acknowledged_incomplete"], "acknowledged_incomplete"
            )
        unknown_acknowledged = [
            name for name in acknowledged_incomplete if name not in outputs
        ]
        if unknown_acknowledged:
            raise SpecError(
                "acknowledged_incomplete not in outputs: "
                + ", ".join(unknown_acknowledged)
            )

        raw_auto_gate = raw.get("auto_gate_outputs") or ()
        auto_gate_outputs = (
            _string_tuple(raw_auto_gate, "auto_gate_outputs") if raw_auto_gate else ()
        )
        unknown_auto_gate = [name for name in auto_gate_outputs if name not in outputs]
        if unknown_auto_gate:
            raise SpecError(
                f"auto_gate_outputs not in outputs: {', '.join(unknown_auto_gate)}"
            )

        return cls(
            program=program,
            period=period,
            outputs=outputs,
            scope=scope,
            rounding=rounding,
            transformations=transformations,
            acknowledged_incomplete=acknowledged_incomplete,
            auto_gate_outputs=auto_gate_outputs,
        )

    def import_scopes(self) -> Mapping[str, tuple[str, ...]]:
        """Scope entries that name RuleSpec import anchors."""

        return {
            key: value
            for key, value in self.scope.items()
            if key not in {"jurisdictions", "include", "exclude"}
        }

    def jurisdictions(self) -> tuple[str, ...]:
        """Allowed jurisdiction prefixes for output discovery."""

        return self.scope.get("jurisdictions", ())

    def to_mapping(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "program": self.program,
            "period": self.period,
            "outputs": list(self.outputs),
            "scope": {key: list(value) for key, value in self.scope.items()},
        }
        if self.rounding is not None:
            payload["rounding"] = self.rounding
        if self.transformations:
            payload["transformations"] = [
                {"pattern": item.pattern, **dict(item.parameters)}
                for item in self.transformations
            ]
        if self.acknowledged_incomplete:
            payload["acknowledged_incomplete"] = list(self.acknowledged_incomplete)
        if self.auto_gate_outputs:
            payload["auto_gate_outputs"] = list(self.auto_gate_outputs)
        return payload


class _SpecLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        # Aliases share the anchor's node and start mark. Keep the location
        # of each key occurrence so diagnostics point at the alias itself.
        if isinstance(parent, yaml.MappingNode) and index is None:
            if not parent.value:
                parent.key_marks = []
            parent.key_marks.append(self.peek_event().start_mark)
        return super().compose_node(parent, index)


def _walk_nodes(root):
    pending = [root]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        yield node
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                pending.extend((key, value))
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)


def _check_keys(root):
    # Construct only scalar keys. Constructing a mapping flattens merges
    # in place, making a legal override look like a duplicate.
    constructor = yaml.constructor.SafeConstructor()
    earliest = None
    for node in _walk_nodes(root):
        if not isinstance(node, yaml.MappingNode) or not node.value:
            continue
        marks = {}
        for (key, _), mark in zip(node.value, node.key_marks, strict=True):
            if (
                not isinstance(key, yaml.ScalarNode)
                or key.tag == "tag:yaml.org,2002:merge"
            ):
                continue
            # PyYAML treats an unquoted '=' as a string in key position.
            if key.tag == "tag:yaml.org,2002:value":
                value = key.value
            else:
                value = constructor.construct_object(key)
            first = marks.setdefault(value, mark)
            if first is not mark and (earliest is None or mark.index < earliest[0]):
                earliest = (mark.index, value, first.line + 1, mark.line + 1)
    if earliest:
        _, value, first, line = earliest
        raise SpecError(
            f"{value} stands twice in one mapping, on lines {first} and {line}; write it once"
        )


def load_spec(path: str | Path) -> ProgramSpec:
    """Load a program spec from YAML."""

    text = Path(path).read_text()
    _check_keys(yaml.compose(text, Loader=_SpecLoader))
    payload = yaml.safe_load(text) or {}
    if not isinstance(payload, Mapping):
        raise SpecError("spec root must be a mapping")
    return ProgramSpec.from_mapping(payload)


def _transformation_from_mapping(raw: Any, index: int) -> TransformationSpec:
    if not isinstance(raw, Mapping):
        raise SpecError(f"transformations[{index}] must be a mapping")
    pattern = _non_empty_string(raw.get("pattern"), f"transformations[{index}].pattern")
    parameters = {str(key): value for key, value in raw.items() if key != "pattern"}
    return TransformationSpec(pattern=pattern, parameters=parameters)


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{name} must be a non-empty string")
    return value.strip()


def _string_tuple(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, list | tuple):
        raise SpecError(f"{name} must be a list of strings")
    result = tuple(_non_empty_string(item, f"{name}[]") for item in value)
    return result
