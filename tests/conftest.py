"""Shared fixtures: no alr, no network, no model."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))))

# pylint: disable=wrong-import-position
from lasv.context import LasvContext  # noqa: E402


@pytest.fixture
def context(tmp_path) -> LasvContext:
    """A fresh context saved under a temporary folder."""
    ctx = LasvContext(filename=str(tmp_path / "lasv.yaml"))
    ctx.load()
    return ctx


def write(path, text: str, encoding: str = "utf-8") -> str:
    """Create a file (and its folders) and return its path."""
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "w", encoding=encoding) as f:
        f.write(text)
    return str(path)


def release(tmp_path, version: str, units: dict[str, str]) -> str:
    """A release of crate "c" on disk with the given specs under src/."""
    rel = tmp_path / "releases" / "c" / f"c_{version}_abc"
    write(rel / "alire.toml", f'name = "c"\nversion = "{version}"\n')
    write(rel / "c.gpr", 'project C is for Source_Dirs use ("src");\n'
          'end C;\n')
    for name, text in units.items():
        write(rel / "src" / name, text)
    return str(rel)


# Specs of a two-release pair: A gains a procedure (the detector rules
# on it), B narrows a range (the detector abstains)
AB_OLD = {"a.ads": "package A is\n   procedure P;\nend A;\n",
          "b.ads": "package B is\n   type T is range 1 .. 9;\nend B;\n"}
AB_NEW = {"a.ads": "package A is\n   procedure P;\n   procedure Q;\n"
                   "end A;\n",
          "b.ads": "package B is\n   type T is range 1 .. 5;\nend B;\n"}


def use_releases(tmp_path, monkeypatch, old: dict[str, str],
                 new: dict[str, str]) -> None:
    """Releases 1.0.0 (old specs) and 1.1.0 (new specs) of crate c on
    disk, found by LASV without alr."""
    # pylint: disable=import-outside-toplevel
    from lasv import releases
    paths = {"1.0.0": release(tmp_path, "1.0.0", old),
             "1.1.0": release(tmp_path, "1.1.0", new)}
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
