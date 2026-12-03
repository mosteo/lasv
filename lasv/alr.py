"""
Running alr, the Alire command-line tool. Every call goes through run(),
which first checks once that the executable prints alr's output alone:
LASV reads that output (JSON, folder names), and anything else on
standard output, such as a line printed by a wrapper script, would be
misread silently.
"""
import functools
import json
import os
import subprocess
import sys
from typing import Callable

# Environment variable naming the alr executable (default: alr on PATH)
ALR_ENV = "LASV_ALR"


class AlrError(Exception):
    """alr cannot be used: missing, or its output is not alr's alone."""


class AlrFailed(AlrError):
    """An alr command failed (non-zero exit status)."""

    def __init__(self, message: str, output: str = "") -> None:
        super().__init__(message)
        self.output = output      # what the command printed on stdout


def executable() -> str:
    """The alr executable to run."""
    return os.environ.get(ALR_ENV) or "alr"


@functools.cache
def _checked(exe: str) -> str:
    """exe, once 'exe --version' prints a single 'alr ...' line."""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True,
                             text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise AlrError(f"cannot run {exe}: {e}") from e
    lines = out.strip().splitlines()
    if len(lines) != 1 or not lines[0].startswith("alr "):
        raise AlrError(
            f"'{exe} --version' printed {out!r}, not alr's output alone "
            f"(a wrapper script?): put the real alr first in PATH or set "
            f"{ALR_ENV} to it")
    return exe


def run(args: list[str]) -> str:
    """Standard output of 'alr ARGS'. Raises AlrFailed if it fails."""
    exe = _checked(executable())
    try:
        return subprocess.run([exe, *args], capture_output=True,
                              text=True, check=True).stdout
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "").strip()[:300]
        raise AlrFailed(f"alr {' '.join(args)}: {detail}",
                        e.stdout or "") from e


def run_json(args: list[str]) -> object | None:
    """Parsed JSON output of 'alr ARGS', or None if it prints nothing."""
    out = run(args)
    if not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise AlrError(f"alr {' '.join(args)}: not JSON: "
                       f"{out[:200]!r}") from e


def main_guard(main: Callable[[], None]) -> None:
    """Run a script's main; if alr cannot be used, say why and exit 1."""
    try:
        main()
    except AlrError as error:
        print(f"Error: {error}")
        sys.exit(1)
