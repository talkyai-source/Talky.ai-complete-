"""
Recording Service — S3-backed object storage.

Replaces the previous PostgreSQL Storage implementation with
S3-compatible object storage (AWS S3, Cloudflare R2, MinIO).

Why S3:
  - Recordings survive server restarts and container recreation
  - Enables horizontal scaling (multiple backend instances share one bucket)
  - Built-in lifecycle policies for retention enforcement
  - Presigned URLs serve audio directly from S3, removing backend from hot path

Configuration (all via environment variables):
  S3_BUCKET_NAME          = talky-recordings           (required)
  S3_REGION               = us-east-1                  (default)
  S3_ACCESS_KEY_ID        = ...                        (required)
  S3_SECRET_ACCESS_KEY    = ...                        (required)
  S3_ENDPOINT_URL         = https://...r2.cloudflarestorage.com
                            (omit for AWS S3, set for R2/MinIO)
  S3_PRESIGNED_URL_EXPIRY = 3600                       (seconds, default 1h)
  S3_STORAGE_CLASS        = STANDARD                   (or INTELLIGENT_TIERING)
  S3_CONNECT_TIMEOUT_SECONDS = 3                       (bounded 1-30)
  S3_READ_TIMEOUT_SECONDS = 10                         (bounded 1-60)
  S3_PERMANENT_DELETE_TIMEOUT_SECONDS = 45             (bounded 5-300)
  S3_PERMANENT_DELETE_MAX_PAGES = 10                   (bounded 1-100)
  S3_PERMANENT_DELETE_MAX_VERSIONS = 5000              (bounded 1-50000)

Retention lifecycle (set on the bucket, not in this code):
  Basic plan    → 30 days  (set S3 lifecycle rule: Expiration 30 days)
  Professional  → 90 days
  Enterprise    → 365 days
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import re
import secrets
import stat
import struct
import time
import wave
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

logger = logging.getLogger(__name__)


@dataclass
class _RecordingPoolBudget:
    remaining: float = 60.0


_recording_pool_budget: ContextVar[Optional[_RecordingPoolBudget]] = ContextVar(
    "recording_pool_budget", default=None,
)


def _with_recording_pool_budget(method):
    """Share one acquisition/backoff budget across nested recording entry points."""
    @wraps(method)
    async def scoped(self, *args, **kwargs):
        if _recording_pool_budget.get() is not None:
            return await method(self, *args, **kwargs)
        token = _recording_pool_budget.set(_RecordingPoolBudget())
        try:
            return await method(self, *args, **kwargs)
        finally:
            _recording_pool_budget.reset(token)
    return scoped


@asynccontextmanager
async def _acquire_recording_connection(
    db_pool, call_id: str, tenant_id: str, *, acquire_context=None,
):
    """Retry pool admission only; never replay SQL, commit or storage work."""
    budget = _recording_pool_budget.get() or _RecordingPoolBudget()
    backoff = 0.5
    async with AsyncExitStack() as stack:
        while budget.remaining > 0:
            # Existing teardown contexts own their default acquisition cap.
            # Do not begin one that exceeds the shared remaining budget.
            if acquire_context is not None and budget.remaining < db._ACQUIRE_TIMEOUT_S:
                break
            options = (
                {"timeout": budget.remaining}
                if budget.remaining < db._ACQUIRE_TIMEOUT_S else {}
            )
            started = time.monotonic()
            try:
                conn = await stack.enter_async_context(
                    acquire_context() if acquire_context is not None
                    else acquire_with_tenant(db_pool, tenant_id, **options)
                )
            except db.DatabasePoolTimeoutError:
                budget.remaining -= max(0.0, time.monotonic() - started)
                if budget.remaining <= 0:
                    break
                delay = min(backoff, budget.remaining)
                started = time.monotonic()
                await asyncio.sleep(delay)
                budget.remaining -= max(delay, time.monotonic() - started)
                backoff = min(backoff * 2, 5.0)
            else:
                budget.remaining -= max(0.0, time.monotonic() - started)
                # Body/transaction exit are outside the retry catch, including
                # an INSERT whose commit result is unknown. Cancellation passes
                # through and ExitStack preserves connection cleanup.
                yield conn
                return
    logger.error("recording_db_pool_retry_exhausted call=%s", call_id)
    raise db.DatabasePoolTimeoutError("Recording database acquisition retry budget exhausted")


def _bounded_env_float(
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    """Read an operator timeout without permitting an unbounded value."""

    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    if not math.isfinite(value):
        value = default
    return max(minimum, min(value, maximum))


def _bounded_env_int(
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Read a storage work cap without permitting an unbounded value."""

    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


# ---------------------------------------------------------------------------
# Optional boto3 import — graceful fallback to local storage if not installed
# ---------------------------------------------------------------------------
try:
    import boto3
    from botocore.exceptions import ClientError, BotoCoreError
    from botocore.config import Config as BotoCoreConfig

    _BOTO3_AVAILABLE = True
except ImportError:
    _BOTO3_AVAILABLE = False
    logger.warning(
        "boto3 not installed — S3 recording upload disabled. " "Install with: pip install boto3"
    )


# ---------------------------------------------------------------------------
# RecordingBuffer (unchanged from original — no behaviour change)
# ---------------------------------------------------------------------------


@dataclass
class RecordingBuffer:
    """
    Accumulates audio chunks during a call for later saving.

    Works with all MediaGateway implementations (Vonage, RTP, etc.)
    """

    call_id: str
    sample_rate: int = 16000
    channels: int = 1
    bit_depth: int = 16

    chunks: List[bytes] = field(default_factory=list)
    total_bytes: int = 0
    started_at: datetime = field(default_factory=datetime.utcnow)

    def add_chunk(self, audio_data: bytes) -> None:
        self.chunks.append(audio_data)
        self.total_bytes += len(audio_data)

    def get_complete_audio(self) -> bytes:
        return b"".join(self.chunks)

    def get_duration_seconds(self) -> float:
        bps = self.sample_rate * self.channels * (self.bit_depth // 8)
        return (self.total_bytes / bps) if bps else 0.0

    def get_wav_bytes(self) -> bytes:
        # Telephony path pre-mixes a stereo WAV externally (mix_stereo_recording)
        # and stores it here to skip re-encoding. Use it if present.
        override = getattr(self, "_wav_bytes_override", None)
        if override:
            return override
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(self.bit_depth // 8)
            wf.setframerate(self.sample_rate)
            wf.writeframes(self.get_complete_audio())
        buf.seek(0)
        return buf.read()

    def clear(self) -> None:
        self.chunks.clear()
        self.total_bytes = 0

    def __repr__(self) -> str:
        return (
            f"RecordingBuffer(call_id={self.call_id}, "
            f"bytes={self.total_bytes}, "
            f"duration={self.get_duration_seconds():.1f}s)"
        )


# ---------------------------------------------------------------------------
# S3Client wrapper — thin layer over boto3
# ---------------------------------------------------------------------------


class S3Client:
    """
    Thin wrapper around boto3 S3 client.
    Handles configuration and provides typed methods used by RecordingService.
    """

    def __init__(self) -> None:
        self.bucket = os.getenv("S3_BUCKET_NAME", "talky-recordings")
        self.region = os.getenv("S3_REGION", "us-east-1")
        self.presigned_expiry = int(os.getenv("S3_PRESIGNED_URL_EXPIRY", "3600"))
        self.storage_class = os.getenv("S3_STORAGE_CLASS", "STANDARD")
        endpoint = os.getenv("S3_ENDPOINT_URL")  # None for AWS S3
        self.access_key = os.getenv("S3_ACCESS_KEY_ID")
        self.secret_key = os.getenv("S3_SECRET_ACCESS_KEY")
        connect_timeout = _bounded_env_float(
            "S3_CONNECT_TIMEOUT_SECONDS", 3.0, minimum=1.0, maximum=30.0
        )
        read_timeout = _bounded_env_float(
            "S3_READ_TIMEOUT_SECONDS", 10.0, minimum=1.0, maximum=60.0
        )
        self._permanent_delete_timeout_seconds = _bounded_env_float(
            "S3_PERMANENT_DELETE_TIMEOUT_SECONDS",
            45.0,
            minimum=5.0,
            maximum=300.0,
        )
        self._permanent_delete_max_pages = _bounded_env_int(
            "S3_PERMANENT_DELETE_MAX_PAGES", 10, minimum=1, maximum=100
        )
        self._permanent_delete_max_versions = _bounded_env_int(
            "S3_PERMANENT_DELETE_MAX_VERSIONS", 5000, minimum=1, maximum=50000
        )

        # boto3.client(...) returns a client object even when no credentials are
        # set, so "client is not None" is NOT a real availability signal. Require
        # actual credentials — otherwise is_available() reports True, save_and_link
        # attempts an S3 upload that fails with NoCredentialsError, the row is
        # marked 'failed', and playback 404s, instead of falling back to local
        # disk (the intended behaviour when S3 isn't configured).
        if not _BOTO3_AVAILABLE or not (self.access_key and self.secret_key):
            self._client = None
            return

        kwargs: Dict[str, Any] = {
            "service_name": "s3",
            "region_name": self.region,
            "aws_access_key_id": self.access_key,
            "aws_secret_access_key": self.secret_key,
            "config": BotoCoreConfig(
                retries={"max_attempts": 3, "mode": "adaptive"},
                max_pool_connections=20,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            ),
        }
        if endpoint:
            kwargs["endpoint_url"] = endpoint

        self._client = boto3.client(**kwargs)

    def is_available(self) -> bool:
        # _client is None unless boto3 is installed AND credentials are present
        # (see __init__), so this no longer reports a credential-less client.
        return _BOTO3_AVAILABLE and self._client is not None

    def upload(self, key: str, data: bytes, content_type: str = "audio/wav") -> None:
        """Upload bytes to S3. Raises on failure."""
        self._client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            StorageClass=self.storage_class,
        )

    def presigned_url(
        self,
        key: str,
        download_filename: Optional[str] = None,
        bucket: Optional[str] = None,
    ) -> str:
        """Generate a presigned GET URL, optionally forcing a safe download name."""
        params: Dict[str, Any] = {"Bucket": bucket or self.bucket, "Key": key}
        if download_filename:
            safe_name = download_filename.replace('"', "").replace("\r", "").replace("\n", "")
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'
        return self._client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=self.presigned_expiry,
        )

    def delete(self, key: str, bucket: Optional[str] = None) -> None:
        """Issue an ordinary object delete (for lifecycle/retention cleanup)."""
        self._client.delete_object(Bucket=bucket or self.bucket, Key=key)

    def delete_permanently(self, key: str, bucket: Optional[str] = None) -> None:
        """Permanently delete one exact key and prove no version remains.

        A bare ``delete_object`` on a versioned bucket only creates a delete
        marker and leaves older audio recoverable. Permanent-erasure callers
        may advance their durable intent only after this method has removed
        every exact version/delete marker and a final HEAD proves absence.
        """

        target_bucket = bucket or self.bucket
        deadline = time.monotonic() + getattr(self, "_permanent_delete_timeout_seconds", 45.0)
        self._require_permanent_delete_time(deadline)
        versioning = self._client.get_bucket_versioning(Bucket=target_bucket)
        self._require_permanent_delete_time(deadline)
        if versioning.get("Status") in {"Enabled", "Suspended"}:
            versions = self._exact_object_versions(
                target_bucket,
                key,
                deadline=deadline,
            )
            for offset in range(0, len(versions), 1000):
                self._require_permanent_delete_time(deadline)
                response = self._client.delete_objects(
                    Bucket=target_bucket,
                    Delete={"Objects": versions[offset : offset + 1000], "Quiet": True},
                )
                self._require_permanent_delete_time(deadline)
                errors = response.get("Errors") or []
                if errors:
                    raise RuntimeError(
                        f"object version deletion failed for {len(errors)} version(s)"
                    )
            if self._exact_object_versions(
                target_bucket,
                key,
                deadline=deadline,
            ):
                raise RuntimeError("object versions remain after permanent deletion")
        else:
            self._require_permanent_delete_time(deadline)
            self._client.delete_object(Bucket=target_bucket, Key=key)
            self._require_permanent_delete_time(deadline)

        try:
            self._require_permanent_delete_time(deadline)
            self._client.head_object(Bucket=target_bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return
            raise
        raise RuntimeError("object remains readable after permanent deletion")

    @staticmethod
    def _require_permanent_delete_time(deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("permanent object deletion exceeded its time budget")

    def _exact_object_versions(
        self,
        bucket: str,
        key: str,
        *,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, str]]:
        objects: List[Dict[str, str]] = []
        key_marker: Optional[str] = None
        version_marker: Optional[str] = None
        pages = 0
        max_pages = getattr(self, "_permanent_delete_max_pages", 10)
        max_versions = getattr(self, "_permanent_delete_max_versions", 5000)
        while True:
            if deadline is not None:
                self._require_permanent_delete_time(deadline)
            pages += 1
            if pages > max_pages:
                raise RuntimeError("object version listing exceeded its page limit")
            kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": key}
            if key_marker:
                kwargs["KeyMarker"] = key_marker
            if version_marker:
                kwargs["VersionIdMarker"] = version_marker
            response = self._client.list_object_versions(**kwargs)
            if deadline is not None:
                self._require_permanent_delete_time(deadline)
            for item in [
                *(response.get("Versions") or []),
                *(response.get("DeleteMarkers") or []),
            ]:
                if item.get("Key") == key and item.get("VersionId") is not None:
                    objects.append({"Key": key, "VersionId": str(item["VersionId"])})
                    if len(objects) > max_versions:
                        raise RuntimeError("object version listing exceeded its version limit")
            if not response.get("IsTruncated"):
                return objects
            key_marker = response.get("NextKeyMarker")
            version_marker = response.get("NextVersionIdMarker")
            if not key_marker:
                raise RuntimeError("invalid object-version pagination response")

    def download(self, key: str, bucket: Optional[str] = None) -> bytes:
        """Download one object as bytes. Raises on storage/network failure."""
        response = self._client.get_object(Bucket=bucket or self.bucket, Key=key)
        body = response["Body"]
        try:
            return body.read()
        finally:
            close = getattr(body, "close", None)
            if close:
                close()

    def head(
        self,
        key: str,
        bucket: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return object metadata or None if not found."""
        try:
            return self._client.head_object(Bucket=bucket or self.bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return None
            raise


# ── Storage encoding ─────────────────────────────────────────────────────────
#
# The gateway hands us 16 kHz stereo PCM16 (caller left, agent right). Stored
# raw, that is 3.8 MB per minute — and the carrier leg is G.711 at 8 kHz, so
# "16 kHz WAV" carries no fidelity that a 64 kbps MP3 or 32 kbps Opus does not.
# Every call-recording product (Twilio, Aircall, Dialpad, Gong) stores MP3 or
# Opus and keeps the two parties on separate channels; we do the same here,
# with ffmpeg (present on the production host) and a WAV fallback when it is
# not. RECORDING_AUDIO_CODEC: mp3 (default, plays in every browser incl.
# Safari) | opus (best voice quality per byte; Ogg container) | wav (raw).
RECORDING_AUDIO_CODEC = (os.getenv("RECORDING_AUDIO_CODEC", "mp3") or "mp3").strip().lower()
_DEFAULT_BITRATES = {"mp3": "64k", "opus": "32k"}
RECORDING_AUDIO_BITRATE = (
    os.getenv("RECORDING_AUDIO_BITRATE") or _DEFAULT_BITRATES.get(RECORDING_AUDIO_CODEC, "64k")
).strip()
_ENCODE_TIMEOUT_S = float(os.getenv("RECORDING_ENCODE_TIMEOUT_S", "120"))

_CODEC_SPECS: Dict[str, tuple[list[str], str, str]] = {
    # ffmpeg args after "-i pipe:0", file extension, MIME type
    "mp3": (["-c:a", "libmp3lame", "-b:a", RECORDING_AUDIO_BITRATE, "-f", "mp3"], ".mp3", "audio/mpeg"),
    "opus": (
        ["-c:a", "libopus", "-b:a", RECORDING_AUDIO_BITRATE, "-application", "voip", "-vbr", "on", "-f", "ogg"],
        ".ogg",
        "audio/ogg",
    ),
}


def encode_recording_audio(
    wav_data: bytes,
    codec: Optional[str] = None,
    *,
    ffmpeg_path: Optional[str] = None,
) -> tuple[bytes, str, str]:
    """Return ``(bytes, extension, mime_type)`` for storage.

    Blocking (subprocess); callers run it through ``asyncio.to_thread``. Any
    failure — ffmpeg missing, non-zero exit, timeout, empty output — falls
    back to the original WAV so a recording is never lost to an encoder.
    """
    codec = (codec or RECORDING_AUDIO_CODEC).lower()
    spec = _CODEC_SPECS.get(codec)
    if spec is None or not wav_data:
        return wav_data, ".wav", "audio/wav"
    import shutil
    import subprocess

    binary = ffmpeg_path or shutil.which("ffmpeg")
    if not binary:
        logger.warning("recording_encode_skipped codec=%s reason=ffmpeg_not_found — storing WAV", codec)
        return wav_data, ".wav", "audio/wav"
    args, ext, mime = spec
    cmd = [binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "wav", "-i", "pipe:0", *args, "pipe:1"]
    try:
        proc = subprocess.run(cmd, input=wav_data, capture_output=True, timeout=_ENCODE_TIMEOUT_S, check=False)
    except Exception as exc:  # noqa: BLE001 — encoder problems must not lose audio
        logger.warning("recording_encode_failed codec=%s err=%r — storing WAV", codec, exc)
        return wav_data, ".wav", "audio/wav"
    if proc.returncode != 0 or not proc.stdout:
        logger.warning(
            "recording_encode_failed codec=%s rc=%s stderr=%s — storing WAV",
            codec, proc.returncode, (proc.stderr or b"")[:200].decode("utf-8", "replace"),
        )
        return wav_data, ".wav", "audio/wav"
    logger.info(
        "recording_encoded codec=%s bitrate=%s wav_bytes=%d out_bytes=%d ratio=%.1fx",
        codec, RECORDING_AUDIO_BITRATE, len(wav_data), len(proc.stdout),
        len(wav_data) / max(1, len(proc.stdout)),
    )
    return proc.stdout, ext, mime


def _write_wav_file(recordings_dir: str, filepath: str, wav_data: bytes) -> None:
    """Synchronous makedirs+write, run off the event loop via
    ``asyncio.to_thread`` by ``RecordingService._save_local``. Kept as a
    free function (rather than inline in a closure) so it has no implicit
    access to ``self``/event-loop state — the thread only ever touches the
    plain, immutable arguments passed in, so there's nothing for it to race.
    """
    # Match the local read/delete boundary: lexical containment alone permits
    # an in-root symlink to direct a recording outside the configured storage.
    root = os.path.realpath(os.path.abspath(recordings_dir))
    path = os.path.realpath(os.path.abspath(filepath))
    try:
        inside = os.path.commonpath((root, path)) == root and path != root
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("Recording path is outside the configured root")

    # makedirs(mode=...) protects only the leaf, not newly created parents.
    # Create every missing level privately without changing the process-wide
    # umask or chmod-ing existing directories owned/configured by the operator.
    missing = []
    directory = os.path.dirname(path)
    while not os.path.exists(directory):
        parent = os.path.dirname(directory)
        if parent == directory:
            raise FileNotFoundError("Recording storage root is unavailable")
        missing.append(directory)
        directory = parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            if not os.path.isdir(directory):
                raise

    # The temporary file is created with mode 0600 and renamed over the
    # destination. An EXISTING destination keeps the mode and owner its operator
    # set (they are carried over to the new file before the rename); only a
    # newly created recording gets 0600. Trusted, non-writable storage parents are still needed:
    # this is not a descriptor-relative traversal against hostile directory swaps.
    # Write a temporary file of its own in the SAME (checked) directory, flush it
    # to disk, then replace the destination: at every moment the destination is
    # whole-old or whole-new, never empty or half-written.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        existing = os.stat(path, follow_symlinks=False)
    except OSError:
        existing = None
    tmp_path = f"{path}.{secrets.token_hex(6)}.tmp"
    descriptor = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as fh:
            fh.write(wav_data)
            fh.flush()
            if existing is not None and stat.S_ISREG(existing.st_mode):
                if hasattr(os, "fchown"):
                    try:
                        os.fchown(fh.fileno(), existing.st_uid, existing.st_gid)
                    except OSError:
                        pass  # not permitted: the file stays ours
                kept_mode = stat.S_IMODE(existing.st_mode)
                if hasattr(os, "fchmod"):
                    os.fchmod(fh.fileno(), kept_mode)
                else:  # Windows: by name
                    os.chmod(tmp_path, kept_mode)
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    # Make the rename itself durable. Opening a directory fails on Windows: skip
    # it there (production is Linux).
    try:
        dir_fd = os.open(os.path.dirname(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


# The temporary name ``_write_wav_file`` gives a file before the rename.
_TEMP_NAME_RE = re.compile(r"^.+\.[0-9a-f]{12}\.tmp$")
_TEMP_SWEEP_MIN_AGE_S = 3600.0
_TEMP_SWEEP_MAX_FILES = 200


def sweep_stale_temp_recordings(
    recordings_dir: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Remove ``<name>.<12 hex>.tmp`` files a crash left beside recordings.

    Only regular files (never a symlink), inside the real recordings root,
    named exactly like ``_write_wav_file``'s temporary files and older than an
    hour by modification time (a live write is seconds old). At most
    ``_TEMP_SWEEP_MAX_FILES`` per run; never raises; returns the count removed.
    No local root on disk (S3-only) means nothing to do.
    Dot-directories and the pending folder (``recording_spool.spool_dir()``,
    wherever configured) are never entered: it has its own deliberate clean-up
    and its ``.tmp`` files hold call audio.
    """
    try:
        from app.domain.services.recording_spool import spool_dir

        pending = os.path.realpath(spool_dir())

        def _in_pending(real_path: str) -> bool:
            try:
                return os.path.commonpath((pending, real_path)) == pending
            except ValueError:
                return False

        if recordings_dir is None:
            recordings_dir = os.getenv("LOCAL_RECORDINGS_DIR", "./recordings")
        # A blank setting resolves to the working directory, which is the
        # application's own folder: never a recordings root. The same for the
        # working directory itself and for a file-system root.
        if not str(recordings_dir or "").strip():
            return 0
        root = os.path.realpath(os.path.abspath(recordings_dir))
        if root == os.path.realpath(os.getcwd()) or os.path.dirname(root) == root:
            return 0
        if not os.path.isdir(root):
            return 0
        now_ts = time.time() if now is None else now
        removed = 0
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            # never descend into a symlinked directory
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".")
                and not os.path.islink(os.path.join(current, d))
                and os.path.realpath(os.path.join(current, d)) != pending
            ]
            for name in filenames:
                if removed >= _TEMP_SWEEP_MAX_FILES:
                    break
                if not _TEMP_NAME_RE.match(name):
                    continue
                path = os.path.join(current, name)
                try:
                    info = os.lstat(path)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if now_ts - info.st_mtime <= _TEMP_SWEEP_MIN_AGE_S:
                        continue
                    real = os.path.realpath(path)
                    if os.path.commonpath((root, real)) != root or real == root:
                        continue
                    if _in_pending(real):
                        continue
                    os.unlink(path)
                    removed += 1
                except (OSError, ValueError):
                    continue
            if removed >= _TEMP_SWEEP_MAX_FILES:
                break
        if removed:
            logger.info("recording_temp_sweep removed=%d", removed)
        return removed
    except Exception:
        return 0


SAVE_SAVED = "saved"      # stored and registered; the pending copy may go
SAVE_REFUSED = "refused"  # a definite decision not to keep it; the pending copy may go
SAVE_RETRY = "retry"      # not decided or not stored yet; the pending copy MUST stay


@dataclass(frozen=True)
class SaveOutcome:
    """What a save attempt came to, for the caller that holds the pending copy.

    Only ``saved`` and ``refused`` are final. ``retry`` covers every case where
    the audio could not be stored or the decision could not be taken now (a
    storage error, a database error, a policy that could not be read): the
    caller keeps its copy and tries again later.
    """

    status: str
    recording_id: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class RetentionVerdict:
    """``status`` is ``keep``, ``refuse`` or ``retry``; ``notice_state`` is set on keep."""

    status: str
    notice_state: Optional[str]
    reason: str


# ---------------------------------------------------------------------------
# RecordingService
# ---------------------------------------------------------------------------


class RecordingService:
    """
    Handles recording storage for call audio.

    Upload flow:
      1. Convert RecordingBuffer → WAV bytes
      2. Upload WAV to S3 under key: {tenant_id}/{campaign_id}/{call_id}.wav
      3. Insert a row into recordings_s3 with S3 metadata
      4. Update calls.recording_url with the internal stream path

    Retrieval flow:
      - API calls get_presigned_url() → returns a time-limited S3 URL
      - The frontend fetches audio directly from S3 (no backend in the hot path)

    Fallback:
      - If S3 is not configured, recordings are skipped and a warning is logged.
        This prevents call failures due to missing storage config.
    """

    def __init__(self, db_pool: Any, s3_client: Optional[S3Client] = None) -> None:
        self._db = db_pool
        self.supabase = db_pool
        self._s3 = s3_client or S3Client()

    # ── Key generation ────────────────────────────────────────────

    @staticmethod
    def _s3_key(tenant_id: str, campaign_id: str, call_id: str, ext: str = ".wav") -> str:
        """
        Build a structured S3 object key.
        Format: {tenant_id}/{campaign_id}/{call_id}.wav
        Sanitised to prevent path traversal.
        """

        def safe(s: str) -> str:
            return s.replace("/", "-").replace("\\", "-").replace("..", "-") if s else "unknown"

        return f"{safe(tenant_id)}/{safe(campaign_id)}/{safe(call_id)}{ext}"

    def _generate_storage_path(self, call_id: str, tenant_id: str, campaign_id: str) -> str:
        """Backward-compatible storage path helper used by legacy tests/callers."""
        return self._s3_key(tenant_id, campaign_id, call_id)

    async def _retention_decision(
        self,
        call_id: str,
        tenant_id: str,
        destination_country_code: Optional[str] = None,
        *,
        strict_notice: bool = False,
    ) -> RetentionVerdict:
        """Decide whether a captured recording is kept, refused or retried.

        Owner decision, 18 November 2026 ("every recording recorded at any
        cost"): a recording of an outbound call is KEPT when the notice receipt
        is missing and marked ``unconfirmed``. It is refused only when the
        tenant's saved policy is ``disabled``, when ``strict_notice`` is set
        (inbound), or when ``RECORDING_REQUIRE_NOTICE_PROOF`` is on. When the
        decision cannot be taken now the answer is ``retry``; nothing is
        destroyed on an error. This is a technical admission, not proof of
        legal consent or human hearing.
        """
        try:
            tenant_uuid = UUID(str(tenant_id))
            try:
                call_uuid = UUID(str(call_id))
            except (ValueError, TypeError, AttributeError):
                call_uuid = None
            async with _acquire_recording_connection(self._db, call_id, str(tenant_uuid)) as conn:
                row = await conn.fetchrow(
                    "SELECT id FROM calls WHERE tenant_id = $1 "
                    "AND (id = $2 OR ($2::uuid IS NULL AND external_call_uuid = $3)) "
                    "ORDER BY created_at DESC LIMIT 1",
                    tenant_uuid,
                    call_uuid,
                    str(call_id),
                )
            if not row:
                logger.warning("recording_call_binding_unavailable call=%s", call_id)
                return RetentionVerdict("retry", None, "call_binding_unavailable")
            from app.domain.services.recording_policy_service import (
                NOTICE_DELIVERED,
                NOTICE_NOT_REQUIRED,
                POLICY_LOOKUP_FAILED_REASON,
                RecordingPolicyService,
                get_callee_country,
                is_saved_policy,
                notice_proof_required,
                notice_state,
            )
            decision = await RecordingPolicyService(self._db).decide(
                tenant_id=str(tenant_uuid),
                destination_country_code=destination_country_code,
                # The country the live notice decision used (QA F12-04).
                callee_country_code=get_callee_country(call_id, str(row["id"])),
            )
            if decision.reason == POLICY_LOOKUP_FAILED_REASON:
                return RetentionVerdict("retry", None, "policy_unavailable")
            if not decision.should_record:
                logger.info(
                    "recording_retention_suppressed call=%s policy_reason=%s",
                    call_id, decision.reason,
                )
                return RetentionVerdict("refuse", None, decision.reason)
            if strict_notice and not is_saved_policy(decision):
                # Inbound: recorded only under a policy the tenant saved.
                logger.info(
                    "recording_retention_suppressed call=%s policy_reason=%s",
                    call_id, decision.reason,
                )
                return RetentionVerdict("refuse", None, "saved_policy_required")
            state = notice_state(decision, call_id, str(row["id"]))
            if state == NOTICE_NOT_REQUIRED:
                return RetentionVerdict("keep", state, "not_required")
            if state == NOTICE_DELIVERED:
                return RetentionVerdict("keep", state, "delivered")
            if strict_notice or notice_proof_required():
                logger.info(
                    "recording_retention_suppressed call=%s policy_reason=%s",
                    call_id, decision.reason,
                )
                return RetentionVerdict("refuse", None, "notice_unconfirmed")
            logger.warning(
                "recording_kept_notice_unconfirmed call=%s policy_reason=%s",
                call_id, decision.reason,
            )
            return RetentionVerdict("keep", state, "unconfirmed")
        except Exception:
            logger.warning("recording_retention_admission_unavailable call=%s", call_id)
            return RetentionVerdict("retry", None, "admission_unavailable")

    async def _retention_allowed(
        self,
        call_id: str,
        tenant_id: str,
        destination_country_code: Optional[str] = None,
    ) -> bool:
        """True when the recording is to be kept (see ``_retention_decision``)."""
        verdict = await self._retention_decision(call_id, tenant_id, destination_country_code)
        return verdict.status == "keep"

    @staticmethod
    def _verdict_outcome(verdict: RetentionVerdict) -> SaveOutcome:
        status = SAVE_REFUSED if verdict.status == "refuse" else SAVE_RETRY
        return SaveOutcome(status, None, verdict.reason)

    async def _already_saved_id(self, call_id: str, tenant_id: str) -> Optional[str]:
        """The id of an ``uploaded`` recording already stored for this call, if any.

        Makes a retried save idempotent. Skipped (None) for a non-UUID call or
        account id. An error of the query itself is RAISED: "could not check"
        is not "not saved yet", and the caller must not write anything then.
        """
        try:
            call_uuid = UUID(str(call_id))
            tenant_uuid = UUID(str(tenant_id))
        except (ValueError, AttributeError, TypeError):
            return None
        async with _acquire_recording_connection(self._db, call_id, str(tenant_uuid)) as conn:
            found = await conn.fetchval(
                "SELECT id FROM recordings_s3 WHERE tenant_id = $1 AND call_id = $2 "
                "AND status = 'uploaded' ORDER BY created_at DESC LIMIT 1",
                tenant_uuid,
                call_uuid,
            )
        return str(found) if isinstance(found, UUID) else None

    @_with_recording_pool_budget
    async def save_recording(
        self,
        call_id: str,
        buffer: RecordingBuffer,
        tenant_id: str,
        campaign_id: str,
    ) -> Optional[str]:
        """Backward-compatible Supabase-storage wrapper."""
        if not buffer or buffer.total_bytes == 0:
            return None

        if hasattr(self.supabase, "storage"):
            if not await self._retention_allowed(call_id, tenant_id):
                return None
            path = self._generate_storage_path(call_id, tenant_id, campaign_id)
            bucket = self.supabase.storage.from_("recordings")
            bucket.upload(path, buffer.get_wav_bytes())
            return path

        return await self.save_and_link(
            call_id=call_id,
            buffer=buffer,
            tenant_id=tenant_id,
            campaign_id=campaign_id,
        )

    # ── Main workflow ─────────────────────────────────────────────

    @_with_recording_pool_budget
    async def save_and_link_outcome(
        self,
        call_id: str,
        buffer: RecordingBuffer,
        tenant_id: str,
        campaign_id: str,
        destination_country_code: Optional[str] = None,
        *,
        strict_notice: bool = False,
        transfer_part: Optional[str] = None,
        mark_failure: bool = True,
        proceed_if_check_unavailable: bool = False,
    ) -> SaveOutcome:
        """Save a recording and say whether the pending copy may be dropped.

        ``proceed_if_check_unavailable`` is set only by the teardown's direct
        save when no pending copy could be written: the capture in memory is
        then the only copy, so an unavailable "already saved" check must not
        stop the save.

        Owner decision, 18 November 2026: a captured outbound recording is kept
        even when the notice receipt is missing, and marked ``unconfirmed``.
        ``strict_notice`` keeps the older rule for this call (a required notice
        with no delivery proof refuses the recording); it is set for inbound
        calls. ``transfer_part`` is ``"included"`` or ``"missing"`` for a call
        that was handed to a person, else ``None``. ``mark_failure`` false
        leaves out the ``failed`` row on a storage error (a retry of a save
        that already left one). Never raises.
        """
        if not buffer or buffer.total_bytes == 0:
            logger.warning(f"No audio to save for call {call_id}")
            return SaveOutcome(SAVE_REFUSED, None, "no_audio")

        try:
            existing = await self._already_saved_id(call_id, tenant_id)
        except Exception as exc:  # noqa: BLE001 - CancelledError is not an Exception: it propagates
            # Not knowing is not "not saved": writing now could replace the stored
            # file with a shorter copy. Write nothing; the pending copy stays.
            logger.warning(
                "recording_saved_check_unavailable call_id=%s error_type=%s%s",
                call_id, type(exc).__name__,
                " proceeding=no_durable_copy" if proceed_if_check_unavailable else "",
            )
            if not proceed_if_check_unavailable:
                return SaveOutcome(SAVE_RETRY, None, "saved_check_unavailable")
            existing = None
        if existing:
            return SaveOutcome(SAVE_SAVED, existing, "already_saved")

        verdict = await self._retention_decision(
            call_id, tenant_id, destination_country_code, strict_notice=strict_notice
        )
        if verdict.status != "keep":
            return self._verdict_outcome(verdict)

        if not self._s3.is_available():
            logger.info(f"S3 not configured — saving recording locally for call {call_id}.")
            return await self._save_local_outcome(
                call_id, buffer, tenant_id, campaign_id, destination_country_code,
                strict_notice=strict_notice, transfer_part=transfer_part,
                mark_failure=mark_failure,
            )

        try:
            wav_data, ext, mime_type = await asyncio.to_thread(
                encode_recording_audio, buffer.get_wav_bytes()
            )
            verdict = await self._retention_decision(
                call_id, tenant_id, destination_country_code, strict_notice=strict_notice
            )
            if verdict.status != "keep":
                return self._verdict_outcome(verdict)
            key = self._s3_key(tenant_id, campaign_id, call_id, ext)
            upload_started = datetime.utcnow()

            logger.info(
                f"Uploading recording call={call_id} "
                f"size={len(wav_data)}B bucket={self._s3.bucket} key={key}"
            )
            # ROOT CAUSE FIX (2026-07-13): S3Client.upload() is a synchronous
            # boto3 call (blocking socket I/O); run it on a worker thread so
            # the single asyncio event loop keeps servicing other calls.
            # `wav_data`/`key` are plain immutable bytes/str, so there is
            # nothing for the thread to race against.
            await asyncio.to_thread(self._s3.upload, key, wav_data, content_type=mime_type)
            upload_finished = datetime.utcnow()

            logger.info(f"Recording uploaded: {key}")

            recording_id = await self._insert_recording_record(
                call_id=call_id,
                tenant_id=tenant_id,
                campaign_id=campaign_id,
                s3_key=key,
                file_size_bytes=len(wav_data),
                duration_seconds=int(buffer.get_duration_seconds()),
                upload_started=upload_started,
                upload_finished=upload_finished,
                mime_type=mime_type,
                notice_state=verdict.notice_state,
                transfer_part=transfer_part,
            )

            if not recording_id:
                await self._discard_unregistered_object(
                    call_id, tenant_id, self._s3.bucket, key
                )
                return SaveOutcome(SAVE_RETRY, None, "register_failed")

            await self._update_call_recording_url(call_id, tenant_id, recording_id)
            return SaveOutcome(SAVE_SAVED, str(recording_id), "")

        except Exception as exc:
            logger.error(f"Recording upload failed for call {call_id}: {exc}", exc_info=True)
            if mark_failure:
                await self._mark_upload_failed(call_id, tenant_id, campaign_id, str(exc))
            return SaveOutcome(SAVE_RETRY, None, "storage_failed")

    @_with_recording_pool_budget
    async def save_and_link(
        self,
        call_id: str,
        buffer: RecordingBuffer,
        tenant_id: str,
        campaign_id: str,
        destination_country_code: Optional[str] = None,
    ) -> Optional[str]:
        """Upload recording and create DB records; the recording id or None.

        Never raises. Thin wrapper over ``save_and_link_outcome``: a refused or
        retry outcome reads as None here; callers that must tell the two apart
        (to keep a pending copy) use the outcome method.
        """
        return (
            await self.save_and_link_outcome(
                call_id, buffer, tenant_id, campaign_id, destination_country_code
            )
        ).recording_id

    # ── Local file fallback ───────────────────────────────────────

    @_with_recording_pool_budget
    async def _save_local(
        self,
        call_id: str,
        buffer: RecordingBuffer,
        tenant_id: str = "unknown",
        campaign_id: str = "unknown",
        destination_country_code: Optional[str] = None,
    ) -> Optional[str]:
        """Local-disk save; the recording id or None (see ``_save_local_outcome``)."""
        return (
            await self._save_local_outcome(
                call_id, buffer, tenant_id, campaign_id, destination_country_code
            )
        ).recording_id

    @_with_recording_pool_budget
    async def _save_local_outcome(
        self,
        call_id: str,
        buffer: RecordingBuffer,
        tenant_id: str = "unknown",
        campaign_id: str = "unknown",
        destination_country_code: Optional[str] = None,
        *,
        strict_notice: bool = False,
        transfer_part: Optional[str] = None,
        mark_failure: bool = True,
    ) -> SaveOutcome:
        """
        Save recording to local filesystem when S3 is not configured.
        Also inserts a row into recordings_s3 (status='local') so the
        frontend can list and stream local recordings.

        Directory is controlled by the LOCAL_RECORDINGS_DIR environment variable
        (default: ./recordings relative to the working directory).

        Follows the same outcome rules as ``save_and_link_outcome``.
        """
        if not buffer or buffer.total_bytes == 0:
            return SaveOutcome(SAVE_REFUSED, None, "no_audio")
        verdict = await self._retention_decision(
            call_id, tenant_id, destination_country_code, strict_notice=strict_notice
        )
        if verdict.status != "keep":
            return self._verdict_outcome(verdict)

        recordings_dir = os.getenv("LOCAL_RECORDINGS_DIR", "./recordings")
        abs_dir = os.path.abspath(recordings_dir)
        mime_type = "audio/wav"
        try:
            raw_wav = buffer.get_wav_bytes()
            if not raw_wav:
                logger.warning(f"No WAV data to save locally for call {call_id}")
                return SaveOutcome(SAVE_REFUSED, None, "no_audio")
            # Compress for storage (MP3 by default; see encode_recording_audio).
            # The encoder is a subprocess, so it runs off the event loop too.
            wav_data, ext, mime_type = await asyncio.to_thread(encode_recording_audio, raw_wav)
            relative_key = self._s3_key(tenant_id, campaign_id, call_id, ext)
            filepath = os.path.abspath(os.path.join(abs_dir, *relative_key.split("/")))
            # `_s3_key` strips path separators and ".." from every
            # caller-provided segment. Keep a containment assertion here as
            # defence in depth in case key generation changes later.
            if os.path.commonpath([abs_dir, filepath]) != abs_dir:
                logger.error(
                    "Refusing local recording path outside configured root: "
                    "call=%s tenant=%s",
                    call_id,
                    tenant_id,
                )
                return SaveOutcome(SAVE_REFUSED, None, "path_outside_root")
            # ROOT CAUSE FIX (2026-07-13): the makedirs+write sequence is
            # synchronous filesystem I/O; offload it to a worker thread.
            verdict = await self._retention_decision(
                call_id, tenant_id, destination_country_code, strict_notice=strict_notice
            )
            if verdict.status != "keep":
                return self._verdict_outcome(verdict)
            await asyncio.to_thread(_write_wav_file, recordings_dir, filepath, wav_data)
            logger.info(
                f"Recording saved locally: {filepath} ({len(wav_data):,} bytes, "
                f"{buffer.get_duration_seconds():.1f}s)"
            )
        except Exception as exc:
            logger.error(f"Local recording save failed for call {call_id}: {exc}", exc_info=True)
            # A full disk (ENOSPC) used to leave no trace but this log line
            # (QA F7-04): leave the same 'failed' row the cloud path does.
            if mark_failure:
                await self._mark_upload_failed(
                    call_id, tenant_id, campaign_id, f"local_write_failed:{type(exc).__name__}",
                    bucket="local", region="local",
                )
            return SaveOutcome(SAVE_RETRY, None, "storage_failed")

        # Insert DB record so the frontend can find this recording.
        # s3_bucket='local' identifies it as local-disk storage.
        # status='uploaded' satisfies the DB check constraint; the stream
        # endpoint inspects s3_bucket to decide whether to serve locally.
        now = datetime.utcnow()
        recording_id = await self._insert_recording_record(
            call_id=call_id,
            tenant_id=tenant_id,
            campaign_id=campaign_id,
            s3_key=filepath,
            file_size_bytes=len(wav_data),
            duration_seconds=int(buffer.get_duration_seconds()),
            upload_started=now,
            upload_finished=now,
            s3_bucket="local",
            s3_region="local",
            status="uploaded",
            mime_type=mime_type,
            notice_state=verdict.notice_state,
            transfer_part=transfer_part,
        )

        if recording_id:
            await self._update_call_recording_url(call_id, tenant_id, recording_id)
            logger.info(f"Local recording registered in DB: recording_id={recording_id}")
            return SaveOutcome(SAVE_SAVED, str(recording_id), "")
        logger.error(f"Local recording saved to disk but DB insert failed for {call_id}")
        await self._discard_unregistered_object(call_id, tenant_id, "local", filepath)
        return SaveOutcome(SAVE_RETRY, None, "register_failed")

    # ── Presigned URL ─────────────────────────────────────────────

    async def get_presigned_url(
        self,
        recording_id: str,
        tenant_id: str,
    ) -> Optional[str]:
        """
        Generate a presigned S3 GET URL for a recording.
        Validates tenant ownership before generating URL.

        Returns URL string or None if not found / access denied.
        """
        if not self._s3.is_available():
            return None

        async with acquire_with_tenant(self._db, tenant_id) as conn:
            row = await conn.fetchrow(
                """
                SELECT s3_key, s3_bucket, status
                FROM recordings_s3
                WHERE id = $1 AND tenant_id = $2
                """,
                UUID(recording_id),
                UUID(tenant_id),
            )

        if not row:
            logger.warning(f"Recording {recording_id} not found or tenant {tenant_id} denied")
            return None

        if row["status"] != "uploaded":
            logger.warning(f"Recording {recording_id} status={row['status']} — not accessible")
            return None

        try:
            return self._s3.presigned_url(
                row["s3_key"],
                bucket=row["s3_bucket"],
            )
        except Exception as exc:
            logger.error(f"Failed to generate presigned URL for {recording_id}: {exc}")
            return None

    async def list_for_call(self, call_id: str, tenant_id: str) -> List[Dict[str, Any]]:
        """Return all recording metadata rows for a call."""
        async with acquire_with_tenant(self._db, tenant_id) as conn:
            rows = await conn.fetch(
                """
                SELECT id, call_id, s3_key, file_size_bytes,
                       duration_seconds, status, created_at
                FROM recordings_s3
                WHERE call_id = $1 AND tenant_id = $2
                ORDER BY created_at DESC
                """,
                UUID(call_id),
                UUID(tenant_id),
            )
        return [dict(r) for r in rows]

    # ── Private DB helpers ────────────────────────────────────────

    async def _resolve_call_uuid(self, call_id: str, tenant_id: str, conn: Any) -> Optional[UUID]:
        """Resolve an incoming ``call_id`` to the authoritative ``calls.id``.

        ``call_id`` is a proper UUID on the dialer/campaign path, but on
        manual/PBX-originated calls it can be a PBX channel string (e.g.
        ``"talky-out-da0f496d..."``) that was never a UUID to begin with.
        Mirrors the resolution pattern already used at recording-persist
        time (``app/domain/services/telephony/recording.py``): if the id
        parses as a UUID it IS the calls.id; otherwise look it up via
        ``calls.external_call_uuid`` (tenant-scoped, same as the stub row
        insert that writes it there). Returns ``None`` — never raises —
        when neither resolves, so the caller can degrade to a clean,
        logged no-op instead of an aborted INSERT.
        """
        try:
            return UUID(call_id)
        except (ValueError, AttributeError, TypeError):
            pass

        try:
            tenant_uuid = UUID(tenant_id)
        except (ValueError, AttributeError, TypeError):
            # A lookup that cannot name its tenant must not search every
            # tenant's calls, so there is nothing to resolve.
            logger.warning(
                "recording_call_id_unresolved call_id=%s — tenant id is not a UUID; "
                "the external_call_uuid lookup is tenant-scoped and was not run",
                call_id,
            )
            return None

        try:
            row = await conn.fetchrow(
                """
                SELECT id FROM calls
                WHERE external_call_uuid = $1
                  AND tenant_id = $2
                ORDER BY created_at DESC
                LIMIT 1
                """,
                call_id,
                tenant_uuid,
            )
        except Exception as exc:
            logger.warning(
                "recording_call_id_resolution_failed call_id=%s err=%s",
                call_id,
                exc,
            )
            return None

        if row:
            return row["id"]

        logger.warning(
            "recording_call_id_unresolved call_id=%s tenant=%s — "
            "no matching calls row (channel id not a UUID and no "
            "external_call_uuid match); recording will not have a "
            "recordings_s3 DB row (WAV remains on disk/S3 only)",
            call_id,
            tenant_id,
        )
        return None

    async def _insert_recording_record(
        self,
        call_id: str,
        tenant_id: str,
        campaign_id: str,
        s3_key: str,
        file_size_bytes: int,
        duration_seconds: int,
        upload_started: datetime,
        upload_finished: datetime,
        s3_bucket: Optional[str] = None,
        s3_region: Optional[str] = None,
        status: str = "uploaded",
        mime_type: str = "audio/wav",
        notice_state: Optional[str] = None,
        transfer_part: Optional[str] = None,
    ) -> Optional[UUID]:
        """Insert a row into recordings_s3 and return the new UUID.

        ``call_id`` may be a PBX channel id rather than a UUID on the
        non-dialer path (see ``_resolve_call_uuid``); it is resolved to
        the authoritative ``calls.id`` before the INSERT so the row is
        never silently dropped by a ``UUID()`` parse failure.
        """
        try:
            async with _acquire_recording_connection(self._db, call_id, tenant_id) as conn:
                try:
                    tenant_uuid = UUID(tenant_id)
                except (ValueError, AttributeError, TypeError):
                    logger.warning(
                        "Failed to insert recording_s3 record: invalid "
                        "tenant_id=%s for call_id=%s",
                        tenant_id,
                        call_id,
                    )
                    return None

                try:
                    campaign_uuid = UUID(campaign_id) if campaign_id else None
                except (ValueError, AttributeError, TypeError):
                    campaign_uuid = None

                # `calls` and `recordings_s3` both carry tenant-isolation RLS
                # policies keyed on app.current_tenant_id, and a pooled
                # connection's value is whatever the LAST request set — an
                # inherited-context lottery. Pin it transaction-locally so the
                # resolution SELECT and the INSERT below are deterministic
                # under RLS (same pattern as the stub-row insert in
                # telephony/recording.py). set_config(..., true) is
                # txn-scoped: nothing leaks back to the pool.
                async with conn.transaction():
                    await conn.execute(
                        "SELECT set_config('app.current_tenant_id', $1, true)",
                        str(tenant_uuid),
                    )
                    resolved_call_id = await self._resolve_call_uuid(call_id, tenant_id, conn)
                    if resolved_call_id is None:
                        return None

                    row = await conn.fetchrow(
                        """
                        INSERT INTO recordings_s3 (
                            call_id, tenant_id, campaign_id,
                            s3_bucket, s3_key, s3_region,
                            file_size_bytes, duration_seconds,
                            status, upload_started_at, upload_finished_at,
                            mime_type, notice_state, transfer_part
                        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                        RETURNING id
                        """,
                        resolved_call_id,
                        tenant_uuid,
                        campaign_uuid,
                        s3_bucket if s3_bucket is not None else self._s3.bucket,
                        s3_key,
                        s3_region if s3_region is not None else self._s3.region,
                        file_size_bytes,
                        duration_seconds,
                        status,
                        upload_started,
                        upload_finished,
                        mime_type,
                        notice_state,
                        transfer_part,
                    )
                return row["id"] if row else None
        except Exception as exc:
            logger.error(f"Failed to insert recording_s3 record: {exc}")
            return None

    async def _update_call_recording_url(
        self, call_id: str, tenant_id: str, recording_id: Optional[UUID]
    ) -> None:
        """Point calls.recording_url at the internal stream API path."""
        if not recording_id:
            return
        try:
            async with _acquire_recording_connection(self._db, call_id, tenant_id) as conn:
                await conn.execute(
                    """
                    UPDATE calls
                    SET recording_url = $1, updated_at = NOW()
                    WHERE id = $2 AND tenant_id = $3
                    """,
                    f"/api/v1/recordings/{recording_id}/stream",
                    UUID(call_id),
                    UUID(tenant_id),
                )
        except Exception as exc:
            logger.warning(f"Could not update calls.recording_url for {call_id}: {exc}")

    async def _discard_unregistered_object(
        self, call_id: str, tenant_id: str, bucket: str, key: str
    ) -> None:
        """Remove audio that was stored but could not be registered.

        Without a recordings_s3 row the audio cannot be listed, played,
        retained or erased on request (DSAR), so it must not stay behind.
        The object key is deterministic per call, so a duplicate/raced insert
        means ANOTHER row may reference this very object: only delete when no
        row references (bucket, key), and keep it (logged) whenever that cannot
        be verified.
        """
        try:
            async with _acquire_recording_connection(self._db, call_id, tenant_id) as conn:
                referenced = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM recordings_s3
                        WHERE tenant_id = $1 AND s3_bucket = $2 AND s3_key = $3
                    )
                    """,
                    UUID(tenant_id),
                    bucket,
                    key,
                )
        except Exception as exc:
            logger.error(
                "recording_orphan_unverified call=%s tenant=%s bucket=%s key=%s err=%s - "
                "audio stored without a DB row and could not be checked; needs manual reconciliation",
                call_id, tenant_id, bucket, key, type(exc).__name__,
            )
            return
        if referenced:
            logger.warning(
                "recording_orphan_skipped call=%s key=%s - another row already references this object",
                call_id, key,
            )
            return
        try:
            if bucket == "local":
                await asyncio.to_thread(os.remove, key)
            else:
                await asyncio.to_thread(self._s3.delete_permanently, key, bucket)
            logger.error(
                "recording_orphan_removed call=%s tenant=%s bucket=%s key=%s - "
                "recording row insert failed, stored audio deleted",
                call_id, tenant_id, bucket, key,
            )
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.error(
                "recording_orphan_delete_failed call=%s tenant=%s bucket=%s key=%s err=%s - "
                "audio remains without a DB row; needs manual cleanup",
                call_id, tenant_id, bucket, key, type(exc).__name__,
            )

    async def _mark_upload_failed(
        self,
        call_id: str,
        tenant_id: str,
        campaign_id: str,
        reason: str,
        *,
        bucket: Optional[str] = None,
        region: Optional[str] = None,
    ) -> None:
        """Insert a 'failed' row so the failure is visible in the admin panel.

        ``bucket``/``region`` default to the cloud store; local-disk saves pass
        "local", as their success rows do. A campaign id that is not a UUID
        ("unknown") is stored as NULL rather than losing the row.
        """
        try:
            campaign_uuid = UUID(str(campaign_id))
        except (ValueError, TypeError, AttributeError):
            campaign_uuid = None
        try:
            async with acquire_with_tenant(self._db, tenant_id) as conn:
                # call_id may be a PBX channel id, not a UUID: use the
                # authoritative calls.id like the success-path insert does.
                call_uuid = await self._resolve_call_uuid(call_id, tenant_id, conn)
                if call_uuid is None:
                    logger.warning(
                        "recording_failed_row_not_written call=%s tenant=%s - call id unresolved",
                        call_id, tenant_id,
                    )
                    return
                await conn.execute(
                    """
                    INSERT INTO recordings_s3 (
                        call_id, tenant_id, campaign_id,
                        s3_bucket, s3_key, s3_region, status
                    ) VALUES ($1,$2,$3,$4,$5,$6,'failed')
                    ON CONFLICT DO NOTHING
                    """,
                    call_uuid,
                    UUID(tenant_id),
                    campaign_uuid,
                    bucket if bucket is not None else self._s3.bucket,
                    f"failed/{call_id}.wav",
                    region if region is not None else self._s3.region,
                )
        except Exception as exc:
            # Best-effort - don't shadow the original error, but leave a trace.
            logger.warning(
                "recording_failed_row_not_written call=%s tenant=%s err=%s",
                call_id, tenant_id, type(exc).__name__,
            )


# ---------------------------------------------------------------------------
# mix_stereo_recording — telephony two-channel recording mixer
# ---------------------------------------------------------------------------


def mix_stereo_recording(
    caller_chunks: List[bytes],
    agent_chunks: List[Tuple[int, bytes]],
    sample_rate: int = 16000,
) -> bytes:
    """
    Mix caller (left) and agent (right) PCM16 audio into a stereo WAV.

    Parameters
    ----------
    caller_chunks : list[bytes]
        Sequential 16-bit little-endian PCM audio from the caller.
        Chunks are concatenated in order to form the left channel.
    agent_chunks : list[tuple[int, bytes]]
        Agent TTS audio as (sample_offset, pcm_bytes) pairs where
        sample_offset is the absolute sample position (MixMonitor cursor)
        at which each chunk should be placed.
        Chunks may overlap the right channel only at their offset position.
    sample_rate : int
        Sample rate in Hz of the recorded buffers. Defaults to 16000 to match
        the post-migration internal telephony rate. Caller passes the live
        gateway sample_rate so old 8 kHz recordings remain re-playable.

    Returns
    -------
    bytes
        Stereo WAV file (2 channels, 16-bit, sample_rate Hz).
    """
    # Build left channel (caller) as a flat bytearray of int16 samples
    caller_pcm = b"".join(caller_chunks)
    caller_samples = len(caller_pcm) // 2  # int16 = 2 bytes per sample

    # Determine the length needed for the right channel (agent)
    max_agent_end = 0
    for offset, chunk in agent_chunks:
        end = offset + (len(chunk) // 2)
        if end > max_agent_end:
            max_agent_end = end

    total_samples = max(caller_samples, max_agent_end)
    if total_samples == 0:
        # Nothing to mix — return an empty stereo WAV
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"")
        buf.seek(0)
        return buf.read()

    # Build right channel (agent) buffer — zero-initialised (silence)
    agent_buf = bytearray(total_samples * 2)
    for offset, chunk in agent_chunks:
        byte_pos = offset * 2
        end_pos = byte_pos + len(chunk)
        if end_pos > len(agent_buf):
            # Trim to fit (guards against cursor drift)
            chunk = chunk[: len(agent_buf) - byte_pos]
            end_pos = len(agent_buf)
        if byte_pos < len(agent_buf):
            agent_buf[byte_pos:end_pos] = chunk

    # Pad left channel with silence if shorter than total
    left_pad = total_samples * 2 - len(caller_pcm)
    left_buf = caller_pcm + bytes(left_pad) if left_pad > 0 else caller_pcm

    # Interleave left/right samples into stereo PCM16
    stereo = bytearray(total_samples * 4)  # 2 channels × 2 bytes
    for i in range(total_samples):
        l_off = i * 2
        s_off = i * 4
        stereo[s_off : s_off + 2] = left_buf[l_off : l_off + 2]
        stereo[s_off + 2 : s_off + 4] = agent_buf[l_off : l_off + 2]

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(stereo))
    buf.seek(0)
    return buf.read()


# ---------------------------------------------------------------------------
# Backwards-compatible factory
# ---------------------------------------------------------------------------


def make_recording_service(db_pool: Any) -> RecordingService:
    """
    Factory used by the DI container and existing call sites.

    Previously: RecordingService(db_client)  — Supabase client
    Now:        make_recording_service(db_pool) — asyncpg pool
    """
    return RecordingService(db_pool=db_pool)


from app.core import db
from app.core.db_utils import acquire_with_tenant
