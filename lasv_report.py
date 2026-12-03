#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Write the results of a LASV context for human review: OUT/results.xlsx
(sheets Pairs, Diagnoses, Specs, Changes; filterable) and one HTML page
per changed spec under OUT/diffs/, linked from the workbook, with the
side-by-side diff and every analyzer's findings at their lines.

Run it from the folder LASV ran in: spec paths are relative to it.

Usage:
    python lasv_report.py [--context lasv.yaml] [--out report] [CRATE...]
"""

import argparse
import os
import sys

import yaml

from lasv import report
from lasv.context import YAML_LOADER


def main() -> None:
    """Generate the report."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("crates", nargs="*", help="Only these crates.")
    parser.add_argument("--context", default="lasv.yaml",
                        help="LASV context file (default lasv.yaml).")
    parser.add_argument("--out", default="report",
                        help="Output folder (default report).")
    args = parser.parse_args()

    if not os.path.exists(args.context):
        print(f"Error: {args.context} not found.")
        sys.exit(1)
    with open(args.context, encoding="utf-8") as f:
        data = yaml.load(f, Loader=YAML_LOADER) or {}
    pairs = report.collect(data, args.crates or None)
    os.makedirs(args.out, exist_ok=True)
    pages = report.write_diff_pages(pairs, args.out)
    workbook = os.path.join(args.out, "results.xlsx")
    report.write_workbook(pairs, workbook, os.path.abspath(args.context))
    print(f"{len(pairs)} pairs, {pages} diff pages; open {workbook}")


if __name__ == "__main__":
    main()
