"""Policy 2.0 store & role-routing registry for Recruiter-Na v0.3."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from match.policy_evidence import LocalJsonPolicyStore, PolicyEvidenceError

ROOT = Path(__file__).resolve().parents[4]
_DEFAULT_POLICIES_DIR = ROOT / "knowledge" / "recruiting" / "policies"
_DEFAULT_STORE_ROOT = _DEFAULT_POLICIES_DIR / "store"
_DEFAULT_REGISTRY_PATH = _DEFAULT_POLICIES_DIR / "registry.json"


def _copy_missing_tree(src: Path, dst: Path) -> None:
    """Copy missing files from src into dst without overwriting immutable history."""
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _atomic_write_bytes(target: Path, raw: bytes) -> None:
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _seed_runtime_policies(target_dir: Path) -> None:
    """Seed writable production policy store/registry and merge newer bundled versions.

    Existing HR-edited fields (status, titles, default_location, hr_note, uploaded_by)
    are strictly preserved when a bundled policy version advances (e.g. v1 -> v2).
    """
    target_registry = target_dir / "registry.json"
    target_store = target_dir / "store"
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / ".seed.lock"
    deadline = time.monotonic() + 5.0
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        fd = None

        if not target_store.is_dir() and _DEFAULT_STORE_ROOT.is_dir():
            shutil.copytree(_DEFAULT_STORE_ROOT, target_store, dirs_exist_ok=True)

        if not target_registry.is_file():
            if _DEFAULT_REGISTRY_PATH.is_file():
                _atomic_write_bytes(target_registry, _DEFAULT_REGISTRY_PATH.read_bytes())
            return

        if not _DEFAULT_REGISTRY_PATH.is_file():
            return

        bundled_doc = json.loads(_DEFAULT_REGISTRY_PATH.read_text(encoding="utf-8"))
        existing_doc = json.loads(target_registry.read_text(encoding="utf-8"))
        bundled_routes = [PolicyRoute.from_dict(r) for r in (bundled_doc.get("routes") or [])]
        existing_routes = [PolicyRoute.from_dict(r) for r in (existing_doc.get("routes") or [])]
        existing_by_id = {r.policy_id: idx for idx, r in enumerate(existing_routes)}

        dirty = False
        for b_route in bundled_routes:
            pid = b_route.policy_id
            src_pdir = _DEFAULT_STORE_ROOT / pid
            dst_pdir = target_store / pid
            idx = existing_by_id.get(pid)
            if idx is None:
                _copy_missing_tree(src_pdir, dst_pdir)
                existing_routes.append(b_route)
                existing_by_id[pid] = len(existing_routes) - 1
                dirty = True
                continue
            e_route = existing_routes[idx]
            if b_route.version is not None and (e_route.version is None or b_route.version > e_route.version):
                _copy_missing_tree(src_pdir, dst_pdir)
                bundled_index = src_pdir / "index.json"
                if bundled_index.is_file():
                    _atomic_write_bytes(dst_pdir / "index.json", bundled_index.read_bytes())
                existing_routes[idx] = PolicyRoute(
                    policy_id=e_route.policy_id,
                    version=b_route.version,
                    profile_ids=e_route.profile_ids or b_route.profile_ids,
                    titles=e_route.titles,
                    retrieval_queries=e_route.retrieval_queries,
                    default_location=e_route.default_location,
                    status=e_route.status,
                    hr_note=e_route.hr_note,
                    uploaded_by=e_route.uploaded_by,
                    updated_at=b_route.updated_at or e_route.updated_at,
                    source_jd_summary=e_route.source_jd_summary or b_route.source_jd_summary,
                    blocking_issues_count=e_route.blocking_issues_count,
                    pending_draft_id=e_route.pending_draft_id,
                    review_notes=b_route.review_notes or e_route.review_notes,
                )
                dirty = True

        if dirty:
            merged_payload = {
                "schema_version": str(existing_doc.get("schema_version") or bundled_doc.get("schema_version") or "1.0"),
                "routes": [r.to_dict() for r in existing_routes],
            }
            _atomic_write_bytes(
                target_registry,
                (json.dumps(merged_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _resolve_default_paths() -> tuple[Path, Path]:
    env_store = (os.environ.get("RECRUITER_POLICY_STORE_ROOT") or "").strip()
    env_reg = (os.environ.get("RECRUITER_POLICY_REGISTRY_PATH") or "").strip()
    if env_store or env_reg:
        return (
            Path(env_store) if env_store else _DEFAULT_STORE_ROOT,
            Path(env_reg) if env_reg else _DEFAULT_REGISTRY_PATH,
        )
    if (os.environ.get("APP_ENV") or "").strip().lower() == "production":
        env_req_db = (os.environ.get("RECRUITER_REQUEST_DB") or "").strip()
        target_dir = (Path(env_req_db).parent / "policies") if env_req_db else (ROOT / "workspace" / "policies")
        _seed_runtime_policies(target_dir)
        return target_dir / "store", target_dir / "registry.json"
    return _DEFAULT_STORE_ROOT, _DEFAULT_REGISTRY_PATH

ACTIVE_POLICY_STATUSES = frozenset({"active", "auto_active_pending_review"})
ALL_POLICY_STATUSES = frozenset({
    "active",
    "auto_active_pending_review",
    "pending_blocking_review",
    "disabled",
})


def _normalize_title(value: Any) -> str:
    text = str(value or "").strip()
    text = text.replace("(", "（").replace(")", "）")
    return re.sub(r"\s+", "", text)


def _char_bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _title_similarity(norm_a: str, norm_b: str) -> str | None:
    if not norm_a or not norm_b:
        return None
    if norm_a == norm_b:
        return "exact"
    if len(norm_a) >= 2 and len(norm_b) >= 2 and (norm_a in norm_b or norm_b in norm_a):
        return "similar"
    ba = _char_bigrams(norm_a)
    bb = _char_bigrams(norm_b)
    if ba and bb:
        jaccard = len(ba & bb) / len(ba | bb)
        if jaccard >= 0.45:
            return "similar"
    return None


@dataclass(frozen=True)
class PolicyRoute:
    policy_id: str
    version: int | None
    profile_ids: tuple[str, ...]
    titles: tuple[str, ...]
    retrieval_queries: tuple[str, ...]
    default_location: str = ""
    status: str = "active"
    hr_note: str = ""
    uploaded_by: str = ""
    updated_at: str = ""
    source_jd_summary: str = ""
    blocking_issues_count: int = 0
    pending_draft_id: str = ""
    review_notes: str = ""

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_POLICY_STATUSES and self.version is not None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PolicyRoute:
        ver_raw = raw.get("version")
        version = int(ver_raw) if ver_raw is not None else None
        raw_status = str(raw.get("status") or "active").strip() or "active"
        status = raw_status if raw_status in ALL_POLICY_STATUSES else "active"
        try:
            blocking_count = int(raw.get("blocking_issues_count") or 0)
        except (TypeError, ValueError):
            blocking_count = 0
        return cls(
            policy_id=str(raw["policy_id"]).strip(),
            version=version,
            profile_ids=tuple(str(x).strip() for x in (raw.get("profile_ids") or []) if str(x).strip()),
            titles=tuple(_normalize_title(x) for x in (raw.get("titles") or []) if _normalize_title(x)),
            retrieval_queries=tuple(str(x).strip() for x in (raw.get("retrieval_queries") or []) if str(x).strip()),
            default_location=str(raw.get("default_location") or "").strip(),
            status=status,
            hr_note=str(raw.get("hr_note") or "").strip(),
            uploaded_by=str(raw.get("uploaded_by") or "").strip(),
            updated_at=str(raw.get("updated_at") or "").strip(),
            source_jd_summary=str(raw.get("source_jd_summary") or "").strip(),
            blocking_issues_count=max(0, blocking_count),
            pending_draft_id=str(raw.get("pending_draft_id") or "").strip(),
            review_notes=str(raw.get("review_notes") or "").strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "policy_id": self.policy_id,
            "version": self.version,
            "profile_ids": list(self.profile_ids),
            "titles": list(self.titles),
            "retrieval_queries": list(self.retrieval_queries),
            "default_location": self.default_location,
        }
        if self.status != "active":
            doc["status"] = self.status
        if self.hr_note:
            doc["hr_note"] = self.hr_note
        if self.uploaded_by:
            doc["uploaded_by"] = self.uploaded_by
        if self.updated_at:
            doc["updated_at"] = self.updated_at
        if self.source_jd_summary:
            doc["source_jd_summary"] = self.source_jd_summary
        if self.blocking_issues_count:
            doc["blocking_issues_count"] = self.blocking_issues_count
        if self.pending_draft_id:
            doc["pending_draft_id"] = self.pending_draft_id
        if self.review_notes:
            doc["review_notes"] = self.review_notes
        return doc


class PolicyRegistry:
    """Resolve hiring requests/profiles to frozen Policy snapshots."""

    def __init__(
        self,
        store_root: str | Path | None = None,
        registry_path: str | Path | None = None,
    ) -> None:
        if store_root is None and registry_path is None:
            default_store, default_reg = _resolve_default_paths()
            self.store_root = default_store
            self.registry_path = default_reg
        else:
            default_store, default_reg = _resolve_default_paths()
            self.store_root = Path(store_root) if store_root is not None else default_store
            self.registry_path = Path(registry_path) if registry_path is not None else default_reg
        self.store = LocalJsonPolicyStore(self.store_root)
        self._routes: list[PolicyRoute] | None = None
        self._schema_version: str = "1.0"

    def reload(self) -> None:
        self._routes = None

    def _load_all_routes(self) -> list[PolicyRoute]:
        if self._routes is None:
            if not self.registry_path.exists():
                self._routes = []
            else:
                doc = json.loads(self.registry_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("schema_version"):
                    self._schema_version = str(doc["schema_version"])
                self._routes = [PolicyRoute.from_dict(r) for r in (doc.get("routes") or [])]
        return self._routes

    def routes(self, *, include_inactive: bool = False) -> list[PolicyRoute]:
        loaded = self._load_all_routes()
        if include_inactive:
            return list(loaded)
        return [r for r in loaded if r.is_active]

    def find_route_by_policy_id(self, policy_id: str, *, include_inactive: bool = True) -> PolicyRoute | None:
        target = str(policy_id or "").strip()
        if not target:
            return None
        for route in self.routes(include_inactive=include_inactive):
            if route.policy_id == target:
                return route
        return None

    def find_similar_routes(
        self,
        title: str,
        *,
        include_inactive: bool = True,
    ) -> list[tuple[str, PolicyRoute]]:
        norm_query = _normalize_title(title)
        if not norm_query:
            return []
        exact: list[tuple[str, PolicyRoute]] = []
        similar: list[tuple[str, PolicyRoute]] = []
        for route in self.routes(include_inactive=include_inactive):
            best: str | None = None
            for rt in route.titles:
                kind = _title_similarity(norm_query, rt)
                if kind == "exact":
                    best = "exact"
                    break
                if kind == "similar":
                    best = "similar"
            if best == "exact":
                exact.append(("exact", route))
            elif best == "similar":
                similar.append(("similar", route))
        return exact + similar

    def save_routes(self, routes: list[PolicyRoute]) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.registry_path.parent / ".registry.lock"
        deadline = time.monotonic() + 5.0
        fd: int | None = None
        while fd is None:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"POLICY_REGISTRY_LOCK_TIMEOUT:{lock_path.name}") from None
                time.sleep(0.05)
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            fd = None
            payload = {
                "schema_version": self._schema_version or "1.0",
                "routes": [r.to_dict() for r in routes],
            }
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            tmp_path = self.registry_path.parent / f".{self.registry_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            try:
                with open(tmp_path, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self.registry_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            self._routes = list(routes)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                lock_path.unlink()
            except OSError:
                pass

    def find_route(self, request: dict[str, Any], profile: Any | None = None) -> PolicyRoute | None:
        payload = request.get("request") or {}
        fields = payload.get("fields") or {}
        match = payload.get("profile_match") or {}
        profile_id = str(getattr(profile, "profile_id", "") or match.get("profile_id") or "").strip()
        title = _normalize_title(fields.get("position_title") or request.get("position_title"))

        routes = self.routes(include_inactive=False)
        if profile_id:
            for route in routes:
                if profile_id in route.profile_ids:
                    return route
        if title:
            for route in routes:
                if title in route.titles:
                    return route
        return None

    def resolve(self, request: dict[str, Any], profile: Any | None = None) -> tuple[PolicyRoute, dict[str, Any]] | None:
        route = self.find_route(request, profile)
        if route is None or route.version is None:
            return None
        try:
            snapshot = self.store.load_snapshot(route.policy_id, version=route.version)
        except (FileNotFoundError, PolicyEvidenceError):
            return None
        return route, snapshot
