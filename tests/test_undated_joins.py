"""A join without ``effective_from`` applies on the days its inputs cover."""

import pytest
import yaml

from axiom_compose import (
    ComposeError,
    CorpusState,
    ProgramSpec,
    RuleSpecModule,
    compose,
    with_corpus_index,
)
from axiom_compose.transformations import TransformationError, build_transformation

MODULE = "us:policies/x/routes"


def _rule(name, *versions, kind="derived", dtype="Judgment"):
    """One corpus rule; a version is ``(start, end)`` or a bare start."""
    dated = []
    for version in versions:
        start, end = version if isinstance(version, tuple) else (version, None)
        entry = {"effective_from": start, "formula": f"has_{name}"}
        if end is not None:
            entry["effective_to"] = end
        dated.append(entry)
    return {"name": name, "kind": kind, "dtype": dtype, "versions": dated}


def _compose(rules, *joins, output="join", **spec):
    corpus = with_corpus_index(
        CorpusState(
            modules={MODULE: RuleSpecModule(target=MODULE, payload={"rules": rules})}
        )
    )
    program = ProgramSpec.from_mapping(
        {
            "program": "us/x",
            "period": "fy-2026",
            "outputs": [output],
            "scope": {"federal": ["policies/x/routes"]},
            "transformations": list(joins),
            **spec,
        }
    )
    payload = yaml.safe_load(compose(program, corpus).source)
    return {rule["name"]: rule for rule in payload["rules"]}


def _any_of(*conditions, name="join", **extra):
    return {
        "pattern": "any_of",
        "name": name,
        "dtype": "Judgment",
        "conditions": list(conditions),
        **extra,
    }


def _formula(formula, name="join", **extra):
    return {"pattern": "derived_formula", "name": name, "formula": formula, **extra}


def _days(rule):
    return [(v["effective_from"], v.get("effective_to")) for v in rule["versions"]]


def test_a_join_starts_with_its_latest_input():
    # The known-bad case: with the earlier start, the join would answer for
    # February 2026 from the old route alone, although the new route has no
    # rule yet.
    rules = [_rule("old_route", "2020-01-01"), _rule("new_route", "2026-03-01")]

    join = _compose(rules, _any_of("old_route", "new_route"))["join"]

    assert _days(join) == [("2026-03-01", None)]
    assert join["versions"][0]["formula"] == "old_route or new_route"


def test_a_join_with_one_input_takes_the_days_of_that_input():
    rules = [_rule("only_route", ("2024-10-01", "2025-09-30"))]

    join = _compose(rules, _any_of("only_route"))["join"]

    assert _days(join) == [("2024-10-01", "2025-09-30")]


def test_a_join_whose_inputs_never_overlap_is_refused():
    rules = [
        _rule("old_route", ("2020-01-01", "2024-12-31")),
        _rule("new_route", "2026-03-01"),
    ]

    with pytest.raises(ComposeError) as refusal:
        _compose(rules, _any_of("old_route", "new_route"))

    message = str(refusal.value)
    assert "'join'" in message
    assert "no day" in message
    assert "old_route (2020-01-01 to 2024-12-31)" in message
    assert "new_route (from 2026-03-01)" in message


def test_a_join_of_supplied_facts_only_sets_no_limit():
    # It renames or combines what the caller gives. The corpus writes a rule
    # without a start as 0001-01-01.
    rules = [_rule("first", "2020-01-01")]

    composed = _compose(
        rules,
        _formula("supplied_wages + supplied_rent", name="total"),
        _formula("total > 0 and first", dtype="Judgment"),
    )

    assert _days(composed["total"]) == [("0001-01-01", None)]
    assert _days(composed["join"]) == [("2020-01-01", None)]


def test_a_supplied_input_and_a_data_relation_set_no_limit():
    relation = {
        "name": "member_of_household",
        "kind": "data_relation",
        "data_relation": {"arity": 2, "arguments": ["Person", "Household"]},
    }
    rules = [_rule("old_route", "2020-01-01"), relation]

    join = _compose(
        rules,
        _formula(
            "count_where(member_of_household, supplied_flag) > 0 and old_route",
            dtype="Judgment",
        ),
    )["join"]

    assert _days(join) == [("2020-01-01", None)]


def test_joins_of_joins_are_resolved_in_any_order():
    rules = [
        _rule("first", "2020-01-01"),
        _rule("second", ("2021-01-01", "2027-06-30")),
        _rule("third", "2022-01-01"),
    ]

    composed = _compose(
        rules,
        _any_of("inner", "third"),
        _any_of("first", "second", name="inner"),
    )

    assert _days(composed["inner"]) == [("2021-01-01", "2027-06-30")]
    assert _days(composed["join"]) == [("2022-01-01", "2027-06-30")]


def test_a_stated_start_is_kept_and_limits_the_joins_that_read_it():
    rules = [_rule("first", "2020-01-01")]

    composed = _compose(
        rules,
        _any_of("first", name="inner", effective_from="2026-01-01"),
        _any_of("inner", "first"),
    )

    assert _days(composed["inner"]) == [("2026-01-01", None)]
    assert _days(composed["join"]) == [("2026-01-01", None)]


def test_a_gap_in_an_input_is_a_gap_in_the_join():
    rules = [
        _rule("first", ("2020-01-01", "2020-12-31"), "2022-01-01"),
        # Adjacent and overlapping versions leave no gap.
        _rule("second", ("2019-01-01", "2020-06-30"), "2020-07-01", "2021-01-01"),
    ]

    join = _compose(rules, _any_of("first", "second"))["join"]

    assert _days(join) == [("2020-01-01", "2020-12-31"), ("2022-01-01", None)]
    assert {v["formula"] for v in join["versions"]} == {"first or second"}


def test_a_parameter_table_limits_the_join():
    table = {
        "name": "limits",
        "kind": "parameter",
        "versions": [
            {"effective_from": "2024-10-01", "values": {1: 10}},
            {"effective_from": "2025-10-01", "values": {1: 11}},
        ],
    }

    join = _compose([table], _formula("limits[household_size]"))["join"]

    assert _days(join) == [("2024-10-01", None)]


def test_from_and_to_are_read_like_the_engine_reads_them():
    rule = {
        "name": "tariff",
        "kind": "derived",
        "versions": [{"from": "2024-01-01", "to": "2024-12-31", "formula": "1"}],
    }

    assert _days(_compose([rule], _formula("tariff + 1"))["join"]) == [
        ("2024-01-01", "2024-12-31")
    ]


@pytest.mark.parametrize(
    "formula",
    [
        'first and kind == "second"  # not second',
        "first# not second",
        r'first and kind == "a \" second"',
        "first and kind == 'second'",
        '"""reads second""" first',
    ],
)
def test_a_rule_name_in_a_text_value_or_a_comment_is_not_an_input(formula):
    rules = [_rule("first", "2020-01-01"), _rule("second", "2026-03-01")]

    join = _compose(rules, _formula(formula, dtype="Judgment"))["join"]

    assert _days(join) == [("2020-01-01", None)]


@pytest.mark.parametrize(
    "formula",
    [
        r'kind == "a\"" and second and other == "b"',
        'kind == "#" and second',
        "first and second",
    ],
)
def test_a_rule_name_after_a_text_value_is_an_input(formula):
    rules = [_rule("first", "2020-01-01"), _rule("second", "2026-03-01")]

    join = _compose(rules, _formula(formula, dtype="Judgment"))["join"]

    assert _days(join) == [("2026-03-01", None)]


def test_a_name_with_a_capital_letter_is_an_input():
    rules = [_rule("first", "2020-01-01"), _rule("paragraph_8B", "2026-03-01")]

    join = _compose(rules, _formula("first and paragraph_8B", dtype="Judgment"))["join"]

    assert _days(join) == [("2026-03-01", None)]


@pytest.mark.parametrize(
    "body",
    [
        {"versions": [{"formula": "1"}]},
        {"versions": [{"effective_from": "2026-13-01", "formula": "1"}]},
        {"formula": "1"},
    ],
)
def test_an_input_without_a_readable_start_is_refused(body):
    rules = [{"name": "first", "kind": "derived", **body}]

    with pytest.raises(ComposeError, match="'first'.*effective_from"):
        _compose(rules, _formula("first + 1"))


def test_joins_that_read_each_other_are_refused():
    rules = [_rule("first", "2020-01-01")]

    with pytest.raises(ComposeError, match="read each other"):
        _compose(
            rules, _any_of("other", "first"), _any_of("join", "first", name="other")
        )


MEMBERS = {
    "name": "member_of_household",
    "kind": "data_relation",
    "data_relation": {"arity": 2, "arguments": ["Person", "Household"]},
}
UNIT = {
    "pattern": "derived_relation",
    "name": "member_of_unit",
    "arity": 2,
    "source_relation": "member_of_household",
    "entity": "Unit",
    "member_relation": "member",
    "predicate": "member_counts",
    "slot_entities": ["Person", "Unit"],
}


def test_a_filtered_relation_takes_the_days_of_its_predicate():
    composed = _compose(
        [_rule("member_counts", "2025-10-01"), MEMBERS],
        UNIT,
        _formula("len(member_of_unit)"),
    )

    assert _days(composed["member_of_unit"]) == [("2025-10-01", None)]
    assert _days(composed["join"]) == [("2025-10-01", None)]


def test_a_filtered_relation_with_a_gap_is_refused():
    # The engine reads one version of a derived relation.
    gap = _rule("member_counts", ("2020-01-01", "2020-12-31"), "2022-01-01")

    with pytest.raises(ComposeError, match="'member_of_unit'.*has a gap"):
        _compose([gap, MEMBERS], UNIT, _formula("len(member_of_unit)"))


@pytest.mark.parametrize("other", [{}, {"effective_from": "2026-01-01"}])
def test_two_joins_with_one_name_are_refused_when_one_is_undated(other):
    with pytest.raises(ComposeError, match="two transformations are named 'join'"):
        _compose(
            [_rule("first", "2020-01-01")],
            _any_of("first"),
            _any_of("first", **other),
        )


def test_an_auto_gated_undated_output_takes_the_days_of_its_gates():
    rules = [
        _rule("x_base_eligible", "2020-01-01"),
        _rule("x_income_eligible", "2026-03-01"),
    ]

    composed = _compose(
        rules,
        _any_of("x_base_eligible", name="x_eligible"),
        output="x_eligible",
        auto_gate_outputs=["x_eligible"],
    )

    assert _days(composed["x_eligible_core"]) == [("2020-01-01", None)]
    assert _days(composed["x_eligible"]) == [("2026-03-01", None)]


@pytest.mark.parametrize("stated", ["", None])
def test_a_stated_but_empty_start_is_still_refused(stated):
    with pytest.raises(TransformationError, match="effective_from"):
        _compose(
            [_rule("first", "2020-01-01")], _any_of("first", effective_from=stated)
        )


def test_a_pattern_built_alone_still_needs_a_start():
    # Only ``compose`` sees the inputs, so only ``compose`` can find the days.
    with pytest.raises(TransformationError, match="effective_from"):
        build_transformation("any_of", {"name": "join", "conditions": ["first"]})
