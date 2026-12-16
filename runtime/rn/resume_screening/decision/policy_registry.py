"""Policy 2.0 store & role-routing registry for Recruiter-Na v0.3."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from match.policy_evidence import LocalJsonPolicyStore, PolicyEvidenceError

ROOT = Path(__file__).resolve().parents[4]
_DEFAULT_STORE_ROOT = ROOT / "knowledge" / "recruiting" / "policies" / "store"
_DEFAULT_REGISTRY_PATH = ROOT / "knowledge" / "recruiting" / "policies" / "registry.json"


def _normalize_title(value: Any) -> str:
    text = str(value or "").strip()
    text = text.replace("(", "（").replace(")", "）")
    return re.sub(r"\s+", "", text)


@dataclass(frozen=True)
class PolicyRoute:
    policy_id: str
    version: int | None
    profile_ids: tuple[str, ...]
    titles: tuple[str, ...]
    retrieval_queries: tuple[str, ...]
    default_location: str = ""
    vector_queries: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PolicyRoute:
        ver_raw = raw.get("version")
        version = int(ver_raw) if ver_raw is not None else None
        vector_queries = raw.get("vector_queries", [])
        if not isinstance(vector_queries, list) or any(not isinstance(query, str) or not query.strip()
                                                       for query in vector_queries):
            raise ValueError("VECTOR_RECALL_POLICY_QUERIES_INVALID")
        return cls(
            policy_id=str(raw["policy_id"]).strip(),
            version=version,
            profile_ids=tuple(str(x).strip() for x in (raw.get("profile_ids") or []) if str(x).strip()),
            titles=tuple(_normalize_title(x) for x in (raw.get("titles") or []) if _normalize_title(x)),
            retrieval_queries=tuple(str(x).strip() for x in (raw.get("retrieval_queries") or []) if str(x).strip()),
            default_location=str(raw.get("default_location") or "").strip(),
            vector_queries=tuple(dict.fromkeys(query.strip() for query in vector_queries)),
        )


class PolicyRegistry:
    """Resolve hiring requests/profiles to frozen Policy snapshots."""

    def __init__(
        self,
        store_root: str | Path | None = None,
        registry_path: str | Path | None = None,
    ) -> None:
        env_store = (os.environ.get("RECRUITER_POLICY_STORE_ROOT") or "").strip()
        env_reg = (os.environ.get("RECRUITER_POLICY_REGISTRY_PATH") or "").strip()
        self.store_root = Path(store_root or env_store or _DEFAULT_STORE_ROOT)
        self.registry_path = Path(registry_path or env_reg or _DEFAULT_REGISTRY_PATH)
        self.store = LocalJsonPolicyStore(self.store_root)
        self._routes: list[PolicyRoute] | None = None

    def routes(self) -> list[PolicyRoute]:
        if self._routes is None:
            if not self.registry_path.exists():
                self._routes = []
            else:
                doc = json.loads(self.registry_path.read_text(encoding="utf-8"))
                self._routes = [PolicyRoute.from_dict(r) for r in (doc.get("routes") or [])]
        return list(self._routes)

    def find_route(self, request: dict[str, Any], profile: Any | None = None) -> PolicyRoute | None:
        payload = request.get("request") or {}
        fields = payload.get("fields") or {}
        match = payload.get("profile_match") or {}
        profile_id = str(getattr(profile, "profile_id", "") or match.get("profile_id") or "").strip()
        title = _normalize_title(fields.get("position_title") or request.get("position_title"))

        routes = self.routes()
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
        if route is None:
            return None
        try:
            snapshot = self.store.load_snapshot(route.policy_id, version=route.version)
        except (FileNotFoundError, PolicyEvidenceError):
            return None
        return route, snapshot
