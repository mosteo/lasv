"""Agreement of repetitions and census rows."""
# pylint: disable=missing-function-docstring
from conftest import write

from lasv import agreement, census, releases
from lasv.context import BumpType


def test_fleiss_kappa_extremes():
    assert agreement.fleiss_kappa([["a", "a"], ["b", "b"]]) == 1.0
    assert agreement.fleiss_kappa([["a", "b"], ["b", "a"]]) < 0
    assert agreement.fleiss_kappa([["a", "a"]]) is None


def test_summary_counts_flips(context):
    for version, verdicts in (("1.1.0", ("no", "no", "no")),
                              ("1.2.0", ("strict", "lax", "strict"))):
        for i, verdict in enumerate(verdicts, 1):
            key = "m(p)" if i == 1 else f"m(p)#{i}"
            context.start_diagnosis("c", version, key)
            context.get_diagnosis("c", version, key)["compliant"] = verdict
    context.start_diagnosis("c", "1.3.0", "m(p)")
    context.get_diagnosis("c", "1.3.0", "m(p)")["compliant"] = "no"
    row = agreement.summarize(context)[0]
    assert row["analyzer"] == "m(p)" and row["repetitions"] == 3
    assert row["releases"] == 2 and row["flipped"] == 1
    assert row["no_majority"] == 0


def test_spec_and_change_agreement(context):
    # Two repetitions agree on the release verdict ("no") but not on
    # the changes: B's MAJOR is seen by one only, A's minor by both
    found = {"m(p)": [("a", "minor", "Q"), ("b", "MAJOR", "T")],
             "m(p)#2": [("a", "minor", "q"), ("a", "minor", "R")]}
    for key, changes in found.items():
        context.start_diagnosis("c", "1.1.0", key, from_version="1.0.0")
        diag = context.get_diagnosis("c", "1.1.0", key)
        diag["compliant"] = "no"
        diag["specs"] = {u: {"status": "sent", "old": f"o/{u}.ads",
                             "new": f"n/{u}.ads"} for u in ("a", "b")}
        diag["changes"] = [{"severity": sev, "line": 1, "col": 1,
                            "description": "", "entity": entity,
                            "filename": f"n/{unit}.ads"}
                           for unit, sev, entity in changes]
    row = agreement.summarize(context)[0]
    assert row["flipped"] == 0    # kappa undefined: one release
    assert row["specs"] == 2 and row["specs_flipped"] == 1
    # a: {minor q} both, {minor r} one; b: {MAJOR t} one
    assert (row["changes_all"], row["changes_any"]) == (1, 3)
    assert row["mean_jaccard"] == (0.5 + 0.0) / 2


def test_analyzer_keys(context):
    context.model = "m"
    context.repetitions = 3
    assert context.analyzer_keys() == ["m(detailed)", "m(detailed)#2",
                                       "m(detailed)#3"]


def test_census_row(tmp_path, monkeypatch):
    def release(version, units):
        rel = tmp_path / f"c_{version}"
        write(rel / "alire.toml", f'name = "c"\nversion = "{version}"\n')
        for name, text in units.items():
            write(rel / "src" / name, text)
        return str(rel)
    paths = {
        "1.0.0": release("1.0.0", {
            "a.ads": "package A is end A;\n",
            "b.ads": "package B is end B; -- x\n",
            "c.ads": "package C is end C;\n",
            "gone.ads": "package Gone is end Gone;\n"}),
        "1.1.0": release("1.1.0", {
            "a.ads": "package A is end A;\n",
            "b.ads": "PACKAGE B IS END B; -- y\n",
            "c.ads": "package C is X : Integer; end C;\n",
            "new.ads": "package New is end New;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    row = census.census_pair("c", "1.0.0", "1.1.0", BumpType.MINOR,
                             detector=True)
    assert (row["lal_ruled"], row["lal_minor"]) == (1, 1)
    assert (row["identical"], row["cosmetic"], row["changed"],
            row["added"], row["removed"]) == (1, 1, 1, 1, 1)
    assert row["discovery_new"] == "scan"
    assert row["chars_stripped"] > 0


def test_census_reports_missing_release(tmp_path, monkeypatch):
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: str(tmp_path / version))
    row = census.census_pair("c", "1.0.0", "1.1.0", BumpType.MINOR)
    assert row["missing"] == "1.0.0 1.1.0"


def test_origin_is_binary():
    from lasv.crates import origin_is_binary  # pylint: disable=C0415
    assert origin_is_binary({"case(os)": {"linux": {"binary": True}}})
    assert origin_is_binary({"binary": True, "url": "x"})
    assert not origin_is_binary({"case(os)": {"linux": {"url": "src"}}})
    assert not origin_is_binary("git+https://x@abc")


def test_empty_alr_show_means_external(context, monkeypatch):
    import subprocess  # pylint: disable=import-outside-toplevel
    from lasv import crates  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(crates.subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(a, 0, "", ""))
    crates.list_crate(context, "curl")
    assert context.data["crates"]["curl"]["external"] is True
