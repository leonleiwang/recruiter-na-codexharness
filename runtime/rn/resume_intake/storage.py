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


def location(root: Path, group: str, digest: str) -> Path:
    if group not in {"blobs", "eml", "steps"} or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise BlobStorageError("INVALID_STORAGE_KEY")
    target = root.absolute() / group / digest[:2] / digest
    if target.resolve() != target:
        raise BlobStorageError("ATTACHMENT_STORAGE_REDIRECTED")
    return target


def verified_bytes(root, group, key, digest, size=None):
    target = location(root, group, digest)
    if key != f"{group}/{digest[:2]}/{digest}" or not target.is_file():
        raise BlobStorageError("FILE_MISSING_OR_INVALID_KEY")
    data = target.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest or (size is not None and size != len(data)):
        raise BlobStorageError("FILE_CONTENT_MISMATCH")
    return data


def store_attachment(root: Path, payload: bytes, *, group="blobs") -> StoredBlob:
    digest = hashlib.sha256(payload).hexdigest()
    blob = StoredBlob(digest, len(payload), Path(group, digest[:2], digest))
    target = location(root, group, digest)
    repair = False
    if target.exists():
        try:
            _verify_blob(target, blob)
            return blob
        except BlobStorageError:
            # Only derived checkpoints can be rebuilt with the exact original digest.
            if group != "steps" or not target.is_file():
                raise
            repair = True

    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".intake-", suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        if temp_path.resolve() != temp_path:
            raise BlobStorageError("ATTACHMENT_STORAGE_REDIRECTED")
        target = location(root, group, digest)
        if repair:
            try:
                _verify_blob(target, blob)
            except BlobStorageError:
                try:
                    os.replace(temp_path, target)
                except PermissionError:
                    _verify_blob(target, blob)
        else:
            # Publish only if absent. A peer publishing the same hash wins
            # without replacing bytes another thread is currently reading.
            try:
                if os.name == "nt":
                    temp_path.rename(target)
                else:
                    os.link(temp_path, target)
            except FileExistsError:
                pass
            except PermissionError:
                if not target.is_file():
                    raise
        _verify_blob(target, blob)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return blob
