#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build the mutation benchmark (roadmap Step 4, layer 3b): real public
specs from the releases on disk, each with one controlled edit whose
label follows by construction. Every pair is syntax-checked with GNAT
(gnat compile -gnats); pairs that fail are discarded.

Usage:
    python lasv_mutate.py --out DIR [--per-operator N] [--seed S]

Writes DIR/pairs/<id>/{old,new}.ads and DIR/index.jsonl.
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile

from lasv.discovery import discover_specs
from lasv.mutations import OPERATORS, mutate
from lasv.releases import is_private_package
from lasv.specs import read_spec


def find_gnat() -> str | None:
    """gnat on PATH, else the newest Alire native toolchain."""
    on_path = shutil.which("gnat")
    if on_path:
        return on_path
    base = os.path.expanduser("~/.local/share/alire/toolchains")
    if not os.path.isdir(base):
        return None
    native = sorted(d for d in os.listdir(base)
                    if d.startswith("gnat_native_"))
    for d in reversed(native):
        gnat = os.path.join(base, d, "bin", "gnat")
        if os.path.isfile(gnat):
            return gnat
    return None


def syntax_ok(gnat: str, filename: str, text: str) -> bool:
    """True if GNAT accepts the spec's syntax (Ada 2022)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        result = subprocess.run(
            [gnat, "compile", "-gnats", "-gnat2022", filename],
            cwd=tmp, capture_output=True, text=True, check=False)
        return result.returncode == 0


def candidate_specs(min_bytes: int, max_bytes: int
                    ) -> list[tuple[str, str]]:
    """(crate, path) of small public specs of each crate's newest
    release on disk."""
    found = []
    for crate in sorted(os.listdir("releases")):
        crate_dir = os.path.join("releases", crate)
        folders = sorted(d for d in os.listdir(crate_dir)
                         if os.path.isdir(os.path.join(crate_dir, d)))
        if not folders:
            continue
        specs = discover_specs(os.path.join(crate_dir, folders[-1]), crate)
        for path in sorted(specs.specs.values()):
            size = os.path.getsize(path)
            if min_bytes <= size <= max_bytes and \
                    not is_private_package(path):
                found.append((crate, path))
    return found


def main() -> None:
    """Generate the benchmark."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--out", required=True, help="Output folder.")
    parser.add_argument("--per-operator", type=int, default=12)
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--min-bytes", type=int, default=300)
    parser.add_argument("--max-bytes", type=int, default=8192)
    args = parser.parse_args()

    gnat = find_gnat()
    if gnat is None:
        print("Error: no GNAT found (needed for the syntax check).")
        sys.exit(1)
    rng = random.Random(args.seed)
    specs = candidate_specs(args.min_bytes, args.max_bytes)
    rng.shuffle(specs)
    print(f"{len(specs)} candidate specs; GNAT: {gnat}")

    os.makedirs(os.path.join(args.out, "pairs"), exist_ok=True)
    index = []
    for operator in OPERATORS:
        used_crates: set[str] = set()
        made = 0
        for crate, path in specs:
            if made >= args.per_operator:
                break
            if crate in used_crates:
                continue
            old = read_spec(path)
            mutation = mutate(old, operator, rng)
            if mutation is None:
                continue
            name = os.path.basename(path)
            if not (syntax_ok(gnat, name, old)
                    and syntax_ok(gnat, name, mutation.new_text)):
                continue
            pair_id = f"{operator}-{made + 1:02d}"
            folder = os.path.join(args.out, "pairs", pair_id)
            os.makedirs(folder, exist_ok=True)
            for fname, text in (("old.ads", old),
                                ("new.ads", mutation.new_text)):
                with open(os.path.join(folder, fname), "w",
                          encoding="utf-8") as f:
                    f.write(text)
            index.append({
                "pair_id": pair_id, "operator": operator, "crate": crate,
                "source": path, "file": name,
                "severity": mutation.severity,
                "category": mutation.category,
                "entity": mutation.entity,
                "description": mutation.description, "seed": args.seed,
            })
            used_crates.add(crate)
            made += 1
        print(f"{operator}: {made}")
    with open(os.path.join(args.out, "index.jsonl"), "w",
              encoding="utf-8") as f:
        for row in index:
            f.write(json.dumps(row) + "\n")
    print(f"{len(index)} pairs written to {args.out}")


if __name__ == "__main__":
    main()
