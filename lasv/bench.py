"""
The mutation benchmark (lasv_mutate.py) as an evaluation set: every
analyzer of a run compares each pair's old.ads and new.ads with the
same code as a study run (specs.compare_spec_content), the results are
stored as diagnoses of a reserved crate, and are scored against the
labels, which hold by construction.
"""
import json
import os
import sys
from collections import defaultdict

from lasv import labels, report
from lasv.context import Compliance, CostLimitReached, LasvContext
from lasv.releases import TRIVIAL_STATUSES
from lasv.specs import DETECTOR_ANALYZER, compare_spec_content

# Not a valid Alire crate name, so it cannot clash with a real crate
BENCH_CRATE = "_benchmark"
OLD_VERSION = "old"
LABEL = "label"
REPORT_FILE = "benchmark.xlsx"


def mixing_error(data: dict, benchmark: bool | None) -> str | None:
    """
    Why a command cannot use this context: benchmark and study
    diagnoses never share a lasv.yaml, since agreement, reports and
    labelling read every crate in it. benchmark: whether the command
    diagnoses the benchmark (True) or the study (False), or only reads
    the context (None).
    """
    crates = set(data.get("crates") or {})
    study, bench = crates - {BENCH_CRATE}, BENCH_CRATE in crates
    if study and bench:
        return "lasv.yaml mixes the benchmark and study crates"
    if benchmark and study:
        return ("lasv.yaml holds study crates: run --benchmark in its "
                "own folder")
    if benchmark is False and bench:
        return ("lasv.yaml holds the benchmark: run the study in its "
                "own folder")
    return None


def exit_if_mixed(data: dict, benchmark: bool | None) -> None:
    """Stop the program if mixing_error has a reason."""
    reason = mixing_error(data, benchmark)
    if reason:
        print(f"Error: {reason}.")
        sys.exit(1)


def load_index(bench_dir: str) -> list[dict]:
    """The benchmark's pairs, as listed in its index.jsonl."""
    with open(os.path.join(bench_dir, "index.jsonl"),
              encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def pair_files(bench_dir: str, pair_id: str) -> tuple[str, str]:
    """Paths of a pair's old and new spec."""
    folder = os.path.join(bench_dir, "pairs", pair_id)
    return (os.path.join(folder, "old.ads"),
            os.path.join(folder, "new.ads"))


def analyzer_keys(context: LasvContext) -> list[str]:
    """The analyzers a run applies: the detector, then the model's."""
    keys = [DETECTOR_ANALYZER] if context.detector else []
    return keys + (context.analyzer_keys() if context.model else [])


def run(context: LasvContext, bench_dir: str, redo: bool = False) -> int:
    """
    Diagnose every pair with every analyzer of the run; finished
    diagnoses are kept unless redo. Returns how many were made now.
    """
    done = 0
    for item in load_index(bench_dir):
        pair_id = item["pair_id"]
        old, new = pair_files(bench_dir, pair_id)
        for key in analyzer_keys(context):
            if not redo and context.diagnosis_is_complete(
                    BENCH_CRATE, pair_id, key, OLD_VERSION):
                continue
            print(f"   {pair_id} ({key})")
            context.remove_diagnosis(BENCH_CRATE, pair_id, key)
            context.start_diagnosis(BENCH_CRATE, pair_id, key,
                                    from_version=OLD_VERSION)
            try:
                result = compare_spec_content(context, BENCH_CRATE,
                                              pair_id, key, old, new)
            except CostLimitReached:
                raise
            except Exception as e:  # pylint: disable=broad-exception-caught
                context.finish_diagnosis_with_error(
                    BENCH_CRATE, pair_id, key, str(e))
                continue
            diag = context.get_diagnosis(BENCH_CRATE, pair_id, key)
            assert diag is not None
            status = result.status.value
            diag["specs"] = {} if result.status in TRIVIAL_STATUSES \
                else {pair_id: {"status": status, "old": old, "new": new}}
            diag["spec_status_counts"] = {status: 1}
            # Marks the diagnosis finished; there is no release verdict
            diag["compliant"] = Compliance.NOT_APPLICABLE.value
            done += 1
    return done


def _label_finding(item: dict) -> report.Finding:
    """The label of a pair, shown as one more analyzer's finding."""
    return report.Finding(LABEL, item["severity"], 0, 0,
                          item.get("category", ""), item.get("entity", ""),
                          item.get("description", ""))


def score(data: dict, bench_dir: str
          ) -> tuple[list[str], list[list], dict[str, list[list]]]:
    """
    Every analyzer's verdict on every pair next to the label. Returns
    the analyzers, one row per pair ([pair, operator, label, verdict
    per analyzer, entity found per analyzer]) and, per operator, the
    rows labels.summary takes ([label, verdict per analyzer]).
    """
    pairs = {p.new: p for p in report.collect(data, [BENCH_CRATE])}
    analyzers = report.analyzers_of(list(pairs.values()))
    rows, by_operator = [], defaultdict(list)
    for item in load_index(bench_dir):
        pair = pairs.get(item["pair_id"])
        spec = pair.specs.get(item["pair_id"]) if pair else None
        verdicts = [labels.analyzer_verdict(spec, a) if spec else
                    _trivial_verdict(pair, a) for a in analyzers]
        entity = item.get("entity", "").lower()
        found = ["" if item["severity"] == "none" or not spec else
                 "yes" if any(f.analyzer == a and f.entity.lower()
                              == entity for f in spec.findings) else "no"
                 for a in analyzers]
        rows.append([item["pair_id"], item["operator"], item["severity"],
                     *verdicts, *found])
        by_operator[item["operator"]].append([item["severity"],
                                              *verdicts])
    return analyzers, rows, dict(by_operator)


def _trivial_verdict(pair: report.PairView | None, analyzer: str) -> str:
    """Verdict on a pair with no spec record: identical or private
    (none), or not diagnosed ('')."""
    if pair is None or analyzer not in pair.diagnoses:
        return ""
    return "none"


def write_report(data: dict, bench_dir: str, out_dir: str) -> str:
    """Write the benchmark workbook and its diff pages; returns its
    path. Derived data: regenerated on every call."""
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    analyzers, rows, by_operator = score(data, bench_dir)
    index = {i["pair_id"]: i for i in load_index(bench_dir)}
    pages = {}
    for pair in report.collect(data, [BENCH_CRATE]):
        for spec in pair.specs.values():
            spec.findings.insert(0, _label_finding(index[spec.unit]))
            pages[spec.unit] = pair.diff_page(spec)
        report.write_diff_pages([pair], out_dir)
    book = Workbook()
    summary = book.active
    summary.title = "Summary"
    head = ["analyzer", "labelled", "decided", "agree", "accuracy",
            "MAJOR recall", "MAJOR precision"]
    summary.append(head)
    for row in labels.summary([r[2:3 + len(analyzers)] for r in rows],
                              analyzers):
        summary.append(row)
    report.add_sheet(
        book, "Operators", ["operator", *head],
        [[op, *row] for op, op_rows in sorted(by_operator.items())
         for row in labels.summary(op_rows, analyzers)])
    n = len(analyzers)
    report.add_sheet(
        book, "Pairs",
        ["pair", "operator", LABEL, *analyzers,
         *[f"entity found: {a}" for a in analyzers], "page", "target"],
        [[*r, "open" if r[0] in pages else "", pages.get(r[0], "")]
         for r in rows],
        links={3 + 2 * n: 4 + 2 * n}, widths={"pair": 28})
    path = os.path.join(out_dir, REPORT_FILE)
    book.save(path)
    return path
