"""Public Python API and its command-line wrapper (issue #5)."""

from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from test_jurisdiction_discovery import US_ONLY_CORPUS

import axiom_compose as api
from axiom_compose import cli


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
        assert callable(getattr(api, name)), name


def test_cached_corpus_survives_composition_in_either_order():
    corpus = api.with_corpus_index(
        api.CorpusState(modules=deepcopy(US_ONLY_CORPUS), corpus_sha="fixture-sha")
    )
    index = corpus.index
    assert isinstance(index, api.CorpusIndex)
    before = deepcopy(corpus)
    federal = api.ProgramSpec("us/child-benefit", "2026-01", ("child_benefit",))
    state = api.ProgramSpec("us-ny/child-benefit", "2026-01", ("child_benefit",))

    def compose(spec):
        program = api.compose(spec, corpus)
        assert corpus == before
        assert corpus.index is index
        assert program.target == f"{spec.program}/{spec.period}"
        assert program.payload["imports"] == ["us:statutes/benefit"]
        return program

    federal_first = compose(federal)
    state_second = compose(state)
    assert compose(state) == state_second
    assert compose(federal) == federal_first


def test_cli_delegates_to_library(monkeypatch, tmp_path, capsysbinary):
    monkeypatch.delenv("AXIOM_RULESPEC_REPO_ROOTS", raising=False)
    root = tmp_path / "rulespec-us"
    root.mkdir()
    path = Path(__file__).parent / "fixtures" / "simple-benefit.yaml"
    spec = api.load_spec(path)
    corpus = api.load_corpus_from_roots([root])
    expected = api.compose(spec, corpus)

    for name in ("load_spec", "load_corpus_from_roots", "compose"):
        function = getattr(api, name)
        assert getattr(cli, name) is function
        monkeypatch.setattr(cli, name, Mock(wraps=function))

    assert cli.main([str(path), "--rulespec-root", str(root)]) == 0
    cli.load_spec.assert_called_once_with(path)
    cli.load_corpus_from_roots.assert_called_once_with([root.resolve()])
    cli.compose.assert_called_once_with(spec, corpus)
    assert capsysbinary.readouterr().out == expected.source
