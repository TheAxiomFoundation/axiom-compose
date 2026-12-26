import json
import os
import subprocess
from pathlib import Path

import pytest

from axiom_compose import CorpusState, RuleSpecModule, compose, load_corpus_from_roots
from axiom_compose.core import ComposeError
from axiom_compose.spec import ProgramSpec
from axiom_compose.transformations import TransformationError, derived_relation

MODULE = "us:policies/return-people"
RELATION = MODULE + "#relation.person_of_return"
FILTER = {
    "pattern": "derived_relation",
    "name": "older_people",
    "arity": 2,
    "source_relation": RELATION,
    "entity": "TaxUnit",
    "member_relation": "older_people_member",
    "slot_entities": ["Person", "TaxUnit"],
    "predicate": "is_older",
    "effective_from": "2026-01-01",
}


def _spec(*rules, scope="policies/x", output="n"):
    return ProgramSpec.from_mapping(
        {
            "program": "us/x",
            "period": "2026",
            "outputs": [output],
            "scope": {"federal": [scope]},
            "transformations": [
                *rules,
                {
                    "pattern": "derived_formula",
                    "name": output,
                    "entity": "TaxUnit",
                    "dtype": "Integer",
                    "period": "Year",
                    "effective_from": "2026-01-01",
                    "formula": "len(older_people)",
                },
            ],
        }
    )


def test_default_source_bytes():
    expected = b"""format: rulespec/v1
module:
  kind: composition
  summary: 'Deterministic composition for us/x at 2026. Outputs: n. Corpus: unversioned corpus.'
imports:
- us:policies/x
rules:
- name: older_people
  kind: derived_relation
  derived_relation:
    arity: 2
    source_relation: us:policies/return-people#relation.person_of_return
    entity: TaxUnit
    member_relation: older_people_member
    slot_entities:
    - Person
    - TaxUnit
  source: axiom-compose:derived_relation
  versions:
  - effective_from: '2026-01-01'
    formula: is_older
- name: n
  kind: derived
  entity: TaxUnit
  dtype: Integer
  period: Year
  source: axiom-compose:derived_formula
  versions:
  - effective_from: '2026-01-01'
    formula: len(older_people)
"""
    assert compose(_spec(FILTER), CorpusState()).source == expected


@pytest.mark.parametrize(
    "entity,sides,current,related",
    [
        ("TaxUnit", ["TaxUnit", "Person"], 0, 1),
        ("TaxUnit", ["Person", "TaxUnit"], 1, 0),
        ("TaxUnit", ["TaxUnit", "Payment", "Person"], 0, 2),
        ("Person", ["Person", "Person"], None, None),
        ("SnapUnit", ["Person", "Household"], None, None),
    ],
)
def test_slots(entity, sides, current, related):
    params = dict(FILTER, entity=entity, slot_entities=sides, arity=len(sides))
    expected = {}
    if current is not None:
        params.update(related_slot=related, current_slot=current)
        expected = {"current_slot": current, "related_slot": related}
    block = derived_relation(params)["derived_relation"]
    assert list(block)[4:] == ["slot_entities", *expected]
    assert block["slot_entities"] == sides
    for key, value in expected.items():
        assert type(block[key]) is int and block[key] == value


@pytest.mark.parametrize("entity", ["Person", "Guardian"])
@pytest.mark.parametrize(
    "sides,current,related",
    [
        (["Person", "Person"], 0, 1),
        (["Person", "Person"], 1, 0),
        (["Person", "Payment", "Person"], 0, 2),
    ],
)
def test_same_kind_twice(entity, sides, current, related):
    params = dict(FILTER, entity=entity, slot_entities=sides, arity=len(sides))
    with pytest.raises(TransformationError, match="both point to Person"):
        derived_relation(dict(params, current_slot=current, related_slot=related))


@pytest.mark.parametrize("field", ["current_slot", "related_slot"])
def test_pair_required(field):
    with pytest.raises(TransformationError, match="current_slot.*related_slot"):
        derived_relation({**FILTER, field: None})


@pytest.mark.parametrize("field", ["current_slot", "related_slot"])
@pytest.mark.parametrize("value", [True, False, None, "0", 0.0, -1, 2])
def test_invalid_slot(field, value):
    params = dict(FILTER, entity="SnapUnit", current_slot=1, related_slot=0)
    params[field] = value
    with pytest.raises(TransformationError, match=field):
        derived_relation(params)


@pytest.mark.parametrize("arity", [2, 1])
def test_equal_slots(arity):
    params = dict(
        FILTER, arity=arity, entity="Person", slot_entities=["Person"] * arity
    )
    with pytest.raises(TransformationError, match="current_slot.*related_slot"):
        derived_relation(dict(params, current_slot=0, related_slot=0))


@pytest.mark.parametrize(
    "sides,slots",
    [
        (["TaxUnit", "Person"], {"current_slot": 1, "related_slot": 0}),
        (["TaxUnit", "Person"], {}),
        (["Person", "TaxUnit"], {"current_slot": 0, "related_slot": 1}),
        (["TaxUnit"], {"current_slot": 1, "related_slot": 0}),
        (["TaxUnit"], {}),
    ],
)
def test_wrong_direction(sides, slots):
    current = slots.get("current_slot", 1)
    with pytest.raises(
        TransformationError, match=f"current_slot {current}.*TaxUnit"
    ) as error:
        derived_relation(dict(FILTER, slot_entities=sides, **slots))
    assert ("1 is the default" in str(error.value)) == (not slots)


FORWARD = dict(
    FILTER, slot_entities=["TaxUnit", "Person"], current_slot=0, related_slot=1
)
REVERSE = dict(FILTER, current_slot=1, related_slot=0)


def _corpus(**fields):
    relation = {
        "kind": "data_relation",
        "name": "person_of_return",
        "data_relation": {"arity": 2, **fields},
    }
    module = RuleSpecModule(target=MODULE, payload={"rules": [relation]})
    return CorpusState(modules={MODULE: module})


def _assert_mismatch(spec, corpus, source):
    with pytest.raises(ComposeError) as error:
        compose(spec, corpus)
    for part in (
        "older_people",
        source,
        "['Person', 'TaxUnit']",
        "['TaxUnit', 'Person']",
    ):
        assert part in str(error.value)


@pytest.mark.parametrize("source", [RELATION, MODULE + "#person_of_return"])
@pytest.mark.parametrize(
    "arguments",
    [
        ["TaxUnit", "Person"],
        [
            {"name": "return", "entity": "TaxUnit"},
            {"name": "person", "entity": "Person"},
        ],
    ],
)
def test_loaded_relation(source, arguments):
    corpus = _corpus(arguments=arguments)
    scope = "policies/return-people"
    compose(_spec(dict(FORWARD, source_relation=source), scope=scope), corpus)
    wrong = _spec(dict(REVERSE, source_relation=source), scope=scope)
    _assert_mismatch(wrong, corpus, source)


def test_local_relation():
    source = "person_of_return"
    relation = {
        "pattern": "data_relation",
        "name": source,
        "arity": 2,
        "arguments": ["TaxUnit", "Person"],
    }
    spec = _spec(relation, dict(REVERSE, source_relation=source))
    _assert_mismatch(spec, CorpusState(), source)


def test_namesake_of_another_kind():
    corpus = _corpus(arguments=["TaxUnit", "Person"])
    namesake = {"kind": "derived", "name": "person_of_return"}
    corpus.modules[MODULE].payload["rules"].insert(0, namesake)
    spec = _spec(REVERSE, scope="policies/return-people")
    _assert_mismatch(spec, corpus, RELATION)


def test_untyped_import():
    compose(_spec(REVERSE, scope="policies/return-people"), _corpus())


RETURN_PEOPLE = """format: rulespec/v1
rules:
  - name: person_of_return
    kind: data_relation
    data_relation:
      arity: 2
      arguments: [TaxUnit, Person]
  - name: age_threshold
    kind: parameter
    dtype: Integer
    period: Year
    source: fixture
    versions:
      - effective_from: '2026-01-01'
        formula: '60'
  - name: is_older
    kind: derived
    entity: Person
    dtype: Judgment
    period: Year
    source: fixture
    versions:
      - effective_from: '2026-01-01'
        formula: age >= age_threshold
"""


def _request(mode, output):
    interval = {"start": "2026-01-01", "end": "2026-12-31"}
    ages = {"ann": 70, "bo": 35, "cy": 40}
    return {
        "mode": mode,
        "dataset": {
            "inputs": [
                {
                    "name": MODULE + "#input.age",
                    "entity": "Person",
                    "entity_id": person,
                    "interval": interval,
                    "value": {"kind": "integer", "value": age},
                }
                for person, age in ages.items()
            ],
            "relations": [
                {"name": RELATION, "tuple": pair, "interval": interval}
                for pair in [["r1", "ann"], ["r1", "bo"], ["r2", "cy"]]
            ],
        },
        "queries": [
            {
                "entity_id": unit,
                "period": {"period_kind": "tax_year", **interval},
                "outputs": [output],
            }
            for unit in ("r1", "r2", "r3")
        ],
    }


def test_engine_counts(tmp_path):
    engine = os.environ.get("AXIOM_RULES_ENGINE_ROOT")
    if not engine:
        pytest.skip("AXIOM_RULES_ENGINE_ROOT is not set")

    def run(*args, stdin=None):
        process = subprocess.run(
            ["cargo", "run", "--quiet", "--", *args],
            cwd=Path(engine),
            input=stdin,
            text=True,
            capture_output=True,
        )
        assert process.returncode == 0, process.stderr
        return process.stdout

    root = tmp_path / "rulespec-us"
    module = root / "us" / "policies" / "return-people.yaml"
    module.parent.mkdir(parents=True)
    module.write_text(RETURN_PEOPLE)
    corpus = load_corpus_from_roots([root], corpus_sha="hermetic")
    output = "older_people_count"
    spec = _spec(FORWARD, scope="policies/return-people", output=output)
    program = tmp_path / "composed.yaml"
    artifact = tmp_path / "compiled.json"
    program.write_bytes(compose(spec, corpus).source)
    run(
        "compile-composed",
        "--program",
        program,
        "--rulespec-root",
        root,
        "--output",
        artifact,
    )
    for mode in ("fast", "explain"):
        result = run(
            "run-compiled",
            "--artifact",
            artifact,
            stdin=json.dumps(_request(mode, output)),
        )
        counts = {
            row["entity_id"]: row["outputs"][output]["value"]["value"]
            for row in json.loads(result)["results"]
        }
        assert counts == {"r1": 1, "r2": 0, "r3": 0}, mode
