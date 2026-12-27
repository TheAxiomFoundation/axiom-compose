"""Pure composition core."""

from __future__ import annotations

import re
import warnings
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

import yaml

from .coverage import FORMULA_KEYWORDS
from .spec import ProgramSpec
from .transformations import build_transformation


class ComposeError(ValueError):
    """Raised when a composition request cannot be satisfied."""


class ComposeWarning(UserWarning):
    """Issued when a composition succeeds but rests on corpus debt that a
    later release of compose will refuse."""


class ConceptRegistryLike(Protocol):
    """Subset of axiom_encode.concepts.registry.ConceptRegistry used here."""

    def concept_for_name(self, name: str) -> Any: ...


IDENT_RE = re.compile(r"\b([a-z][a-z0-9_]*)\b")
# One canonical keyword list shared with the coverage analyzer (#26).
BUILTIN_IDENTIFIERS = FORMULA_KEYWORDS


@dataclass(frozen=True)
class RuleSpecModule:
    """A parsed RuleSpec module in an explicit corpus state."""

    target: str
    imports: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Producer:
    """One rule producer in a RuleSpec module."""

    name: str
    target: str
    kind: str


@dataclass(frozen=True)
class CorpusIndex:
    """Cacheable graph index over a loaded RuleSpec corpus."""

    producers_by_name: Mapping[str, tuple[Producer, ...]]
    consumed_by_target: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class CorpusState:
    """Explicit, immutable input describing the available RuleSpec corpus."""

    modules: Mapping[str, RuleSpecModule] = field(default_factory=dict)
    corpus_sha: str | None = None
    concept_registry: ConceptRegistryLike | None = None
    index: CorpusIndex | None = None


@dataclass(frozen=True)
class RunnableProgram:
    """Deterministic emitted RuleSpec program."""

    target: str
    payload: Mapping[str, Any]
    source: bytes

    def text(self) -> str:
        return self.source.decode("utf-8")


def compose(spec: ProgramSpec, corpus_state: CorpusState) -> RunnableProgram:
    """Compose a runnable RuleSpec program.

    This function is pure: callers must pass all corpus and registry state in.
    """

    _validate_outputs_against_registry(spec, corpus_state.concept_registry)
    root_imports = _root_imports(spec, corpus_state)
    imports = dependency_closure(root_imports, corpus_state)
    _assert_imports_resolve(imports, corpus_state)
    rules = [
        build_transformation(item.pattern, {"pattern": item.pattern, **item.parameters})
        for item in spec.transformations
    ]
    rules, gated_outputs = _apply_auto_gate_outputs(spec, corpus_state, imports, rules)
    _assert_aggregated_relations_typed(rules)

    # Every declared output must resolve to an actual rule in the
    # composition — a typo'd output must not compose to a module that
    # silently lacks it (#22). Module-less corpus states (pattern-synthesis
    # fixtures) are exempt: imported modules' rules cannot be inspected.
    rules_by_name = _rules_in_scope(imports, corpus_state, rules)
    if corpus_state.modules:
        missing_outputs = sorted(
            output for output in spec.outputs if output not in rules_by_name
        )
        if missing_outputs:
            raise ComposeError(
                "declared outputs are not produced by the composed module: "
                + ", ".join(missing_outputs)
            )

    # Coverage assertion: walk each eligibility-shaped output and refuse to
    # compose if there are atomic eligibility rules in scope the output
    # silently ignores. Closes the "compose succeeds but engine returns
    # over-permissive answer" trap that bit CA SNAP. Specs can opt out per
    # output via `acknowledged_incomplete:` for honest bootstrap states.
    _assert_eligibility_coverage(spec, rules_by_name, gated_outputs)
    _assert_derived_relation_slots(rules, corpus_state)

    payload: dict[str, Any] = {
        "format": "rulespec/v1",
        "module": {
            "kind": "composition",
            "summary": _summary(spec, corpus_state),
        },
    }
    if imports:
        payload["imports"] = list(imports)
    if rules:
        payload["rules"] = rules

    target = _program_target(spec.program, spec.period)
    source = _dump_yaml(payload)
    return RunnableProgram(target=target, payload=payload, source=source)


def _rules_in_scope(
    imports: tuple[str, ...],
    corpus_state: CorpusState,
    synthesized_rules: list[Mapping[str, Any]],
    *,
    check_namesakes: bool = True,
) -> dict[str, Mapping[str, Any]]:
    """Unified rule map: atomic rules from imported modules plus synthesized
    transformation rules. Both sides expose `versions`-with-formulas the
    coverage analyzer understands. Synthesized rules win over corpus rules
    of the same name — they're the program-level override.

    ``check_namesakes`` runs ``_check_data_relation_namesakes``. ``compose``
    builds the scope twice when it auto-gates outputs, and only its own call
    checks, so each warning is issued once per ``compose``.
    """

    rules_by_name: dict[str, Mapping[str, Any]] = {}
    defined_in: dict[str, str] = {}
    # name -> every (module target, data_relation rule) in import order, a
    # module's repeated declarations included, for the namesake check.
    relation_declarations: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(
        list
    )
    for target in imports:
        module = corpus_state.modules.get(target)
        if module is None:
            continue
        for rule in module.payload.get("rules") or ():
            if not isinstance(rule, Mapping):
                continue
            name = rule.get("name")
            if not isinstance(name, str) or not name:
                continue
            is_relation = rule.get("kind") == "data_relation"
            previous = defined_in.get(name)
            if previous is not None and previous != target:
                # Two imported modules defining the same rule name would
                # otherwise resolve first-import-wins with no error, unlike
                # discovery which raises on ambiguity (#26). Data relations
                # are exempt: the corpus declares e.g. member_of_household
                # in every module that scopes to it. Their shapes are
                # checked together after the loop, so the result does not
                # depend on import order (#33); see
                # _check_data_relation_namesakes.
                if not (
                    is_relation and rules_by_name[name].get("kind") == "data_relation"
                ):
                    raise ComposeError(
                        f"rule {name!r} is defined by two imported modules: "
                        f"{previous} and {target}"
                    )
            if is_relation:
                relation_declarations[name].append((target, rule))
                # An untyped declaration never replaces a typed namesake, so
                # the rule in scope carries the slot kinds when any
                # declaration has them.
                stored = rules_by_name.get(name)
                if (
                    stored is not None
                    and _data_relation_shape(stored)[1]
                    and not _data_relation_shape(rule)[1]
                ):
                    continue
            rules_by_name[name] = rule
            defined_in[name] = target
    if check_namesakes:
        for name in sorted(relation_declarations):
            if len(relation_declarations[name]) > 1:
                _check_data_relation_namesakes(name, relation_declarations[name])
    for rule in synthesized_rules:
        name = rule.get("name") if isinstance(rule, Mapping) else None
        if isinstance(name, str) and name:
            # Synthesized rules win over corpus rules of the same name —
            # they're the program-level override.
            rules_by_name[name] = rule
    return rules_by_name


def _data_relation_shape(
    rule: Mapping[str, Any],
) -> tuple[Any, tuple[str, ...]]:
    """(arity, slot entity kinds) of a data_relation rule.

    Arguments normalize the way the engine reads them: a bare kind or the
    older ``{name: ..., entity: ...}`` object form, whose name is
    descriptive only. An absent or empty list is the untyped shape ``()``.
    """

    body = rule.get("data_relation")
    if not isinstance(body, Mapping):
        return (None, ())
    kinds: list[str] = []
    for argument in body.get("arguments") or ():
        if isinstance(argument, Mapping):
            argument = argument.get("entity")
        kinds.append(str(argument))
    return (body.get("arity"), tuple(kinds))


def _check_data_relation_namesakes(
    name: str, declarations: list[tuple[str, Mapping[str, Any]]]
) -> None:
    """Check every imported data_relation that shares a short name.

    In axiom-rules-engine an imported relation is named
    ``<module>#relation.<name>``, so namesakes in different modules are
    separate engine relations, and the engine never merges them. When it
    merges two declarations of one relation it lets an empty slot list take
    a typed one, and raises ``RelationSlotEntitiesConflict`` only when both
    lists are non-empty and differ. It refuses ``untyped_relation`` only
    when a rule executes an aggregation over a relation with no slot kinds,
    which ``_assert_aggregated_relations_typed`` mirrors for composed rules.

    Compose resolves rules in scope by short name, so it keeps one shape
    per name. The result depends only on the set of declarations, not on
    import order:

    - refuse when any two declarations differ in arity, or both declare
      non-empty ``arguments`` that differ;
    - otherwise, warn once for each untyped declaration that has a typed
      namesake (``compose`` runs this check once, so once per ``compose``;
      a module that declares the name twice contributes both
      declarations). The corpus has such pairs today
      (``us:statutes/7/2012/j#member_of_household`` is untyped while state
      modules and ``us:policies/usda/snap/state-plan-composition`` declare
      ``[Person, Household]``), and refusing them would block seven SNAP
      specs that compose and that the engine does not refuse on this
      ground. A later compose release should refuse this case once
      rulespec-us types ``us:statutes/7/2012/j#member_of_household``, as
      axiom-compose#36 tracks.

    Declarations are visited in (module target, position in import order)
    order, so the refused pair and the warning text are the same for every
    import order. A warning cites the first typed declaration in that order.
    """

    ordered = sorted(
        (
            (target, position, _data_relation_shape(rule))
            for position, (target, rule) in enumerate(declarations)
        ),
        key=lambda item: (item[0], item[1]),
    )
    for index, (first, _, first_shape) in enumerate(ordered):
        for second, _, second_shape in ordered[index + 1 :]:
            (first_arity, first_kinds), (second_arity, second_kinds) = (
                first_shape,
                second_shape,
            )
            if first_arity != second_arity or (
                first_kinds and second_kinds and first_kinds != second_kinds
            ):
                raise ComposeError(
                    _namesake_detail(name, first, first_shape, second, second_shape)
                )
    typed = [(target, shape) for target, _, shape in ordered if shape[1]]
    if not typed:
        return
    typed_target, typed_shape = typed[0]
    for target, _, shape in ordered:
        if shape[1]:
            continue
        (first, first_shape), (second, second_shape) = sorted(
            ((target, shape), (typed_target, typed_shape)), key=lambda item: item[0]
        )
        warnings.warn(
            _namesake_detail(name, first, first_shape, second, second_shape)
            + f"; type the declaration in {target} with the same `arguments`",
            ComposeWarning,
            stacklevel=3,
        )


def _namesake_detail(
    name: str,
    first: str,
    first_shape: tuple[Any, tuple[str, ...]],
    second: str,
    second_shape: tuple[Any, tuple[str, ...]],
) -> str:
    return (
        f"data relation {name!r} is declared differently by two imported "
        f"modules: {first} declares {_format_relation_shape(first_shape)} and "
        f"{second} declares {_format_relation_shape(second_shape)}"
    )


def _format_relation_shape(shape: tuple[Any, tuple[str, ...]]) -> str:
    arity, kinds = shape
    typed = f"arguments [{', '.join(kinds)}]" if kinds else "no arguments"
    return f"arity {arity} with {typed}"


def _assert_derived_relation_slots(
    rules: list[Mapping[str, Any]], corpus_state: CorpusState
) -> None:
    local = {
        rule["name"]: rule for rule in rules if rule.get("kind") == "data_relation"
    }
    for rule in rules:
        if rule.get("kind") != "derived_relation":
            continue
        body = rule["derived_relation"]
        source = body["source_relation"]
        target, separator, fragment = source.partition("#")
        if separator:
            module = corpus_state.modules.get(target)
            if module is None:
                continue
            name = fragment.removeprefix("relation.")
            relation = next(
                (
                    item
                    for item in module.payload.get("rules") or ()
                    if isinstance(item, Mapping)
                    and item.get("kind") == "data_relation"
                    and item.get("name") == name
                ),
                None,
            )
        else:
            relation = local.get(source)
        if relation is None:
            continue
        _, arguments = _data_relation_shape(relation)
        sides = body["slot_entities"]
        if arguments and tuple(sides) != arguments:
            raise ComposeError(
                f"{rule['name']} slot_entities {sides} differ from "
                f"{source} arguments {list(arguments)}"
            )


def _assert_aggregated_relations_typed(rules: list[Mapping[str, Any]]) -> None:
    """Refuse an untyped composition-level data_relation that a composed
    rule aggregates (#33).

    Composed rules are originless, so the engine binds a short relation
    name they read to the composition's own declaration, not to same-named
    declarations in imported modules. The engine refuses to execute an
    aggregation over a relation without slot kinds (``untyped_relation``),
    so the composition must declare ``arguments`` for every relation its
    own rules aggregate. A relation counts as aggregated when a composed
    rule's formula names it or a composed derived_relation filters it.
    """

    untyped = {
        rule["name"]
        for rule in rules
        if rule.get("kind") == "data_relation"
        and isinstance(rule.get("name"), str)
        and not _data_relation_shape(rule)[1]
    }
    if not untyped:
        return
    readers: dict[str, set[str]] = defaultdict(set)
    for rule in rules:
        name = rule.get("name")
        derived = rule.get("derived_relation")
        if isinstance(derived, Mapping):
            source_relation = derived.get("source_relation")
            if isinstance(source_relation, str) and source_relation in untyped:
                readers[source_relation].add(str(name))
        for version in rule.get("versions") or ():
            formula = version.get("formula") if isinstance(version, Mapping) else None
            if not isinstance(formula, str):
                continue
            for identifier in IDENT_RE.findall(formula):
                if identifier in untyped:
                    readers[identifier].add(str(name))
    if readers:
        details = "; ".join(
            f"{relation} (read by {', '.join(sorted(readers[relation]))})"
            for relation in sorted(readers)
        )
        raise ComposeError(
            "data_relation declarations aggregated by composed rules must "
            "declare `arguments` (one entity kind per tuple slot, in tuple "
            f"order): {details}"
        )


def _assert_imports_resolve(
    imports: tuple[str, ...], corpus_state: CorpusState
) -> None:
    # An emitted import that names no module in the loaded corpus would
    # surface as an engine load error three repos downstream instead of a
    # compose error (#22 — observed live when uk/universal-credit composed
    # against rulespec-uk alone emitted a rulespec-uk-official target).
    # Module-less corpus states (pattern-synthesis fixtures) are exempt.
    if not corpus_state.modules:
        return
    unresolved = sorted(
        target for target in imports if target not in corpus_state.modules
    )
    if unresolved:
        raise ComposeError(
            "composed imports do not resolve to any module in the corpus: "
            + ", ".join(unresolved)
        )


def _assert_eligibility_coverage(
    spec: ProgramSpec,
    rules_by_name: Mapping[str, Mapping[str, Any]],
    gated_outputs: frozenset[str],
) -> None:
    """Raise ComposeError if any eligibility-shaped output silently drops
    atomic eligibility rules that the imported corpus exposes."""
    # Outputs the auto-gate actually processed opt out of strict coverage:
    # the gate already wired in the household-level eligibility gates; any
    # remaining uncovered rules are conditional alternatives or exception
    # clauses the gate deliberately excludes (because AND-gating them would
    # require inputs the program doesn't expose). auto_gate_outputs the
    # gate could NOT process (corpus-produced rules) get no exemption —
    # that combination was previously a silent no-op that reopened the
    # over-permissive trap (#20).
    from .coverage import (
        ELIGIBILITY_MARKERS,
        _transitive_dependencies,
        find_uncovered_eligibility_rules,
        format_coverage_error,
        is_judgment_shaped,
    )

    acknowledged = set(spec.acknowledged_incomplete) | set(gated_outputs)
    # Outputs subject to the check: eligibility-shaped judgments that are
    # neither acknowledged nor auto-gated. A Money output whose name
    # happens to carry an eligibility marker (*_gross_income_limit) is a
    # value, not a gate. Outputs absent from the rule map occur only in
    # module-less corpus states (the producibility check errors first
    # otherwise) — nothing to walk there.
    checked = [
        output
        for output in spec.outputs
        if output not in acknowledged
        and output in rules_by_name
        and any(marker in output for marker in ELIGIBILITY_MARKERS)
        and is_judgment_shaped(rules_by_name[output])
    ]
    deps_by_output = {
        output: _transitive_dependencies(output, rules_by_name) - {output}
        for output in checked
    }

    for output in checked:
        # An output that another CHECKED output strictly reaches is a
        # component the program also happens to expose (e.g.
        # `ak_atap_resources_eligible` alongside the `ak_atap_eligible`
        # rollup) — coverage polices the rollups. Only strict, one-way
        # reach by an output that is itself policed confers the skip:
        # acknowledged/gated/benefit siblings confer nothing (or
        # acknowledging one output would silently un-police the rollups
        # it references), and mutually-referencing outputs stay checked
        # on both sides.
        if any(
            other != output
            and output in deps_by_output[other]
            and other not in deps_by_output[output]
            for other in checked
        ):
            continue
        uncovered = find_uncovered_eligibility_rules(
            output=output, rules_by_name=rules_by_name
        )
        if uncovered:
            raise ComposeError(format_coverage_error(output, uncovered))


def dependency_closure(
    roots: tuple[str, ...] | list[str],
    corpus_state: CorpusState,
) -> tuple[str, ...]:
    """Return deterministic import and formula-dependency closure.

    Jurisdiction filtering happens at root selection (producer discovery);
    the closure itself follows explicit imports and import-bounded formula
    dependencies only — it deliberately has no prefix filter (#26)."""

    seen: set[str] = set()
    ordered: list[str] = []

    def visit(target: str) -> None:
        normalized = _normalize_import(target)
        if normalized in seen:
            return
        seen.add(normalized)
        ordered.append(normalized)
        module = corpus_state.modules.get(normalized)
        if module is None:
            return
        for child in module.imports:
            visit(child)
        if corpus_state.index is None:
            return
        reachable = (
            normalized,
            *_explicit_import_closure(module.imports, corpus_state),
        )
        for identifier in corpus_state.index.consumed_by_target.get(normalized, ()):
            producer = _resolve_producer_in_context(
                identifier,
                corpus_state,
                reachable_targets=reachable,
            )
            if producer is not None:
                visit(producer.target)

    for root in roots:
        visit(root)
    return tuple(ordered)


def _explicit_import_closure(
    roots: tuple[str, ...] | list[str], corpus_state: CorpusState
) -> tuple[str, ...]:
    """Return closure from encoded imports only, without formula inference."""

    seen: set[str] = set()
    ordered: list[str] = []

    def visit(target: str) -> None:
        normalized = _normalize_import(target)
        if normalized in seen:
            return
        seen.add(normalized)
        ordered.append(normalized)
        module = corpus_state.modules.get(normalized)
        if module is None:
            return
        for child in module.imports:
            visit(child)

    for root in roots:
        visit(root)
    return tuple(ordered)


def build_corpus_index(corpus_state: CorpusState) -> CorpusIndex:
    """Build a reusable graph index from already-loaded RuleSpec modules."""

    producers: dict[str, list[Producer]] = defaultdict(list)
    consumed_by_target: dict[str, list[str]] = defaultdict(list)

    for target in sorted(corpus_state.modules):
        module = corpus_state.modules[target]
        rules = module.payload.get("rules") or []
        if not isinstance(rules, list):
            continue
        module_producers: set[str] = set()
        for rule in rules:
            if not isinstance(rule, Mapping):
                continue
            name = rule.get("name")
            if not isinstance(name, str) or not name:
                continue
            kind = rule.get("kind")
            producers[name].append(
                Producer(name=name, target=target, kind=str(kind or ""))
            )
            module_producers.add(name)
            for identifier in _rule_consumed_identifiers(rule):
                if identifier not in consumed_by_target[target]:
                    consumed_by_target[target].append(identifier)
        consumed_by_target[target] = [
            identifier
            for identifier in consumed_by_target[target]
            if identifier not in module_producers
        ]

    return CorpusIndex(
        producers_by_name={
            name: tuple(sorted(values, key=lambda item: item.target))
            for name, values in sorted(producers.items())
        },
        consumed_by_target={
            target: tuple(values)
            for target, values in sorted(consumed_by_target.items())
        },
    )


def with_corpus_index(corpus_state: CorpusState) -> CorpusState:
    """Return corpus state with a built index, preserving explicit inputs."""

    return CorpusState(
        modules=corpus_state.modules,
        corpus_sha=corpus_state.corpus_sha,
        concept_registry=corpus_state.concept_registry,
        index=build_corpus_index(corpus_state),
    )


def module_from_payload(target: str, payload: Mapping[str, Any]) -> RuleSpecModule:
    """Create a corpus module from parsed RuleSpec YAML."""

    imports = payload.get("imports") or ()
    if isinstance(imports, str) or not isinstance(imports, list | tuple):
        raise ComposeError(f"{target}: imports must be a list")
    return RuleSpecModule(
        target=_normalize_import(target),
        imports=tuple(_normalize_import(str(item)) for item in imports),
        payload=payload,
    )


def load_corpus_state(
    modules: Mapping[str, Path],
    *,
    corpus_sha: str | None = None,
    concept_registry: ConceptRegistryLike | None = None,
) -> CorpusState:
    """I/O helper for callers and tests. The pure core does not call this."""

    parsed = {}
    for target, path in modules.items():
        payload = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(payload, Mapping):
            raise ComposeError(f"{path}: module root must be a mapping")
        parsed[_normalize_import(target)] = module_from_payload(target, payload)
    return CorpusState(
        modules=parsed,
        corpus_sha=corpus_sha,
        concept_registry=concept_registry,
    )


_JURISDICTION_DIR_RE = re.compile(r"^[a-z]{2}(-[a-z0-9-]+)*$")
_CONTENT_MARKER_DIRS = ("statutes", "regulations", "policies", "legislation", "sources")

# Directories that never contain atomic RuleSpec modules. `programs/` holds
# compose specs (the engine forbids programs/ import targets); dot- and
# underscore-prefixed directories hold CI config, manifests, and prior
# compose outputs (`.github/`, `.axiom/`, `_compose/`).
_NON_MODULE_DIRS = frozenset({"programs"})


def _is_module_dir(name: str) -> bool:
    return not (
        name.startswith(".") or name.startswith("_") or name in _NON_MODULE_DIRS
    )


def _is_module_file(path: Path) -> bool:
    return not (
        path.name.startswith(".")
        or path.name.endswith(".test.yaml")
        or path.name.endswith(".test.yml")
    )


def _iter_module_files(
    content_root: Path, *, claimed_children: frozenset[str] = frozenset()
) -> list[Path]:
    """RuleSpec module files under one jurisdiction content root.

    Never descends into dotdirs, underscore dirs, or `programs/` (CI
    config, manifests, prior compose outputs, compose specs — the engine
    forbids programs/ import targets). ``claimed_children`` names the
    monorepo jurisdiction directories owned by their own prefix; only
    those are skipped, so a legacy repo's content dirs that merely look
    jurisdiction-shaped (``ui/``, ``id/``) still load (#19 without
    silent corpus narrowing).
    """

    files = [
        path
        for path in sorted(content_root.glob("*.yml"))
        + sorted(content_root.glob("*.yaml"))
        if _is_module_file(path)
    ]
    for child in sorted(content_root.iterdir()):
        if not child.is_dir():
            continue
        if not _is_module_dir(child.name) or child.name in claimed_children:
            continue
        for path in sorted(child.rglob("*.yml")) + sorted(child.rglob("*.yaml")):
            if not _is_module_file(path):
                continue
            relative_parts = path.relative_to(child).parts[:-1]
            if any(not _is_module_dir(part) for part in relative_parts):
                continue
            files.append(path)
    return files


def _jurisdiction_roots(root: Path) -> list[tuple[str, Path]]:
    """(prefix, content root) pairs for one checkout.

    Two layouts are supported, yielding identical targets:
    - legacy standalone repo `rulespec-<prefix>` with content at its root;
    - country monorepo `rulespec-<country>` holding one directory per
      jurisdiction (us/, us-co/, …), each with its own content dirs.
    """
    country = _repo_prefix(root)
    jurisdiction_dirs = [
        (child.name, child)
        for child in sorted(root.iterdir())
        if child.is_dir()
        and _JURISDICTION_DIR_RE.match(child.name)
        and (child.name == country or child.name.startswith(f"{country}-"))
        and any((child / marker).is_dir() for marker in _CONTENT_MARKER_DIRS)
    ]
    if jurisdiction_dirs:
        roots = []
        if _has_rulespec_content_files(root):
            roots.append((country, root))
        roots.extend(jurisdiction_dirs)
        return roots
    if any((root / marker).is_dir() for marker in _CONTENT_MARKER_DIRS):
        return [(country, root)]
    return [(country, root)]


def _has_rulespec_content_files(root: Path) -> bool:
    """Whether root-level content marker dirs contain actual RuleSpec modules.

    Empty marker directories can remain in a country monorepo after content is
    moved under jurisdiction directories. They should not make the loader treat
    the whole monorepo as one standalone jurisdiction.
    """

    for marker in _CONTENT_MARKER_DIRS:
        directory = root / marker
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.yml")) + sorted(
            directory.rglob("*.yaml")
        ):
            if path.name.endswith(".test.yaml") or path.name.endswith(".test.yml"):
                continue
            return True
    return False


def load_corpus_from_roots(
    roots: list[Path] | tuple[Path, ...],
    *,
    corpus_sha: str | None = None,
    concept_registry: ConceptRegistryLike | None = None,
) -> CorpusState:
    """Load and index all RuleSpec modules under rulespec-style repo roots.

    Each root may be a legacy standalone jurisdiction repo or a country
    monorepo (see `_jurisdiction_roots`). This is an I/O helper for
    startup/cache-building code. The pure composition function does not
    call it.
    """

    modules: dict[str, RuleSpecModule] = {}
    loaded_from: dict[str, Path] = {}
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            raise ComposeError(
                f"{root}: rulespec root does not exist or is not a directory"
            )
        jurisdiction_roots = _jurisdiction_roots(root)
        claimed = frozenset(
            content_root.name
            for _, content_root in jurisdiction_roots
            if content_root != root
        )
        for prefix, content_root in jurisdiction_roots:
            children = claimed if content_root == root else frozenset()
            for path in _iter_module_files(content_root, claimed_children=children):
                target = _target_for_repo_file(prefix, content_root, path)
                payload = yaml.safe_load(path.read_text()) or {}
                if not isinstance(payload, Mapping):
                    raise ComposeError(f"{path}: module root must be a mapping")
                previous = loaded_from.get(target)
                if previous is not None and previous != path:
                    # Identical content under the same target is tolerated:
                    # during the monorepo transition a country checkout and
                    # its archived legacy sibling legitimately carry the
                    # same modules. Diverging content stays a hard error
                    # (#24 — .yml vs .yaml shadowing, stale duplicate
                    # checkouts).
                    if modules[target].payload != payload:
                        raise ComposeError(
                            f"module target {target!r} loaded from two files "
                            f"with different content: {previous} and {path}"
                        )
                    continue
                modules[target] = module_from_payload(target, payload)
                loaded_from[target] = path
    return with_corpus_index(
        CorpusState(
            modules=modules,
            corpus_sha=corpus_sha,
            concept_registry=concept_registry,
        )
    )


def load_default_concept_registry() -> ConceptRegistryLike:
    """Load the canonical registry from axiom-encode when available."""

    try:
        from axiom_encode.concepts import load_concept_registry
    except ImportError as exc:
        raise ComposeError(
            "axiom-encode is required to load the default concept registry"
        ) from exc
    return load_concept_registry()


def _validate_outputs_against_registry(
    spec: ProgramSpec, registry: ConceptRegistryLike | None
) -> None:
    if registry is None:
        return
    missing = [name for name in spec.outputs if registry.concept_for_name(name) is None]
    if missing:
        raise ComposeError(
            "outputs are not registered canonical concepts or synonyms: "
            + ", ".join(sorted(missing))
        )


def _root_imports(spec: ProgramSpec, corpus_state: CorpusState) -> tuple[str, ...]:
    explicit_roots = tuple(
        _scope_target(spec.program, scope_name, path)
        for scope_name, paths in spec.import_scopes().items()
        for path in paths
    )
    if explicit_roots:
        _assert_scope_roots_in_corpus(explicit_roots, corpus_state)
        return explicit_roots
    if corpus_state.index is None:
        raise ComposeError(
            "spec does not declare explicit scope imports and CorpusState has no index"
        )
    allowed = _allowed_prefixes_for_program(
        spec.program, corpus_state, explicit=spec.jurisdictions()
    )
    roots: list[str] = []
    program_prefix = spec.program.split("/", 1)[0]
    for output in spec.outputs:
        producer = _resolve_producer(
            output,
            corpus_state,
            allowed_prefixes=allowed,
            program_prefix=program_prefix,
            required=True,
        )
        if producer is not None:
            roots.append(producer.target)
    return tuple(roots)


def _producer_rank(prefix: str, program_prefix: str) -> tuple[int, int]:
    if prefix == program_prefix:
        return (0, 0)
    if program_prefix.startswith(f"{prefix}-"):
        # Ancestor of the program's jurisdiction: nearer (longer) wins.
        return (1, -len(prefix.split("-")))
    return (2, 0)


def _resolve_producer(
    name: str,
    corpus_state: CorpusState,
    *,
    allowed_prefixes: tuple[str, ...],
    program_prefix: str,
    required: bool,
) -> Producer | None:
    if corpus_state.index is None:
        if required:
            raise ComposeError("CorpusState has no index for producer discovery")
        return None
    candidates = tuple(
        candidate
        for candidate in corpus_state.index.producers_by_name.get(name, ())
        if _target_prefix(candidate.target) in allowed_prefixes
    )
    if not candidates:
        if required:
            allowed = ", ".join(allowed_prefixes)
            raise ComposeError(f"no producer found for {name!r} in scope: {allowed}")
        return None

    # Rank within the program's own jurisdiction family, not by the
    # spec's list order (#23) and not by raw prefix length: the program's
    # exact prefix wins, then its nearest ancestor (us-ny beats us for a
    # us-ny program), and producers outside the family never silently
    # outrank family ones — a uk program with us-ny in scope must not
    # bind a US state rule over the UK one. Equal-rank candidates stay a
    # loud ambiguity error.
    ranked: dict[tuple[int, int], list[Producer]] = defaultdict(list)
    for candidate in candidates:
        ranked[_producer_rank(_target_prefix(candidate.target), program_prefix)].append(
            candidate
        )
    best = tuple(sorted(ranked[min(ranked)], key=lambda item: item.target))
    if len(best) > 1:
        targets = ", ".join(item.target for item in best)
        raise ComposeError(f"ambiguous producers for {name!r}: {targets}")
    return best[0]


def _resolve_producer_in_context(
    name: str,
    corpus_state: CorpusState,
    *,
    reachable_targets: tuple[str, ...],
) -> Producer | None:
    if corpus_state.index is None:
        return None
    reachable = set(reachable_targets)
    candidates = tuple(
        candidate
        for candidate in corpus_state.index.producers_by_name.get(name, ())
        if candidate.target in reachable
    )
    if not candidates:
        return None
    if len(candidates) > 1:
        targets = ", ".join(
            item.target for item in sorted(candidates, key=lambda x: x.target)
        )
        raise ComposeError(
            f"ambiguous producers for {name!r} in import context: {targets}"
        )
    return candidates[0]


def _country_root(prefix: str) -> str:
    """Country-level prefix for a jurisdiction (`us-ny` -> `us`, `uk` -> `uk`)."""

    return prefix.split("-", 1)[0]


def _allowed_prefixes_for_program(
    program: str, corpus_state: CorpusState, *, explicit: tuple[str, ...]
) -> tuple[str, ...]:
    # The country-level fallback is derived from the program's own
    # jurisdiction — never a hardcoded `us` (#21: a uk/ program with a
    # missing producer must error, not silently bind to a same-named
    # US rule).
    program_prefix = program.split("/", 1)[0] if program else ""
    country = _country_root(program_prefix) if program_prefix else ""
    if explicit:
        return _dedupe((*explicit, *((country,) if country else ())))
    if not program:
        prefixes = tuple(
            _target_prefix(target) for target in sorted(corpus_state.modules)
        )
        return _dedupe(prefixes)
    return _dedupe((program_prefix, country))


def _assert_scope_roots_in_corpus(
    roots: tuple[str, ...], corpus_state: CorpusState
) -> None:
    # A scope entry that names no module in the corpus would otherwise pass
    # through composition and surface as an engine import error three repos
    # downstream. Module-less corpus states (pattern-synthesis fixtures) are
    # exempt: there is nothing to resolve against.
    if not corpus_state.modules:
        return
    missing = sorted(root for root in roots if root not in corpus_state.modules)
    if missing:
        raise ComposeError(
            "scope entries do not resolve to any module in the corpus: "
            + ", ".join(missing)
        )


def _scope_target(program: str, scope_name: str, path: str) -> str:
    if ":" in path:
        return _normalize_import(path)
    prefix = _scope_prefix(program, scope_name)
    return _normalize_import(f"{prefix}:{path}")


def _scope_prefix(program: str, scope_name: str) -> str:
    normalized = scope_name.strip()
    if normalized == "federal":
        # Country-level scope resolves per program family, not to a
        # hardcoded `us` (#21): `uk-sct/...` programs' federal scope is
        # `uk`, US state programs' is `us`.
        return _country_root(program.split("/", 1)[0])
    if normalized == "state":
        return program.split("/", 1)[0]
    return normalized


def _normalize_import(target: str) -> str:
    prefix, separator, path = target.strip().partition(":")
    if not separator or not prefix or not path:
        raise ComposeError(f"invalid RuleSpec import target: {target!r}")
    # Imports are module-level: a `#fragment` names a rule inside the
    # module, but the engine's compile-composed only accepts canonical
    # atomic module targets (#29). Stripping here keeps the closure walk
    # resolving fragment-qualified imports to their module and dedupes
    # them in the emitted output.
    path = path.split("#", 1)[0]
    if not path.strip().strip("/"):
        raise ComposeError(f"invalid RuleSpec import target: {target!r}")
    return f"{prefix}:{path.strip().strip('/')}"


def _repo_prefix(root: Path) -> str:
    name = root.name
    if name.startswith("rulespec-"):
        return name.removeprefix("rulespec-")
    if name.startswith("rules-"):
        return name.removeprefix("rules-")
    raise ComposeError(f"{root}: expected repo name rulespec-<prefix>")


def _target_for_repo_file(prefix: str, root: Path, path: Path) -> str:
    relative = path.relative_to(root).with_suffix("")
    return _normalize_import(f"{prefix}:{relative.as_posix()}")


def _target_prefix(target: str) -> str:
    prefix, _, _ = _normalize_import(target).partition(":")
    return prefix


def _dedupe(values: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    result = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def _rule_consumed_identifiers(rule: Mapping[str, Any]) -> tuple[str, ...]:
    identifiers: list[str] = []
    versions = rule.get("versions") or []
    if not isinstance(versions, list):
        return ()
    for version in versions:
        if not isinstance(version, Mapping):
            continue
        formula = version.get("formula")
        if not isinstance(formula, str):
            continue
        for identifier in IDENT_RE.findall(formula):
            if identifier in BUILTIN_IDENTIFIERS or identifier in identifiers:
                continue
            identifiers.append(identifier)
    return tuple(identifiers)


def _program_target(program: str, period: str) -> str:
    return f"{program.strip().strip('/')}/{period.strip()}"


def _summary(spec: ProgramSpec, corpus_state: CorpusState) -> str:
    sha = corpus_state.corpus_sha or "unversioned corpus"
    outputs = ", ".join(spec.outputs)
    return (
        f"Deterministic composition for {spec.program} at {spec.period}. "
        f"Outputs: {outputs}. Corpus: {sha}."
    )


# Name suffixes that identify a household-level eligibility gate.
# Restrict auto-gating to these to avoid pulling in conditional
# alternatives or exception-handling rules that require inputs the
# program doesn't expose.
#
# ``_categorically_eligible`` is intentionally NOT in this list:
# categorical eligibility is an OR-alternative to the income test, not
# an AND-requirement on top of it. Auto-gating it produces wrong
# answers (live failure 2026-05-28 on us-ny/snap: federal
# ``snap_regular_categorically_eligible`` AND-gated alongside NY's BBCE
# excluded NY-BBCE-eligible households that don't also receive
# TANF/SSI). Categorical eligibility belongs inside a rolled-up
# ``*_income_eligible`` rule via an OR, which the rulespec encodes.
#
# Add suffixes here as new gate families emerge across benefit programs.
_HOUSEHOLD_GATE_SUFFIXES: tuple[str, ...] = (
    "_income_eligible",
    "_resource_eligible",
    "_residency_eligible",
)


def _filter_to_household_gate_candidates(
    candidates: list[str], output_name: str, program_token: str
) -> list[str]:
    """Return only names that look like a top-level household eligibility
    gate AND belong to the same program as the output being gated.

    "Belongs to" matches the program token as an underscore-bounded token
    anywhere in the rule name. This handles state-namespaced rules like
    ``ny_snap_categorically_eligible`` for an ``us-ny/snap`` program — the
    older output-prefix-only check rejected those because their leading
    token was the state code, not ``snap``. ``program_token`` comes from
    ``spec.program`` so cross-program rules (e.g. ``ctc_*`` in a SNAP
    program's shared scope) are still rejected.

    Both the program token and the legacy output-derived prefix are
    accepted to preserve compatibility with bench specs that don't set
    ``program`` explicitly (existing tests rely on the output-prefix
    fallback)."""
    tokens: list[str] = []
    if program_token:
        tokens.append(program_token)
    output_prefix = _program_prefix(output_name).rstrip("_")
    if output_prefix and output_prefix not in tokens:
        tokens.append(output_prefix)
    if not tokens:
        return []

    def belongs(name: str) -> bool:
        for tok in tokens:
            if name == tok or name.startswith(f"{tok}_") or f"_{tok}_" in name:
                return True
        return False

    return [
        name
        for name in candidates
        if belongs(name)
        and any(name.endswith(suffix) for suffix in _HOUSEHOLD_GATE_SUFFIXES)
    ]


def _program_prefix(name: str) -> str:
    """Return ``"<root>_"`` from a snake_case name (e.g. snap_eligible -> snap_)."""
    if "_" not in name:
        return ""
    return name.split("_", 1)[0] + "_"


def _minimal_cover(
    candidates: list[str], rules_by_name: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """Drop candidates that are transitively reachable from another candidate.

    The eligibility-marker filter sweeps in both top-level rollups
    (``snap_income_eligible``) AND their constituent leaves
    (``ny_snap_categorically_eligible``, ``snap_standard_income_eligible``).
    AND-gating both is at best redundant and at worst wrong: if the rollup
    expresses an OR over alternatives, gating the leaves forces all the
    alternatives to hold simultaneously, which they're not designed to.
    Keeping only rules that no other candidate reaches preserves the
    rulespec's encoded OR-structure inside each gated rollup."""

    from .coverage import _transitive_dependencies

    candidate_set = set(candidates)
    dominated: set[str] = set()
    for cand in candidates:
        deps = _transitive_dependencies(cand, rules_by_name)
        for dep in deps:
            if dep != cand and dep in candidate_set:
                dominated.add(dep)
    return [c for c in candidates if c not in dominated]


def _program_token(program: str) -> str:
    """Return the program identifier from a ``spec.program`` path.

    ``us-ny/snap`` → ``snap``; ``co/medicaid`` → ``medicaid``; ``snap`` →
    ``snap``. Used by auto-gate to recognize rules that belong to the
    program regardless of state-namespace prefix."""
    if not program:
        return ""
    tail = program.rsplit("/", 1)[-1].strip()
    return tail.lower()


def _apply_auto_gate_outputs(
    spec: ProgramSpec,
    corpus_state: CorpusState,
    imports: tuple[str, ...],
    rules: list[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], frozenset[str]]:
    """For each output in ``spec.auto_gate_outputs``, AND-gate the existing
    rule with eligibility-shaped rules from scope that the output doesn't
    reach. Rename the original rule to ``<name>_core`` and synthesize a new
    ``<name> = all_of(<name>_core, ...discovered)`` wrapping it.

    The discovered conditions come from a transitive-dependency walk over
    the existing rule plus all imported corpus rules — only eligibility-
    shaped rules that the original output does not already reach get
    AND-gated in. Programs without ``auto_gate_outputs`` are unchanged.

    Returns the (possibly rewritten) rules plus the set of outputs the
    gate actually processed. The gate mechanism rewrites the output rule,
    and compose cannot rewrite rules inside imported corpus modules — so a
    corpus-produced output is never processed here and gets NO exemption
    from the coverage assertion; the corpus module must cover its own
    gates or composition fails there (#20).
    """
    if not spec.auto_gate_outputs:
        return rules, frozenset()

    # compose checks namesakes on its own scope call, after this one.
    rules_by_name = _rules_in_scope(imports, corpus_state, rules, check_namesakes=False)

    new_rules: list[Mapping[str, Any]] = []
    processed: set[str] = set()
    for rule in rules:
        name = rule.get("name") if isinstance(rule, Mapping) else None
        if not isinstance(name, str) or name not in spec.auto_gate_outputs:
            new_rules.append(rule)
            continue
        processed.add(name)

        from .coverage import find_uncovered_eligibility_rules, is_judgment_shaped

        # The wrapper is an all_of conjunction — always a judgment. Gating
        # a non-judgment output would silently retype it (#26). Checked
        # before gate discovery so misuse fails deterministically, not
        # only when the corpus happens to contain uncovered gates.
        if not is_judgment_shaped(rule):
            raise ComposeError(
                f"auto_gate_outputs only applies to judgment outputs; "
                f"{name!r} has dtype {rule.get('dtype')!r}"
            )

        uncovered = find_uncovered_eligibility_rules(
            output=name, rules_by_name=rules_by_name
        )
        # Only AND-gate rules that look like household-level eligibility
        # gates (income/resource/residency/categorical) AND share the gated
        # output's program prefix. The broader "any uncovered eligibility
        # rule" set sweeps in conditional alternatives and exception clauses
        # that require inputs not present in every household — AND-gating
        # those collapses the formula to None for the common case (live
        # failure 2026-05-28: 0/8 cases evaluated when 9 unrelated rules
        # were pulled in).
        gate_uncovered = _filter_to_household_gate_candidates(
            uncovered, name, _program_token(spec.program)
        )
        # Reduce to minimal cover: drop any candidate that's reachable
        # via another candidate's dependency tree. The rulespec already
        # rolls alternative gates up (e.g. snap_income_eligible reaches
        # ny_snap_categorically_eligible via its OR-formula), so gating
        # both the rollup and its leaves redundantly AND-chains an OR
        # alternative — collapsing the formula to False for cases that
        # qualify under one branch but not the other.
        gate_uncovered = _minimal_cover(gate_uncovered, rules_by_name)
        if not gate_uncovered:
            new_rules.append(rule)
            continue

        core_name = f"{name}_core"
        if core_name in rules_by_name:
            raise ComposeError(
                f"auto-gate cannot rename {name!r}: {core_name!r} already "
                "exists in scope"
            )
        renamed_core = dict(rule)
        renamed_core["name"] = core_name
        new_rules.append(renamed_core)

        # Synthesize the wrapper via the all_of pattern so the formula and
        # metadata stay consistent with hand-written all_of transformations.
        wrapper_params = {
            "pattern": "all_of",
            "name": name,
            "entity": rule.get("entity", "Household"),
            "dtype": rule.get("dtype", "Judgment"),
            "period": rule.get("period", "Month"),
            "source": rule.get("source", ""),
            "conditions": [core_name, *gate_uncovered],
        }
        version = (rule.get("versions") or [{}])[0]
        for key in ("effective_from", "effective_to"):
            if key in version:
                wrapper_params[key] = version[key]
        new_rules.append(build_transformation("all_of", wrapper_params))

    return new_rules, frozenset(processed)


def _dump_yaml(payload: Mapping[str, Any]) -> bytes:
    text = yaml.safe_dump(
        payload,
        sort_keys=False,
        allow_unicode=False,
        width=4096,
        default_flow_style=False,
    )
    return text.encode("utf-8")
