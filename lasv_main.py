#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
This program without arguments list all alr crates and,
for each one, obtains its releases, if there are at least two of them.
Then, for each pair of consecutive releases, it queries a LLM to print
all interface changes, classifying them as minor- or major-number changes.

Intermediate (and final) results are cached in a "lasv.yaml" file.

Data is outputted to a YAML file for further processing.

Input arguments: optional crate name to process only that crate.
"""


import argparse
import atexit
import os
import sys

from lasv import agreement
from lasv import alr
from lasv import bench
from lasv import census
from lasv import crates
from lasv.context import (
    ContextLocked, CostLimitReached, LasvContext, normalize_model_name,
    fix_context_data)


def lasv_main() -> None:
    """
    Load context if it exists. Obtain from it the 'crates' list.
    If a crate name is given as argument, process only that crate.
    """
    parser = argparse.ArgumentParser(
        description="Version compliance analysis using LLMs."
    )
    parser.add_argument(
        "crate",
        nargs="?",
        help="Crate name to process (optional).",
    )
    parser.add_argument(
        "--model",
        help="LLM model to use for analysis (optional)."
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Only list crates without performing pair detection and analysis."
    )
    parser.add_argument(
        "--find-pairs",
        action="store_true",
        help="Find release pairs and retrieve them, without analysis."
    )
    parser.add_argument(
        "--redo",
        action="store_true",
        help="Remove existing diagnosis and redo it."
    )
    parser.add_argument(
        "--all-releases",
        action="store_true",
        help="Analyze all releases (do not stop early)."
    )
    parser.add_argument(
        "--all-specs",
        action="store_true",
        help="Analyze all specs (else stop once contract confirmed/broken)."
    )
    parser.add_argument(
        "--detector",
        action="store_true",
        help="Also run the rule-based Libadalang detector (analyzer "
             "'lal'); needs the libadalang Python package."
    )
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help="With --model: specs the detector fully rules on are not "
             "sent to the model (analyzer key model(prompt)+lal)."
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=1,
        help="Diagnose each pair this many times per model (keys "
             "model(prompt), model(prompt)#2, ...)."
    )
    parser.add_argument(
        "--agreement",
        action="store_true",
        help="Print the agreement of repeated diagnoses and exit."
    )
    parser.add_argument(
        "--census",
        action="store_true",
        help="Count pairs and spec changes without any model (releases "
             "must be on disk), write census.csv and exit."
    )
    parser.add_argument(
        "--max-cost",
        type=float,
        help="Stop cleanly once this run has spent this many USD "
             "(unfinished diagnoses are redone by the next run)."
    )
    parser.add_argument(
        "--pair",
        action="append",
        metavar="CRATE=VERSION",
        help="Diagnose only this release against its previous one "
             "(repeatable; e.g. for the vetting run)."
    )
    parser.add_argument(
        "--benchmark",
        metavar="DIR",
        help="Run the analyzers (--detector, --model, --hybrid, "
             "--repetitions) on the mutation benchmark in DIR instead of "
             "releases, score them against its labels and write "
             "benchmark-report/. Use a context of its own (folder)."
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Normalize stored model keys (remove ':free') and exit."
    )
    args = parser.parse_args()

    context = LasvContext()
    try:
        context.lock()
    except ContextLocked as e:
        print(f"Error: {e}")
        sys.exit(1)
    context.load()
    # Final save whatever happens (normal end, error, Ctrl-C); in-run
    # saves are throttled checkpoints
    atexit.register(context.save)
    context.load_config()

    if args.benchmark and (args.census or args.pair or args.crate
                           or args.fix or args.agreement):
        print("Error: --benchmark runs on its own.")
        sys.exit(1)
    if not args.fix:
        bench.exit_if_mixed(context.data, None if args.agreement
                            else bool(args.benchmark))

    if args.agreement:
        agreement.print_summary(context)
        return

    if args.census:
        if not args.crate:
            crates.list_crates(context)
        else:
            crates.list_crate(context, args.crate)
        census.run_census(context, [args.crate] if args.crate
                          else sorted(context.data['crates']),
                          detector=args.detector)
        return

    if args.fix:
        fixed_count = fix_context_data(context)
        if fixed_count:
            context.save()
        print(f"Fixed {fixed_count} key(s).")
        return

    # Set the model in context if provided
    if args.model:
        context.model = args.model
        context.model_key = normalize_model_name(args.model)
        key_env = context.endpoint().api_key_env
        if key_env and not os.environ.get(key_env):
            print(f"Error: --model {args.model} requires {key_env} to be "
                  "set.")
            sys.exit(1)
    context.all_releases = args.all_releases
    context.all_specs = args.all_specs
    context.max_cost = args.max_cost
    context.repetitions = max(1, args.repetitions)
    context.detector = args.detector
    context.hybrid = args.hybrid

    if args.benchmark:
        run_benchmark(context, args.benchmark, args.redo)
        return

    pairs = []
    for spec in args.pair or []:
        crate, sep, version = spec.partition("=")
        if not sep or not crate or not version:
            print(f"Error: --pair expects CRATE=VERSION, got {spec!r}")
            sys.exit(1)
        pairs.append((crate, version))
    if pairs and args.crate:
        print("Error: give either a crate or --pair, not both.")
        sys.exit(1)

    if pairs:
        print(f"Processing {len(pairs)} pair(s).")
    elif args.crate:
        print(f"Processing only crate: {args.crate}")
    else:
        print("Processing all crates.")
        crates.list_crates(context)

    try:
        crates.process(context, args.crate,
                       list_only=args.list_only,
                       find_pairs=args.find_pairs,
                       redo=args.redo, pairs=pairs)
    except CostLimitReached as e:
        context.save()
        print(f"Stopped: {e}")
        sys.exit(3)
    context.save()
    if context.repetitions > 1:
        agreement.print_summary(context)
    if context.model:
        print(f"Run cost: ${context.run_cost:.4f}"
              + (f" ({context.unknown_costs} queries without cost)"
                 if context.unknown_costs else ""))

def run_benchmark(context: LasvContext, bench_dir: str,
                  redo: bool) -> None:
    """Diagnose and score the mutation benchmark."""
    try:
        made = bench.run(context, bench_dir, redo)
    except CostLimitReached as e:
        context.save()
        print(f"Stopped: {e}")
        sys.exit(3)
    context.save()
    print(f"{made} benchmark diagnoses made")
    path = bench.write_report(context.data, bench_dir, "benchmark-report")
    print(f"Scores: {path}")
    if context.repetitions > 1:
        agreement.print_summary(context)
    if context.model:
        print(f"Run cost: ${context.run_cost:.4f}")


# Program entry point
if __name__ == "__main__":
    alr.main_guard(lasv_main)
