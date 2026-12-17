#!/usr/bin/env python3
"""Restricted SSH forced command. Run as the dedicated OpenSIPS table writer."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

SCHEMAS = Path("/usr/share/opensips/dbtext/opensips")
TABLES = ("address", "registrant")
RECEIPT = "inventory.sha256"


def mi(command):
    result = subprocess.run(["opensips-cli", "-o", "fifo_file=/run/opensips/opensips_fifo",
                             "-x", "mi", command], check=True, capture_output=True, timeout=5)
    body = result.stdout.strip()
    if command in {"address_reload", "reg_reload"} and body not in (b"OK", b'"OK"'):
        raise RuntimeError("management command not confirmed")
    return body


@contextmanager
def exclusive(target):
    import fcntl

    fd = os.open(target / ".update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def reload_pair():
    mi("address_reload")
    mi("reg_reload")


def staged(directory, name, data):
    path = directory / name
    path.write_bytes(data)
    path.chmod(0o640)
    return path


def receive(stream, target):
    expected = {*TABLES, RECEIPT}
    files = {}
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            if (member.name not in expected or member.name in files
                    or not member.isfile() or not 0 < member.size <= 4_194_304):
                raise ValueError("invalid inventory")
            files[member.name] = archive.extractfile(member).read()
    if set(files) != expected:
        raise ValueError("incomplete inventory")
    digest = hashlib.sha256(files["address"] + files["registrant"]).hexdigest()
    if files[RECEIPT] != (digest + "\n").encode():
        raise ValueError("invalid digest")
    if target.is_symlink() or not target.is_dir():
        raise ValueError("invalid target")
    for name in TABLES:
        header = (SCHEMAS / name).read_bytes().splitlines()[0].rstrip()
        if (not files[name].endswith(b"\n") or b"\0" in files[name]
                or header != files[name].splitlines()[0].rstrip()):
            raise ValueError("schema mismatch")
    with exclusive(target):
        if any((target / name).is_symlink() for name in expected):
            raise ValueError("unsafe destination")
        # Both tables must be bootstrapped before first use. If a reload
        # fails we must be able to put back a complete, known pair.
        previous = {name: (target / name).read_bytes() for name in TABLES}
        receipt = target / RECEIPT
        last = receipt.read_bytes() if receipt.is_file() else None
        if last == files[RECEIPT] and all(previous[name] == files[name] for name in TABLES):
            return
        with tempfile.TemporaryDirectory(dir=target) as tmp:
            folder = Path(tmp)
            for name in TABLES:
                staged(folder, name, files[name])
                staged(folder, name + ".previous", previous[name])
            staged(folder, RECEIPT, files[RECEIPT])
            receipt.unlink(missing_ok=True)
            try:
                for name in TABLES:
                    (folder / name).replace(target / name)
                reload_pair()
                (folder / RECEIPT).replace(receipt)
            except Exception:
                for name in TABLES:
                    (folder / (name + ".previous")).replace(target / name)
                reload_pair()
                if last is not None:
                    staged(folder, RECEIPT, last).replace(receipt)
                raise


def main():
    os.umask(0o027)
    command = os.getenv("SSH_ORIGINAL_COMMAND")
    if command == "install-inventory":
        receive(sys.stdin.buffer, Path("/etc/opensips/dbtext"))
    elif command == "health-state":
        report = Path("/var/lib/talky-ha-watch/edge.json")
        if report.is_symlink() or report.stat().st_size > 2048:
            raise ValueError("invalid edge observation")
        data = json.loads(report.read_bytes())
        print(json.dumps({name: data[name] for name in ("node", "time", "held", "healthy")}))
    elif command == "registration-state":
        rows = json.loads(mi("reg_list"))["Records"]
        print(json.dumps([{field: item[field] for field in ("AOR", "state", "enabled")}
                          for item in rows]))
    else:
        raise ValueError("unsupported request")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Inventory operation failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
