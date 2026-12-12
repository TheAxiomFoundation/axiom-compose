import pytest

from axiom_compose.transformations import TransformationError, build_transformation


class CustomInt(int):
    pass


DATA = {"name": "members"}
DERIVED = {
    "name": "eligible_members",
    "source_relation": "members",
    "entity": "Group",
    "member_relation": "group_members",
    "slot_entities": ["Person", "Group"],
    "predicate": "eligible",
    "effective_from": "2026-01-01",
}
TABLE = {
    "name": "amount",
    "index": "size",
    "table": "amounts",
    "extension": "extra",
    "minimum_index": 1,
    "maximum_index": 8,
    "effective_from": "2026-01-01",
}


@pytest.mark.parametrize(
    "pattern,parameters,key",
    [
        ("derived_relation", DERIVED, "arity"),
        ("data_relation", DATA, "arity"),
        ("table_lookup_with_extension", TABLE, "minimum_index"),
        ("table_lookup_with_extension", TABLE, "maximum_index"),
    ],
)
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, "1", None])
def test_rejects_invalid_integer_parameter(pattern, parameters, key, value):
    message = rf"^{key} must be a positive integer$"
    with pytest.raises(TransformationError, match=message):
        build_transformation(pattern, {**parameters, key: value})


@pytest.mark.parametrize(
    "pattern,parameters", [("derived_relation", DERIVED), ("data_relation", DATA)]
)
@pytest.mark.parametrize("arity", [2, CustomInt(2)])
def test_preserves_positive_arity(pattern, parameters, arity):
    rule = build_transformation(pattern, {**parameters, "arity": arity})
    assert rule[pattern]["arity"] is arity


@pytest.mark.parametrize("integer", [int, CustomInt])
def test_accepts_positive_table_bounds(integer):
    parameters = {**TABLE, "minimum_index": integer(1), "maximum_index": integer(8)}
    rule = build_transformation("table_lookup_with_extension", parameters)
    formula = rule["versions"][0]["formula"]
    assert "amounts[max(min(size, 8), 1)]" in formula
    assert "max(size - 8, 0) * extra" in formula
