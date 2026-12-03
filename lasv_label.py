#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Human-labelled sample (roadmap Step 4, paper/plan/codebook.md).

    python lasv_label.py sample DIR [--size 60] [--calibration 12]
                                    [--seed 2027] [--per-crate 2]
                                    [--bumps major,minor,patch]
        Draw changed specs from the detector's diagnoses ('lal' analyzer,
        run LASV with --detector first) and write DIR/sample.yaml, blind
        pages under DIR/pages/ and DIR/labels.xlsx to fill in. Never
        overwrites an existing labels.xlsx.

    python lasv_label.py compare DIR
        Read DIR/labels.xlsx back and write DIR/comparison.xlsx: the
        human verdict of each item next to every analyzer's, agreement
        per analyzer, and review pages with all findings and the labels.

Run it from the folder LASV ran in: spec paths are relative to it.
"""

import argparse
import os
import sys

import yaml

from lasv import bench, labels, report
from lasv.context import YAML_LOADER


def load_context(path: str) -> dict:
    """The data of a LASV context file."""
    if not os.path.exists(path):
        print(f"Error: {path} not found.")
        sys.exit(1)
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=YAML_LOADER) or {}


def main() -> None:
    """Sample or compare."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--context", default="lasv.yaml",
                        help="LASV context file (default lasv.yaml).")
    sub = parser.add_subparsers(dest="command", required=True)
    sample = sub.add_parser("sample", help="Draw a sample to label.")
    sample.add_argument("dir")
    sample.add_argument("--size", type=int, default=60)
    sample.add_argument("--calibration", type=int, default=12,
                        help="Items the detector rules on (default 12).")
    sample.add_argument("--seed", type=int, default=2027)
    sample.add_argument("--per-crate", type=int, default=2)
    sample.add_argument("--bumps", default="major,minor,patch")
    compare = sub.add_parser("compare", help="Compare labels with "
                             "the analyzers.")
    compare.add_argument("dir")
    args = parser.parse_args()

    data = load_context(args.context)
    bench.exit_if_mixed(data, None)
    if args.command == "sample":
        params = {"size": args.size, "calibration": args.calibration,
                  "seed": args.seed, "per_crate": args.per_crate,
                  "bumps": args.bumps, "context": args.context}
        items, population = labels.draw(
            report.collect(data), args.size, args.calibration, args.seed,
            set(args.bumps.split(",")), args.per_crate)
        try:
            labels.write_sample(items, population, params, args.dir)
        except FileExistsError as e:
            print(f"Error: {e}")
            sys.exit(1)
        print(f"{len(items)} items drawn from {population}")
        print(f"Fill in {os.path.join(args.dir, labels.LABELS_FILE)}")
    else:
        path, problems = labels.compare(args.dir, data)
        for problem in problems:
            print(f"Warning: {problem}")
        print(f"Wrote {path}")


if __name__ == "__main__":
    main()
