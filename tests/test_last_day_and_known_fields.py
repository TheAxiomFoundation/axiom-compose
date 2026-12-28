import json
import os
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from axiom_compose import (
    CorpusState,
    RuleSpecModule,
    compose,
    load_corpus_from_roots,
    load_spec,
)
from axiom_compose.spec import ProgramSpec
from axiom_compose.transformations import (
    PATTERN_FIELDS,
    PATTERNS,
    TransformationError,
    build_transformation,
)

FIRST = "2026-01-01"
LAST = "2026-09-30"
DATED = {
    "all_of": {"conditions": ["eligible"]},
    "any_of": {"conditions": ["eligible"]},
    "any_related": {"relation": "members", "condition": "eligible"},
    "conditional_value": {
        "condition": "eligible",
        "when_true": "amount",
        "when_false": 0,
    },
    "derived_formula": {"formula": "base_amount"},
    "sum_terms": {"terms": ["amount"]},
    "table_lookup_with_extension": {
        "index": "size",
        "table": "amounts",
        "extension": "extra",
        "minimum_index": 1,
        "maximum_index": 4,
    },
}


@pytest.mark.parametrize("pattern", DATED)
@pytest.mark.parametrize("last", [LAST, FIRST])
def test_last_day(pattern, last):
    rule = build_transformation(
        pattern,
        {
            "name": "answer",
            "effective_from": FIRST,
            "effective_to": last,
            **DATED[pattern],
        },
    )
    (version,) = rule["versions"]
    assert list(version) == ["effective_from", "effective_to", "formula"]
    assert version["effective_from"] == FIRST
    assert version["effective_to"] == last


def _formula(**dates):
    return build_transformation(
        "derived_formula", {"name": "answer", "formula": "base_amount", **dates}
    )


@pytest.mark.parametrize(
    "last",
    [
        "2025-12-31",
        None,
        "",
        date(2026, 9, 30),
        20260930,
        "20260930",
        "2026-9-30",
        "2026-W39-3",
        "2026-09-31",
        "2026-09-30T00:00:00",
        "2026-09",
        True,
        " 2026-09-30",
    ],
)
def test_invalid_last_day(last):
    with pytest.raises(TransformationError, match="effective_to"):
        _formula(effective_from=FIRST, effective_to=last)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"effective_from": "2026-1-1"},
        {"effective_from": date(2026, 1, 1)},
        {"effective_from": "2026-02-29"},
    ],
)
def test_last_day_requires_first_day(fields):
    with pytest.raises(TransformationError, match="effective_from"):
        _formula(**fields, effective_to=LAST)


def test_open_ended_first_day():
    assert _formula(effective_from="2026-1-1")["versions"] == [
        {"effective_from": "2026-1-1", "formula": "base_amount"}
    ]


def test_auto_gate_last_day():
    spec = ProgramSpec.from_mapping(
        {
            "program": "us-ca/snap",
            "period": "2026-01",
            "outputs": ["widget_eligible"],
            "scope": {"federal": ["statutes/x/1"]},
            "transformations": [
                {
                    "pattern": "all_of",
                    "name": "widget_eligible",
                    "effective_from": FIRST,
                    "effective_to": LAST,
                    "entity": "Household",
                    "dtype": "Judgment",
                    "period": "Month",
                    "source": "us:statutes/x/1",
                    "conditions": ["widget_member_eligible"],
                }
            ],
            "auto_gate_outputs": ["widget_eligible"],
        }
    )
    target = "us:statutes/x/1"
    rules = [
        {
            "name": f"widget_{kind}_eligible",
            "kind": "derived",
            "versions": [{"formula": "true"}],
        }
        for kind in ("member", "income", "resource")
    ]
    corpus = CorpusState(
        modules={target: RuleSpecModule(target=target, payload={"rules": rules})},
        corpus_sha="auto-gate-fixture",
    )
    versions = {
        rule["name"]: rule["versions"][0]
        for rule in compose(spec, corpus).payload["rules"]
    }
    for name in ("widget_eligible_core", "widget_eligible"):
        assert versions[name]["effective_from"] == FIRST
        assert versions[name]["effective_to"] == LAST


def test_open_ended_bytes():
    root = Path(__file__).parent
    spec = load_spec(root / "fixtures" / "simple-benefit.yaml")
    program = compose(spec, CorpusState(corpus_sha="test-sha"))
    assert (
        program.source
        == (root / "golden" / "simple-benefit.rulespec.yaml").read_bytes()
    )


def _parameters(pattern):
    common = {"pattern": pattern, "name": "answer", "source": "fixture"}
    kinds = ["Person", "Household"]
    if pattern == "data_relation":
        return {**common, "arity": 2, "arguments": kinds}
    if pattern == "derived_relation":
        return {
            **common,
            "arity": 2,
            "effective_from": FIRST,
            "entity": "Household",
            "source_relation": "members",
            "member_relation": "included",
            "predicate": "eligible",
            "slot_entities": kinds,
            "current_slot": 1,
            "related_slot": 0,
        }
    return {
        **common,
        **DATED[pattern],
        "effective_from": FIRST,
        "effective_to": LAST,
        "entity": "Household",
        "period": "Month",
        "dtype": "Money",
        "unit": "USD",
    }


@pytest.mark.parametrize("pattern", PATTERNS)
def test_unknown_field(pattern):
    with pytest.raises(TransformationError, match=rf"{pattern}.*effective_too"):
        build_transformation(pattern, {**_parameters(pattern), "effective_too": None})


def test_unknown_fields_before_build():
    with pytest.raises(TransformationError, match="sum_terms.*zebra_a.*zebra_b"):
        build_transformation("sum_terms", {"zebra_b": 1, "zebra_a": 2})


@pytest.mark.parametrize(
    "pattern,key",
    [("derived_relation", "effective_to"), ("data_relation", "effective_from")],
)
def test_relation_dates(pattern, key):
    with pytest.raises(TransformationError, match=rf"{pattern}.*{key}"):
        build_transformation(pattern, {**_parameters(pattern), key: LAST})


class RecordingDict(dict):
    def __init__(self, values):
        super().__init__(values)
        self.read = set()

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.read.add(key)
        return super().__contains__(key)


@pytest.mark.parametrize("pattern", PATTERNS)
def test_fields_read(pattern):
    assert PATTERNS.keys() == PATTERN_FIELDS.keys()
    params = RecordingDict(_parameters(pattern))
    fields = PATTERN_FIELDS[pattern]
    assert params.keys() == fields
    rule = build_transformation(pattern, params)
    if pattern in {"all_of", "any_of", "any_related"}:
        assert rule["dtype"] == "Judgment"
        fields = fields - {"dtype"}
    assert params.read == fields


MODULE = """format: rulespec/v1
rules:
  - name: base_amount
    kind: derived
    entity: Household
    dtype: Money
    unit: USD
    period: Month
    source: fixture
    versions:
      - effective_from: '2026-01-01'
        formula: rent + 1
"""


def _request(mode, start, end):
    interval = {"start": start, "end": end}
    return {
        "mode": mode,
        "dataset": {
            "inputs": [
                {
                    "name": "us:policies/rent#input.rent",
                    "entity": "Household",
                    "entity_id": "h",
                    "interval": interval,
                    "value": {"kind": "decimal", "value": "11"},
                }
            ],
            "relations": [],
        },
        "queries": [
            {
                "entity_id": "h",
                "period": {"period_kind": "month", **interval},
                "outputs": ["answer"],
            }
        ],
    }


def test_engine_last_day(tmp_path):
    engine = os.environ.get("AXIOM_RULES_ENGINE_ROOT")
    if not engine:
        pytest.skip("AXIOM_RULES_ENGINE_ROOT is not set")

    def run(*args, request=None):
        return subprocess.run(
            ["cargo", "run", "--quiet", "--", *args],
            cwd=engine,
            input=json.dumps(request) if request else None,
            text=True,
            capture_output=True,
        )

    root = tmp_path / "rulespec-us"
    module = root / "us" / "policies" / "rent.yaml"
    module.parent.mkdir(parents=True)
    module.write_text(MODULE)
    corpus = load_corpus_from_roots([root], corpus_sha="hermetic")
    spec = ProgramSpec.from_mapping(
        {
            "program": "us/rent",
            "period": "2026-09",
            "scope": {"federal": ["policies/rent"]},
            "outputs": ["answer"],
            "transformations": [
                {
                    "pattern": "derived_formula",
                    "name": "answer",
                    "effective_from": FIRST,
                    "effective_to": LAST,
                    "unit": "USD",
                    "formula": "base_amount",
                }
            ],
        }
    )
    program = tmp_path / "composed.yaml"
    artifact = tmp_path / "compiled.json"
    program.write_bytes(compose(spec, corpus).source)
    compiled = run(
        "compile-composed",
        "--program",
        program,
        "--rulespec-root",
        root,
        "--output",
        artifact,
    )
    assert compiled.returncode == 0, compiled.stderr
    for mode in ("fast", "explain"):
        args = ("run-compiled", "--artifact", artifact)
        september = run(*args, request=_request(mode, "2026-09-01", LAST))
        assert september.returncode == 0, september.stderr
        answer = json.loads(september.stdout)["results"][0]["outputs"]["answer"]
        assert Decimal(answer["value"]["value"]) == 12, mode

        october = run(*args, request=_request(mode, "2026-10-01", "2026-10-31"))
        if october.returncode:
            assert october.returncode > 0 and not october.stdout.strip(), october
        else:
            for row in json.loads(october.stdout)["results"]:
                answer = row["outputs"].get("answer")
                assert answer is None or answer.get("value") is None, october.stdout
