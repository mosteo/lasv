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
