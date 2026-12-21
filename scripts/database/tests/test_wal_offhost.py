import hashlib
from pathlib import Path
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wal_offhost as wal
import number_request_backup as docs


class Cipher:
    def encrypt(self, source, target):
        target.write_bytes(source.read_bytes()[::-1])

    decrypt = encrypt

    def decrypted_digest(self, source):
        data = source.read_bytes()[::-1]
        return hashlib.sha256(data).hexdigest(), len(data)


@pytest.fixture
def pair(tmp_path):
    dirs = [tmp_path / name for name in ("archive", "remote", "receipts")]
    for directory in dirs:
        directory.mkdir()
    for name in ("0" * 24, "00000002.history", "00000002.history.tmp"):
        (dirs[0] / name).write_bytes(b"wal-stream")
    return (*dirs, Cipher(), lambda: "configured mount")


def test_merge_retry_and_restore(pair, tmp_path):
    assert wal.ship(*pair) == {"published": 2, "verified": 2}
    assert wal.ship(*pair) == {"published": 0, "verified": 0}
    local, remote, receipts, cipher, check = pair
    (receipts / ("0" * 24)).unlink()
    assert wal.ship(*pair) == {"published": 0, "verified": 1}
    destination = tmp_path / "restored"
    assert wal.restore(remote, destination, cipher, check) == {"restored": 2}
    assert (destination / ("0" * 24)).read_bytes() == b"wal-stream"
    with pytest.raises(FileExistsError):
        wal.restore(remote, destination, cipher, check)
    assert len(list(local.iterdir())) == 3


def test_conflict_does_not_replace_existing_segment(pair):
    wal.ship(*pair)
    (pair[0] / ("0" * 24)).write_bytes(b"changed")
    with pytest.raises(wal.RecoveryError):
        wal.ship(*pair)
    assert (pair[1] / ("0" * 24 + ".gpg")).read_bytes() == b"wal-stream"[::-1]


def test_lost_mount_never_publishes(pair):
    reads = iter(("configured", "configured", "lost"))
    with pytest.raises(wal.RecoveryError):
        wal.ship(*pair[:-1], lambda: next(reads))
    assert not list(pair[1].iterdir())


def test_object_document_backup_is_bound_to_dump_and_size(tmp_path):
    tenant = "00000000-0000-4000-8000-000000000001"
    document = "00000000-0000-4000-8000-000000000002"
    name = f"{tenant}/{document}.tnr"
    rows = [b"COPY public.telephony_number_request_documents (tenant_id, id, storage_key, size_bytes, files_deleted_at) FROM stdin;",
            f"{tenant}\t{document}\t{name}\t8\t\\N".encode(), b"\\."]
    archive = tmp_path / "docs.tar"
    blob = b"TNR1" + bytes(36)

    def read(relative, limit):
        assert relative == name and limit == 41
        return blob

    with pytest.raises(docs.RecoveryError):
        docs.capture(rows, tmp_path, archive, "0" * 64, read_object=lambda *_: b"short")
    assert not archive.exists()
    assert docs.capture(rows, tmp_path, archive, "0" * 64, read_object=read) == 1
    with tarfile.open(archive) as captured:
        assert captured.extractfile(name).read() == blob
