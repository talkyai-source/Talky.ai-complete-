"""S3 storage for authenticated, encrypted number-request documents."""
from functools import cached_property
import os

from . import config
from .store import (
    DocumentFileMissing, DocumentStore, HEADER_LEN, PublishedFile, StoragePathError,
    TAG_LEN, _KEY_RE,
)

PREFIX = "number-requests/"


def object_name(relative: str) -> str:
    if not _KEY_RE.fullmatch(relative):
        raise StoragePathError("invalid document path")
    return PREFIX + relative


class ObjectDocumentStore(DocumentStore):
    def __init__(self, root=None, *, client=None, bucket=None):
        super().__init__(root)
        self.bucket = bucket or os.environ["S3_BUCKET_NAME"]
        self._provided = client

    @cached_property
    def client(self):
        if self._provided is not None:
            return self._provided
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3", endpoint_url=os.getenv("S3_ENDPOINT_URL") or None,
            region_name=os.getenv("S3_REGION", "us-east-1"),
            aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
            config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}),
        )

    def publish(self, temp_path, key):
        source = self._inside(temp_path)
        if os.path.dirname(source) != os.path.realpath(self.incoming_dir()):
            raise StoragePathError("temp file is not in the incoming folder")
        with open(source, "rb") as handle:
            self.client.put_object(Bucket=self.bucket, Key=object_name(key), Body=handle,
                                   ContentType="application/octet-stream", IfNoneMatch="*")
        self.discard(temp_path)

    def read_plaintext(self, key, *, tenant_id, document_id, kind, dek):
        if key != f"{tenant_id}/{document_id}.tnr":
            raise StoragePathError("document identity mismatch")
        try:
            stream = self.client.get_object(Bucket=self.bucket, Key=object_name(key))["Body"]
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise DocumentFileMissing("document file is missing") from exc
            raise
        try:
            blob = stream.read(config.MAX_MAX_FILE_BYTES + HEADER_LEN + TAG_LEN + 1)
        finally:
            stream.close()
        return self._decrypt(blob, tenant_id, document_id, kind, dek)

    def remove(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=object_name(key))
        return True

    def iter_published(self):
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=PREFIX):
            for obj in page.get("Contents", []):
                path = obj["Key"]
                if not path.startswith(PREFIX):
                    continue
                relative = path[len(PREFIX):]
                if _KEY_RE.fullmatch(relative):
                    tenant, document = relative[:-4].split("/")
                    yield PublishedFile(tenant, document, relative, obj["LastModified"].timestamp())
