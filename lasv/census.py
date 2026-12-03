"""
Census of the study population, without any model: every consecutive
post-1.0 release pair of every source crate, with its public spec
changes and the text volume a model would receive at each normalization
stage. Releases must already be on disk (see --find-pairs).
"""
import csv
import os
import subprocess
from collections import Counter

from lasv.context import LasvContext, BumpType
from lasv.discovery import comparable, discover_specs
from lasv import releases
from lasv.llm import Endpoint
from lasv.specs import (
    SpecStatus, cosmetic_key, model_input, read_spec, removed_context,
    strip_comments, tokens_over_budget)

FIELDS = [
    "crate", "v1", "v2", "bump", "missing", "discovery_old",
    "discovery_new", "specs_total", "identical", "cosmetic", "changed",
    "too_large", "added", "removed", "private", "unmatched",
    "context_removed",
    "chars_verbatim",
    "chars_noncosmetic", "chars_stripped",
    # Rule-based detector over the changed specs (with --detector)
    "lal_ruled", "lal_abstained", "lal_major", "lal_minor",
]


def _release_path(crate: str, version: str) -> str | None:
    """Folder of a release if it is on disk, else None."""
    try:
        path = releases.get_release_path(crate, version)
    except subprocess.CalledProcessError:
        return None
    return path if os.path.isdir(path) else None


def census_pair(crate: str, v1: str, v2: str, bump: BumpType,
                detector: bool = False,
                prompt_name: str = "structured") -> dict:
    """
    One census row for the pair v1 -> v2. Specs count as too large when
    the request would not fit a model with the default context window.
    """
    row: dict = {f: 0 for f in FIELDS}
    row.update(crate=crate, v1=v1, v2=v2, bump=bump.value, missing="",
               discovery_old="", discovery_new="")
    path1, path2 = _release_path(crate, v1), _release_path(crate, v2)
    missing = [v for v, p in ((v1, path1), (v2, path2)) if p is None]
    if missing:
        row["missing"] = " ".join(missing)
        return row

    old, new = discover_specs(path1, crate), discover_specs(path2, crate)
    row["discovery_old"], row["discovery_new"] = old.method, new.method
    names = sorted(set(old.specs) | set(new.specs))
    row["specs_total"] = len(names)
    matched = comparable(old, new)
    for name in names:
        p1, p2 = old.specs.get(name), new.specs.get(name)
        if not matched and (p1 is None or p2 is None):
            row["unmatched"] += 1
            continue
        settled = releases.classify_file_level(p1, p2)
        if settled is not None:
            row[settled[0].value] += 1
            continue
        old_text, new_text = read_spec(p1), read_spec(p2)
        if old_text == new_text:
            row[SpecStatus.IDENTICAL.value] += 1
            continue
        if removed_context(old_text, new_text):
            row["context_removed"] += 1
        verbatim = len(old_text) + len(new_text)
        row["chars_verbatim"] += verbatim
        if cosmetic_key(old_text) == cosmetic_key(new_text):
            row[SpecStatus.COSMETIC.value] += 1
            continue
        stripped = (len(strip_comments(old_text))
                    + len(strip_comments(new_text)))
        if tokens_over_budget(prompt_name, Endpoint(),
                              *model_input(prompt_name, old_text,
                                           new_text)):
            row["too_large"] += 1
            continue
        row["changed"] += 1
        row["chars_noncosmetic"] += verbatim
        row["chars_stripped"] += stripped
        if detector:
            _detect_into(row, old_text, new_text, name)
    return row


def _detect_into(row: dict, old_text: str, new_text: str,
                 name: str) -> None:
    """Add the detector's verdict on one changed spec to a census row."""
    from lasv import detector  # pylint: disable=import-outside-toplevel
    detection = detector.detect(old_text, new_text, name)
    row["lal_ruled" if detection.settled else "lal_abstained"] += 1
    row["lal_major"] += sum(c.severity == "MAJOR"
                            for c in detection.changes)
    row["lal_minor"] += sum(c.severity == "minor"
                            for c in detection.changes)


def run_census(context: LasvContext, crates: list[str],
               filename: str = "census.csv",
               detector: bool = False) -> list[dict]:
    """Census of the given crates, written as CSV, with totals printed."""
    rows = []
    for crate in crates:
        if crate in context.blacklist or \
                not releases.is_source_crate(context, crate):
            continue
        last = (context.data["crates"].get(crate) or {}).get("last_version")
        if not last:
            continue
        print(f"Census: {crate}")
        for v1, v2, bump in releases.iter_pairs(crate, last):
            rows.append(census_pair(crate, v1, v2, bump, detector,
                                    context.prompt_name))
    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print_totals(rows)
    print(f"Census written to {filename}")
    return rows


def print_totals(rows: list[dict]) -> None:
    """Population table: pairs, crates and spec changes per bump type."""
    by_bump: dict[str, Counter] = {}
    crates: dict[str, set] = {}
    for row in rows:
        total = by_bump.setdefault(row["bump"], Counter())
        crates.setdefault(row["bump"], set()).add(row["crate"])
        total["pairs"] += 1
        total["context_pairs"] += 1 if row["context_removed"] else 0
        total["missing"] += 1 if row["missing"] else 0
        total["no_change"] += 1 if not row["missing"] and not (
            row["changed"] or row["too_large"] or row["added"]
            or row["removed"]) else 0
        for field in ("changed", "cosmetic", "too_large", "added",
                      "removed", "chars_verbatim", "chars_noncosmetic",
                      "chars_stripped", "lal_ruled", "lal_abstained"):
            total[field] += row[field]
    print(f"{'bump':6} {'pairs':>6} {'crates':>6} {'missing':>7} "
          f"{'no chg':>6} {'changed':>7} {'cosm.':>6} {'large':>5} "
          f"{'added':>5} {'remov':>5} {'Mchar raw':>9} {'Mchar strip':>11}")
    for bump in [b.value for b in BumpType]:
        t = by_bump.get(bump)
        if not t:
            continue
        print(f"{bump:6} {t['pairs']:6d} {len(crates[bump]):6d} "
              f"{t['missing']:7d} {t['no_change']:6d} {t['changed']:7d} "
              f"{t['cosmetic']:6d} {t['too_large']:5d} {t['added']:5d} "
              f"{t['removed']:5d} {t['chars_verbatim'] / 1e6:9.2f} "
              f"{t['chars_stripped'] / 1e6:11.2f}")
    print("Pairs removing a context clause entry from a spec (codebook "
          "C4): " + ", ".join(f"{b} {t['context_pairs']}"
                              for b, t in by_bump.items()))
    ruled = sum(t["lal_ruled"] for t in by_bump.values())
    abstained = sum(t["lal_abstained"] for t in by_bump.values())
    if ruled + abstained:
        print(f"Detector: {ruled} of {ruled + abstained} changed specs "
              f"fully ruled ({100.0 * ruled / (ruled + abstained):.1f}%)")
