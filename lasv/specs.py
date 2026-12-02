"""
Reading, normalizing and comparing the content of Ada package specs.
"""
import os
import re
from dataclasses import dataclass
from enum import Enum

from lasv.context import LasvContext, ChangeType, ChangeInfo
from lasv import llm
from lasv import colors

MAX_SPEC_BYTES = 64 * 1024


class SpecStatus(Enum):
    """How the comparison of one spec pair was settled."""
    IDENTICAL = "identical"      # byte-identical text
    COSMETIC = "cosmetic"        # differs only in comments/case/layout
    ADDED = "added"              # public spec only in the new release
    REMOVED = "removed"          # public spec only in the old release
    PRIVATE = "private"          # private package in both releases
    NO_MODEL = "no_model"        # content differs, but no model given
    TOO_LARGE = "too_large"      # changed, but above MAX_SPEC_BYTES
    SENT = "sent"                # changed, sent to the model
    SUSPECT = "suspect"          # sent, but the reply could not be parsed


@dataclass
class SpecComparisonResult:
    """Result of comparing two spec files."""
    has_major: bool
    has_minor: bool
    status: SpecStatus

    @property
    def sent_to_llm(self) -> bool:
        """True if the model was queried for this spec."""
        return self.status in (SpecStatus.SENT, SpecStatus.SUSPECT)


def read_spec(path: str) -> str:
    """
    Return the text of a spec file verbatim. Ada sources are often
    Latin-1 (GNAT's default), so fall back to it when UTF-8 fails;
    Latin-1 decodes any byte sequence.
    """
    with open(path, "rb") as f:
        raw = f.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _split_code_comment(line: str) -> tuple[str, str]:
    """
    Split a line into code and comment at the first "--" that is not
    inside a string or character literal.
    """
    i = 0
    in_string = False
    while i < len(line):
        c = line[i]
        if in_string:
            if c == '"':
                # "" is an escaped quote inside a string literal
                if i + 1 < len(line) and line[i + 1] == '"':
                    i += 2
                    continue
                in_string = False
        elif c == '"':
            in_string = True
        elif c == "'" and i + 2 < len(line) and line[i + 2] == "'":
            # Character literal such as '"' or '-': skip it whole
            i += 3
            continue
        elif c == "-" and line.startswith("--", i):
            return line[:i], line[i:]
        i += 1
    return line, ""


def strip_comments(text: str) -> str:
    """
    Remove comments, keeping every line (and line break) in place so that
    positions reported against the stripped text match the original.
    Trailing whitespace left behind is removed too.
    """
    lines = text.splitlines(keepends=True)
    out = []
    for line in lines:
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        code, _comment = _split_code_comment(body)
        out.append(code.rstrip() + ending)
    return "".join(out)


def _lower_outside_strings(code: str) -> str:
    """Lower-case Ada code except inside string and character literals."""
    out = []
    i = 0
    in_string = False
    while i < len(code):
        c = code[i]
        if in_string:
            out.append(c)
            if c == '"':
                if i + 1 < len(code) and code[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                in_string = False
        elif c == '"':
            in_string = True
            out.append(c)
        elif c == "'" and i + 2 < len(code) and code[i + 2] == "'":
            out.append(code[i:i + 3])
            i += 3
            continue
        else:
            out.append(c.lower())
        i += 1
    return "".join(out)


def cosmetic_key(text: str) -> str:
    """
    Normal form under which two specs are equal if they differ only in
    comments, identifier casing (Ada is case-insensitive) and layout.
    String and character literals keep their case.
    """
    code = _lower_outside_strings(strip_comments(text))
    return re.sub(r"\s+", " ", code).strip()


# One reported change, tolerating spacing and light markdown around the
# protocol "MAJOR (line, col): description"
CHANGE_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?\**(MAJOR|minor)\**\s*"
    r"\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*:\s*(.*)$")


def parse_reply(reply: str) -> tuple[list[tuple[str, int, int, str]], int]:
    """
    Parse a model reply into (severity, line, col, description) tuples.
    Also returns the number of non-empty lines that are neither a
    change nor the NONE token: unparsed text that may hide changes.
    """
    changes = []
    unparsed = 0
    for line in reply.splitlines():
        match = CHANGE_LINE.match(line)
        if match:
            severity, line_num, col_num, description = match.groups()
            changes.append((severity, int(line_num), int(col_num),
                            description.strip()))
        elif line.strip() and line.strip().upper() != "NONE":
            unparsed += 1
    return changes, unparsed


def _short_name(path: str) -> str:
    """Parent folder and file name, for console output."""
    return os.path.join(os.path.basename(os.path.dirname(path)),
                        os.path.basename(path))


def compare_spec_content(
    context: LasvContext,
    crate: str,
    version: str,
    analyzer: str,
    path1: str,
    path2: str,
) -> SpecComparisonResult:
    """
    Compare two existing spec files: settle identical and cosmetic-only
    pairs mechanically, otherwise ask the model (if any).

    :param analyzer: Key under which changes are stored.
    :param path1: Path to the old specification file.
    :param path2: Path to the new specification file.
    """
    old_text = read_spec(path1)
    new_text = read_spec(path2)

    if old_text == new_text:
        print(f"         Identical spec in {_short_name(path2)}")
        return SpecComparisonResult(False, False, SpecStatus.IDENTICAL)
    if cosmetic_key(old_text) == cosmetic_key(new_text):
        print(f"         Cosmetic-only changes in {_short_name(path2)}")
        return SpecComparisonResult(False, False, SpecStatus.COSMETIC)

    if not context.model:
        print(f"         Changed spec (not analyzed without a model) in "
              f"{_short_name(path2)}")
        return SpecComparisonResult(False, False, SpecStatus.NO_MODEL)

    old_code = strip_comments(old_text)
    new_code = strip_comments(new_text)
    if max(len(old_code), len(new_code)) > MAX_SPEC_BYTES:
        print(colors.yellow(
            f"         Skipping large changed spec (>64k): "
            f"{_short_name(path2)}"
        ))
        return SpecComparisonResult(False, False, SpecStatus.TOO_LARGE)

    context.check_budget()
    response, usage = llm.query_model(
        context.model, old_code, new_code, context.prompt_name,
        context.endpoint()
    )
    total_cost = context.record_query(crate, version, analyzer,
                                      os.path.basename(path2), usage,
                                      response)
    cost_text = ("instant cost: N/A" if usage.cost is None
                 else f"instant cost: ${usage.cost:.5f}")
    total_text = ("accumulated cost: N/A" if total_cost is None
                  else f"accumulated cost: ${total_cost:.5f}")
    print(colors.lilac(f"         {cost_text}, {total_text}"))

    changes, unparsed = parse_reply(response)
    if changes:
        print(f"         {_short_name(path2)}:")
    for severity_str, line_num, col_num, description in changes:
        severity = (ChangeType.MAJOR if severity_str == "MAJOR"
                    else ChangeType.MINOR)
        context.emit_change(
            crate, version, analyzer,
            ChangeInfo(severity, line_num, col_num, description,
                       path2, path1),
        )
    has_major = any(c[0] == "MAJOR" for c in changes)
    has_minor = any(c[0] == "minor" for c in changes)

    if usage.truncated:
        # Changes found so far stand, but others may be missing
        print(colors.yellow(f"         Truncated reply for "
                            f"{_short_name(path2)}"))
        return SpecComparisonResult(has_major, has_minor,
                                    SpecStatus.SUSPECT)
    if unparsed and not changes:
        print(colors.yellow(f"         Unparseable reply ({unparsed} "
                            f"lines) for {_short_name(path2)}"))
        return SpecComparisonResult(False, False, SpecStatus.SUSPECT)
    if not changes:
        print(f"         No semantic changes in {_short_name(path2)}")
    return SpecComparisonResult(has_major, has_minor, SpecStatus.SENT)
