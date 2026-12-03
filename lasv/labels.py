"""
Human ground truth (roadmap Step 4, layer 3d; paper/plan/codebook.md).

sample: draw changed specs from the detector's diagnoses, mostly those
it abstains on plus a calibration set it rules on, stratified by bump
type, at most a few per crate (so that large crates do not dominate).
Writes the sample, one blind diff page per item and labels.xlsx, the
workbook the labeller fills in: no analyzer output, no versions.

compare: read the filled-in labels back, set every analyzer's verdict
on each item next to the human one, and write comparison.xlsx with the
non-blind review pages, where the human labels appear as one more
analyzer ("human").
"""
import datetime
import os
import random
from dataclasses import dataclass

import yaml

from lasv import prompts, report
from lasv.context import lasv_version
from lasv.releases import FILES_ANALYZER
from lasv.specs import DETECTOR_ANALYZER, SpecStatus, read_spec

LABELLER = "human"
SEVERITIES = ["MAJOR", "minor"]
SIDES = ["new", "old"]
YES = "yes"
MAX_CHANGED_LINES = 200     # larger diffs are excluded and counted
CHANGE_ROWS = 400           # blank rows offered in the Changes sheet
# Statuses under which an analyzer decided a spec
DECIDED = {s.value for s in (SpecStatus.RULED, SpecStatus.SENT,
                             SpecStatus.ADDED, SpecStatus.REMOVED,
                             SpecStatus.COSMETIC, SpecStatus.IDENTICAL)}
# Detector statuses sampled, as strata: content changes only
STRATA = (SpecStatus.ABSTAINED.value, SpecStatus.RULED.value)

SAMPLE_FILE = "sample.yaml"
LABELS_FILE = "labels.xlsx"
COMPARISON_FILE = "comparison.xlsx"

INSTRUCTIONS = [
    "Labelling protocol (paper/plan/codebook.md; cite its version).",
    "",
    "1. Open each item's page from the Items sheet. It shows the two "
    "texts only:",
    "   no analyzer output, no versions. Do not look them up.",
    "2. For every API change, add a row in Changes: item, severity, "
    "category,",
    "   entity, line (in NEW; in OLD for removals), side, rationale.",
    "3. If the item has no API change, put 'yes' in 'no API change'.",
    "4. If it cannot be labelled (e.g. needs other units), put the "
    "reason in",
    "   'excluded' and add no changes.",
    "5. Severity: MAJOR if a client that compiled and worked with OLD "
    "may fail",
    "   to compile or behave differently through the API with NEW; "
    "minor for a",
    "   compatible addition or change. Private parts and bodies are "
    "never",
    "   labelled.",
    "",
    "Disagreements found later amend the codebook (new version); "
    "labels are",
    "not edited silently.",
]


@dataclass
class Item:
    """One sampled spec of a pair."""
    item: str
    crate: str
    old_version: str
    new_version: str
    bump: str
    unit: str
    old: str
    new: str
    stratum: str

    def page(self) -> str:
        """Blind page of the item, relative to the sample folder."""
        return os.path.join("pages", f"{self.item}.html")


def _changed_lines(old: str, new: str) -> int:
    """Number of rows of the side-by-side diff that differ."""
    rows = report.diff_rows(*(read_spec(p).splitlines()
                              for p in (old, new)))
    return sum(r.tag != "equal" for r in rows)


def _candidates(pairs: list[report.PairView], bumps: set[str]
                ) -> tuple[dict[tuple[str, str], list[Item]], int]:
    """
    Detector-diagnosed changed specs by (stratum, bump), and how many
    were left out for exceeding MAX_CHANGED_LINES or missing on disk.
    """
    strata: dict[tuple[str, str], list[Item]] = {}
    excluded = 0
    for pair in pairs:
        if pair.bump not in bumps:
            continue
        for unit in sorted(pair.specs):
            spec = pair.specs[unit]
            status = spec.status.get(DETECTOR_ANALYZER)
            if status not in STRATA or not spec.old or not spec.new:
                continue
            try:
                too_big = _changed_lines(spec.old, spec.new) \
                    > MAX_CHANGED_LINES
            except OSError:
                too_big = True
            if too_big:
                excluded += 1
                continue
            strata.setdefault((status, pair.bump), []).append(Item(
                "", pair.crate, pair.old, pair.new, pair.bump, unit,
                spec.old, spec.new, status))
    return strata, excluded


def allocate(total: int, sizes: dict[str, int]) -> dict[str, int]:
    """Split total over strata in proportion to their sizes (largest
    remainder), never above a stratum's size."""
    available = sum(sizes.values())
    if available == 0:
        return {k: 0 for k in sizes}
    total = min(total, available)
    exact = {k: total * n / available for k, n in sizes.items()}
    quota = {k: int(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: exact[k] - quota[k],
                    reverse=True)[:total - sum(quota.values())]:
        quota[k] += 1
    return quota


def draw(pairs: list[report.PairView], size: int, calibration: int,
         seed: int, bumps: set[str], per_crate: int
         ) -> tuple[list[Item], dict]:
    """
    Draw the sample: size items, calibration of them ruled by the
    detector and the rest abstained on, each group split over bump types
    in proportion; at most per_crate items per crate. Items get random
    ids. Returns the items and the population figures.
    """
    rng = random.Random(seed)
    strata, excluded = _candidates(pairs, bumps)
    wanted = {SpecStatus.RULED.value: calibration,
              SpecStatus.ABSTAINED.value: size - calibration}
    per_crate_count: dict[str, int] = {}
    chosen: list[Item] = []
    for stratum, total in wanted.items():
        sizes = {b: len(v) for (s, b), v in strata.items()
                 if s == stratum}
        for bump, quota in sorted(allocate(total, sizes).items()):
            pool = list(strata[(stratum, bump)])
            rng.shuffle(pool)
            taken = 0
            for item in pool:
                if taken >= quota:
                    break
                if per_crate_count.get(item.crate, 0) >= per_crate:
                    continue
                per_crate_count[item.crate] = \
                    per_crate_count.get(item.crate, 0) + 1
                chosen.append(item)
                taken += 1
    rng.shuffle(chosen)
    for i, item in enumerate(chosen, 1):
        item.item = f"S{i:03d}"
    population = {f"{s}/{b}": len(v)
                  for (s, b), v in sorted(strata.items())}
    population["excluded_too_large"] = excluded
    return chosen, population


def write_sample(items: list[Item], population: dict, params: dict,
                 out_dir: str) -> None:
    """Write sample.yaml, the blind pages and labels.xlsx."""
    labels = os.path.join(out_dir, LABELS_FILE)
    if os.path.exists(labels):
        raise FileExistsError(f"{labels} exists: labels are primary data "
                              "and are never overwritten")
    os.makedirs(os.path.join(out_dir, "pages"), exist_ok=True)
    for item in items:
        with open(os.path.join(out_dir, item.page()), "w",
                  encoding="utf-8") as f:
            f.write(report.render_page(
                f"{item.item}: {item.unit}",
                [("Item", item.item), ("Unit", item.unit)],
                item.old, item.new))
    record = {
        "created": datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds"),
        "lasv_version": lasv_version(),
        "params": params, "population": population,
        "items": [vars(i) for i in items]}
    with open(os.path.join(out_dir, SAMPLE_FILE), "w",
              encoding="utf-8") as f:
        yaml.safe_dump(record, f, sort_keys=False, allow_unicode=True)
    _write_label_workbook(items, labels)


def _validation(sheet, column: str, values: list[str], rows: int) -> None:
    """Restrict a column (below the header) to a list of values."""
    # pylint: disable=import-outside-toplevel
    from openpyxl.worksheet.datavalidation import DataValidation
    check = DataValidation(type="list",
                           formula1='"' + ",".join(values) + '"',
                           allow_blank=True)
    check.error = "Pick a value from the list."
    sheet.add_data_validation(check)
    check.add(f"{column}2:{column}{rows + 1}")


def _write_label_workbook(items: list[Item], path: str) -> None:
    """The workbook the labeller fills in."""
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    book = Workbook()
    info = book.active
    info.title = "Instructions"
    for line in INSTRUCTIONS:
        info.append([line])
    info.append([])
    info.append(["Categories:"])
    for category in prompts.CATEGORIES:
        info.append([f"   {category}"])
    info.column_dimensions["A"].width = 90
    sheet = report.add_sheet(
        book, "Items",
        ["item", "page", "unit", "no API change", "excluded", "notes"],
        [[i.item, "open", i.unit, "", "", ""] for i in
         sorted(items, key=lambda i: i.item)],
        widths={"unit": 35, "excluded": 30, "notes": 60})
    # Link targets are stored in the cells themselves (not shown)
    for row, item in enumerate(sorted(items, key=lambda i: i.item), 2):
        sheet.cell(row, 2).hyperlink = item.page()
        sheet.cell(row, 2).style = "Hyperlink"
    _validation(sheet, "D", [YES], len(items))
    changes = report.add_sheet(
        book, "Changes",
        ["item", "severity", "category", "entity", "line", "side",
         "rationale"], [],
        widths={"category": 22, "entity": 25, "rationale": 70})
    ids = [i.item for i in items]
    if ids:
        _validation(changes, "A", ids, CHANGE_ROWS)
    _validation(changes, "B", SEVERITIES, CHANGE_ROWS)
    _validation(changes, "C", list(prompts.CATEGORIES), CHANGE_ROWS)
    _validation(changes, "F", SIDES, CHANGE_ROWS)
    book.save(path)


def load_sample(out_dir: str) -> list[Item]:
    """Items of a sample folder."""
    with open(os.path.join(out_dir, SAMPLE_FILE), encoding="utf-8") as f:
        record = yaml.safe_load(f)
    return [Item(**i) for i in record["items"]]


def _rows(sheet) -> list[dict]:
    """Rows of a sheet as dicts keyed by header; blank rows skipped."""
    values = list(sheet.values)
    if not values:
        return []
    header = [str(h).strip() if h is not None else "" for h in values[0]]
    return [dict(zip(header, row)) for row in values[1:]
            if any(v not in (None, "") for v in row)]


def read_labels(path: str) -> tuple[dict[str, dict],
                                    dict[str, list[report.Finding]],
                                    list[str]]:
    """
    The labels of a filled-in workbook: per item its Items row, per item
    its changes as findings of the "human" analyzer, and the problems
    found (unknown items, bad values), which compare reports.
    """
    # pylint: disable=import-outside-toplevel
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True)
    items = {str(r["item"]): r for r in _rows(book["Items"])}
    changes: dict[str, list[report.Finding]] = {}
    problems = []
    for n, row in enumerate(_rows(book["Changes"]), 2):
        item = str(row.get("item") or "")
        severity = row.get("severity")
        if item not in items:
            problems.append(f"Changes row {n}: unknown item {item!r}")
            continue
        if severity not in SEVERITIES:
            problems.append(f"Changes row {n}: bad severity {severity!r}")
            continue
        try:
            line = int(row.get("line") or 0)
        except (TypeError, ValueError):
            problems.append(f"Changes row {n}: bad line {row['line']!r}")
            line = 0
        side = row.get("side")
        changes.setdefault(item, []).append(report.Finding(
            LABELLER, severity, line, 0, row.get("category") or "",
            str(row.get("entity") or ""), str(row.get("rationale") or ""),
            side if side in SIDES else ""))
    return items, changes, problems


def human_verdict(row: dict, changes: list[report.Finding]) -> str:
    """Worst severity labelled for an item, 'none', or why there is no
    usable label (excluded, unlabelled, inconsistent)."""
    if row.get("excluded"):
        return "excluded"
    no_change = str(row.get("no API change") or "").strip().lower() == YES
    if changes and no_change:
        return "inconsistent"
    if no_change:
        return "none"
    return worst(changes) or "unlabelled"


def worst(findings: list[report.Finding]) -> str:
    """MAJOR, minor or '' for a list of findings."""
    severities = {f.severity for f in findings}
    return next((s for s in SEVERITIES if s in severities), "")


def analyzer_verdict(spec: report.SpecView | None, analyzer: str) -> str:
    """
    An analyzer's verdict on a spec: worst severity or 'none' when it
    decided it, 'undecided' otherwise (abstained, suspect, too large...),
    '-' when it did not reach the spec, '' without a diagnosis. A MAJOR
    finding decides the spec whatever else was left undecided.
    """
    if spec is None or analyzer not in spec.status:
        return report.NO_STATUS if spec is not None else ""
    found = worst([f for f in spec.findings if f.analyzer == analyzer])
    if found == "MAJOR":
        return found
    if spec.status[analyzer] not in DECIDED:
        return "undecided"
    return found or "none"


def summary(rows: list[list[str]], analyzers: list[str]) -> list[list]:
    """
    Per analyzer, over the items with a usable human label: decided,
    agreeing, MAJOR recall and precision against the human labels.
    """
    usable = [r for r in rows if r[0] in ("none", "minor", "MAJOR")]
    out = []
    for i, analyzer in enumerate(analyzers, 1):
        decided = [(r[0], r[i]) for r in usable
                   if r[i] in ("none", "minor", "MAJOR")]
        agree = sum(h == a for h, a in decided)
        human_major = sum(h == "MAJOR" for h, _ in decided)
        said_major = sum(a == "MAJOR" for _, a in decided)
        both = sum(h == a == "MAJOR" for h, a in decided)
        out.append([analyzer, len(usable), len(decided), agree,
                    _ratio(agree, len(decided)), _ratio(both, human_major),
                    _ratio(both, said_major)])
    return out


def _ratio(a: int, b: int) -> float | None:
    """a/b rounded, or None when b is 0."""
    return round(a / b, 3) if b else None


def compare(sample_dir: str, data: dict) -> tuple[str, list[str]]:
    """
    Write comparison.xlsx and the review pages for a labelled sample.
    Returns the workbook path and the problems found in the labels.
    """
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    items = load_sample(sample_dir)
    rows_by_item, changes, problems = read_labels(
        os.path.join(sample_dir, LABELS_FILE))
    pairs = {(p.crate, p.old, p.new): p for p in report.collect(
        data, sorted({i.crate for i in items}))}
    # The files analyzer never reads contents: always undecided here
    analyzers = [a for a in report.analyzers_of(list(pairs.values()))
                 if a != FILES_ANALYZER]
    review = os.path.join(sample_dir, "review")
    table, rows = [], []
    for item in items:
        pair = pairs.get((item.crate, item.old_version, item.new_version))
        spec = pair.specs.get(item.unit) if pair else None
        human = human_verdict(rows_by_item.get(item.item, {}),
                              changes.get(item.item, []))
        verdicts = [analyzer_verdict(spec, a) for a in analyzers]
        page = ""
        if pair and spec:
            spec.findings = changes.get(item.item, []) + [
                f for f in spec.findings if f.analyzer != LABELLER]
            page = os.path.join("review", pair.diff_page(spec))
            report.write_diff_pages(
                [report.PairView(pair.crate, pair.old, pair.new,
                                 pair.diagnoses, {item.unit: spec})],
                review)
        rows.append([human, *verdicts])
        decided = {v for v in verdicts if v in ("none", "minor", "MAJOR")}
        differs = human in ("none", "minor", "MAJOR") \
            and bool(decided - {human})
        table.append([item.item, item.crate, item.old_version,
                      item.new_version, item.bump, item.unit, item.stratum,
                      human, *verdicts, YES if differs else "",
                      "review", page])
    book = Workbook()
    book.active.title = "Summary"
    head = ["analyzer", "labelled", "decided", "agree", "accuracy",
            "MAJOR recall", "MAJOR precision"]
    book.active.append(head)
    for row in summary(rows, analyzers):
        book.active.append(row)
    if problems:
        book.active.append([])
        book.active.append(["Problems in the labels:"])
    for problem in problems:
        book.active.append([problem])
    n = len(analyzers)
    report.add_sheet(
        book, "Items",
        ["item", "crate", "from", "to", "bump", "unit", "stratum",
         LABELLER, *analyzers, "disagree", "page", "target"],
        table, links={9 + n: 10 + n}, widths={"unit": 30})
    path = os.path.join(sample_dir, COMPARISON_FILE)
    book.save(path)
    return path, problems
