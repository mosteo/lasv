"""The review report: per-spec records, diff pages and the workbook."""
# pylint: disable=missing-function-docstring
import openpyxl
from conftest import release

from lasv import releases, report, specs
from lasv.report import DiffRow, Finding


def _diagnose(tmp_path, context, monkeypatch) -> None:
    """Pair 1.0.0 -> 1.1.0 of crate c: one spec ruled by the detector,
    one sent to the model, one identical, one removed."""
    paths = {
        "1.0.0": release(tmp_path, "1.0.0", {
            "a.ads": "package A is\n   procedure P;\nend A;\n",
            "b.ads": "package B is\n   type T is range 1 .. 9;\nend B;\n",
            "c.ads": "package C is end C;\n",
            "d.ads": "package D is end D;\n"}),
        "1.1.0": release(tmp_path, "1.1.0", {
            "a.ads": "package A is\n   procedure P;\n   procedure Q;\n"
                     "end A;\n",
            "b.ads": "package B is\n   type T is range 1 .. 5;\nend B;\n",
            "c.ads": "package C is end C;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    monkeypatch.setattr(specs.llm, "query_model", lambda *a: (
        "MAJOR (2, 4): range of T narrowed",
        specs.llm.LlmUsage(1, 1, 0.01)))
    context.all_specs = True
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "lal", False)
    context.model = "m"
    context.hybrid = True
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0",
                           context.analyzer_key(), False)


def test_diagnosis_keeps_per_spec_records(tmp_path, context, monkeypatch):
    _diagnose(tmp_path, context, monkeypatch)
    lal = context.get_diagnosis("c", "1.1.0", "lal")["specs"]
    hybrid = context.get_diagnosis("c", "1.1.0", "m(detailed)+lal")["specs"]
    assert {u: r["status"] for u, r in lal.items()} == {
        "a": "ruled", "b": "abstained", "d": "removed"}
    assert {u: r["status"] for u, r in hybrid.items()} == {
        "a": "ruled", "b": "sent", "d": "removed"}
    assert lal["d"]["new"] is None and lal["d"]["old"].endswith("d.ads")


def test_collect_joins_analyzers_per_spec(tmp_path, context, monkeypatch):
    _diagnose(tmp_path, context, monkeypatch)
    pairs = report.collect(context.data)
    assert len(pairs) == 1
    pair = pairs[0]
    assert (pair.old, pair.new, pair.bump) == ("1.0.0", "1.1.0", "minor")
    assert report.analyzers_of(pairs) == ["lal", "m(detailed)+lal"]
    b = pair.specs["b"]
    assert b.status == {"lal": "abstained", "m(detailed)+lal": "sent"}
    assert [(f.analyzer, f.severity, f.line) for f in b.findings] == [
        ("m(detailed)+lal", "MAJOR", 2)]
    assert "lal" in b.abstentions and "m(detailed)+lal" in b.replies
    assert {f.analyzer for f in pair.specs["d"].findings} == {
        "lal", "m(detailed)+lal"}


def test_diff_rows_align_and_collapse():
    old = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]
    new = ["a", "b", "c", "d", "E", "f", "g", "h", "i", "j", "k"]
    rows = report.diff_rows(old, new)
    assert [r.tag for r in rows].count("replace") == 1
    assert rows[-1] == DiffRow("insert", 0, "", 11, "k")
    shown = report.collapse(rows, keep=set(), context=1)
    assert [r.tag for r in shown] == [
        "skip", "equal", "replace", "equal", "skip", "equal", "insert"]
    assert shown[0].old_no == 3          # rows hidden by the first skip
    # A finding on an unchanged line keeps it visible
    kept = report.collapse(rows, keep={("old", 1)}, context=0)
    assert kept[0].old_no == 1 and kept[0].tag == "equal"


def test_page_shows_findings_unless_blind(tmp_path):
    old = tmp_path / "o.ads"
    new = tmp_path / "n.ads"
    old.write_text("package A is\n   X : Integer;\nend A;\n")
    new.write_text("package A is\nend A;\n")
    finding = Finding("m", "MAJOR", 2, 4, "declaration_removed", "X",
                      "X <removed>")
    page = report.render_page("t", [], str(old), str(new), [finding])
    assert "X &lt;removed&gt;" in page and 'class="note MAJOR"' in page
    blind = report.render_page("t", [], str(old), str(new))
    assert "<h2>Findings" not in blind \
        and 'class="note' not in blind and "removed&gt;" not in blind


def test_agree_ignores_undecided_verdicts():
    assert report.agree(["no", "incomplete", "no"]) == "yes"
    assert report.agree(["strict", "lax"]) == "compliant"
    assert report.agree(["strict", "no", "error"]) == "no"


def test_workbook_links_specs_to_pages(tmp_path, context, monkeypatch):
    _diagnose(tmp_path, context, monkeypatch)
    pairs = report.collect(context.data)
    out = tmp_path / "report"
    assert report.write_diff_pages(pairs, str(out)) == 3
    report.write_workbook(pairs, str(out / "results.xlsx"), "test")
    book = openpyxl.load_workbook(out / "results.xlsx")
    assert book.sheetnames == ["About", "Pairs", "Diagnoses", "Specs",
                               "Changes"]
    pair_rows = list(book["Pairs"].values)
    assert pair_rows[1][4:7] == ("no", "no", "yes")
    spec_sheet = book["Specs"]
    header = [c.value for c in spec_sheet[1]]
    b_row = list(spec_sheet[3])
    assert b_row[header.index("unit")].value == "b"
    assert b_row[header.index("m(detailed)+lal")].value == "sent MAJOR×1"
    target = b_row[header.index("diff")].hyperlink.target
    assert (out / target).is_file()
