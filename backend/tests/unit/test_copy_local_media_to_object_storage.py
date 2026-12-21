import hashlib
import io
from pathlib import Path
from uuid import uuid4

import pytest

from scripts import copy_local_media_to_object_storage as media


class AlreadyPresent(Exception):
    response = {"Error": {"Code": "PreconditionFailed"}}


class Objects:
    def __init__(self):
        self.data = {}
        self.reads = 0

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentLength, **kw):
        assert IfNoneMatch == "*"
        if (Bucket, Key) in self.data:
            raise AlreadyPresent
        data = Body.read()
        assert len(data) == ContentLength
        self.data[Bucket, Key] = data

    def get_object(self, *, Bucket, Key):
        self.reads += 1
        data = self.data[Bucket, Key]
        return dict(Body=io.BytesIO(data), ContentLength=len(data))


@pytest.fixture(params=list(media.TYPES))
def example(request, tmp_path, monkeypatch):
    kind = request.param
    tenant, item, call = uuid4(), uuid4(), uuid4()
    monkeypatch.setenv(media.TYPES[kind].root_setting, str(tmp_path))
    blob = b"TNR1" + bytes(64)
    saved, remote = {
        "recording": (f"{tenant}/campaign/{call}.wav", f"{tenant}/campaign/{call}.wav"),
        "call_feedback": (f"{item}.webm", f"feedback/{tenant}/{call}/{item}.webm"),
        "attachment": (f"support/{tenant}/{item}.pdf", f"support/{tenant}/{item}.pdf"),
        "document": (f"{tenant}/{item}.tnr", f"number-requests/{tenant}/{item}.tnr"),
    }[kind]
    source = tmp_path / saved
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(blob)
    location = str(source) if kind in {"call_feedback", "recording"} else saved
    row = dict(location=location, tenant_id=tenant, id=item, call_id=call, length=len(blob),
               expected=hashlib.sha256(blob).hexdigest(), mime="application/octet-stream", uploaded_by=uuid4())
    return kind, row, source, remote


def test_dry_run_copy_readback_and_retry(example):
    kind, row, source, remote = example
    assert media.transfer(kind, row, None, "")[:2] == (source, remote)
    store = Objects()
    for _ in range(2):
        assert media.transfer(kind, row, store, "bucket")[:2] == (source, remote)
    assert store.data == {("bucket", remote): source.read_bytes()}
    assert store.reads == 2


def test_existing_different_bytes_not_overwritten(example):
    kind, row, source, remote = example
    store = Objects()
    previous = b"x" * row["length"]
    store.data["bucket", remote] = previous
    with pytest.raises(media.CopyError, match="differs"):
        media.transfer(kind, row, store, "bucket")
    assert store.data["bucket", remote] == previous and source.exists()


def test_bad_size_or_identity_never_uploads(example):
    kind, row, source, _ = example
    store = Objects()
    with pytest.raises(media.CopyError):
        media.transfer(kind, dict(row, length=1), store, "bucket")
    with pytest.raises(media.CopyError):
        media.transfer(kind, dict(row, tenant_id=uuid4(), id=uuid4()), store, "bucket")
    assert not store.data and source.exists()


def test_escape_and_symlink_refused(example, tmp_path):
    kind, row, source, _ = example
    store = Objects()
    with pytest.raises((media.CopyError, ValueError)):
        media.transfer(kind, dict(row, location="../unsafe"), store, "bucket")
    backup = source.with_suffix(".save")
    source.rename(backup)
    try:
        source.symlink_to(backup)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(media.CopyError):
        media.transfer(kind, row, store, "bucket")
    assert not store.data


def test_same_bytes_replaced_between_inspection_and_open_are_rejected(example, monkeypatch):
    kind, row, source, _ = example
    replacement = source.with_suffix(".incoming")
    replacement.write_bytes(source.read_bytes())
    original = Path.open

    def switched(path, *args, **kwargs):
        if path == source:
            replacement.replace(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", switched)
    store = Objects()
    with pytest.raises(media.CopyError, match="replaced"):
        media.transfer(kind, row, store, "bucket")
    assert not store.data


def test_staff_upload_bound_to_uploader(tmp_path, monkeypatch):
    monkeypatch.setenv("SUPPORT_ATTACHMENT_LOCAL_DIR", str(tmp_path))
    uploader, item = uuid4(), uuid4()
    saved = f"support/staff/{uploader}/{item}.pdf"
    file = tmp_path / saved
    file.parent.mkdir(parents=True)
    file.write_bytes(b"data")
    row = dict(tenant_id=None, id=item, uploaded_by=uploader, location=saved)
    assert media.paths("attachment", row) == (file, saved)
    with pytest.raises(media.CopyError):
        media.paths("attachment", dict(row, uploaded_by=uuid4()))


def test_apply_is_required_for_deletion():
    with pytest.raises(SystemExit):
        media.main(["--delete-local-after-verify"])
