"""
Agreement of repeated diagnoses (analyzer keys "model(prompt)",
"model(prompt)#2", ...) at three levels:
- release verdicts: how often they agree, Fleiss' kappa;
- spec verdicts (worst severity per changed spec, as in the labelling
  comparison): Fleiss' kappa;
- changes, matched by spec, severity and entity: how many of those
  reported by any repetition all of them report, and the mean Jaccard
  index per spec.
Verdicts can agree while the changes behind them differ.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from lasv import labels, report
from lasv.context import LasvContext


def base_key(analyzer: str) -> str:
    """Analyzer key without its repetition suffix."""
    return analyzer.split("#", 1)[0]


def collect(context: LasvContext) -> dict[str, list[list[str]]]:
    """
    For each repeated analyzer, the verdicts of every release diagnosed
    by all its repetitions: {base_key: [[verdict per repetition], ...]}.
    """
    per_base: dict[str, list[dict[str, str]]] = defaultdict(list)
    reps: dict[str, set[str]] = defaultdict(set)
    for crate_data in context.data.get("crates", {}).values():
        releases = (crate_data or {}).get("releases", {}) or {}
        for release in releases.values():
            diagnosis = (release or {}).get("diagnosis", {}) or {}
            verdicts: dict[str, dict[str, str]] = defaultdict(dict)
            for key, diag in diagnosis.items():
                if not isinstance(diag, dict) or "compliant" not in diag:
                    continue
                verdicts[base_key(key)][key] = diag["compliant"]
                reps[base_key(key)].add(key)
            for base, by_key in verdicts.items():
                per_base[base].append(by_key)
    result = {}
    for base, releases_verdicts in per_base.items():
        keys = sorted(reps[base])
        if len(keys) < 2:
            continue
        result[base] = [[v[k] for k in keys] for v in releases_verdicts
                        if all(k in v for k in keys)]
    return result


@dataclass
class SpecAgreement:
    """Spec- and change-level agreement of one repeated analyzer."""
    ratings: list[list[str]] = field(default_factory=list)
    changes_any: int = 0        # reported by at least one repetition
    changes_all: int = 0        # reported by every repetition
    jaccard: list[float] = field(default_factory=list)


def _repetitions(pairs: list[report.PairView]) -> dict[str, list[str]]:
    """Every repetition key of each repeated analyzer."""
    keys: dict[str, set[str]] = defaultdict(set)
    for pair in pairs:
        for key in pair.diagnoses:
            keys[base_key(key)].add(key)
    return {b: sorted(k) for b, k in keys.items() if len(k) > 1}


def spec_agreement(data: dict) -> dict[str, SpecAgreement]:
    """
    Per repeated analyzer, over the changed specs of the pairs that all
    its repetitions diagnosed (identical and private specs, trivially
    agreed, are left out).
    """
    pairs = report.collect(data)
    result: dict[str, SpecAgreement] = {}
    for base, keys in _repetitions(pairs).items():
        acc = result.setdefault(base, SpecAgreement())
        for pair in pairs:
            if not all(k in pair.diagnoses for k in keys):
                continue
            for spec in pair.specs.values():
                if not all(k in spec.status for k in keys):
                    continue
                acc.ratings.append([labels.analyzer_verdict(spec, k)
                                    for k in keys])
                found = [{(f.severity, f.entity.lower())
                          for f in spec.findings if f.analyzer == k}
                         for k in keys]
                union, common = set().union(*found), set.intersection(
                    *found)
                acc.changes_any += len(union)
                acc.changes_all += len(common)
                if union:
                    acc.jaccard.append(len(common) / len(union))
    return result


def fleiss_kappa(ratings: list[list[str]]) -> float | None:
    """
    Fleiss' kappa for subjects each rated by the same number of raters.
    None when undefined (fewer than two subjects or raters).
    """
    if len(ratings) < 2 or len(ratings[0]) < 2:
        return None
    n = len(ratings[0])
    subjects = len(ratings)
    totals: Counter = Counter()
    p_bar = 0.0
    for row in ratings:
        counts = Counter(row)
        totals.update(counts)
        p_bar += (sum(c * c for c in counts.values()) - n) / (n * (n - 1))
    p_bar /= subjects
    p_e = sum((t / (subjects * n)) ** 2 for t in totals.values())
    if p_e == 1.0:
        return 1.0
    return (p_bar - p_e) / (1 - p_e)


def summarize(context: LasvContext) -> list[dict]:
    """Agreement figures per repeated analyzer."""
    summary = []
    specs = spec_agreement(context.data)
    for base, ratings in sorted(collect(context).items()):
        spec = specs.get(base, SpecAgreement())
        unanimous = sum(1 for row in ratings if len(set(row)) == 1)
        majority_flips = sum(
            1 for row in ratings
            if Counter(row).most_common(1)[0][1] * 2 <= len(row))
        summary.append({
            "analyzer": base,
            "repetitions": len(ratings[0]) if ratings else 0,
            "releases": len(ratings),
            "unanimous": unanimous,
            "flipped": len(ratings) - unanimous,
            "no_majority": majority_flips,
            "kappa": fleiss_kappa(ratings),
            "specs": len(spec.ratings),
            "specs_flipped": sum(1 for r in spec.ratings
                                 if len(set(r)) > 1),
            "spec_kappa": fleiss_kappa(spec.ratings),
            "changes_any": spec.changes_any,
            "changes_all": spec.changes_all,
            "mean_jaccard": (sum(spec.jaccard) / len(spec.jaccard)
                             if spec.jaccard else None),
        })
    return summary


def _fmt(value: float | None) -> str:
    """A ratio with three decimals, or n/a."""
    return "n/a" if value is None else f"{value:.3f}"


def print_summary(context: LasvContext) -> None:
    """Print the agreement of every repeated analyzer."""
    summary = summarize(context)
    if not summary:
        print("No analyzer has repeated diagnoses.")
        return
    for row in summary:
        flipped_pct = (100.0 * row["flipped"] / row["releases"]
                       if row["releases"] else 0.0)
        print(f"{row['analyzer']}: {row['repetitions']} repetitions, "
              f"{row['releases']} releases, {row['flipped']} flipped "
              f"({flipped_pct:.1f}%), {row['no_majority']} without "
              f"majority, Fleiss kappa {_fmt(row['kappa'])}")
        print(f"   specs: {row['specs']} changed, {row['specs_flipped']} "
              f"flipped, Fleiss kappa {_fmt(row['spec_kappa'])}; "
              f"changes: {row['changes_all']} of {row['changes_any']} "
              f"reported by every repetition, mean Jaccard per spec "
              f"{_fmt(row['mean_jaccard'])}")
