"""
Reading, normalizing and comparing the content of Ada package specs.
"""
import json
import os
import re
from dataclasses import dataclass, replace
from enum import Enum

from lasv.context import LasvContext, ChangeType, ChangeInfo
from lasv import llm
from lasv import colors
from lasv import prompts

DETECTOR_ANALYZER = "lal"   # the rule-based detector's analyzer key


class SpecStatus(Enum):
    """How the comparison of one spec pair was settled."""
    IDENTICAL = "identical"      # byte-identical text
    COSMETIC = "cosmetic"        # differs only in comments/case/layout
    ADDED = "added"              # public spec only in the new release
    REMOVED = "removed"          # public spec only in the old release
    PRIVATE = "private"          # private package in both releases
    NO_MODEL = "no_model"        # content differs, but no model given
    TOO_LARGE = "too_large"      # changed, but does not fit the
                                 # model's context window
    SENT = "sent"                # changed, sent to the model
    SUSPECT = "suspect"          # sent, but the reply could not be parsed
    UNMATCHED = "unmatched"      # added/removed, but releases discovered
                                 # by incomparable methods (unreliable)
    RULED = "ruled"              # every difference ruled by the detector
    ABSTAINED = "abstained"      # the detector abstained on something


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


class ReplyError(ValueError):
    """A structured reply that does not match the schema."""


def close_json(text: str) -> str | None:
    """
    The text with its missing closing brackets appended, when that is
    its only defect: it ends right after a complete element (with "]" or
    "}"), no string is left open and the brackets it closes match. None
    otherwise, also when nothing is missing.
    """
    closers: list[str] = []
    in_string = escaped = False
    for c in text:
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
        elif c == '"':
            in_string = True
        elif c in "[{":
            closers.append("]" if c == "[" else "}")
        elif c in "]}":
            if not closers or closers.pop() != c:
                return None
    if in_string or not closers or not text.rstrip().endswith(("]", "}")):
        return None
    return text.rstrip() + "".join(reversed(closers))


def parse_json_reply(reply: str) -> tuple[list[tuple[str, int, int, str,
                                                       str, str]], bool]:
    """
    Parse and validate a structured reply into (severity, line, col,
    description, entity, category) tuples, plus whether the reply had
    to be repaired: some providers end the JSON before its last closing
    brackets (see close_json), which are then added. Raises ReplyError
    when the reply is not valid JSON otherwise or breaks the schema:
    providers may enforce the schema loosely, so it is checked here
    again.
    """
    text = reply.strip()
    if text.startswith("```"):
        # Tolerate a fenced block around the JSON
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    repaired = False
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        closed = close_json(text)
        if closed is None:
            raise ReplyError(f"invalid JSON: {e}") from e
        try:
            data = json.loads(closed)
        except json.JSONDecodeError:
            raise ReplyError(f"invalid JSON: {e}") from e
        repaired = True
    if not isinstance(data, dict) or not isinstance(data.get("changes"),
                                                    list):
        raise ReplyError("missing 'changes' list")
    result = []
    for item in data["changes"]:
        if not isinstance(item, dict):
            raise ReplyError("change is not an object")
        severity = item.get("severity")
        category = item.get("category")
        # Positions are only a convenience: missing ones default to 0
        line, col = item.get("line", 0), item.get("col", 0)
        if severity not in ("MAJOR", "minor"):
            raise ReplyError(f"bad severity {severity!r}")
        if category not in prompts.CATEGORIES:
            raise ReplyError(f"bad category {category!r}")
        if not isinstance(line, int) or not isinstance(col, int):
            raise ReplyError("line/col not integers")
        result.append((severity, line, col,
                       str(item.get("description", "")).strip(),
                       str(item.get("entity", "")).strip(), category))
    return result, repaired


def number_lines(text: str) -> str:
    """Prefix every line with its number, as "NNNN| "."""
    return "".join(f"{i:4d}| {line}" for i, line in
                   enumerate(text.splitlines(keepends=True), 1))


def model_input(prompt_name: str, old_text: str, new_text: str
                ) -> tuple[str, str]:
    """
    The two spec texts as a model receives them: comments stripped, and
    lines numbered for the structured prompts.
    """
    old_code, new_code = strip_comments(old_text), strip_comments(new_text)
    if prompt_name in prompts.JSON_PROMPTS:
        return number_lines(old_code), number_lines(new_code)
    return old_code, new_code


def tokens_over_budget(prompt_name: str, endpoint: llm.Endpoint,
                       old_code: str, new_code: str) -> int:
    """
    Estimated input tokens of a request, if they exceed what the model's
    context window allows (leaving room for the reply); else 0.
    """
    tokens = llm.estimate_tokens(prompt_name, old_code, new_code)
    return tokens if tokens > endpoint.input_budget() else 0


def _detect(old_text: str, new_text: str, path2: str):
    """The rule-based detector's ruling on a changed spec pair."""
    # Imported here so that Libadalang is only needed when used
    from lasv import detector  # pylint: disable=import-outside-toplevel
    return detector.detect(old_text, new_text, os.path.basename(path2))


def _record_detection(context: LasvContext, crate: str, version: str,
                      analyzer: str, path1: str, path2: str,
                      detection) -> SpecComparisonResult:
    """
    Record the detector's findings (sound: they always stand) and its
    abstentions under an analyzer; status ruled or abstained.
    """
    for change in detection.changes:
        context.emit_change(crate, version, analyzer, ChangeInfo(
            ChangeType.MAJOR if change.severity == "MAJOR"
            else ChangeType.MINOR,
            change.line, change.col, change.description, path2, path1,
            change.entity, change.category))
    has_major = any(c.severity == "MAJOR" for c in detection.changes)
    has_minor = any(c.severity == "minor" for c in detection.changes)
    if detection.abstained:
        print(f"         Detector abstained on {_short_name(path2)}: "
              f"{'; '.join(detection.abstained[:3])}")
        diag = context.get_diagnosis(crate, version, analyzer)
        if diag is not None:
            diag.setdefault('abstentions', {})[
                os.path.basename(path2)] = detection.abstained
        return SpecComparisonResult(has_major, has_minor,
                                    SpecStatus.ABSTAINED)
    return SpecComparisonResult(has_major, has_minor, SpecStatus.RULED)


# Library unit start after the context clause (generic, private, package,
# procedure, function), used to delimit the context clause
_UNIT_START = re.compile(
    r"\b(?:private\s+)?(?:generic|package|procedure|function)\b",
    re.IGNORECASE)


def context_clauses(text: str) -> set[str]:
    """
    Units named by the context clause of a spec, as "with:<name>" and
    "use:<name>" (lower-cased; limited/private with included). Those of
    a package spec also apply to its child units, which clients may
    write: removing one is not counted as an API change (codebook C4),
    but it is recorded.
    """
    code = re.sub(r'"[^"]*"', '""', strip_comments(text))
    # Hide "private" of "private with" (same length, offsets kept) so
    # that it is not taken for a private library unit
    masked = re.sub(r"\bprivate(?=\s+with\b)",
                    lambda m: " " * len(m.group(0)), code,
                    flags=re.IGNORECASE)
    start = _UNIT_START.search(masked)
    prelude = code[:start.start()] if start else code
    names: set[str] = set()
    for kind, body in re.findall(
            r"\b(?:limited\s+)?(?:private\s+)?(with|use(?:\s+type)?)"
            r"\s+([^;]+);", prelude, flags=re.IGNORECASE):
        tag = "with" if kind.lower() == "with" else "use"
        for name in body.split(","):
            name = " ".join(name.split()).lower()
            if name:
                names.add(f"{tag}:{name}")
    return names


def removed_context(old_text: str, new_text: str) -> list[str]:
    """Context clause entries present in OLD and gone in NEW."""
    return sorted(context_clauses(old_text) - context_clauses(new_text))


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
    removed = removed_context(old_text, new_text)
    diag = context.get_diagnosis(crate, version, analyzer)
    if removed and diag is not None:
        # Not an API change (codebook C4), but reported: child units
        # written by clients inherit the parent spec's context clause
        diag.setdefault('context_removed', {})[
            os.path.basename(path2)] = removed
    if cosmetic_key(old_text) == cosmetic_key(new_text):
        print(f"         Cosmetic-only changes in {_short_name(path2)}")
        return SpecComparisonResult(False, False, SpecStatus.COSMETIC)

    if analyzer == DETECTOR_ANALYZER:
        return _record_detection(context, crate, version, analyzer,
                                 path1, path2,
                                 _detect(old_text, new_text, path2))
    if not context.model:
        print(f"         Changed spec (not analyzed without a model) in "
              f"{_short_name(path2)}")
        return SpecComparisonResult(False, False, SpecStatus.NO_MODEL)
    if not context.hybrid:
        return _ask_model(context, crate, version, analyzer, path1, path2,
                          old_text, new_text)
    # Hybrid: the detector's findings are sound and always kept; the
    # model is only asked when they do not decide the spec already
    detection = _detect(old_text, new_text, path2)
    if detection.decisive:
        return _record_detection(context, crate, version, analyzer,
                                 path1, path2, detection)
    ruling = _record_detection(context, crate, version, analyzer, path1,
                               path2, replace(detection, abstained=[]))
    result = _ask_model(context, crate, version, analyzer, path1, path2,
                        old_text, new_text,
                        {(c.severity, c.entity.lower())
                         for c in detection.changes})
    return SpecComparisonResult(result.has_major or ruling.has_major,
                                result.has_minor or ruling.has_minor,
                                result.status)


def _too_large(context: LasvContext, crate: str, version: str,
               analyzer: str, path2: str, why: str) -> SpecComparisonResult:
    """Record a changed spec that does not fit the model's context."""
    print(colors.yellow(f"         Skipping changed spec too large for "
                        f"the model: {_short_name(path2)} ({why})"))
    diag = context.get_diagnosis(crate, version, analyzer)
    if diag is not None:
        diag.setdefault('too_large', {})[os.path.basename(path2)] = why
    return SpecComparisonResult(False, False, SpecStatus.TOO_LARGE)


def _ask_model(context: LasvContext, crate: str, version: str,
               analyzer: str, path1: str, path2: str, old_text: str,
               new_text: str,
               known: set[tuple[str, str]] | None = None
               ) -> SpecComparisonResult:
    """
    Query the model on a changed spec pair and record its changes,
    except those already recorded as known (severity, lower-case
    entity) by the detector in hybrid mode.
    """
    old_code, new_code = model_input(context.prompt_name, old_text,
                                     new_text)
    endpoint = context.endpoint()
    excess = tokens_over_budget(context.prompt_name, endpoint, old_code,
                                new_code)
    if excess:
        return _too_large(context, crate, version, analyzer, path2,
                          f"~{excess} tokens, budget "
                          f"{endpoint.input_budget()}")

    structured = context.prompt_name in prompts.JSON_PROMPTS

    # Structured replies that break the schema are retried once
    attempts = 2 if structured else 1
    for attempt in range(attempts):
        context.check_budget()
        try:
            response, usage = llm.query_model(
                context.model, old_code, new_code, context.prompt_name,
                endpoint)
        except llm.ContextTooLong as e:
            return _too_large(context, crate, version, analyzer, path2,
                              str(e))
        total_cost = context.record_query(crate, version, analyzer,
                                          os.path.basename(path2), usage,
                                          response)
        cost_text = ("instant cost: N/A" if usage.cost is None
                     else f"instant cost: ${usage.cost:.5f}")
        total_text = ("accumulated cost: N/A" if total_cost is None
                      else f"accumulated cost: ${total_cost:.5f}")
        print(colors.lilac(f"         {cost_text}, {total_text}"))
        if not response.strip():
            # No answer at all is never "no changes". Cut or filtered
            # replies would be cut or filtered again: no retry for them
            print(colors.yellow(f"         Empty reply for "
                                f"{_short_name(path2)} (finish reason "
                                f"{usage.finish_reason})"))
            if usage.finish_reason != "stop" or attempt == attempts - 1:
                return SpecComparisonResult(False, False,
                                            SpecStatus.SUSPECT)
            continue
        if not structured:
            parsed, unparsed = parse_reply(response)
            changes = [(sev, ln, col, desc, "", "")
                       for sev, ln, col, desc in parsed]
            break
        try:
            changes, repaired = parse_json_reply(response)
            unparsed = 0
            if repaired:
                print(colors.yellow(f"         Reply for "
                                    f"{_short_name(path2)} lacked closing "
                                    "brackets; completed"))
                diag = context.get_diagnosis(crate, version, analyzer)
                if diag is not None:
                    diag['queries'][-1]['repaired'] = True
                    diag['replies_repaired'] = \
                        diag.get('replies_repaired', 0) + 1
            break
        except ReplyError as e:
            print(colors.yellow(f"         Invalid structured reply for "
                                f"{_short_name(path2)}: {e}"))
            if attempt == attempts - 1:
                return SpecComparisonResult(False, False,
                                            SpecStatus.SUSPECT)

    changes = [c for c in changes
               if (c[0], c[4].lower()) not in (known or set())]
    if changes:
        print(f"         {_short_name(path2)}:")
    for sev, line_num, col_num, desc, entity, category in changes:
        context.emit_change(
            crate, version, analyzer,
            ChangeInfo(ChangeType.MAJOR if sev == "MAJOR"
                       else ChangeType.MINOR,
                       line_num, col_num, desc, path2, path1,
                       entity, category),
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
        print(f"         No {'further ' if known else ''}semantic changes "
              f"in {_short_name(path2)}")
    return SpecComparisonResult(has_major, has_minor, SpecStatus.SENT)
