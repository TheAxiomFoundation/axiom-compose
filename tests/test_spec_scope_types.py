import pytest
import yaml

from axiom_compose.spec import ProgramSpec, SpecError, load_spec


@pytest.fixture(params=["mapping", "yaml"])
def parse_spec(request, tmp_path):
    def parse(**fields):
        raw = {
            "program": "us/example",
            "period": "2026-01",
            "outputs": ["benefit"],
            **fields,
        }
        if request.param == "mapping":
            return ProgramSpec.from_mapping(raw)
        path = tmp_path / "spec.yaml"
        path.write_text(yaml.safe_dump(raw))
        return load_spec(path)

    return parse


@pytest.mark.parametrize("scope", [False, 0, "", [], True, 1, "us", ["us"]])
def test_rejects_non_mapping_scope(parse_spec, scope):
    with pytest.raises(SpecError, match="^scope must be a mapping$"):
        parse_spec(scope=scope)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, {}),
        ({"scope": None}, {}),
        ({"scope": {}}, {}),
        (
            {"scope": {"jurisdictions": [" us-or ", "us"]}},
            {"jurisdictions": ("us-or", "us")},
        ),
    ],
)
def test_scope_round_trip(parse_spec, fields, expected):
    spec = parse_spec(**fields)
    assert spec.scope == expected
    assert ProgramSpec.from_mapping(spec.to_mapping()) == spec
