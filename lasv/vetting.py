"""
The author's vetting sheet for a hand-checked run (roadmap Step 6):
one row per pair and per changed spec with the checklist columns to
fill in, and every .ads file of each release marked as included in the
analysis or not, to check that nothing is missing and nothing extra.
"""
import os

from lasv import report
from lasv.discovery import discover_specs, find_crate_root, unit_name
from lasv.releases import get_release_path, is_private_package

CHECK_VALUES = ["ok", "wrong", "n/a"]
CHECK_ROWS = 2000               # rows offered a dropdown per sheet
VETTING_FILE = "vetting.xlsx"

INSTRUCTIONS = [
    "Vetting checklist (paper/plan/roadmap-jsa.md, Step 6).",
    "",
    "Pairs: discovery (nothing missing, nothing extra: see Files),",
    "   verdict of each analyzer, stored records (queries, replies,",
    "   tokens, run metadata) complete. 'ok', 'wrong' or 'n/a'; explain",
    "   every 'wrong' in notes.",
    "Specs: open the page; every reported change real and located,",
    "   no change in the diff missed, severities right.",
    "Files: every .ads file of each release; 'included' gives the unit",
    "   the analysis compared, 'private' those never analyzed.",
    "",
    "Results that are wrong are fixed in the code and the run is",
    "repeated; the sheet is never regenerated over your answers.",
]


def release_files(crate: str, version: str) -> list[list[str]]:
    """
    Every .ads file under the crate's folder in a release, with the unit
    under which discovery included it ('' when it did not) and whether
    it is a private package.
    """
    path = get_release_path(crate, version)
    root = find_crate_root(path, crate) or path
    included = {os.path.normpath(p): u for u, p in
                discover_specs(path, crate).specs.items()}
    rows = []
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            if not name.lower().endswith(".ads"):
                continue
            full = os.path.normpath(os.path.join(folder, name))
            unit = included.get(full, "")
            rows.append([version, os.path.relpath(full, root), unit,
                         "private" if unit and is_private_package(full)
                         else "", "" if unit else unit_name(full) or ""])
    return rows


def write_vetting(pairs: list[report.PairView], out_dir: str) -> str:
    """Write the vetting workbook next to the report; never overwrite."""
    # pylint: disable=import-outside-toplevel
    from lasv.labels import add_validation
    path = os.path.join(out_dir, VETTING_FILE)
    if os.path.exists(path):
        raise FileExistsError(f"{path} exists: it holds the author's "
                              "answers and is never overwritten")
    analyzers = report.analyzers_of(pairs)
    book = report.instructions_book(INSTRUCTIONS)

    checks = ["discovery", "verdicts", "records"]
    sheet = report.add_sheet(
        book, "Pairs",
        ["crate", "from", "to", "bump", *analyzers, *checks, "notes"],
        [[p.crate, p.old, p.new, p.bump,
          *[p.diagnoses.get(a, {}).get("compliant", "")
            for a in analyzers], *[""] * len(checks), ""]
         for p in pairs],
        widths={"notes": 60},
        verdict_cols=set(range(4, 4 + len(analyzers))))
    first = 5 + len(analyzers)
    for col in range(first, first + len(checks)):
        add_validation(sheet, col, CHECK_VALUES, CHECK_ROWS)

    spec_checks = ["changes real", "none missed", "severities"]
    rows = []
    for pair in pairs:
        for unit in sorted(pair.specs):
            spec = pair.specs[unit]
            rows.append([pair.crate, pair.old, pair.new, unit, "open",
                         *[report.spec_cell(spec, a) for a in analyzers],
                         *[""] * len(spec_checks), "",
                         pair.diff_page(spec)])
    n = len(analyzers)
    sheet = report.add_sheet(
        book, "Specs",
        ["crate", "from", "to", "unit", "page", *analyzers, *spec_checks,
         "notes", "target"],
        rows, links={4: 9 + n},
        widths={"unit": 30, "notes": 60})
    for col in range(6 + n, 6 + n + len(spec_checks)):
        add_validation(sheet, col, CHECK_VALUES, CHECK_ROWS)

    files = []
    for pair in pairs:
        for version in (pair.old, pair.new):
            files += [[pair.crate, *row]
                      for row in release_files(pair.crate, version)]
    report.add_sheet(
        book, "Files",
        ["crate", "release", "file", "included as", "private",
         "unit (not included)"], files,
        widths={"file": 60, "included as": 30, "unit (not included)": 30})
    book.save(path)
    return path
