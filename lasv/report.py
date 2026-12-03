"""
Results for human review: an .xlsx workbook (pairs, diagnoses, specs and
changes, filterable) whose spec rows link to one static HTML page per
changed spec, with the old/new diff side by side and every analyzer's
findings shown at their lines. Read-only over a LASV context.
"""
import datetime
import difflib
import html
import os
import re
from dataclasses import dataclass, field

import semver

from lasv.context import (BumpType, Compliance, _detect_version_bump,
                          lasv_version)
from lasv.releases import FILES_ANALYZER
from lasv.specs import DETECTOR_ANALYZER, SpecStatus, read_spec

CONTEXT_LINES = 3        # unchanged lines kept around each change
NO_STATUS = "-"          # spec not reached by an analyzer (early stop)
SIMILAR = 0.6            # paired lines this similar get inline marks


@dataclass
class Finding:
    """One change reported by one analyzer on one spec."""
    analyzer: str
    severity: str
    line: int
    col: int
    category: str
    entity: str
    description: str
    where: str = ""     # "old" or "new" when known (human labels)

    @property
    def side(self) -> str:
        """File the line refers to: removals point into OLD."""
        if self.where:
            return self.where
        return "old" if self.category == "declaration_removed" else "new"


@dataclass
class SpecView:
    """A changed spec of a pair, as seen by all its analyzers."""
    unit: str
    old: str | None
    new: str | None
    status: dict[str, str] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    abstentions: dict[str, list[str]] = field(default_factory=dict)
    replies: dict[str, list[str]] = field(default_factory=dict)
    context_removed: list[str] = field(default_factory=list)

    @property
    def basename(self) -> str:
        """File name of the spec (new release, else old)."""
        return os.path.basename(self.new or self.old or self.unit)


@dataclass
class PairView:
    """A release pair with the diagnoses of all analyzers."""
    crate: str
    old: str
    new: str
    diagnoses: dict[str, dict]
    specs: dict[str, SpecView] = field(default_factory=dict)

    @property
    def bump(self) -> str:
        """Bump type of the pair (Alire's caret rule for 0.x)."""
        try:
            return _detect_version_bump(semver.Version.parse(self.old),
                                        semver.Version.parse(self.new)
                                        ).value
        except ValueError:
            return BumpType.NONE.value

    @property
    def folder(self) -> str:
        """Folder of the pair's diff pages, relative to the report."""
        return os.path.join("diffs", safe_name(self.crate),
                            safe_name(f"{self.old}_{self.new}"))

    def diff_page(self, spec: SpecView) -> str:
        """Diff page of a spec, relative to the report folder."""
        return os.path.join(self.folder, f"{safe_name(spec.unit)}.html")


def safe_name(text: str) -> str:
    """A string usable as a file name."""
    return re.sub(r"[^\w.+-]", "_", text)


def analyzer_order(key: str) -> tuple[int, str]:
    """Files analyzer first, then the detector, then models by name."""
    rank = {FILES_ANALYZER: 0, DETECTOR_ANALYZER: 1}
    return rank.get(key, 2), key


def _from_version(diagnosis: dict, release: dict) -> str | None:
    """Previous release a diagnosis was made against."""
    return ((diagnosis.get("run") or {}).get("from_version")
            or (release.get("diagnosis") or {}).get("from_version"))


def _matches(change: dict, spec: SpecView) -> bool:
    """True if a stored change belongs to a spec."""
    return bool((change.get("filename") and change["filename"] == spec.new)
                or (change.get("old_filename")
                    and change["old_filename"] == spec.old))


def _add_spec_findings(pair: PairView, analyzer: str,
                       diagnosis: dict) -> None:
    """Attach one diagnosis' per-spec data to the pair's specs."""
    for unit, record in (diagnosis.get("specs") or {}).items():
        spec = pair.specs.setdefault(
            unit, SpecView(unit, record.get("old"), record.get("new")))
        spec.status[analyzer] = record.get("status", "")
        base = spec.basename
        if base in (diagnosis.get("abstentions") or {}):
            spec.abstentions[analyzer] = diagnosis["abstentions"][base]
        removed = (diagnosis.get("context_removed") or {}).get(base)
        if removed:
            spec.context_removed = removed
        replies = [q.get("reply", "") for q in diagnosis.get("queries", [])
                   if q.get("spec") == base]
        if replies:
            spec.replies[analyzer] = replies
        for change in diagnosis.get("changes") or []:
            if _matches(change, spec):
                spec.findings.append(Finding(
                    analyzer, change.get("severity", ""),
                    int(change.get("line", 0)), int(change.get("col", 0)),
                    change.get("category", ""), change.get("entity", ""),
                    change.get("description", "")))


def collect(data: dict, crates: list[str] | None = None
            ) -> list[PairView]:
    """
    All diagnosed pairs of a context, sorted by crate and version. A
    release diagnosed against two previous releases (the index changed)
    gives two pairs.
    """
    pairs: dict[tuple[str, str, str], PairView] = {}
    for crate, crate_data in sorted((data.get("crates") or {}).items()):
        if crates and crate not in crates:
            continue
        releases = (crate_data or {}).get("releases") or {}
        for version, release in releases.items():
            if not isinstance(release, dict):
                continue
            for analyzer, diag in (release.get("diagnosis") or {}).items():
                if not isinstance(diag, dict) or "compliant" not in diag:
                    continue
                old = _from_version(diag, release)
                if old is None:
                    continue
                key = (crate, old, version)
                pair = pairs.setdefault(
                    key, PairView(crate, old, version, {}))
                pair.diagnoses[analyzer] = diag
    result = sorted(pairs.values(), key=_pair_sort_key)
    for pair in result:
        for analyzer in sorted(pair.diagnoses, key=analyzer_order):
            _add_spec_findings(pair, analyzer, pair.diagnoses[analyzer])
    return result


def _pair_sort_key(pair: PairView) -> tuple:
    """Crate, then new version in SemVer order."""
    try:
        version: tuple = (0, semver.Version.parse(pair.new))
    except ValueError:
        version = (1, pair.new)
    return pair.crate, version


def analyzers_of(pairs: list[PairView]) -> list[str]:
    """Every analyzer that diagnosed some pair, in display order."""
    keys = {a for p in pairs for a in p.diagnoses}
    return sorted(keys, key=analyzer_order)


# ----------------------------------------------------------------------
# Side-by-side diff pages

@dataclass
class DiffRow:
    """One row of a side-by-side diff; numbers are 1-based, 0 = none."""
    tag: str            # equal, replace, delete, insert, skip
    old_no: int = 0
    old_text: str = ""
    new_no: int = 0
    new_text: str = ""


def diff_rows(old_lines: list[str], new_lines: list[str]) -> list[DiffRow]:
    """Align two files line by line, changed blocks paired in order."""
    rows = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines,
                                      autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            rows += [DiffRow(tag, i1 + k + 1, old_lines[i1 + k],
                             j1 + k + 1, new_lines[j1 + k])
                     for k in range(i2 - i1)]
            continue
        for k in range(max(i2 - i1, j2 - j1)):
            row = DiffRow(tag)
            if i1 + k < i2:
                row.old_no, row.old_text = i1 + k + 1, old_lines[i1 + k]
            if j1 + k < j2:
                row.new_no, row.new_text = j1 + k + 1, new_lines[j1 + k]
            if tag == "replace":
                # A replace block may pair a line with nothing
                row.tag = ("replace" if row.old_no and row.new_no
                           else "delete" if row.old_no else "insert")
            rows.append(row)
    return rows


def collapse(rows: list[DiffRow], keep: set[tuple[str, int]],
             context: int = CONTEXT_LINES) -> list[DiffRow]:
    """
    Replace long runs of unchanged rows by a "skip" row, keeping some
    context around changes and every row with a finding (keep holds
    (side, line) pairs).
    """
    visible = [False] * len(rows)
    for i, row in enumerate(rows):
        if row.tag != "equal" or ("old", row.old_no) in keep \
                or ("new", row.new_no) in keep:
            for j in range(max(0, i - context),
                           min(len(rows), i + context + 1)):
                visible[j] = True
    result: list[DiffRow] = []
    hidden = 0
    for row, show in zip(rows, visible):
        if show:
            if hidden:
                result.append(DiffRow("skip", hidden))
                hidden = 0
            result.append(row)
        else:
            hidden += 1
    if hidden:
        result.append(DiffRow("skip", hidden))
    return result


def _tokens(line: str) -> list[str]:
    """Words, runs of blanks and single symbols of a line."""
    return re.findall(r"\w+|\s+|[^\w\s]", line)


def _highlight(a: str, b: str) -> tuple[str, str]:
    """HTML of two changed lines with their differing words marked."""
    out_a, out_b = [], []
    ta, tb = _tokens(a), _tokens(b)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, ta, tb, autojunk=False).get_opcodes():
        sa = html.escape("".join(ta[i1:i2]))
        sb = html.escape("".join(tb[j1:j2]))
        if tag == "equal":
            out_a.append(sa)
            out_b.append(sb)
        else:
            out_a.append(f'<span class="hl">{sa}</span>' if sa else "")
            out_b.append(f'<span class="hl">{sb}</span>' if sb else "")
    return "".join(out_a), "".join(out_b)


PAGE_STYLE = """
body { font-family: sans-serif; margin: 1em; }
h1 { font-size: 1.2em; } h2 { font-size: 1em; margin-top: 1.5em; }
table.meta td { padding: 0 1em 0 0; vertical-align: top; }
table.findings { border-collapse: collapse; }
table.findings td, table.findings th { border: 1px solid #ccc;
  padding: 2px 6px; vertical-align: top; }
table.diff { border-collapse: collapse; width: 100%;
  font-family: monospace; font-size: 13px; table-layout: fixed; }
table.diff td { white-space: pre-wrap; word-break: break-all;
  padding: 0 4px; vertical-align: top; }
td.no { width: 3.5em; text-align: right; color: #888;
  background: #f4f4f4; }
tr.delete td.o, tr.replace td.o { background: #fdd; }
tr.insert td.n, tr.replace td.n { background: #dfd; }
span.hl { background: #fa6; }
tr.skip td { background: #eef; color: #557; text-align: center; }
tr.note td { font-family: sans-serif; font-size: 12px;
  padding: 2px 8px; }
tr.note.MAJOR td { background: #fbb; } tr.note.minor td {
  background: #ffe9a8; }
.MAJOR { color: #a00; font-weight: bold; } .minor { color: #850; }
pre.reply { background: #f6f6f6; padding: 4px; white-space: pre-wrap; }
"""


def _note_rows(findings: list[Finding], side: str, line: int) -> str:
    """Annotation rows for the findings anchored at one line."""
    out = []
    for f in findings:
        if f.side == side and f.line == line:
            out.append(
                f'<tr class="note {html.escape(f.severity)}"><td></td>'
                f'<td colspan="3">{html.escape(f.analyzer)}: '
                f'<b>{html.escape(f.severity)}</b> '
                f'[{html.escape(f.category)}] '
                f'{html.escape(f.entity)} — '
                f'{html.escape(f.description)}</td></tr>')
    return "".join(out)


def _diff_table(rows: list[DiffRow], findings: list[Finding]) -> str:
    """HTML table of a collapsed side-by-side diff with annotations."""
    out = ['<table class="diff"><colgroup><col style="width:3.5em">'
           '<col><col style="width:3.5em"><col></colgroup>']
    for row in rows:
        if row.tag == "skip":
            out.append(f'<tr class="skip"><td colspan="4">… {row.old_no} '
                       'unchanged lines …</td></tr>')
            continue
        if row.tag == "replace" and difflib.SequenceMatcher(
                None, row.old_text, row.new_text).ratio() >= SIMILAR:
            old_html, new_html = _highlight(row.old_text, row.new_text)
        else:
            old_html = html.escape(row.old_text)
            new_html = html.escape(row.new_text)
        out.append(
            f'<tr class="{row.tag}">'
            f'<td class="no">{row.old_no or ""}</td>'
            f'<td class="o">{old_html}</td>'
            f'<td class="no">{row.new_no or ""}</td>'
            f'<td class="n">{new_html}</td></tr>')
        if row.old_no:
            out.append(_note_rows(findings, "old", row.old_no))
        if row.new_no:
            out.append(_note_rows(findings, "new", row.new_no))
    out.append("</table>")
    return "".join(out)


def _lines(path: str | None) -> tuple[list[str], str]:
    """Lines of a spec file and a note when it cannot be shown."""
    if path is None:
        return [], "absent"
    try:
        return read_spec(path).splitlines(), ""
    except OSError as e:
        return [], f"not readable: {e}"


def _findings_table(findings: list[Finding]) -> str:
    """HTML table listing findings (file-level ones included)."""
    if not findings:
        return "<p>No findings.</p>"
    out = ['<table class="findings"><tr><th>Analyzer</th><th>Severity'
           '</th><th>Category</th><th>Entity</th><th>Line</th>'
           '<th>Description</th></tr>']
    for f in findings:
        where = f"{f.line} ({f.side})" if f.line else "file"
        out.append(
            f'<tr><td>{html.escape(f.analyzer)}</td>'
            f'<td class="{html.escape(f.severity)}">'
            f'{html.escape(f.severity)}</td>'
            f'<td>{html.escape(f.category)}</td>'
            f'<td>{html.escape(f.entity)}</td><td>{where}</td>'
            f'<td>{html.escape(f.description)}</td></tr>')
    out.append("</table>")
    return "".join(out)


def render_page(title: str, meta: list[tuple[str, str]],
                old_path: str | None, new_path: str | None,
                findings: list[Finding] | None = None,
                notes: str = "") -> str:
    """
    A self-contained HTML page with the side-by-side diff of two specs.
    Without findings (None) the page is blind: no analyzer output, and
    no file paths, whose folder names give the versions away.
    """
    old_lines, old_note = _lines(old_path)
    new_lines, new_note = _lines(new_path)
    shown = findings or []
    keep = {(f.side, f.line) for f in shown if f.line}
    rows = collapse(diff_rows(old_lines, new_lines), keep)
    meta_html = "".join(f"<tr><td><b>{html.escape(k)}</b></td>"
                        f"<td>{html.escape(v)}</td></tr>" for k, v in meta)
    parts = [f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
             f"<title>{html.escape(title)}</title>"
             f"<style>{PAGE_STYLE}</style></head><body>"
             f"<h1>{html.escape(title)}</h1>"
             f'<table class="meta">{meta_html}']
    for side, path, note in (("OLD", old_path, old_note),
                             ("NEW", new_path, new_note)):
        shown_path = path if findings is not None else ""
        if shown_path or note:
            parts.append(f"<tr><td><b>{side}</b></td><td>"
                         f"{html.escape(shown_path or '')} "
                         f"{html.escape(note)}</td></tr>")
    parts.append("</table>")
    if findings is not None:
        parts.append("<h2>Findings</h2>" + _findings_table(findings))
    parts.append(notes)
    parts.append("<h2>Diff (OLD left, NEW right)</h2>"
                 + _diff_table(rows, shown) + "</body></html>")
    return "".join(parts)


def _spec_notes(spec: SpecView) -> str:
    """HTML of the per-analyzer details of a spec, for vetting."""
    out = ["<h2>Analyzers</h2><ul>"]
    for analyzer, status in sorted(spec.status.items(),
                                   key=lambda kv: analyzer_order(kv[0])):
        out.append(f"<li>{html.escape(analyzer)}: "
                   f"<b>{html.escape(status)}</b>")
        if analyzer in spec.abstentions:
            out.append("<br>abstained on: " + html.escape(
                "; ".join(spec.abstentions[analyzer])))
        out.append("</li>")
    out.append("</ul>")
    if spec.context_removed:
        out.append("<p>Context clause entries removed (not an API change, "
                   "codebook C4): " + html.escape(
                       ", ".join(spec.context_removed)) + "</p>")
    for analyzer, replies in spec.replies.items():
        for i, reply in enumerate(replies, 1):
            out.append(f"<details><summary>Raw reply of "
                       f"{html.escape(analyzer)} ({i}/{len(replies)})"
                       f"</summary><pre class='reply'>"
                       f"{html.escape(reply)}</pre></details>")
    return "".join(out)


def write_diff_pages(pairs: list[PairView], out_dir: str) -> int:
    """Write the diff page of every changed spec; returns how many."""
    count = 0
    for pair in pairs:
        for spec in pair.specs.values():
            path = os.path.join(out_dir, pair.diff_page(spec))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            meta = [("Crate", pair.crate),
                    ("Pair", f"{pair.old} -> {pair.new} "
                             f"({pair.bump} bump)"),
                    ("Unit", spec.unit)]
            with open(path, "w", encoding="utf-8") as f:
                f.write(render_page(
                    f"{pair.crate} {pair.old} -> {pair.new}: {spec.unit}",
                    meta, spec.old, spec.new, spec.findings,
                    _spec_notes(spec)))
            count += 1
    return count


# ----------------------------------------------------------------------
# Workbook

VERDICT_FILLS = {
    Compliance.STRICT.value: "C6EFCE", Compliance.LAX.value: "E2F0D9",
    Compliance.NO.value: "FFC7CE", Compliance.INCOMPLETE.value: "FFEB9C",
    Compliance.ERROR.value: "D9D9D9", Compliance.NOT_APPLICABLE.value:
    "EDEDED",
}
STATUSES = [s.value for s in SpecStatus]
LEGEND = [
    ("Verdicts", ""),
    ("strict", "Bump matches the changes found exactly."),
    ("lax", "Bump larger than needed (SemVer-compliant)."),
    ("no", "Bump too small for the changes found (violation)."),
    ("incomplete", "Some changed spec was not decided by this analyzer."),
    ("n/a", "No version bump between the releases."),
    ("error", "The analysis failed (see Diagnoses)."),
    ("agree", "Pairs: decided verdicts (not incomplete/error) coincide; "
              "'compliant' if they differ only in strict vs lax."),
    ("worst", "Specs: worst severity reported by any analyzer."),
    ("", ""),
    ("Spec statuses", ""),
    ("cosmetic", "Differs only in comments, casing or layout."),
    ("added / removed", "Public spec present in one release only."),
    ("unmatched", "Added/removed, but the releases' specs were found by "
                  "incomparable methods (unreliable)."),
    ("ruled", "Detector ruled on every difference."),
    ("abstained", "Detector left some difference undecided."),
    ("sent", "Sent to the model; the reply was valid."),
    ("suspect", "Sent, but the reply was invalid or truncated."),
    ("too_large", "Changed, but does not fit the model's context "
                  "window; not analyzed."),
    ("no_model", "Changed; the analyzer cannot read contents (files)."),
    (NO_STATUS, "Not reached: the verdict was already decided."),
]


def spec_cell(spec: SpecView, analyzer: str) -> str:
    """Status of a spec for one analyzer, with its findings counted."""
    status = spec.status.get(analyzer, NO_STATUS)
    found = [f.severity for f in spec.findings if f.analyzer == analyzer]
    counts = [f"{sev}×{found.count(sev)}" for sev in ("MAJOR", "minor")
              if sev in found]
    return " ".join([status] + counts)


def add_sheet(workbook, title: str, header: list[str], rows: list[list],
           links: dict[int, int] | None = None, widths: dict | None = None,
           verdict_cols: set[int] | None = None):
    """
    Add a sheet with a frozen, filterable header. links maps a column to
    the column holding its target; verdict_cols are colored.
    """
    # Imported here: only the report needs openpyxl
    # pylint: disable=import-outside-toplevel
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    sheet = workbook.create_sheet(title)
    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    fills = {v: PatternFill("solid", fgColor=c)
             for v, c in VERDICT_FILLS.items()}
    for values in rows:
        sheet.append(values)
        r = sheet.max_row
        for col, target in (links or {}).items():
            cell = sheet.cell(r, col + 1)
            if values[target]:
                cell.hyperlink = values[target]
                cell.style = "Hyperlink"
        for col in verdict_cols or ():
            fill = fills.get(values[col])
            if fill:
                sheet.cell(r, col + 1).fill = fill
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for i, name in enumerate(header, 1):
        width = (widths or {}).get(name, max(10, min(40, len(name) + 2)))
        sheet.column_dimensions[get_column_letter(i)].width = width
    return sheet


def instructions_book(lines: list[str]):
    """A new workbook whose first sheet, Instructions, holds lines."""
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    book = Workbook()
    info = book.active
    info.title = "Instructions"
    for line in lines:
        info.append([line])
    info.column_dimensions["A"].width = 90
    return book


def agree(verdicts: list[str]) -> str:
    """
    'yes' if all decided verdicts (not incomplete or error) coincide,
    'compliant' if they differ only between strict and lax, else 'no'.
    """
    decided = {v for v in verdicts
               if v not in ("", Compliance.INCOMPLETE.value,
                            Compliance.ERROR.value)}
    if len(decided) <= 1:
        return "yes"
    compliant = {Compliance.STRICT.value, Compliance.LAX.value}
    return "compliant" if decided <= compliant else "no"


def _pairs_rows(pairs: list[PairView], analyzers: list[str]
                ) -> list[list]:
    """Rows of the Pairs sheet."""
    rows = []
    for pair in pairs:
        verdicts = [pair.diagnoses.get(a, {}).get("compliant", "")
                    for a in analyzers]
        some = next(iter(pair.diagnoses.values()))
        discovery = some.get("spec_discovery") or {}
        rows.append([pair.crate, pair.old, pair.new, pair.bump,
                     *verdicts, agree(verdicts),
                     some.get("specs_total"), len(pair.specs),
                     discovery.get("old", ""), discovery.get("new", "")])
    return rows


def _diagnoses_rows(pairs: list[PairView]) -> list[list]:
    """Rows of the Diagnoses sheet (one per pair and analyzer)."""
    rows = []
    for pair in pairs:
        for analyzer in sorted(pair.diagnoses, key=analyzer_order):
            d = pair.diagnoses[analyzer]
            counts = d.get("spec_status_counts") or {}
            queries = d.get("queries") or []
            run = d.get("run") or {}
            rows.append([
                pair.crate, pair.old, pair.new, pair.bump, analyzer,
                d.get("compliant"),
                d.get("noncompliance") or d.get("error_message", ""),
                d.get("specs_total"),
                *[counts.get(s, 0) for s in STATUSES],
                len(d.get("changes") or []), len(queries),
                d.get("replies_repaired", 0),
                sum(q.get("prompt_tokens") or 0 for q in queries),
                sum(q.get("completion_tokens") or 0 for q in queries),
                d.get("llm_cost"), run.get("lasv_version", ""),
                run.get("date", "")])
    return rows


def _specs_rows(pairs: list[PairView], analyzers: list[str]
                ) -> list[list]:
    """Rows of the Specs sheet (one per changed spec of a pair)."""
    rows = []
    for pair in pairs:
        for unit in sorted(pair.specs):
            spec = pair.specs[unit]
            severities = {f.severity for f in spec.findings}
            worst = next((s for s in ("MAJOR", "minor")
                          if s in severities), "")
            rows.append([pair.crate, pair.old, pair.new, pair.bump, unit,
                         "diff", *[spec_cell(spec, a) for a in analyzers],
                         worst,
                         ", ".join(spec.context_removed),
                         spec.old or "", spec.new or "",
                         pair.diff_page(spec)])
    return rows


def _changes_rows(pairs: list[PairView]) -> list[list]:
    """Rows of the Changes sheet (one per finding)."""
    rows = []
    for pair in pairs:
        for unit in sorted(pair.specs):
            spec = pair.specs[unit]
            for f in spec.findings:
                rows.append([pair.crate, pair.old, pair.new, pair.bump,
                             unit, f.analyzer, f.severity, f.category,
                             f.entity, f.line, f.side if f.line else "",
                             f.description, "diff", pair.diff_page(spec)])
    return rows


def write_workbook(pairs: list[PairView], path: str, source: str) -> None:
    """Write the review workbook."""
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    analyzers = analyzers_of(pairs)
    workbook = Workbook()
    about = workbook.active
    about.title = "About"
    for row in [("Source", source), ("LASV", lasv_version()),
                ("Generated", datetime.datetime.now(
                    datetime.timezone.utc).isoformat(timespec="seconds")),
                ("Pairs", str(len(pairs))),
                ("Analyzers", ", ".join(analyzers)), ("", ""), *LEGEND]:
        about.append(list(row))
    about.column_dimensions["A"].width = 18
    about.column_dimensions["B"].width = 90

    pair_head = ["crate", "from", "to", "bump"]
    n = len(analyzers)
    add_sheet(workbook, "Pairs",
           pair_head + analyzers + ["agree", "specs", "changed specs",
                                    "discovery old", "discovery new"],
           _pairs_rows(pairs, analyzers),
           verdict_cols=set(range(4, 4 + n)))
    add_sheet(workbook, "Diagnoses",
           pair_head + ["analyzer", "verdict", "reason", "specs"]
           + STATUSES + ["changes", "queries", "repaired",
                         "prompt tokens",
                         "completion tokens", "cost", "lasv", "date"],
           _diagnoses_rows(pairs), widths={"reason": 50},
           verdict_cols={5})
    add_sheet(workbook, "Specs",
           pair_head + ["unit", "diff"] + analyzers
           + ["worst", "context removed", "old path", "new path",
              "page"],
           _specs_rows(pairs, analyzers), links={5: 10 + n},
           widths={"unit": 30, "old path": 50, "new path": 50})
    add_sheet(workbook, "Changes",
           pair_head + ["unit", "analyzer", "severity", "category",
                        "entity", "line", "side", "description", "diff",
                        "page"],
           _changes_rows(pairs), links={12: 13},
           widths={"unit": 30, "analyzer": 30, "description": 60})
    workbook.save(path)
