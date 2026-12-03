"""The mutation benchmark as an evaluation set."""
# pylint: disable=missing-function-docstring
import json

import openpyxl
from conftest import write

from lasv import bench

PAIRS = {
    # pair id: (old, new, severity, entity)
    "remove-01": ("package A is\n   procedure P;\n   procedure Q;\nend A;\n",
                  "package A is\n   procedure P;\nend A;\n",
                  "MAJOR", "Q"),
    "narrow-01": ("package B is\n   type T is range 1 .. 9;\nend B;\n",
                  "package B is\n   type T is range 1 .. 5;\nend B;\n",
                  "MAJOR", "T"),
    "private-01": ("package C is\n   X : Integer;\nprivate\n   Y : Integer;"
                   "\nend C;\n",
                   "package C is\n   X : Integer;\nprivate\n   Y : Float;"
                   "\nend C;\n", "none", ""),
}


def _benchmark(tmp_path) -> str:
    root = tmp_path / "bench"
    lines = []
    for pair_id, (old, new, severity, entity) in PAIRS.items():
        write(root / "pairs" / pair_id / "old.ads", old)
        write(root / "pairs" / pair_id / "new.ads", new)
        lines.append(json.dumps({
            "pair_id": pair_id,
            "operator": pair_id.split("-", maxsplit=1)[0],
            "severity": severity, "category": "", "entity": entity,
            "description": ""}))
    write(root / "index.jsonl", "\n".join(lines) + "\n")
    return str(root)


def test_benchmark_run_is_scored_and_idempotent(tmp_path, context):
    root = _benchmark(tmp_path)
    context.detector = True
    assert bench.run(context, root) == 3
    assert bench.run(context, root) == 0          # nothing redone
    analyzers, rows, by_operator = bench.score(context.data, root)
    assert analyzers == ["lal"]
    got = {r[0]: (r[2], r[3], r[4]) for r in rows}
    assert got == {"remove-01": ("MAJOR", "MAJOR", "yes"),
                   "narrow-01": ("MAJOR", "undecided", "no"),
                   "private-01": ("none", "none", "")}
    assert set(by_operator) == {"remove", "narrow", "private"}
    path = bench.write_report(context.data, root, str(tmp_path / "out"))
    book = openpyxl.load_workbook(path)
    summary = list(book["Summary"].values)
    # lal: 3 labelled, 2 decided, both right
    assert summary[1][:5] == ("lal", 3, 2, 2, 1)
    pairs = list(book["Pairs"].values)
    header = pairs[0]
    target = next(r for r in pairs if r[0] == "remove-01")[
        header.index("target")]
    page = (tmp_path / "out" / target).read_text()
    assert "label" in page          # the label shown next to findings


def test_benchmark_and_study_never_share_a_context():
    study = {"crates": {"adabots": {}}}
    both = {"crates": {"adabots": {}, bench.BENCH_CRATE: {}}}
    only = {"crates": {bench.BENCH_CRATE: {}}}
    assert bench.mixing_error({}, True) is None
    assert bench.mixing_error(only, True) is None
    assert bench.mixing_error(study, False) is None
    assert bench.mixing_error(study, True)
    assert bench.mixing_error(only, False)
    assert bench.mixing_error(both, False)
    assert bench.mixing_error(both, None)           # readers refuse too
    assert bench.mixing_error(only, None) is None
