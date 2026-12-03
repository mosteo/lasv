#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Write the results of a LASV context for human review: OUT/results.xlsx
(sheets Pairs, Diagnoses, Specs, Changes; filterable) and one HTML page
per changed spec under OUT/diffs/, linked from the workbook, with the
side-by-side diff and every analyzer's findings at their lines.

Run it from the folder LASV ran in: spec paths are relative to it.

Usage:
    python lasv_report.py [--context lasv.yaml] [--out report] [--vetting]
                          [CRATE...]

With --vetting, also OUT/vetting.xlsx: the author's checklist per pair
and per changed spec, and every .ads file of each release marked as
included or not (needs alr to locate the releases). Never overwritten.
"""

import argparse
import os
import sys

import yaml

from lasv import alr, bench, report, vetting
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
    parser.add_argument("--vetting", action="store_true",
                        help="Also write the vetting checklist.")
    args = parser.parse_args()

    if not os.path.exists(args.context):
        print(f"Error: {args.context} not found.")
        sys.exit(1)
    with open(args.context, encoding="utf-8") as f:
        data = yaml.load(f, Loader=YAML_LOADER) or {}
    bench.exit_if_mixed(data, None)
    pairs = report.collect(data, args.crates or None)
    os.makedirs(args.out, exist_ok=True)
    pages = report.write_diff_pages(pairs, args.out)
    workbook = os.path.join(args.out, "results.xlsx")
    report.write_workbook(pairs, workbook, os.path.abspath(args.context))
    print(f"{len(pairs)} pairs, {pages} diff pages; open {workbook}")
    if args.vetting:
        try:
            print(f"Checklist: {vetting.write_vetting(pairs, args.out)}")
        except FileExistsError as e:
            print(f"Warning: {e}")


if __name__ == "__main__":
    alr.main_guard(main)
