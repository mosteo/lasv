"""Running alr: its output must be alr's alone, failures never pass."""
# pylint: disable=missing-function-docstring
import subprocess

import pytest

from lasv import alr, releases


def _fake(monkeypatch, version_out: str, out: str = "", code: int = 0):
    def run(cmd, **_kwargs):
        stdout = version_out if cmd[1:] == ["--version"] else out
        if code and cmd[1:] != ["--version"]:
            raise subprocess.CalledProcessError(code, cmd, stdout, "boom")
        return subprocess.CompletedProcess(cmd, 0, stdout, "")
    monkeypatch.setattr(alr.subprocess, "run", run)
    alr._checked.cache_clear()  # pylint: disable=protected-access


def test_a_wrapper_printing_extra_lines_is_refused(monkeypatch):
    _fake(monkeypatch, "Using /x/alr to run alr...\nalr 3.0.0\n")
    with pytest.raises(alr.AlrError, match="wrapper"):
        alr.run(["show", "x"])


def test_no_match_is_none_and_failure_raises(monkeypatch):
    _fake(monkeypatch, "alr 3.0.0\n", out="")
    assert releases.show_release("c<1.0.0") is None
    _fake(monkeypatch, "alr 3.0.0\n", out="", code=1)
    with pytest.raises(alr.AlrFailed):
        releases.show_release("c")
    with pytest.raises(alr.AlrFailed):     # never "no executables"
        releases.declares_executables("c")


def test_dirname_is_alr_output(monkeypatch):
    _fake(monkeypatch, "alr 3.0.0\n", out="c_1.0.0_abcdef12\n")
    assert releases.get_release_path("c", "1.0.0").endswith(
        "c_1.0.0_abcdef12")
