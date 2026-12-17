#!/usr/bin/env python3
"""Capture Buy Now ciphertext referenced by one database dump; restore into a new directory.

capture reads pg_restore's data-only COPY output on stdin. It never reads an upload's
original filename or a key from the host. The repository's dump is always in COPY format.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
from contextlib import contextmanager
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from uuid import UUID

from recovery import RecoveryError, digest


MAX_CIPHERTEXT = 25 * 1024 * 1024 + 32
COPY = re.compile(rb"COPY public\.telephony_number_request_documents \(([^)]+)\) FROM stdin;")
STAMP = "database.sha256"
COUNT = "document-count"


def checksum_record(text: str) -> tuple[str, bool]:
    """Read the ordinary checksum line and the optional dump-bound requirement."""
    lines = text.strip().splitlines()
    if not lines or not re.fullmatch(r"[0-9a-f]{64}", lines[0].split(maxsplit=1)[0]):
        raise RecoveryError("the dump checksum is malformed")
    if len(lines) == 1:
        return lines[0], False
    digest_field = lines[0].split(maxsplit=1)[0]
    if lines[1:] != [f"# number-request-documents-required {digest_field}"]:
        raise RecoveryError("the document requirement does not match the database checksum")
    return lines[0], True


def valid_key(value: str) -> bool:
    tenant, sep, doc = value.partition("/")
    try:
        return bool(sep and str(UUID(tenant)) == tenant and doc.endswith(".tnr") and str(UUID(doc[:-4])) == doc[:-4])
    except ValueError:
        return False


def archived_rows(lines):
    columns = None
    complete = False
    for raw in lines:
        line = raw.rstrip(b"\r\n")
        if columns is None:
            match = COPY.fullmatch(line)
            if match:
                if complete:
                    raise RecoveryError("duplicate document table in dump")
                names = match.group(1).split(b", ")
                columns = [names.index(name) for name in (b"tenant_id", b"id", b"storage_key", b"size_bytes", b"files_deleted_at")]
            continue
        if line == b"\\.":
            complete, columns = True, None
            continue
        fields = line.split(b"\t")
        tenant, document, key, size, deleted = (fields[pos] for pos in columns)
        if deleted != b"\\N":
            continue
        name = key.decode("ascii")
        if not valid_key(name) or key != tenant + b"/" + document + b".tnr":
            raise RecoveryError("document reference in dump is invalid")
        length = int(size) + 32
        if not 32 < length <= MAX_CIPHERTEXT:
            raise RecoveryError("document length in dump is invalid")
        yield name, length
    if not complete or columns is not None:
        raise RecoveryError("document table is missing or incomplete in dump")


def _add(tar, name, data):
    info = tarfile.TarInfo(name)
    info.mode, info.size = 0o600, len(data)
    info.pax_headers["TALKY.sha256"] = hashlib.sha256(data).hexdigest()
    tar.addfile(info, io.BytesIO(data))


@contextmanager
def _new_archive(output):
    with tempfile.TemporaryDirectory(prefix=".number-docs-", dir=output.parent) as work:
        private = Path(work) / "files.tar"
        fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as stream, tarfile.open(fileobj=stream, mode="w") as tar:
            yield tar
        os.link(private, output)


def object_reader():
    """Read only the encrypted bytes referenced in the verified dump."""
    try:
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3", endpoint_url=os.getenv("S3_ENDPOINT_URL") or None,
            region_name=os.getenv("S3_REGION", "us-east-1"),
            aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
            config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}),
        )
        bucket = os.environ["S3_BUCKET_NAME"]
    except Exception as exc:
        raise RecoveryError("document backup storage unavailable") from exc

    def read(name, limit):
        try:
            remote_name = "number-requests/" + name
            stream = client.get_object(Bucket=bucket, Key=remote_name)["Body"]
            try:
                return stream.read(limit)
            finally:
                stream.close()
        except Exception as exc:
            raise RecoveryError("could not read encrypted document") from exc

    return read


def capture(lines, root: Path, output: Path, database_hash: str, *, read_object=None):
    if not re.fullmatch("[0-9a-f]{64}", database_hash):
        raise RecoveryError("database checksum is invalid")
    seen = set()
    with _new_archive(output) as archive:
        _add(archive, STAMP, database_hash.encode("ascii"))
        for key, length in archived_rows(lines):
            path = root / key
            if key in seen or (read_object is None and any(p.is_symlink() for p in (path, *path.parents))):
                raise RecoveryError("document reference is duplicated or points to a symbolic link")
            seen.add(key)
            if read_object is None:
                with path.open("rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != length:
                        raise RecoveryError("stored document length differs from dump")
                    data = source.read(length + 1)
            else:
                data = read_object(key, length + 1)
            if len(data) != length or not data.startswith(b"TNR1"):
                raise RecoveryError("stored file is not complete document ciphertext")
            _add(archive, key, data)
        _add(archive, COUNT, str(len(seen)).encode("ascii"))
    return len(seen)


def restore(archive: Path, dump: Path, destination: Path):
    if destination.exists() or destination.is_symlink() or any(p.is_symlink() for p in destination.parents):
        raise RecoveryError("a new private restore directory is required")
    expected_hash = digest(dump).encode("ascii")
    seen = set()
    with tempfile.TemporaryDirectory(prefix=".number-docs-", dir=destination.parent) as tmp:
        staging = Path(tmp) / "documents"
        staging.mkdir(mode=0o700)
        with tarfile.open(archive, "r:") as tar:
            for member in tar:
                name = member.name
                if (COUNT in seen or (name not in {STAMP, COUNT} and not valid_key(name)) or name in seen or not member.isreg()
                        or not 0 < member.size <= MAX_CIPHERTEXT):
                    raise RecoveryError("unexpected document archive member")
                seen.add(name)
                with tar.extractfile(member) as source:
                    data = source.read(member.size + 1)
                if len(data) != member.size or hashlib.sha256(data).hexdigest() != member.pax_headers.get("TALKY.sha256"):
                    raise RecoveryError("document archive checksum mismatch")
                if name == STAMP:
                    if data != expected_hash:
                        raise RecoveryError("document archive belongs to another database dump")
                elif name == COUNT:
                    if data != str(len(seen) - 2).encode("ascii"):
                        raise RecoveryError("document archive count mismatch")
                else:
                    if not data.startswith(b"TNR1") or len(data) <= 32:
                        raise RecoveryError("document archive member is not ciphertext")
                    target = staging / name
                    target.parent.mkdir(mode=0o700, exist_ok=True)
                    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as out:
                        out.write(data)
        if STAMP not in seen or COUNT not in seen:
            raise RecoveryError("document archive is incomplete")
        # Claim the new path exclusively. File contents have already been verified.
        destination.mkdir(mode=0o700)
        try:
            for tenant in staging.iterdir():
                tenant.rename(destination / tenant.name)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return len(seen) - 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--root", required=True, type=Path)
    cap.add_argument("--output", required=True, type=Path)
    cap.add_argument("--database-sha256", required=True)
    rec = sub.add_parser("restore")
    rec.add_argument("--archive", required=True, type=Path)
    rec.add_argument("--dump", required=True, type=Path)
    rec.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "capture":
            mode = os.getenv("NUMBER_REQUEST_DOCUMENTS_BACKEND", "local").strip().lower()
            if mode not in {"local", "s3"}:
                raise RecoveryError("unsupported document source")
            count = capture(sys.stdin.buffer, args.root, args.output, args.database_sha256,
                            read_object=object_reader() if mode == "s3" else None)
        else:
            count = restore(args.archive, args.dump, args.destination)
        print(f"number request document {args.command}: ok files={count}")
        return 0
    except (RecoveryError, OSError, ValueError, tarfile.TarError, EOFError, IndexError) as exc:
        print(f"number request document {args.command} failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
