"""Immutable local manifests. Keep the returned digest with the owning workflow."""
import calendar
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile

from .facts import SHANGHAI, canonical, digest, utc


@dataclass(frozen=True)
class Reference:
    namespace: str
    position_id: str | None
    candidate_id: str
    application_id: str
    resume_id: str
    attachment_id: str
    file_sha256: str
    parse_revision: int
    fact_sha256: str

    @classmethod
    def from_row(cls, namespace, row):
        return cls(namespace, str(row["position_id"]) if row["position_id"] else None,
                   str(row["candidate_id"]), str(row["application_id"]), str(row["resume_id"]),
                   str(row["attachment_id"]), row["file_sha256"], row["parse_revision"], row["fact_sha256"])


@dataclass(frozen=True)
class Snapshot:
    namespace: str
    task_id: str
    position_id: str
    start_utc: str | None
    as_of_utc: str
    policy_sha256: str
    members: tuple[Reference, ...]


def window(as_of: datetime, months: int | None):
    end = utc(as_of)
    if months is None:
        return None, end
    if type(months) is not int or months < 1:
        raise ValueError("months")
    local = as_of.astimezone(SHANGHAI)
    year, m = divmod(local.year * 12 + local.month - 1 - months, 12)
    day = min(local.day, calendar.monthrange(year, m + 1)[1])
    return utc(local.replace(year=year, month=m + 1, day=day)), end


class Artifacts:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key):
        if not re.fullmatch("[0-9a-f]{64}", key):
            raise ValueError("invalid artifact digest")
        path = self.root / (key + ".json")
        if path.resolve() != path:
            raise ValueError("redirected artifact")
        return path

    def put(self, obj):
        text = canonical(obj)
        key = digest(text)
        path = self._path(key)
        tmp = tempfile.NamedTemporaryFile(dir=self.root, delete=False)
        temp = Path(tmp.name)
        try:
            with tmp:
                tmp.write(text.encode("utf-8"))
                tmp.flush()
                os.fsync(tmp.fileno())
            try:
                # Windows rename rejects existing targets. POSIX rename can overwrite.
                if os.name == "nt":
                    temp.rename(path)
                else:
                    os.link(temp, path)
            except FileExistsError:
                pass
            self.read(key)
        finally:
            temp.unlink(missing_ok=True)
        return key

    def read(self, key):
        text = self._path(key).read_bytes().decode("utf-8")
        if digest(text) != key:
            raise ValueError("artifact digest mismatch")
        return json.loads(text)

    def save(self, snapshot):
        return self.put(asdict(snapshot))

    def restore(self, key, namespace, task_id):
        raw = self.read(key)
        if raw["namespace"] != namespace or raw["task_id"] != task_id:
            raise ValueError("snapshot scope mismatch")
        members = tuple(Reference(**x) for x in raw.pop("members"))
        if any(x.namespace != namespace or x.position_id != raw["position_id"] for x in members):
            raise ValueError("invalid member")
        return Snapshot(**raw, members=members)
