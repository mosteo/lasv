"""
Agreement of repeated diagnoses (analyzer keys "model(prompt)",
"model(prompt)#2", ...): how often release verdicts agree, and Fleiss'
kappa over the verdict categories.
"""
from collections import Counter, defaultdict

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
    for base, ratings in sorted(collect(context).items()):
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
        })
    return summary


def print_summary(context: LasvContext) -> None:
    """Print the agreement of every repeated analyzer."""
    summary = summarize(context)
    if not summary:
        print("No analyzer has repeated diagnoses.")
        return
    for row in summary:
        kappa = ("n/a" if row["kappa"] is None
                 else f"{row['kappa']:.3f}")
        flipped_pct = (100.0 * row["flipped"] / row["releases"]
                       if row["releases"] else 0.0)
        print(f"{row['analyzer']}: {row['repetitions']} repetitions, "
              f"{row['releases']} releases, {row['flipped']} flipped "
              f"({flipped_pct:.1f}%), {row['no_majority']} without "
              f"majority, Fleiss kappa {kappa}")
