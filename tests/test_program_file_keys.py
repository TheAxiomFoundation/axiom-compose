from pathlib import Path

import pytest
import yaml

from axiom_compose import spec
from axiom_compose.spec import ProgramSpec, SpecError, load_spec

HEADER = "program: toy\nperiod: spring\noutputs: [score]\n"
STEP = "transformations:\n  - pattern: toy\n"


def write_program(tmp_path, text):
    path = tmp_path / "toy.yaml"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "body,key,first,second",
    [
        ("outputs: [other]", "outputs", 3, 4),
        ("transformations: []\ntransformations: []", "transformations", 4, 5),
        ("scope:\n  local: [a]\n  local: [b]", "local", 5, 6),
        (STEP + "    params:\n      size: 1\n      size: 2", "size", 7, 8),
        (STEP + '    name: a\n    "name": b', "name", 6, 7),
        (STEP + "    params: {1: a, 01: b}", "1", 6, 6),
        (STEP + "    label: &alias name\n    *alias : b\n    name: c", "name", 7, 8),
        (STEP + "    <<: &base\n      size: 1\n      size: 2", "size", 7, 8),
        ("scope:\n  local: [a]\n  local: [b]\noutputs: [b]", "local", 5, 6),
    ],
)
def test_duplicate(tmp_path, body, key, first, second):
    with pytest.raises(SpecError) as error:
        load_spec(write_program(tmp_path, HEADER + body))
    assert str(error.value) == (
        f"{key} stands twice in one mapping, on lines {first} and {second}; write it once"
    )


@pytest.mark.parametrize("day", ["2030-01-01", "2030-01-02"])
def test_duplicate_day(tmp_path, day):
    body = STEP + f"    effective_to: 2030-01-01\n    effective_to: {day}\n"
    with pytest.raises(SpecError) as error:
        load_spec(write_program(tmp_path, HEADER + body))
    assert str(error.value) == (
        "effective_to stands twice in one mapping, on lines 6 and 7; write it once"
    )


def test_separate_steps(tmp_path):
    body = STEP + "    name: a\n  - pattern: toy\n    name: b"
    steps = load_spec(write_program(tmp_path, HEADER + body)).transformations
    assert [step.parameters["name"] for step in steps] == ["a", "b"]


def parameters(tmp_path, body):
    return (
        load_spec(write_program(tmp_path, HEADER + STEP + body))
        .transformations[0]
        .parameters
    )


def test_override(tmp_path):
    params = parameters(
        tmp_path, "    base: &base {size: 1}\n    <<: *base\n    size: 2"
    )
    assert params["size"] == 2


def test_nested_override(tmp_path):
    params = parameters(
        tmp_path,
        """\
    nested:
      base: &base
        <<: {size: 1, color: blue}
        size: 2
    <<: *base
    size: 3
""",
    )
    assert params["nested"]["base"] == {"size": 2, "color": "blue"}
    assert (params["size"], params["color"]) == (3, "blue")


def test_two_merges(tmp_path):
    params = parameters(tmp_path, "    <<: {size: 1}\n    <<: {color: blue}")
    assert params == {"size": 1, "color": "blue"}


def test_recursive_anchor(tmp_path):
    loop = parameters(tmp_path, "    loop: &loop {self: *loop}")["loop"]
    assert loop["self"] is loop


def test_visit_once(tmp_path, monkeypatch):
    body = "    item0: &a0 {}\n" + "".join(
        f"    item{i}: &a{i} {{left: *a{i - 1}, right: *a{i - 1}}}\n"
        for i in range(1, 20)
    )
    walk = spec._walk_nodes
    visited = set()

    def counted(root):
        for node in walk(root):
            assert node not in visited
            visited.add(node)
            yield node

    monkeypatch.setattr(spec, "_walk_nodes", counted)
    parameters(tmp_path, body)
    starts = (yaml.ScalarEvent, yaml.MappingStartEvent, yaml.SequenceStartEvent)
    assert len(visited) == sum(
        isinstance(event, starts) for event in yaml.parse(HEADER + STEP + body)
    )


@pytest.mark.parametrize(
    "text", ["bad: [", "? [a, b]\n: x", "? {a: b}\n: x", "---\na\n---\nb", "", "[a]"]
)
def test_existing_errors(tmp_path, text):
    with pytest.raises((yaml.YAMLError, SpecError)) as old:
        payload = yaml.safe_load(text) or {}
        if not isinstance(payload, dict):
            raise SpecError("spec root must be a mapping")
        ProgramSpec.from_mapping(payload)
    with pytest.raises(type(old.value)) as new:
        load_spec(write_program(tmp_path, text))
    assert type(new.value) is type(old.value)
    assert str(new.value) == str(old.value)


def test_equals(tmp_path):
    assert parameters(tmp_path, "    =: toy") == {"=": "toy"}


@pytest.mark.parametrize(
    "path", sorted(Path(__file__).with_name("fixtures").glob("*.yaml"))
)
def test_fixture(path):
    assert load_spec(path) == ProgramSpec.from_mapping(yaml.safe_load(path.read_text()))
