"""Recover the published document ciphertext for one exact PostgreSQL dump."""
import hashlib
import io
import os
import tarfile
from pathlib import Path
from uuid import uuid4

import pytest

from app.domain.services.number_requests.store import DocumentStore, StreamEncryptor, make_aad


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts" / "database"))
    import number_request_backup
    return number_request_backup


def dump_lines(tenant, doc, size, *, deleted=False, closed=True):
    header = "COPY public.telephony_number_request_documents (id, tenant_id, storage_key, size_bytes, files_deleted_at, file_name) FROM stdin;\n"
    mark = "2026-12-01" if deleted else r"\N"
    row = f"{doc}\t{tenant}\t{tenant}/{doc}.tnr\t{size}\t{mark}\tunneeded document name.pdf\n"
    return io.BytesIO((header + row + ("\\.\n" if closed else "")).encode())


def published(root):
    tenant, doc, kind = str(uuid4()), str(uuid4()), "business_registration"
    plain = b"synthetic registration document"
    dek = bytes(range(32))
    enc = StreamEncryptor(dek, make_aad(tenant, doc, kind))
    store = DocumentStore(str(root))
    name, fd = store.create_temp()
    with os.fdopen(fd, "wb") as out:
        out.write(enc.begin() + enc.update(plain) + enc.finish())
    store.publish(name, f"{tenant}/{doc}.tnr")
    return tenant, doc, kind, plain, dek


def test_round_trip_compares_the_dump_and_only_restores_committed_ciphertext(tools, tmp_path):
    root = tmp_path / "uploads"
    tenant, doc, kind, plain, dek = published(root)
    published(root)  # An unreferenced file was published after this database snapshot.
    (root / ".incoming" / "pending.part").write_bytes(b"unfinished")
    dump = tmp_path / "talky.dump"
    dump.write_bytes(b"verified database dump with its wrapped keys")
    archive = tmp_path / "copy.tar"
    assert tools.capture(dump_lines(tenant, doc, len(plain)), root, archive, tools.digest(dump)) == 1
    assert plain not in archive.read_bytes()
    assert b"unneeded document name" not in archive.read_bytes()
    recovered = tmp_path / "private-restore"
    assert tools.restore(archive, dump, recovered) == 1
    assert list(recovered.rglob("*.tnr")) == [recovered / tenant / f"{doc}.tnr"]
    assert DocumentStore(str(recovered)).read_plaintext(f"{tenant}/{doc}.tnr", tenant_id=tenant, document_id=doc,
                                                       kind=kind, dek=dek) == plain
    if os.name == "posix":
        assert recovered.stat().st_mode & 0o777 == 0o700
        assert (recovered / tenant / f"{doc}.tnr").stat().st_mode & 0o777 == 0o600
    with pytest.raises(tools.RecoveryError):
        tools.restore(archive, dump, recovered)
    wrong_dump = tmp_path / "different.dump"
    wrong_dump.write_bytes(b"different snapshot")
    with pytest.raises(tools.RecoveryError, match="another database dump"):
        tools.restore(archive, wrong_dump, tmp_path / "wrong")
    assert not (tmp_path / "wrong").exists()


def test_missing_or_incomplete_ciphertext_refuses_but_deleted_files_are_omitted(tools, tmp_path):
    tenant, doc = str(uuid4()), str(uuid4())
    root = tmp_path / "documents"
    dump = tmp_path / "database.dump"
    dump.write_bytes(b"database")
    with pytest.raises(FileNotFoundError):
        tools.capture(dump_lines(tenant, doc, 23), root, tmp_path / "missing", tools.digest(dump))
    assert not (tmp_path / "missing").exists()
    (root / tenant).mkdir(parents=True)
    (root / tenant / f"{doc}.tnr").write_bytes(b"short")
    with pytest.raises(tools.RecoveryError, match="length"):
        tools.capture(dump_lines(tenant, doc, 23), root, tmp_path / "incomplete", tools.digest(dump))
    assert not (tmp_path / "incomplete").exists()
    deleted = tmp_path / "deleted.tar"
    assert tools.capture(dump_lines(tenant, doc, 23, deleted=True), root, deleted, tools.digest(dump)) == 0
    assert tools.restore(deleted, dump, tmp_path / "restored") == 0
    with pytest.raises(tools.RecoveryError, match="incomplete"):
        tools.capture(dump_lines(tenant, doc, 23, deleted=True, closed=False), root, tmp_path / "partial-dump", tools.digest(dump))
    assert not (tmp_path / "partial-dump").exists()


def test_corrupted_archive_never_leaves_a_restore_directory(tools, tmp_path):
    root = tmp_path / "docs"
    tenant, doc, _, plain, _ = published(root)
    dump = tmp_path / "database.dump"
    dump.write_bytes(b"database")
    archive = tmp_path / "copy.tar"
    tools.capture(dump_lines(tenant, doc, len(plain)), root, archive, tools.digest(dump))
    blob = archive.read_bytes().replace(b"TNR1", b"TNR2", 1)
    archive.write_bytes(blob)
    with pytest.raises(tools.RecoveryError, match="checksum"):
        tools.restore(archive, dump, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_mounted_offhost_payload_keeps_the_document_archive_alongside_its_dump(tools, tmp_path):
    import offhost
    dump = tmp_path / "talky-20261202T010000Z.dump"
    dump.write_bytes(b"verified dump")
    companion = tmp_path / (dump.name + ".documents.tar")
    tenant, doc = str(uuid4()), str(uuid4())
    tools.capture(dump_lines(tenant, doc, 10, deleted=True), tmp_path, companion, tools.digest(dump))
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    payload = tmp_path / "payload.tar"
    count, included = offhost._payload(dump, recordings, payload, {"sha256": tools.digest(dump), "snapshot_time": "2026-12-02T01:00:00Z"})
    assert count == 0 and included
    with tarfile.open(payload) as tar:
        assert tar.extractfile("number-request-documents.tar").read() == companion.read_bytes()
        assert hashlib.sha256(tar.extractfile("database.dump").read()).hexdigest() == tools.digest(dump)
