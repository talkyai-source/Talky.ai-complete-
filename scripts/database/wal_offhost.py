#!/usr/bin/env python3
"""Join both nodes' immutable WAL files on one pinned encrypted remote mount."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from offhost import _path, inspect_remote  # noqa: E402
from recovery import Gpg, RecoveryError, digest, sync_file  # noqa: E402

WAL = re.compile(r"(?:[0-9A-F]{24}(?:\.partial|\.[0-9A-F]{8}\.backup)?|[0-9A-F]{8}\.history)")


def stamp(path):
    info = _path(path).stat()
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def ship(archive, remote, state, cipher, check):
    """Verify new files by decryption. Retry interrupted copies without overwriting."""
    archive = _path(archive, directory=True)
    remote = _path(remote, directory=True)
    state = _path(state, directory=True)
    identity = check()
    copied = verified = 0
    for source in sorted(archive.iterdir()):
        if not WAL.fullmatch(source.name):
            continue
        local = stamp(source)
        if local[1] == 0:
            raise RecoveryError("empty WAL file")
        target = remote / (source.name + ".gpg")
        marker = state / source.name
        if target.exists() and marker.exists():
            saved = json.loads(_path(marker).read_text(encoding="utf-8"))
            if saved == [identity, local, stamp(target)]:
                continue
        if check() != identity:
            raise RecoveryError("archive mount changed")
        original = (digest(source), local[1])
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=remote, prefix=".wal-") as temp:
                pending = Path(temp) / "segment.gpg"
                cipher.encrypt(source, pending)
                sync_file(pending)
                if cipher.decrypted_digest(pending) != original or stamp(source) != local:
                    raise RecoveryError("staged WAL copy failed verification")
                if check() != identity:
                    raise RecoveryError("archive mount changed")
                try:
                    os.link(pending, target)
                    copied += 1
                except FileExistsError:
                    pass  # The other node may have published the same timeline history.
        before = stamp(target)
        if cipher.decrypted_digest(target) != original:
            raise RecoveryError("conflicting or corrupt WAL archive")
        if before != stamp(target) or stamp(source) != local or check() != identity:
            raise RecoveryError("archive changed during verification")
        with tempfile.TemporaryDirectory(dir=state) as temp:
            receipt = Path(temp) / "verified"
            receipt.write_text(json.dumps([identity, local, before]), encoding="utf-8")
            receipt.replace(marker)
        verified += 1
    if check() != identity:
        raise RecoveryError("archive mount changed")
    return {"published": copied, "verified": verified}


def restore(remote, destination, cipher, check):
    """Decrypt into a fresh private directory. PITR must still prove continuity."""
    identity = check()
    remote = _path(remote, directory=True)
    parent = _path(destination.parent, directory=True)
    destination.mkdir(mode=0o700)
    count = 0
    for item in sorted(remote.glob("*.gpg")):
        if not WAL.fullmatch(item.stem):
            raise RecoveryError("unrecognized archive member")
        with tempfile.TemporaryDirectory(dir=parent) as temp:
            pending = Path(temp) / item.stem
            cipher.decrypt(_path(item), pending)
            if not pending.stat().st_size or check() != identity:
                raise RecoveryError("invalid WAL archive")
            sync_file(pending)
            os.link(pending, destination / item.stem)
            count += 1
    if count == 0:
        raise RecoveryError("no WAL files restored")
    return {"restored": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    send = sub.add_parser("ship")
    send.add_argument("--archive", required=True, type=Path)
    send.add_argument("--state", required=True, type=Path)
    sub.add_parser("restore").add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        root = Path(os.environ["TALKY_OFFHOST_ROOT"]) / "wal"
        cipher = Gpg(Path(os.environ["TALKY_OFFHOST_PASSPHRASE_FILE"]))

        def check():
            return inspect_remote(root, os.environ["TALKY_OFFHOST_SOURCE"],
                                  os.environ["TALKY_OFFHOST_FSTYPE"])

        check()
        if args.operation == "ship":
            result = ship(args.archive, root, args.state, cipher, check)
        else:
            result = restore(root, args.destination, cipher, check)
        print(json.dumps(result))
    except (OSError, KeyError, ValueError, RecoveryError) as exc:
        print(f"WAL operation failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
