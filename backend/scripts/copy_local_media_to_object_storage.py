#!/usr/bin/env python3
"""Copy local media to S3 during a write freeze. Default to a read-only inventory."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import UUID

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.domain.services import media_privacy  # noqa: E402

CLEANUP_LOCK = 72741001
CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Media:
    table: str
    columns: str
    available: str
    root_setting: str
    default: str
    update: str


TYPES = {
    "recording": Media(
        "recordings_s3", "call_id, s3_key AS location, file_size_bytes AS length, mime_type AS mime",
        "s3_bucket='local' AND status='uploaded'", "LOCAL_RECORDINGS_DIR", "recordings",
        """UPDATE recordings_s3 SET s3_bucket=$4, s3_key=$5, s3_region=$6
           WHERE tenant_id=$1 AND id=$2 AND s3_key=$3 AND s3_bucket='local'
             AND status='uploaded' AND file_size_bytes=$7 RETURNING id""",
    ),
    "call_feedback": Media(
        "call_feedback", "call_id, audio_key AS location, "
        "audio_size_bytes AS length, "
        "audio_mime_type AS mime, audio_sha256 AS expected",
        "audio_storage_provider='local' AND audio_bucket='local'", "LOCAL_FEEDBACK_DIR", "feedback_audio",
        """UPDATE call_feedback SET audio_bucket=$4, audio_key=$5, audio_storage_provider='s3'
           WHERE tenant_id=$1 AND id=$2 AND audio_key=$3 AND audio_storage_provider='local'
             AND audio_bucket='local' AND audio_sha256=$6 AND audio_size_bytes=$7 RETURNING id""",
    ),
    "attachment": Media(
        "support_ticket_attachments", "uploaded_by, storage_key AS location, size_bytes AS length, content_type AS mime",
        "storage_backend='local'", "SUPPORT_ATTACHMENT_LOCAL_DIR", "support_attachments",
        """UPDATE support_ticket_attachments SET storage_backend='s3'
           WHERE tenant_id IS NOT DISTINCT FROM $1::uuid AND id=$2 AND storage_key=$3
             AND storage_backend='local' AND size_bytes=$4 RETURNING id""",
    ),
    "document": Media(
        "telephony_number_request_documents",
        "storage_key AS location, size_bytes + 32 AS length, 'application/octet-stream' AS mime",
        "files_deleted_at IS NULL", "NUMBER_REQUEST_DOCUMENTS_DIR", "number_request_documents",
        # The storage selector is global. Keep the encrypted document identity
        # unchanged and recheck it in the same locked row before the cutover.
        """SELECT id FROM telephony_number_request_documents
           WHERE tenant_id=$1 AND id=$2 AND storage_key=$3 AND size_bytes+32=$4
             AND files_deleted_at IS NULL FOR UPDATE""",
    ),
}


class CopyError(RuntimeError):
    pass


def paths(kind, row):
    info = TYPES[kind]
    root = Path(os.environ.get(info.root_setting) or info.default).absolute()
    stored = row["location"]
    path = Path(stored)
    if kind in {"recording", "call_feedback"}:
        if not path.is_absolute():
            raise CopyError("expected absolute source")
    else:
        if path.is_absolute() or "\\" in stored or path.as_posix() != stored:
            raise CopyError("invalid relative name")
        path = root / path
    relative = path.relative_to(root)
    if ".." in relative.parts or any(parent.is_symlink() for parent in (path, *path.parents)):
        raise CopyError("invalid source path")
    if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
        raise CopyError("source outside configured directory")
    tenant, item = str(row["tenant_id"]), str(row["id"])
    extension = path.suffix
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", extension):
        raise CopyError("unexpected extension")
    destination = relative.as_posix()
    if kind == "recording":
        if (len(relative.parts) != 3 or relative.parts[0] != tenant
                or path.stem != str(row["call_id"]) or extension not in {".mp3", ".wav"}):
            raise CopyError("recording identity mismatch")
    elif kind == "call_feedback":
        if destination != item + extension:
            raise CopyError("feedback identity mismatch")
        destination = f"feedback/{tenant}/{row['call_id']}/{destination}"
    elif kind == "attachment":
        allowed = {f"support/staff/{row['uploaded_by']}/{item}{extension}"}
        if row["tenant_id"] is not None:
            allowed.add(f"support/{tenant}/{item}{extension}")
        if destination not in allowed:
            raise CopyError("attachment identity mismatch")
    else:
        if destination != f"{tenant}/{item}.tnr":
            raise CopyError("document identity mismatch")
        destination = "number-requests/" + destination
    return path, destination


def fingerprint(info):
    # On Windows lstat and fstat can disagree about st_ctime for the same
    # NTFS handle. Use the explicit creation time there. On Unix retain the
    # inode change time, including changes to metadata alone.
    stamp = info.st_birthtime_ns if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


def hash_stream(stream, limit):
    result = hashlib.sha256()
    size = 0
    while part := stream.read(min(CHUNK, limit - size + 1)):
        size += len(part)
        if size > limit:
            raise CopyError("media too long")
        result.update(part)
    if size != limit:
        raise CopyError("truncated media")
    return result.hexdigest()


def verify_remote(client, bucket, destination, length, checksum):
    response = client.get_object(Bucket=bucket, Key=destination)
    body = response["Body"]
    try:
        if response["ContentLength"] != length or hash_stream(body, length) != checksum:
            raise CopyError("object differs from local media")
    finally:
        body.close()


def transfer(kind, row, client, bucket):
    path, destination = paths(kind, row)
    length = row["length"]
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != length or length <= 0:
        raise CopyError("unexpected size or type")
    stamp = fingerprint(info)
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != stamp:
            raise CopyError("source was replaced")
        if kind == "document":
            if source.read(4) != b"TNR1" or length <= 32:
                raise CopyError("invalid encrypted document")
            source.seek(0)
        checksum = hash_stream(source, length)
        if kind == "call_feedback" and checksum != row["expected"]:
            raise CopyError("feedback digest mismatch")
        if client is not None:
            source.seek(0)
            try:
                client.put_object(Bucket=bucket, Key=destination, IfNoneMatch="*", Body=source,
                                  ContentLength=length, ContentType=row["mime"] or "application/octet-stream")
            except Exception as exc:
                # A previous attempt may have uploaded and then lost the row race.
                if getattr(exc, "response", {}).get("Error", {}).get("Code") not in {"412", "PreconditionFailed"}:
                    raise
            verify_remote(client, bucket, destination, length, checksum)
        if fingerprint(path.lstat()) != stamp:
            raise CopyError("source changed while copying")
    return path, destination, stamp, checksum


async def bind_operator(conn, principal):
    await conn.execute("SELECT set_config('app.current_user_id', $1, true), "
                       "set_config('app.bypass_rls', 'true', true)", str(principal))
    if not await conn.fetchval("""SELECT EXISTS (SELECT 1 FROM public.user_profiles
        WHERE id=$1 AND role='platform_admin' AND is_active AND is_verified)""", principal):
        raise CopyError("inactive operator")


async def eligible(conn, kind, tenant, item):
    if tenant is not None:
        if not await conn.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('talky:media-hold:' || $1::text,0))",
            str(tenant),
        ):
            return False
        if await media_privacy.has_active_compliance_hold(conn, tenant):
            return False
    if kind in {"recording", "call_feedback"}:
        return not await conn.fetchval("""SELECT EXISTS (
            SELECT 1 FROM admin_media_deletion_intents
            WHERE tenant_id=$1 AND resource_type=$2 AND resource_id=$3)""", tenant, kind, item)
    return True


async def confirm_pointer(conn, kind, tenant, item, bucket, destination, original):
    """Never unlink if the media changed in the interval after commit."""
    checks = {
        "recording": ("s3_bucket=$3 AND s3_key=$4 AND status='uploaded'", [bucket, destination]),
        "call_feedback": ("audio_storage_provider='s3' AND audio_bucket=$3 AND audio_key=$4",
                          [bucket, destination]),
        "attachment": ("storage_backend='s3' AND storage_key=$3", [destination]),
        "document": ("storage_key=$3 AND files_deleted_at IS NULL", [original]),
    }
    condition, values = checks[kind]
    return await conn.fetchval(f"""SELECT id FROM {TYPES[kind].table}
        WHERE tenant_id IS NOT DISTINCT FROM $1::uuid AND id=$2 AND {condition}
        FOR UPDATE SKIP LOCKED""", tenant, item, *values) == item


async def copy_one(conn, kind, tenant, item, principal, client, bucket, region, delete=False):
    info = TYPES[kind]
    async with conn.transaction(readonly=client is None):
        await bind_operator(conn, principal)
        sql = f"""SELECT tenant_id, id, {info.columns} FROM {info.table}
                  WHERE tenant_id IS NOT DISTINCT FROM $1::uuid AND id=$2 AND {info.available}"""
        row = await conn.fetchrow(sql + (" FOR UPDATE SKIP LOCKED" if client is not None else ""), tenant, item)
        if not row or not await eligible(conn, kind, tenant, item):
            return "skipped"
        if kind in {"call_feedback", "recording"} and client is not None:
            _, name = paths(kind, row)
            for location, address in (("local", row["location"]), (bucket, name)):
                if not await conn.fetchval("""SELECT pg_try_advisory_xact_lock(
                    hashtextextended('talky:media-object:' || $1::text || ':' || $2::text, 0))""",
                                           location, address):
                    return "skipped"
        path, destination, stamp, checksum = await asyncio.to_thread(transfer, kind, row, client, bucket)
        if client is None:
            return "would_copy"
        extra = []
        if kind in {"recording", "call_feedback"}:
            extra = [bucket, destination, region if kind == "recording" else checksum]
        switched = await conn.fetchval(info.update, tenant, item, row["location"], *extra, row["length"])
        if switched != item:
            raise CopyError("media changed before commit")
    # An unconfirmed commit must always leave the source in place.
    if delete and (kind != "document" or os.getenv("NUMBER_REQUEST_DOCUMENTS_BACKEND") == "s3"):
        async with conn.transaction():
            await bind_operator(conn, principal)
            if not await confirm_pointer(conn, kind, tenant, item, bucket, destination, row["location"]):
                return "retained"
            if not await eligible(conn, kind, tenant, item):
                return "retained"
            await asyncio.to_thread(verify_remote, client, bucket, destination, row["length"], checksum)
            if fingerprint(path.lstat()) != stamp:
                raise CopyError("source changed before unlink")
            path.unlink()
        return "deleted_local"
    return "verified"


async def migrate(conn, principal, kinds, tenants, staff, client, bucket, region, delete):
    if not await conn.fetchval("SELECT pg_try_advisory_lock($1::bigint)", CLEANUP_LOCK):
        raise CopyError("cleanup already running")
    counts = Counter()
    try:
        async with conn.transaction(readonly=True):
            await bind_operator(conn, principal)
            if tenants is None:
                tenants = [r["id"] for r in await conn.fetch("SELECT id FROM tenants ORDER BY id")]
            if not tenants and not staff:
                raise CopyError("no visible tenants")
        for kind in kinds:
            info = TYPES[kind]
            scopes = list(tenants)
            if kind == "attachment" and staff:
                scopes.append(None)
            for tenant in scopes:
                last = None
                while True:
                    async with conn.transaction(readonly=True):
                        await bind_operator(conn, principal)
                        items = await conn.fetch(f"""SELECT id FROM {info.table}
                            WHERE tenant_id IS NOT DISTINCT FROM $1::uuid AND {info.available}
                              AND ($2::uuid IS NULL OR id > $2)
                            ORDER BY id LIMIT 100""", tenant, last)
                    if not items:
                        break
                    for row in items:
                        last = row["id"]
                        try:
                            state = await copy_one(conn, kind, tenant, last, principal, client, bucket, region, delete)
                        except Exception as exc:
                            # Report no path, DSN, provider message or customer data.
                            state = "error"
                            print(f"{kind} {last} failed ({type(exc).__name__})", file=sys.stderr)
                        counts[state] += 1
                    if len(items) < 100:
                        break
        return counts
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1::bigint)", CLEANUP_LOCK)


async def run(args):
    principal = UUID(os.environ["TALKY_MEDIA_PRINCIPAL_ID"])
    bucket = os.environ.get("S3_BUCKET_NAME", "")
    region = os.environ.get("S3_REGION", "us-east-1")
    client = None
    if args.apply:
        if not bucket or bucket == "local":
            raise CopyError("explicit S3 bucket required")
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3", endpoint_url=os.getenv("S3_ENDPOINT_URL") or None, region_name=region,
            aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
            config=Config(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 2}),
        )
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10, command_timeout=60)
    try:
        counts = await migrate(conn, principal, args.kind or TYPES, args.tenant_id, args.include_staff,
                               client, bucket, region, args.delete_local_after_verify)
    finally:
        await conn.close()
    print(json.dumps({"dry_run": not args.apply, "counts": counts}, sort_keys=True))
    return int(bool(counts["error"] or counts["skipped"] or counts["retained"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=UUID, action="append", help="default is every tenant")
    parser.add_argument("--include-staff", action="store_true", help="also process unassigned staff attachments")
    parser.add_argument("--kind", action="append", choices=sorted(TYPES))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--delete-local-after-verify", action="store_true")
    args = parser.parse_args(argv)
    if args.delete_local_after_verify and not args.apply:
        parser.error("--delete-local-after-verify requires --apply")
    try:
        return asyncio.run(run(args))
    except Exception as exc:
        print(f"media migration stopped ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
