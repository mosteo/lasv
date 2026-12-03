"""The human-labelled sample: drawing, blind pages, labels read back."""
# pylint: disable=missing-function-docstring
import openpyxl
import pytest
from conftest import AB_NEW, AB_OLD, use_releases

from lasv import labels, releases, report
from lasv.report import Finding, SpecView


def _pairs(tmp_path, context, monkeypatch) -> list[report.PairView]:
    """Pair 1.0.0 -> 1.1.0 of crate c, diagnosed by the detector:
    a ruled (procedure added), b abstained (range narrowed)."""
    use_releases(tmp_path, monkeypatch, AB_OLD, AB_NEW)
    context.all_specs = True
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "lal", False)
    return report.collect(context.data)


def test_allocation_is_proportional_and_bounded():
    assert labels.allocate(10, {"minor": 30, "patch": 10}) == {
        "minor": 8, "patch": 2}
    assert labels.allocate(10, {"minor": 3, "patch": 1}) == {
        "minor": 3, "patch": 1}
    assert labels.allocate(5, {}) == {}


def test_draw_is_stratified_reproducible_and_capped(tmp_path, context,
                                                    monkeypatch):
    pairs = _pairs(tmp_path, context, monkeypatch)
    items, population = labels.draw(pairs, 2, 1, 7, {"minor"}, 5)
    assert population == {"abstained/minor": 1, "ruled/minor": 1,
                          "excluded_too_large": 0}
    assert sorted(i.stratum for i in items) == ["abstained", "ruled"]
    assert sorted(i.item for i in items) == ["S001", "S002"]
    again, _ = labels.draw(pairs, 2, 1, 7, {"minor"}, 5)
    assert [vars(i) for i in again] == [vars(i) for i in items]
    capped, _ = labels.draw(pairs, 2, 1, 7, {"minor"}, 1)
    assert len(capped) == 1          # both specs belong to crate c
    assert not labels.draw(pairs, 2, 1, 7, {"patch"}, 5)[0]


def test_sample_round_trip(tmp_path, context, monkeypatch):
    pairs = _pairs(tmp_path, context, monkeypatch)
    items, population = labels.draw(pairs, 2, 1, 7, {"minor"}, 5)
    out = tmp_path / "sample"
    labels.write_sample(items, population, {"seed": 7}, str(out))
    by_unit = {i.unit: i for i in labels.load_sample(str(out))}
    page = (out / by_unit["b"].page()).read_text()
    assert "1.1.0" not in page and "releases/" not in page
    assert "Findings" not in page.split("</style>")[1]
    with pytest.raises(FileExistsError):
        labels.write_sample(items, population, {}, str(out))

    book = openpyxl.load_workbook(out / labels.LABELS_FILE)
    rows = {r[0]: n for n, r in
            enumerate(book["Items"].iter_rows(values_only=True), 1)}
    book["Items"].cell(rows[by_unit["a"].item], 4).value = "yes"
    book["Changes"].append([by_unit["b"].item, "MAJOR", "subtype_range",
                            "T", 2, "new", "range narrowed"])
    book["Changes"].append(["S999", "minor", "other", "", 1, "new", ""])
    book.save(out / labels.LABELS_FILE)

    path, problems = labels.compare(str(out), context.data)
    assert problems == ["Changes row 3: unknown item 'S999'"]
    result = openpyxl.load_workbook(path)
    table = list(result["Items"].values)
    header = table[0]
    got = {r[header.index("unit")]: (r[header.index("human")],
                                     r[header.index("lal")],
                                     r[header.index("disagree")])
           for r in table[1:]}
    # a: detector ruled minor (Q added), labeller said no API change
    assert got == {"a": ("none", "minor", "yes"),
                   "b": ("MAJOR", "undecided", None)}
    summary = list(result["Summary"].values)
    assert summary[1][:4] == ("lal", 2, 1, 0)
    b_row = next(r for r in table[1:] if r[header.index("unit")] == "b")
    review = out / b_row[header.index("target")]
    assert "range narrowed" in review.read_text()


def test_human_and_analyzer_verdicts():
    major = Finding("human", "MAJOR", 1, 0, "other", "", "")
    assert labels.human_verdict({"excluded": "why"}, [major]) == \
        "excluded"
    assert labels.human_verdict({"no API change": "yes"}, [major]) == \
        "inconsistent"
    assert labels.human_verdict({"no API change": "Yes"}, []) == "none"
    assert labels.human_verdict({}, []) == "unlabelled"
    spec = SpecView("u", "o", "n", status={"m": "sent", "d": "abstained"},
                    findings=[Finding("m", "minor", 1, 0, "", "", "")])
    assert labels.analyzer_verdict(spec, "m") == "minor"
    assert labels.analyzer_verdict(spec, "d") == "undecided"
    assert labels.analyzer_verdict(spec, "x") == "-"
    assert labels.analyzer_verdict(None, "m") == ""
    spec.findings.append(Finding("d", "MAJOR", 1, 0, "", "", ""))
    assert labels.analyzer_verdict(spec, "d") == "MAJOR"
