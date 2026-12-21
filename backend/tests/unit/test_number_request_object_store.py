"""Exercise object retention and authenticated reads without a cloud account."""
from datetime import datetime, timezone
from io import BytesIO
import os
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.domain.services.number_requests import store
from app.domain.services.number_requests.object_store import ObjectDocumentStore, object_name


def test_local_storage_is_still_the_default(monkeypatch):
    monkeypatch.delenv("NUMBER_REQUEST_DOCUMENTS_BACKEND", raising=False)
    assert type(store.get_store()) is store.DocumentStore
    monkeypatch.setenv("NUMBER_REQUEST_DOCUMENTS_BACKEND", "s3")
    monkeypatch.setenv("S3_BUCKET_NAME", "test")
    assert isinstance(store.get_store(), ObjectDocumentStore)


def test_roundtrip_across_replicas_and_retention(tmp_path):
    objects = {}
    client = Mock()

    def upload(**params):
        assert params["IfNoneMatch"] == "*"
        objects[params["Key"]] = params["Body"].read()

    client.put_object.side_effect = upload
    client.get_object.side_effect = lambda **params: {"Body": BytesIO(objects[params["Key"]])}
    client.delete_object.side_effect = lambda **params: objects.pop(params["Key"], None)
    first, second = (ObjectDocumentStore(str(tmp_path / node), client=client, bucket="test")
                     for node in ("app1", "app2"))
    tenant, doc = str(uuid4()), str(uuid4())
    relative = f"{tenant}/{doc}.tnr"
    name = object_name(relative)
    dek = os.urandom(32)
    enc = store.StreamEncryptor(dek, store.make_aad(tenant, doc, "proof"))
    path, fd = first.create_temp()
    with os.fdopen(fd, "wb") as output:
        output.write(enc.begin() + enc.update(b"private contents") + enc.finish())
    first.publish(path, relative)
    assert not os.path.exists(path)
    assert b"private contents" not in objects[name]
    options = dict(tenant_id=tenant, document_id=doc, kind="proof", dek=dek)
    assert second.read_plaintext(relative, **options) == b"private contents"
    with pytest.raises(store.StoragePathError):
        second.read_plaintext(relative, **dict(options, tenant_id=str(uuid4())))
    with pytest.raises(store.DocumentUnreadable):
        second.read_plaintext(relative, **dict(options, kind="other"))
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": name, "LastModified": datetime.now(timezone.utc)}]},
        {"Contents": [{"Key": "other/k"}]},
    ]
    published, = second.iter_published()
    assert (published.tenant_id, published.document_id) == (tenant, doc)
    with pytest.raises(store.StoragePathError):
        second.remove("../outside")
    assert second.remove(relative)
    assert not objects


def test_failed_upload_preserves_the_temporary_file(tmp_path):
    client = Mock()
    client.put_object.side_effect = OSError
    target = ObjectDocumentStore(str(tmp_path), client=client, bucket="test")
    path, fd = target.create_temp()
    os.close(fd)
    with pytest.raises(OSError):
        target.publish(path, f"{uuid4()}/{uuid4()}.tnr")
    assert os.path.isfile(path)
