"""Public Python API and its command-line wrapper (issue #5)."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from inspect import Parameter, signature
from pathlib import Path

import pytest

import axiom_compose as api
from axiom_compose import cli, core


def _derived_module(target, name, formula, *, imports=()):
    return api.RuleSpecModule(
        target=target,
        imports=imports,
        payload={
            "rules": [
                {
                    "name": name,
                    "kind": "derived",
                    "versions": [{"effective_from": "2026-01-01", "formula": formula}],
                }
            ]
        },
    )


@pytest.fixture
def benefit_modules():
    return {
        "us:statutes/benefit": _derived_module(
            "us:statutes/benefit", "child_benefit", "100"
        ),
        "us:statutes/base": _derived_module("us:statutes/base", "base_amount", "200"),
        "us-ny:statutes/benefit": _derived_module(
            "us-ny:statutes/benefit",
            "child_benefit",
            "base_amount",
            imports=("us:statutes/base",),
        ),
    }


def _indexed_corpus(modules):
    return api.with_corpus_index(
        corpus_state=api.CorpusState(
            modules=deepcopy(modules), corpus_sha="fixture-sha"
        )
    )


class _ReadTrackingMapping(Mapping):
    def __init__(self, values):
        self._values = values
        self.reads = 0

    def __getitem__(self, key):
        self.reads += 1
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def test_public_exports():
    assert set(api.__all__) == {
        "ComposeError",
        "ComposeWarning",
        "CorpusState",
        "CorpusIndex",
        "ProgramSpec",
        "RuleSpecModule",
        "RunnableProgram",
        "compose",
        "load_corpus_from_roots",
        "load_spec",
        "with_corpus_index",
    }
    for name in api.__all__:
        assert hasattr(api, name), name
    assert (
        signature(api.load_corpus_from_roots).parameters["corpus_sha"].kind
        is Parameter.KEYWORD_ONLY
    )


@pytest.mark.parametrize(
    "order",
    [("federal", "state"), ("state", "federal")],
    ids=["federal-then-state", "state-then-federal"],
)
def test_cached_corpus_survives_composition_in_either_order(
    order, benefit_modules, monkeypatch
):
    cases = {
        "federal": (
            api.ProgramSpec("us/child-benefit", "2026-01", ("child_benefit",)),
            ["us:statutes/benefit"],
        ),
        "state": (
            api.ProgramSpec("us-ny/child-benefit", "2026-01", ("child_benefit",)),
            ["us-ny:statutes/benefit", "us:statutes/base"],
        ),
    }
    baselines = {}
    for name, (spec, imports) in cases.items():
        baseline = api.compose(spec=spec, corpus_state=_indexed_corpus(benefit_modules))
        assert baseline.target == f"{spec.program}/{spec.period}"
        assert baseline.payload["imports"] == imports
        assert b"fixture-sha" in baseline.source
        baselines[name] = baseline

    corpus = _indexed_corpus(benefit_modules)
    before = deepcopy(corpus)
    index = corpus.index
    assert index is not None
    producers = _ReadTrackingMapping(index.producers_by_name)
    corpus = replace(corpus, index=replace(index, producers_by_name=producers))

    def unexpected_rebuild(*args, **kwargs):
        pytest.fail("compose rebuilt an already indexed corpus")

    # Guard the index-building boundary and observe reads through the supplied index.
    monkeypatch.setattr(core, "build_corpus_index", unexpected_rebuild)

    for name in order:
        spec, imports = cases[name]
        reads_before = producers.reads
        program = api.compose(spec=spec, corpus_state=corpus)
        assert producers.reads > reads_before, (
            "compose did not consult the supplied index"
        )
        assert corpus == before
        assert program.target == baselines[name].target
        assert program.payload["imports"] == imports
        assert program.source == baselines[name].source


@pytest.mark.parametrize("with_root", [False, True], ids=["no-roots", "explicit-root"])
def test_cli_matches_direct_library_output(
    with_root, monkeypatch, tmp_path, capsysbinary
):
    monkeypatch.delenv("AXIOM_RULESPEC_REPO_ROOTS", raising=False)
    path = Path(__file__).parent / "fixtures" / "simple-benefit.yaml"
    args = [str(path)]
    corpus = api.CorpusState()
    if with_root:
        root = tmp_path / "rulespec-us"
        root.mkdir()
        args.extend(["--rulespec-root", str(root)])
        corpus = api.load_corpus_from_roots(roots=[root], corpus_sha=None)
        assert corpus.index is not None
    expected = api.compose(spec=api.load_spec(path=path), corpus_state=corpus)
    received = []

    def record_compose(spec, corpus_state):
        received.append(corpus_state)
        return api.compose(spec=spec, corpus_state=corpus_state)

    monkeypatch.setattr(cli, "compose", record_compose)
    assert cli.main(args) == 0
    assert received == [corpus]
    captured = capsysbinary.readouterr()
    assert captured.out == expected.source
    assert captured.err == b""


def test_cli_reports_library_error_for_missing_root(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("AXIOM_RULESPEC_REPO_ROOTS", raising=False)
    path = Path(__file__).parent / "fixtures" / "simple-benefit.yaml"
    root = (tmp_path / "rulespec-us").resolve()
    with pytest.raises(api.ComposeError) as error:
        api.load_corpus_from_roots(roots=[root])

    assert cli.main([str(path), "--rulespec-root", str(root)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(error.value) in captured.err
