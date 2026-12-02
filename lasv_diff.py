#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Compare a release of a crate with its previous release using meld.

The previous release is the one the stored diagnosis was made against
(from_version in lasv.yaml), or else the one the index reports. Both
are located as LASV stores them (alr get --dirname), and meld opens the
crate's own folder, also for crates published from a subfolder of a
shared repository.

Usage:
    python lasv_diff.py <crate_name> <version> [--from <version>]

Example:
    python lasv_diff.py hello 1.0.2
"""

import argparse
import os
import subprocess
import sys
from typing import Optional

import yaml

from lasv import releases
from lasv.discovery import find_crate_root


def stored_previous_version(crate: str, version: str,
                            context_file: str = "lasv.yaml"
                            ) -> Optional[str]:
    """The previous release recorded by the last diagnosis, if any."""
    if not os.path.exists(context_file):
        return None
    with open(context_file, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    release = (data.get("crates", {}).get(crate, {}) or {}) \
        .get("releases", {}).get(version, {}) or {}
    return (release.get("diagnosis") or {}).get("from_version")


def release_folder(crate: str, version: str) -> Optional[str]:
    """The crate's folder inside a release on disk, or None."""
    try:
        path = releases.get_release_path(crate, version)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    if not os.path.isdir(path):
        return None
    return find_crate_root(path, crate) or path


def main() -> None:
    """Main entry point for lasv_diff."""
    parser = argparse.ArgumentParser(
        description="Compare a release with its previous one using meld."
    )
    parser.add_argument("crate", help="Name of the crate to compare.")
    parser.add_argument("version", help="Version to compare.")
    parser.add_argument(
        "--from", dest="from_version",
        help="Previous version (default: stored diagnosis, then index)."
    )
    args = parser.parse_args()

    previous = (args.from_version
                or stored_previous_version(args.crate, args.version)
                or releases.find_previous_version(args.crate,
                                                  args.version))
    if previous is None:
        print(f"Error: no release of {args.crate} before {args.version}.")
        sys.exit(1)

    old = release_folder(args.crate, previous)
    new = release_folder(args.crate, args.version)
    for version, folder in ((previous, old), (args.version, new)):
        if folder is None:
            print(f"Error: {args.crate}={version} is not on disk "
                  "(retrieve it with lasv_main.py --find-pairs).")
            sys.exit(1)

    print(f"Comparing {args.crate} {previous} -> {args.version}:")
    print(f"  Previous: {old}")
    print(f"  Current:  {new}")
    try:
        subprocess.run(["meld", old, new], check=True)
    except FileNotFoundError:
        print("Error: 'meld' command not found.")
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        print(f"Error running meld: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
