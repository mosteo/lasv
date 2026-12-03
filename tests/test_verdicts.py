"""Bump detection, verdicts and the release-level comparison."""
# pylint: disable=missing-function-docstring
import semver
from conftest import AB_NEW, AB_OLD, release, use_releases, write

from lasv import releases, specs
from lasv.context import (
    BumpType, Compliance, CostLimitReached, _calculate_compliance,
    _detect_version_bump)

V = semver.Version.parse
MAJOR = [{"severity": "MAJOR"}]
MINOR = [{"severity": "minor"}]


def test_bump_detection():
    assert _detect_version_bump(V("1.2.3"), V("2.0.0")) == BumpType.MAJOR
    assert _detect_version_bump(V("1.2.3"), V("1.3.0")) == BumpType.MINOR
    assert _detect_version_bump(V("1.2.3"), V("1.2.4")) == BumpType.PATCH
    assert _detect_version_bump(V("1.0.0-rc1"), V("1.0.0")) == BumpType.NONE
    assert _detect_version_bump(V("0.3.0"), V("0.4.0")) == BumpType.MAJOR


def test_compliance_table():
    def verdict(bump, major, minor):
        return _calculate_compliance(bump, major, minor)[0]
    assert verdict(BumpType.PATCH, [], MINOR) == Compliance.NO
    assert verdict(BumpType.MINOR, MAJOR, []) == Compliance.NO
    assert verdict(BumpType.MINOR, [], []) == Compliance.LAX
    assert verdict(BumpType.MINOR, [], MINOR) == Compliance.STRICT
    assert verdict(BumpType.MAJOR, [], MINOR) == Compliance.LAX
    assert verdict(BumpType.NONE, MAJOR, []) == Compliance.NOT_APPLICABLE


def test_skipped_spec_makes_verdict_incomplete(context):
    context.start_diagnosis("c", "1.1.0", "m", from_version="1.0.0")
    context.get_diagnosis("c", "1.1.0", "m")["specs_too_large"] = 1
    context.finish_diagnosis("c", "1.0.0", "1.1.0", "m")
    assert context.get_diagnosis("c", "1.1.0", "m")["compliant"] == \
        "incomplete"


def test_decisive_verdict_survives_skipped_spec(context):
    context.start_diagnosis("c", "1.1.0", "m", from_version="1.0.0")
    diag = context.get_diagnosis("c", "1.1.0", "m")
    diag["specs_too_large"] = 1
    diag["changes"].append({"severity": "MAJOR", "line": 0, "col": 0,
                            "description": "x"})
    context.finish_diagnosis("c", "1.0.0", "1.1.0", "m")
    assert diag["compliant"] == "no"


def test_unfinished_and_failed_diagnoses_are_redone(context):
    context.start_diagnosis("c", "1.1.0", "m")
    assert not context.diagnosis_is_complete("c", "1.1.0", "m")
    context.finish_diagnosis_with_error("c", "1.1.0", "m", "boom")
    assert not context.diagnosis_is_complete("c", "1.1.0", "m")


def test_save_is_atomic_and_keeps_backup(context, tmp_path):
    context.data["x"] = 1
    context.save()
    context.data["x"] = 2
    context.save()
    assert (tmp_path / "lasv.yaml.old").exists()
    assert not (tmp_path / "lasv.yaml.tmp").exists()


def test_removed_spec_settles_llm_verdict_without_queries(
        tmp_path, context, monkeypatch):
    paths = {
        "1.0.0": release(tmp_path, "1.0.0", {
            "c.ads": "package C is end C;\n",
            "c-old.ads": "package C.Old is end C.Old;\n",
            "c-x.ads": "package C.X is end C.X;\n"}),
        "1.1.0": release(tmp_path, "1.1.0", {
            "c.ads": "package C is end C;\n",
            "c-x.ads": "package C.X is Y : Integer; end C.X;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])

    def no_query(*_args):
        raise AssertionError("model queried")

    monkeypatch.setattr(specs.llm, "query_model", no_query)
    context.model = "some/model"
    key = context.analyzer_key()
    assert releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", key,
                                  redo=False)
    diag = context.get_diagnosis("c", "1.1.0", key)
    assert diag["compliant"] == "no"
    assert diag["specs_analyzed"] == 0
    assert diag["all_specs"] is False


def test_missing_release_gives_error_verdict(tmp_path, context,
                                              monkeypatch):
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: str(tmp_path / version))
    assert not releases.run_diagnosis(context, "c", "1.0.0", "1.1.0",
                                      "files", redo=False)
    diag = context.get_diagnosis("c", "1.1.0", "files")
    assert diag["compliant"] == "error"


def test_cost_guard_stops_before_query(tmp_path, context, monkeypatch):
    paths = {
        "1.0.0": release(tmp_path, "1.0.0", {
            "c.ads": "package C is end C;\n"}),
        "1.0.1": release(tmp_path, "1.0.1", {
            "c.ads": "package C is X : Integer; end C;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    monkeypatch.setattr(specs.llm, "query_model", lambda *a: (
        "minor (1, 14): X added", specs.llm.LlmUsage(10, 5, 0.5)))
    context.model = "some/model"
    context.max_cost = 0.5
    context.run_cost = 0.5
    key = context.analyzer_key()
    try:
        releases.run_diagnosis(context, "c", "1.0.0", "1.0.1", key, False)
        assert False, "expected CostLimitReached"
    except CostLimitReached:
        pass
    assert not context.diagnosis_is_complete("c", "1.0.1", key)
    context.max_cost = None
    assert releases.run_diagnosis(context, "c", "1.0.0", "1.0.1", key,
                                  False)
    diag = context.get_diagnosis("c", "1.0.1", key)
    assert diag["compliant"] == "no"
    assert diag["queries"][0]["reply"] == "minor (1, 14): X added"
    assert diag["run"]["prompt"] == "detailed"
    assert len(diag["run"]["prompt_sha256"]) == 64
    assert context.run_cost == 1.0


def test_truncated_reply_is_suspect(tmp_path, context, monkeypatch):
    monkeypatch.setattr(specs.llm, "query_model", lambda *a: (
        "minor (1, 14): X added",
        specs.llm.LlmUsage(10, 5, 0.0, finish_reason="length")))
    context.model = "some/model"
    context.start_diagnosis("c", "1.1.0", "an")
    old = write(tmp_path / "o" / "a.ads", "package A is end A;\n")
    new = write(tmp_path / "n" / "a.ads",
                "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status.value == "suspect" and result.has_minor


def test_changed_previous_release_forces_redo(context):
    context.start_diagnosis("c", "2.0.0", "m", from_version="1.0.0")
    context.finish_diagnosis("c", "1.0.0", "2.0.0", "m")
    assert context.diagnosis_is_complete("c", "2.0.0", "m", "1.0.0")
    assert not context.diagnosis_is_complete("c", "2.0.0", "m", "1.5.0")


def test_detector_analyzer_end_to_end(tmp_path, context, monkeypatch):
    paths = {
        "1.0.0": release(tmp_path, "1.0.0", {
            "c.ads": "package C is\n   procedure P (X : Integer);\n"
                     "   procedure Q;\nend C;\n"}),
        "1.1.0": release(tmp_path, "1.1.0", {
            "c.ads": "package C is\n   procedure P (X : in out Integer);"
                     "\nend C;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    assert releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "lal",
                                  redo=False)
    diag = context.get_diagnosis("c", "1.1.0", "lal")
    assert diag["compliant"] == "no"
    assert {c["category"] for c in diag["changes"]} == {
        "parameter_mode", "declaration_removed"}
    assert diag["spec_status_counts"] == {"ruled": 1}


def test_hybrid_queries_only_the_residue(tmp_path, context, monkeypatch):
    use_releases(tmp_path, monkeypatch, AB_OLD, AB_NEW)
    queried = []

    def fake_query(_model, _old, new, _prompt, _endpoint=None):
        queried.append(new)
        return ("MAJOR (2, 4): range of T narrowed",
                specs.llm.LlmUsage(1, 1, 0.01))

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "m"
    context.hybrid = True
    key = context.analyzer_key()
    assert key == "m(detailed)+lal"
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", key, False)
    diag = context.get_diagnosis("c", "1.1.0", key)
    assert len(queried) == 1 and "range 1 .. 5" in queried[0]
    assert diag["spec_status_counts"] == {"ruled": 1, "sent": 1}
    assert diag["compliant"] == "no"


def _hybrid_run(tmp_path, context, monkeypatch, new_b: str,
                reply: str) -> tuple[dict, list[str]]:
    """Hybrid diagnosis of spec B changed to new_b; the model replies
    reply. Returns the diagnosis and the specs queried."""
    old_b = ("package B is\n   type T is range 1 .. 9;\n   procedure Q;\n"
             "end B;\n")
    use_releases(tmp_path, monkeypatch, {**AB_OLD, "b.ads": old_b},
                 {**AB_OLD, "b.ads": new_b})
    queried = []

    def fake_query(_model, _old, new, _prompt, _endpoint=None):
        queried.append(new)
        return reply, specs.llm.LlmUsage(1, 1, 0.01)

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "m"
    context.hybrid = True
    context.prompt_name = "structured"
    key = context.analyzer_key()
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", key, False)
    return context.get_diagnosis("c", "1.1.0", key), queried


def test_hybrid_detector_major_needs_no_query(tmp_path, context,
                                              monkeypatch):
    # Range narrowed (detector abstains) and Q removed (sound MAJOR)
    diag, queried = _hybrid_run(
        tmp_path, context, monkeypatch,
        "package B is\n   type T is range 1 .. 5;\nend B;\n", "")
    assert not queried
    assert diag["compliant"] == "no"
    assert [c["category"] for c in diag["changes"]] == [
        "declaration_removed"]


def test_hybrid_keeps_detector_minor_when_model_is_asked(
        tmp_path, context, monkeypatch):
    # Range narrowed (abstains) and R added (sound minor); the model
    # repeats R (deduplicated) and says nothing about the range
    diag, queried = _hybrid_run(
        tmp_path, context, monkeypatch,
        "package B is\n   type T is range 1 .. 5;\n   procedure R;\n"
        "   procedure Q;\nend B;\n",
        '{"changes": [{"severity": "minor", "line": 3, "col": 4, '
        '"entity": "R", "category": "declaration_added", '
        '"description": "R added"}]}')
    assert len(queried) == 1
    assert [(c["severity"], c["entity"]) for c in diag["changes"]] == [
        ("minor", "r")]
    assert diag["spec_status_counts"] == {"identical": 1, "sent": 1}
    assert diag["compliant"] == "strict"   # minor bump, minor found


def test_context_lock(tmp_path, context):
    from lasv.context import (  # pylint: disable=import-outside-toplevel
        ContextLocked, LasvContext)
    context.lock()
    other = LasvContext(filename=context.filename)
    # Same process holds it: simulate another live process
    lock_file = tmp_path / "lasv.yaml.lock"
    lock_file.write_text("1")          # pid 1 is always alive
    try:
        other.lock()
        assert False, "expected ContextLocked"
    except ContextLocked:
        pass
    lock_file.write_text("999999999")  # no such process: taken over
    other.lock()
    other.unlock()
    assert not lock_file.exists()


def test_incomparable_discovery_gives_unmatched(tmp_path, context,
                                                 monkeypatch):
    old = tmp_path / "releases" / "c" / "c_1.0.0_abc"
    write(old / "alire.toml", 'name = "c"\nversion = "1.0.0"\n')
    write(old / "src" / "c.ads", "package C is end C;\n")
    write(old / "extra" / "c-x.ads", "package C.X is end C.X;\n")
    paths = {"1.0.0": str(old),
             "1.1.0": release(tmp_path, "1.1.0", {
                 "c.ads": "package C is end C;\n"})}
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "files", False)
    diag = context.get_diagnosis("c", "1.1.0", "files")
    assert diag["spec_discovery"] == {"old": "scan", "new": "gpr"}
    assert diag["specs_unmatched"] == 1 and not diag["changes"]
    assert diag["compliant"] == "incomplete"


def test_files_analyzer_is_incomplete_on_unread_changes(
        tmp_path, context, monkeypatch):
    paths = {
        "1.0.0": release(tmp_path, "1.0.0", {
            "c.ads": "package C is procedure P; end C;\n"}),
        "1.1.0": release(tmp_path, "1.1.0", {
            "c.ads": "package C is procedure P (X : Integer); end C;\n"}),
        "1.2.0": release(tmp_path, "1.2.0", {
            "c.ads": "PACKAGE C IS procedure P (X : Integer); END C;\n"}),
    }
    monkeypatch.setattr(releases, "get_release_path",
                        lambda crate, version: paths[version])
    releases.run_diagnosis(context, "c", "1.0.0", "1.1.0", "files", False)
    releases.run_diagnosis(context, "c", "1.1.0", "1.2.0", "files", False)
    # A real change it cannot read: no verdict
    assert context.get_diagnosis("c", "1.1.0", "files")["compliant"] == \
        "incomplete"
    # Cosmetic only: it can tell there is no API change
    assert context.get_diagnosis("c", "1.2.0", "files")["compliant"] == \
        "lax"


def test_process_pair_diagnoses_exactly_one_pair(tmp_path, context,
                                                 monkeypatch):
    use_releases(tmp_path, monkeypatch, AB_OLD, AB_NEW)
    monkeypatch.setattr(releases, "find_previous_version",
                        lambda crate, version: {"1.1.0": "1.0.0",
                                                "1.0.0": "0.9.0"}[version])
    context.data["crates"]["c"] = {"last_version": "1.1.0",
                                   "executables": False}
    context.detector = True
    assert releases.process_pair(context, "c", "1.1")    # fixed to 1.1.0
    assert set(context.data["crates"]["c"]["releases"]) == {"1.1.0"}
    assert {k for k in context.data["crates"]["c"]["releases"]["1.1.0"]
            ["diagnosis"]} == {"from_version", "files", "lal"}
    # 0.x previous releases are exempt, as in a full run
    assert not releases.process_pair(context, "c", "1.0.0")
    context.data["crates"]["c"]["binary"] = True
    assert not releases.process_pair(context, "c", "1.1.0")


def test_crates_declaring_executables_are_out(context, monkeypatch):
    # Only the oldest release declares one: the whole crate is out
    index = {"c": {"version": "2.0.0"},
             "c<2.0.0": {"version": "1.0.0", "executables": ["tool"]},
             "c<1.0.0": None,
             "d": {"version": "1.1"}, "d<1.1.0": None}
    asked = []

    def show(target):
        asked.append(target)
        return index[target]
    monkeypatch.setattr(releases, "show_release", show)
    context.data["crates"]["c"] = {"last_version": "2.0.0"}
    context.data["crates"]["d"] = {"last_version": "1.1"}
    assert releases.exclusion(context, "c") == "declares executables"
    assert releases.exclusion(context, "d") is None
    assert context.data["crates"]["c"]["executables"] is True
    asked.clear()
    assert releases.exclusion(context, "c")       # cached: alr not asked
    assert not asked
    context.data["crates"]["d"]["binary"] = True
    assert releases.exclusion(context, "d") == "binary"
