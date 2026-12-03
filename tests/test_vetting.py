"""The vetting checklist."""
# pylint: disable=missing-function-docstring
import openpyxl
import pytest
from conftest import AB_NEW, AB_OLD, use_releases

from lasv import releases, report, vetting


def test_vetting_sheet_lists_every_file(tmp_path, context, monkeypatch):
    old = {**AB_OLD, "p.ads": "private package P is end P;\n"}
    use_releases(tmp_path, monkeypatch, old, AB_NEW)
    # An extra .ads outside the project's source dirs: not included
    tests = tmp_path / "releases" / "c" / "c_1.1.0_abc" / "tests"
    tests.mkdir()
    (tests / "t.ads").write_text("package T is end T;\n")
    monkeypatch.setattr(vetting, "get_release_path",
                        releases.get_release_path)
    context.all_specs = True
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "lal", False)
    pairs = report.collect(context.data)
    path = vetting.write_vetting(pairs, str(tmp_path))
    book = openpyxl.load_workbook(path)
    files = {(r[1], r[2]): tuple(v or "" for v in r[3:6])
             for r in list(book["Files"].values)[1:]}
    assert files[("1.0.0", "src/p.ads")] == ("p", "private", "")
    assert files[("1.1.0", "src/a.ads")] == ("a", "", "")
    assert files[("1.1.0", "tests/t.ads")] == ("", "", "t")
    specs = list(book["Specs"].values)
    assert [r[3] for r in specs[1:]] == ["a", "b"]   # p: private
    with pytest.raises(FileExistsError):
        vetting.write_vetting(pairs, str(tmp_path))
