"""The component matrix of the plan job comes from the real components.tsv."""

import json

import binaries_matrix
from conftest import ROOT


def test_the_matrix_lists_every_component(monkeypatch, tmp_path, capsys):
    """The exported matrix is exactly the names of src/components.tsv."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert binaries_matrix.main(["src"]) == 0
    names = json.loads(capsys.readouterr().out.removeprefix("matrix="))["component"]
    assert names == ["scx", "extest", "ghostty", "sunshine"]
    assert (tmp_path / "out").read_text().startswith("matrix=")
