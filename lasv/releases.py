"""
Release pairs of Alire crates: retrieval, spec comparison and diagnosis.
"""
import json
import os
import re
import shutil
import subprocess
from typing import Iterator, Optional

import semver

from lasv.context import (
    CostLimitReached,
    LasvContext,
    ChangeType,
    ChangeInfo,
    BumpType,
    _detect_version_bump,
    normalize_model_name,
)
from lasv import specs as specs_module
from lasv.specs import SpecComparisonResult, SpecStatus
from lasv.discovery import comparable, discover_specs
from lasv import colors

FILES_ANALYZER = "files"
# Spec statuses not worth a per-spec record in a diagnosis
TRIVIAL_STATUSES = (SpecStatus.IDENTICAL, SpecStatus.PRIVATE)


def get_release_path(crate: str, version: str) -> str:
    """
    Local path where a release is (or will be) stored, as named by
    `alr get --dirname`.
    """
    result = subprocess.run(
        ["alr", "get", "--dirname", f"{crate}={version}"],
        capture_output=True,
        text=True,
        check=True
    )
    return resolve_release_dir(crate, result.stdout.strip())


def resolve_release_dir(crate: str, dirname: str) -> str:
    """
    Map alr's dirname for a release to its folder under releases/<crate>.
    Recent alr versions append the crate's subfolder for crates published
    from a shared repository ("repo_abc_123/./sub/"): only the top folder
    is ours. Releases downloaded by older alr versions use another name
    for the same checkout ("repo_123"); they are found by the trailing
    commit or archive hash, so they need not be downloaded again.
    """
    top = dirname.replace("\\", "/").split("/")[0]
    crate_dir = os.path.join("releases", crate)
    path = os.path.join(crate_dir, top)
    if os.path.exists(path) or not os.path.isdir(crate_dir):
        return path
    suffix = top.rsplit("_", 1)[-1]
    if len(suffix) < 8:
        return path
    matches = sorted(d for d in os.listdir(crate_dir)
                     if d.endswith("_" + suffix)
                     and os.path.isdir(os.path.join(crate_dir, d)))
    return os.path.join(crate_dir, matches[0]) if len(matches) == 1 \
        else path


def is_private_package(spec_path: str) -> bool:
    """
    Check if a spec file declares a private package: 'private' appears
    before 'package' (and before 'generic', whose formals may contain
    'is private'). Handles multi-line declarations.
    """
    try:
        content = specs_module.read_spec(spec_path)
    except OSError:
        return False

    cleaned_lines = []
    for line in content.split('\n'):
        comment_pos = line.find('--')
        if comment_pos >= 0:
            line = line[:comment_pos]
        cleaned_lines.append(line)
    cleaned = re.sub(r'\s+', ' ', ' '.join(cleaned_lines).lower())
    # "private with" clauses are not package privacy indicators
    cleaned = re.sub(r'private with', '', cleaned)

    private_match = re.search(r'\bprivate\b', cleaned)
    generic_match = re.search(r'\bgeneric\b', cleaned)
    package_match = re.search(r'\bpackage\b', cleaned)

    # A private after generic belongs to the formals ("is private")
    if generic_match and private_match:
        if private_match.start() > generic_match.start():
            private_match = None
    if private_match and package_match:
        return private_match.start() < package_match.start()
    return False


def classify_file_level(
    path1: Optional[str], path2: Optional[str],
) -> Optional[tuple[SpecStatus, Optional[ChangeType], str]]:
    """
    Settle a spec pair without looking at its content when possible:
    added, removed, private in both, or privacy changed. Returns the
    status, the change to report (if any) and its description, or None
    when the content must be compared.
    """
    if path1 is None and path2 is not None:
        if is_private_package(path2):
            return SpecStatus.PRIVATE, None, ""
        return (SpecStatus.ADDED, ChangeType.MINOR,
                f"Public spec file added: {os.path.basename(path2)}")
    if path2 is None and path1 is not None:
        if is_private_package(path1):
            return SpecStatus.PRIVATE, None, ""
        return (SpecStatus.REMOVED, ChangeType.MAJOR,
                f"Public spec file removed: {os.path.basename(path1)}")
    assert path1 is not None and path2 is not None
    private1 = is_private_package(path1)
    private2 = is_private_package(path2)
    if private1 and private2:
        return SpecStatus.PRIVATE, None, ""
    if private1:
        return (SpecStatus.ADDED, ChangeType.MINOR, "Public spec file "
                f"added: {os.path.basename(path2)} (was private)")
    if private2:
        return (SpecStatus.REMOVED, ChangeType.MAJOR, "Public spec file "
                f"removed: {os.path.basename(path2)} (now private)")
    return None


def _file_level_change(
    context: LasvContext, crate: str, version: str, analyzer: str,
    path1: Optional[str], path2: Optional[str],
) -> Optional[SpecComparisonResult]:
    """
    Record the file-level change of a spec pair, if it has one (see
    classify_file_level). Returns None when the content must be compared.
    """
    settled = classify_file_level(path1, path2)
    if settled is None:
        return None
    status, kind, text = settled
    if kind is not None:
        context.emit_change(crate, version, analyzer, ChangeInfo(
            kind, 0, 0, text, path2 or "", path1 or ""))
    return SpecComparisonResult(kind == ChangeType.MAJOR,
                                kind == ChangeType.MINOR, status)


def _decided(bump_type: Optional[BumpType], has_major: bool,
             has_minor: bool) -> bool:
    """True when the evidence so far already fixes the verdict."""
    if bump_type in (BumpType.MINOR, BumpType.MAJOR):
        return has_major
    if bump_type == BumpType.PATCH:
        return has_major or has_minor
    return False


def compare_specs(
    context: LasvContext, crate: str, v1: str, v2: str, analyzer: str,
) -> None:
    """
    Compare the public specs of two releases and record the changes
    under the given analyzer. File-level changes (specs added, removed,
    privacy changed) are settled first, before any model query, so that
    early stopping can decide a release without spending tokens.
    Raises ReleaseMissingError if a release folder is not on disk.
    """
    print(f"      Comparing specs {v1} -> {v2} (analyzer: {analyzer})...")
    old = discover_specs(get_release_path(crate, v1), crate)
    new = discover_specs(get_release_path(crate, v2), crate)

    names = sorted(set(old.specs) | set(new.specs))
    bump_type = None
    if context.model and not context.all_specs:
        try:
            bump_type = _detect_version_bump(
                semver.Version.parse(v1), semver.Version.parse(v2))
        except ValueError:
            bump_type = None

    counts: dict[str, int] = {}
    records: dict[str, dict] = {}
    has_major = False
    has_minor = False
    pending: list[str] = []

    def account(name: str, result: SpecComparisonResult) -> bool:
        """Record a result; True when the verdict is now decided."""
        nonlocal has_major, has_minor
        has_major = has_major or result.has_major
        has_minor = has_minor or result.has_minor
        key = result.status.value
        counts[key] = counts.get(key, 0) + 1
        if result.status not in TRIVIAL_STATUSES:
            records[name] = {"status": key,
                             "old": old.specs.get(name),
                             "new": new.specs.get(name)}
        return _decided(bump_type, has_major, has_minor)

    decided = False
    matched = comparable(old, new)
    for name in names:
        p1, p2 = old.specs.get(name), new.specs.get(name)
        if not matched and (p1 is None or p2 is None):
            account(name, SpecComparisonResult(False, False,
                                               SpecStatus.UNMATCHED))
            continue
        settled = _file_level_change(context, crate, v2, analyzer, p1, p2)
        if settled is None:
            pending.append(name)
        elif account(name, settled):
            decided = True
            break

    if not decided:
        for name in pending:
            if account(name, specs_module.compare_spec_content(
                    context, crate, v2, analyzer,
                    old.specs[name], new.specs[name])):
                break

    diagnosis = context.get_diagnosis(crate, v2, analyzer)
    if diagnosis is not None:
        diagnosis["all_specs"] = sum(counts.values()) == len(names)
        diagnosis["specs_total"] = len(names)
        diagnosis["specs_analyzed"] = (
            counts.get(SpecStatus.SENT.value, 0)
            + counts.get(SpecStatus.SUSPECT.value, 0))
        diagnosis["spec_status_counts"] = counts
        # Per spec (unit name), all but identical or private ones; specs
        # not reached because the verdict was decided are absent
        diagnosis["specs"] = records
        diagnosis["specs_too_large"] = counts.get(
            SpecStatus.TOO_LARGE.value, 0)
        diagnosis["specs_suspect"] = counts.get(
            SpecStatus.SUSPECT.value, 0)
        diagnosis["specs_abstained"] = counts.get(
            SpecStatus.ABSTAINED.value, 0)
        diagnosis["specs_unmatched"] = counts.get(
            SpecStatus.UNMATCHED.value, 0)
        diagnosis["specs_no_model"] = counts.get(
            SpecStatus.NO_MODEL.value, 0)
        diagnosis["spec_discovery"] = {"old": old.method,
                                       "new": new.method}
        if old.collisions or new.collisions:
            diagnosis["spec_collisions"] = (len(old.collisions)
                                            + len(new.collisions))
        context.checkpoint()


def retrieve(context: LasvContext, crate: str, version: str) -> bool:
    """
    Make sure a release is on disk under 'releases/<crate>/', downloading
    it if needed. Failures are recorded in the context; returns success.
    """
    dest_path = None
    try:
        dest_path = get_release_path(crate, version)
        if os.path.exists(dest_path):
            context.clear_retrieve_failure(crate, version)
            return True
        parent_path = os.path.dirname(dest_path)
        os.makedirs(parent_path, exist_ok=True)
        print(f"      Retrieving {crate}={version}...")
        subprocess.run(
            ["alr", "-C", parent_path, "get", "--only",
             f"{crate}={version}"],
            check=True, capture_output=True, text=True
        )
        context.clear_retrieve_failure(crate, version)
        return True
    except subprocess.CalledProcessError as e:
        message = (e.stderr or str(e)).strip()
        print(colors.red(f"      Error retrieving {crate}={version}: "
                         f"{message}"))
        if dest_path and os.path.exists(dest_path):
            shutil.rmtree(dest_path, ignore_errors=True)
        context.record_retrieve_failure(crate, version, message)
        return False


def fix_version(v: str) -> str:
    """
    Fix version string to ensure it has proper format for alr.
    Adds '.0.0' if no dots, '.0' if only one dot.
    """
    if '.' not in v:
        return f"{v}.0.0"
    if v.count('.') == 1:
        return f"{v}.0"
    return v


def show_release(target: str) -> Optional[dict]:
    """
    The index manifest of the newest release matching target (a crate
    name, optionally with a version constraint, as alr takes it), or
    None if there is none.
    """
    try:
        result = subprocess.run(
            ["alr", "--format", "show", target],
            capture_output=True,
            text=True,
            check=True,
        )
        if result.stdout.strip() == "":
            return None
        return json.loads(result.stdout)
    except (subprocess.CalledProcessError, FileNotFoundError,
            json.JSONDecodeError) as e:
        print(f"Error showing {target}: {e}")
        return None


def find_previous_version(crate: str, version: str) -> Optional[str]:
    """
    Find the previous version of a crate before the given version.
    Returns the previous version string, or None if not found.
    """
    info = show_release(f"{crate}<{version}")
    return fix_version(info.get("version")) if info else None


def declares_executables(crate: str) -> bool:
    """True if any release of the crate in the index declares
    executables."""
    info = show_release(crate)
    while info:
        if info.get("executables"):
            return True
        info = show_release(f"{crate}<{fix_version(info['version'])}")
    return False


def is_pre_1_0(version: str) -> bool:
    """True for 0.x versions, which SemVer exempts from its rules."""
    try:
        return semver.Version.parse(version).major < 1
    except ValueError:
        return int(version.split('.')[0]) < 1


def run_diagnosis(
    context: LasvContext, crate: str, v1: str, v2: str, analyzer: str,
    redo: bool,
) -> bool:
    """
    Diagnose the pair v1 -> v2 with one analyzer (the files analyzer
    when context.model is None). An existing complete diagnosis is kept
    unless redo; unfinished or failed ones are always redone. Returns
    True if a diagnosis was produced now.
    """
    if not redo and context.diagnosis_is_complete(crate, v2, analyzer, v1):
        print(f"      Skipping '{analyzer}' diagnosis (already exists)")
        return False
    if context.get_diagnosis(crate, v2, analyzer) is not None:
        context.remove_diagnosis(crate, v2, analyzer)
        print(f"      Removed existing '{analyzer}' diagnosis")
    try:
        context.start_diagnosis(crate, v2, analyzer, from_version=v1)
        compare_specs(context, crate, v1, v2, analyzer)
        context.finish_diagnosis(crate, v1, v2, analyzer)
        return True
    except CostLimitReached:
        # Left unfinished on purpose: the next run redoes it
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(colors.red(f"      Error during '{analyzer}' diagnosis: {e}"))
        context.finish_diagnosis_with_error(crate, v2, analyzer, str(e))
        return False


def analyze_release_with_model(
    context: LasvContext, crate: str, version: str, model: str,
    redo: bool = True
) -> bool:
    """
    Analyze a single release pair (previous -> version) using only the
    given model. Returns True if analysis was performed.
    """
    v1 = find_previous_version(crate, version)
    if v1 is None:
        print(f"   No release <{version} found.")
        return False
    if is_pre_1_0(v1):
        print(f"   Skipping pair {v1} -> {version} (v1 is pre-1.0.0)")
        return False
    if not (retrieve(context, crate, version)
            and retrieve(context, crate, v1)):
        return False

    context.model = model
    context.model_key = normalize_model_name(model)
    done = False
    for key in context.analyzer_keys():
        done = run_diagnosis(context, crate, v1, version, key, redo) or done
    return done


def iter_pairs(crate: str, last_version: str
               ) -> Iterator[tuple[str, str, BumpType]]:
    """
    Consecutive post-1.0 release pairs (v1, v2, bump) of a crate, newest
    first, as known to the current index. Pairs whose older release is
    0.x are skipped: SemVer exempts initial development.
    """
    v2 = fix_version(last_version)
    while True:
        v1 = find_previous_version(crate, v2)
        if v1 is None:
            return
        if is_pre_1_0(v1):
            print(f"   Skipping pair {v1} -> {v2} (v1 is pre-1.0.0)")
        else:
            try:
                bump = _detect_version_bump(semver.Version.parse(v1),
                                            semver.Version.parse(v2))
            except ValueError:
                bump = BumpType.NONE
            yield v1, v2, bump
        v2 = v1


def exclusion(context: LasvContext, crate: str) -> Optional[str]:
    """
    Why the crate is outside the population, or None if it is in:
    binary and external crates have no sources; crates of which any
    release declares executables are applications (even those that are
    libraries too), whose compatibility concerns their command line,
    not their specs. The latter is looked up once and kept in the
    context.
    """
    info = context.data["crates"].get(crate)
    if info is None:            # not listed: nothing to cache in
        return ("declares executables" if declares_executables(crate)
                else None)
    if info.get("external", False):
        return "external"
    if info.get("binary", False):
        return "binary"
    if "executables" not in info:
        info["executables"] = declares_executables(crate)
    return "declares executables" if info["executables"] else None


def diagnose_pair(context: LasvContext, crate: str, v1: str, v2: str,
                  find_pairs_only: bool = False, redo: bool = False
                  ) -> None:
    """
    Retrieve both releases of the pair v1 -> v2 and (unless
    find_pairs_only) diagnose it with every configured analyzer: files,
    the detector if enabled, and each repetition of the model if any.
    """
    # Both ends every time: a skipped pair may have left v2 unfetched
    fetched = retrieve(context, crate, v2) & retrieve(context, crate, v1)
    if find_pairs_only:
        context.ensure_release(crate, v2)
        context.ensure_release(crate, v1)
        return
    if not fetched:
        print(colors.red("      Skipping diagnosis: release missing"))
        return
    saved_model = context.model
    context.model = None
    run_diagnosis(context, crate, v1, v2, FILES_ANALYZER, redo)
    if context.detector:
        run_diagnosis(context, crate, v1, v2,
                      specs_module.DETECTOR_ANALYZER, redo)
    context.model = saved_model
    if context.model:
        for key in context.analyzer_keys():
            run_diagnosis(context, crate, v1, v2, key, redo)


def process_pair(context: LasvContext, crate: str, version: str,
                 redo: bool = False) -> bool:
    """
    Diagnose one release against its previous release in the index,
    under the same rules as a full run (crates in the population only,
    post-1.0 pairs only). Returns False if the pair was not diagnosed.
    """
    reason = exclusion(context, crate)
    if reason:
        print(f"   Skipping {crate}: {reason}.")
        return False
    v2 = fix_version(version)
    v1 = find_previous_version(crate, v2)
    if v1 is None:
        print(colors.red(f"   No release of {crate} before {v2}."))
        return False
    if is_pre_1_0(v1):
        print(f"   Skipping pair {v1} -> {v2} (v1 is pre-1.0.0)")
        return False
    print(f"   Pair: {colors.version(v1)} -> {colors.version(v2)}")
    diagnose_pair(context, crate, v1, v2, redo=redo)
    return True


def find_pairs(
    context: LasvContext, crate: str, find_pairs_only: bool = False,
    redo: bool = False
) -> tuple[int, int, int, int]:
    """
    Find the pairs of consecutive post-1.0 releases of a crate, newest
    first, retrieve their sources and (unless find_pairs_only) diagnose
    them, once per repetition for models. Without context.all_releases,
    only the newest pair of each bump type is processed. Returns
    (pairs, major, minor, patch).
    """
    counts = {BumpType.MAJOR: 0, BumpType.MINOR: 0, BumpType.PATCH: 0}
    found_count = 0

    reason = exclusion(context, crate)
    if reason:
        print(f"   Skipping: {reason}.")
        return (0, 0, 0, 0)

    last_version = context.data["crates"][crate].get("last_version")
    if not last_version:
        print("   Skipping: no release known for this crate.")
        return (0, 0, 0, 0)
    for v1, v2, bump_type in iter_pairs(crate, last_version):
        if not context.all_releases:
            if bump_type not in counts:
                continue
            if counts[bump_type] > 0:
                print(colors.lilac(
                    f"   Skipping pair {v1} -> {v2} "
                    f"({bump_type.value} bump already processed)"))
                continue

        if bump_type in counts:
            counts[bump_type] += 1
        print(f"   Found pair: {colors.version(v1)} -> "
              f"{colors.version(v2)}")
        found_count += 1
        diagnose_pair(context, crate, v1, v2, find_pairs_only, redo)

        if not context.all_releases and all(counts.values()):
            print(colors.yellow(
                "   Stopping early: first major, minor, and patch bumps "
                "processed."))
            break

    if found_count == 0:
        print("   No post-1.0 release pairs found.")
    return (found_count, counts[BumpType.MAJOR], counts[BumpType.MINOR],
            counts[BumpType.PATCH])
