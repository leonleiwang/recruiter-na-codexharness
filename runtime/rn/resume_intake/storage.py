"""Store validated attachment bytes under content-derived paths."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


class BlobStorageError(RuntimeError):
    """A safe error code for a storage layout or content conflict."""


@dataclass(frozen=True)
class StoredBlob:
    sha256: str
    size_bytes: int
    relative_path: Path


def _verify_blob(path: Path, blob: StoredBlob) -> None:
    if not path.is_file() or path.stat().st_size != blob.size_bytes:
        raise BlobStorageError("ATTACHMENT_BLOB_CONTENT_MISMATCH")
    checksum = hashlib.sha256()
    with path.open("rb") as stored:
        for block in iter(lambda: stored.read(64 * 1024), b""):
            checksum.update(block)
    if checksum.hexdigest() != blob.sha256:
        raise BlobStorageError("ATTACHMENT_BLOB_CONTENT_MISMATCH")


def store_attachment(root: Path, payload: bytes) -> StoredBlob:
    digest = hashlib.sha256(payload).hexdigest()
    blob = StoredBlob(digest, len(payload), Path("blobs", digest[:2], digest))
    target = root.resolve() / blob.relative_path
    if target.resolve() != target:
        raise BlobStorageError("ATTACHMENT_STORAGE_REDIRECTED")
    if target.exists():
        _verify_blob(target, blob)
        return blob

    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".intake-", suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_path, target)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return blob
