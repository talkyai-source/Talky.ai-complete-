#!/usr/bin/env python3
"""Compare the packages installed for this interpreter with a lock file.

Usage:
    python scripts/check_installed_packages.py requirements.lock [--allow-extra]

Exit 0 only when the installed set equals the lock.  pip, setuptools and
wheel are ignored unless the lock names them.  A package installed more than
once (a stale copy left by an interrupted upgrade) is a failure.  Standard
library only, so it runs before anything else is installed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from importlib import metadata
from pathlib import Path
from typing import Dict, List, Tuple

IGNORED = frozenset({"pip", "setuptools", "wheel"})
# A lock line is a name, two equals signs and one version: no extras, no
# markers, no ranges, no wildcards.  Anything else would be read differently
# by pip than by this check, so it is refused.
_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)\Z")


def normalize(name: str) -> str:
    """PEP 503 name normalisation."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> Dict[str, str]:
    """Read ``name==version`` lines; comments and blank lines are skipped."""
    pins: Dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN.match(line)
        if match is None:
            raise ValueError(f"expected a plain name==version pin on line {number}")
        name = normalize(match.group(1))
        if name in pins:
            raise ValueError(f"duplicate entry: {name}")
        pins[name] = match.group(2)
    if not pins:
        raise ValueError("lock contains no packages")
    return pins


def read_installed() -> Dict[str, str]:
    """Installed versions; the first copy on the path wins, as it does for import."""
    installed: Dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            installed.setdefault(normalize(name), dist.version)
    return installed


def find_duplicates() -> Dict[str, List[str]]:
    """Report competing metadata even if both copies claim the same version."""
    # Deduplicate the search roots, not the distributions inside a root.
    # Two distinct .dist-info directories can describe the same package.
    roots = dict.fromkeys(
        os.path.normcase(os.path.realpath(entry)) for entry in sys.path if isinstance(entry, str)
    )
    copies: Dict[str, List[str]] = {}
    for dist in metadata.distributions(path=list(roots)):
        name = dist.metadata["Name"]
        if not name:
            continue
        copies.setdefault(normalize(name), []).append(dist.version or "<missing>")
    return {
        name: sorted(set(found))
        for name, found in copies.items()
        if len(found) > 1
    }


def compare(
    installed: Dict[str, str],
    locked: Dict[str, str],
    allow_extra: bool = False,
) -> Tuple[List[str], List[str], bool]:
    """Return (problem lines, note lines, ok).  Pure: no I/O."""
    installed = {normalize(k): v for k, v in installed.items()}
    locked = {normalize(k): v for k, v in locked.items()}
    problems: List[str] = []
    notes: List[str] = []
    for name in sorted(locked):
        if name not in installed:
            problems.append(f"missing: {name}=={locked[name]}")
        elif installed[name] != locked[name]:
            problems.append(
                f"version differs: {name} installed {installed[name]}, lock {locked[name]}"
            )
    for name in sorted(set(installed) - set(locked) - IGNORED):
        line = f"not in lock: {name}=={installed[name]}"
        (notes if allow_extra else problems).append(line)
    return problems, notes, not problems


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path, help="lock file with name==version lines")
    parser.add_argument(
        "--allow-extra",
        action="store_true",
        help="installed packages missing from the lock are a note, not a failure",
    )
    args = parser.parse_args(argv)
    try:
        locked = parse_lock(args.lock.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"FAIL: {exc}")
        return 1
    problems, notes, ok = compare(read_installed(), locked, args.allow_extra)
    for name, versions in sorted(find_duplicates().items()):
        problems.append(f"installed more than once: {name} ({', '.join(versions)})")
    ok = not problems
    for line in problems:
        print(line)
    for line in notes:
        print(f"note: {line}")
    if not ok:
        print(f"FAIL: {len(problems)} difference(s)")
    elif notes:
        print(f"OK: all locked versions installed, {len(notes)} extra package(s) allowed")
    else:
        print("OK: installed set equals the lock")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
