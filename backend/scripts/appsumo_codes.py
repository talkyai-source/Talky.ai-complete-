"""Generate and review private code batches. Never pass a code on the command line."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

import asyncpg

from app.domain.services.appsumo import codes
from app.domain.services.appsumo.licenses import DealError

ROOT = Path(__file__).resolve().parents[2]


def private_path(path: Path) -> Path:
    target = path.resolve()
    if (path.is_symlink() or target.is_relative_to(ROOT) or target.suffix.lower() != ".csv"
            or any((directory / ".git").exists() for directory in target.parents)):
        raise DealError("private_file_required")
    return target


def _check_file(fd: int, path: Path) -> None:
    details = os.fstat(fd)
    if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1 or path.is_symlink()
            or not os.path.samestat(details, path.stat())):
        raise DealError("private_file_required")
    if os.name == "posix" and (details.st_uid != os.getuid() or stat.S_IMODE(details.st_mode) & 0o077):
        raise DealError("private_file_required")
    if os.name == "nt":
        _check_windows_acl(path)


def _check_windows_acl(path: Path) -> None:
    """A Windows mode of 0600 alone does not restrict access."""
    import subprocess

    script = r"""
    $ErrorActionPreference = 'Stop'
    $sid = [Security.Principal.SecurityIdentifier]
    $caller = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl = [System.IO.File]::GetAccessControl($env:TALKLEE_PRIVATE_BATCH)
    if ($acl.GetOwner($sid).Value -ne $caller) { exit 1 }
    # S-1-3-4 represents the current file owner, checked above.
    $rules = $acl.GetAccessRules($true, $true, $sid)
    if ($rules.Count -eq 0) { exit 1 }
    foreach ($rule in $rules) {
        if ($rule.AccessControlType -eq 'Allow' -and
            $rule.IdentityReference.Value -notin @($caller,'S-1-3-4','S-1-5-18','S-1-5-32-544')) { exit 1 }
    }
    """
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
        env={"SystemRoot": os.environ["SystemRoot"], "TALKLEE_PRIVATE_BATCH": str(path)},
        capture_output=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise DealError("private_file_required")


def _file(args) -> bytes:
    path = private_path(args.file)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    if args.action == "generate":
        raw = codes.generate(args.product, args.version, args.count)
        with os.fdopen(os.open(path, flags | os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb") as output:
            _check_file(output.fileno(), path)
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        return raw
    if not path.is_file():
        raise DealError("private_file_required")
    with os.fdopen(os.open(path, flags | os.O_RDONLY), "rb") as source:
        _check_file(source.fileno(), path)
        return source.read(codes.MAX_BYTES + 1)


async def _write(dsn: str, batch: codes.Batch, *, revoke: bool) -> int:
    conn = await asyncpg.connect(dsn, timeout=10, command_timeout=30)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='5s'")
            await conn.execute("SET LOCAL search_path=pg_catalog,public")
            await conn.execute("SET LOCAL app.bypass_rls='on'")
            return await (codes.revoke_batch if revoke else codes.load_batch)(conn, batch)
    finally:
        await conn.close(timeout=5)


def _run(args):
    raw = _file(args)
    batch = codes.parse_csv(raw)
    digest = hashlib.sha256(raw).hexdigest()
    result = {"product": batch.product, "version": batch.version, "count": len(batch.references), "sha256": digest}
    if args.action in ("import", "revoke"):
        if os.getenv("APPSUMO_PRODUCT_ID") != str(batch.product):
            raise DealError("wrong_product")
        if args.approve != digest:
            raise DealError("approval_mismatch")
        if args.action == "import" and os.getenv("APPSUMO_CODE_REDEMPTION_ENABLED", "").casefold() != "true":
            raise DealError("codes_disabled")
        dsn = os.getenv("DATABASE_URL")
        if not dsn:
            raise DealError("database_unconfigured")
        result["changed"] = asyncio.run(_write(dsn, batch, revoke=args.action == "revoke"))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("generate", "validate", "import", "revoke"):
        cmd = actions.add_parser(action, allow_abbrev=False)
        cmd.add_argument("file", type=Path, help="Private CSV outside the repository")
        if action == "generate":
            cmd.add_argument("--product", type=int, required=True)
            cmd.add_argument("--version", required=True)
            cmd.add_argument("--count", type=int, required=True)
        if action in ("import", "revoke"):
            cmd.add_argument("--approve", required=True, help="SHA-256 of this reviewed batch")
    args = parser.parse_args(argv)
    try:
        result = _run(args)
    except DealError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except Exception:
        print('{"error":"batch_unconfirmed"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
