"""Owner-scoped model pilots with bounded, recoverable-error fallback."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Callable, TypeVar

from rn.resume_screening.decision.semantic_evidence_evaluator import EvidenceEvaluationError

_RETRYABLE_ERRORS = {"LLM_HTTP_RETRYABLE", "LLM_REQUEST_RETRYABLE"}
_Result = TypeVar("_Result")


def owner_is_in_pilot(owner_staff_id: str, setting: str) -> bool:
    owner = str(owner_staff_id or "").strip()
    return bool(owner) and owner in {entry.strip() for entry in os.getenv(setting, "").split(",")}


def pilot_seconds(value: str, default: float) -> float:
    try:
        seconds = float(value)
    except ValueError:
        return default
    return seconds if 0 < seconds <= 300 else default


def _call_with_limit(
    invoke: Callable[[str, float], _Result], model: str, timeout: float,
) -> _Result:
    """Keep the caller's wall time bounded even during DNS or a trickling response."""
    results = Queue(maxsize=1)
    deadline = monotonic() + timeout

    def run() -> None:
        try:
            results.put((True, invoke(model, timeout)))
        except Exception as exc:
            results.put((False, exc))

    # A timed-out HTTP request is never consumed. This worker cannot outlive
    # the host's per-message process or prevent it from exiting.
    Thread(target=run, daemon=True).start()
    try:
        ok, value = results.get(timeout=max(0, deadline - monotonic()))
    except Empty:
        raise EvidenceEvaluationError("LLM_REQUEST_RETRYABLE", "model pilot tier timed out") from None
    if monotonic() > deadline:
        raise EvidenceEvaluationError("LLM_REQUEST_RETRYABLE", "model pilot tier timed out")
    if not ok:
        raise value
    return value


@dataclass(frozen=True)
class ModelPilot:
    stage: str
    models: tuple[str, ...]
    tier_seconds: tuple[float, ...]
    total_seconds: float

    def run(self, invoke: Callable[[str, float], _Result]) -> _Result:
        deadline = monotonic() + self.total_seconds
        for index, (model, timeout) in enumerate(zip(self.models, self.tier_seconds), 1):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                result = _call_with_limit(invoke, model, min(timeout, remaining))
            except EvidenceEvaluationError as exc:
                print(f"[model-pilot] stage={self.stage} tier={index} outcome={exc.code}", file=sys.stderr, flush=True)
                if exc.code not in _RETRYABLE_ERRORS:
                    raise EvidenceEvaluationError(exc.code, exc.code) from None
                if monotonic() >= deadline:
                    break
                if index == len(self.models):
                    raise EvidenceEvaluationError(exc.code, exc.code) from None
            else:
                if monotonic() >= deadline:
                    break
                print(f"[model-pilot] stage={self.stage} tier={index} outcome=success", file=sys.stderr, flush=True)
                return result
        print(f"[model-pilot] stage={self.stage} outcome=LLM_PILOT_DEADLINE", file=sys.stderr, flush=True)
        raise EvidenceEvaluationError("LLM_PILOT_DEADLINE", "LLM_PILOT_DEADLINE")
