"""Single-switch cloud bindings for the independent intake Worker."""
import hashlib
import os

from match.llm.bailian import BailianStructuredModel, BailianTransport
from rn.resume_screening.decision.policy_model_bridge import (
    DEFAULT_FALLBACK_LLM_MODELS,
    FallbackStructuredModel,
)
from .db.facts import canonical
from .mineru_api import MinerUClient, MinerUText
from .source_auth import verify_boss_dkim


def factory(env=None):
    """Build MinerU + Bailian full-text pipeline behind one explicit switch."""
    env = os.environ if env is None else env
    if env.get("RN_INTAKE_CLOUD_ENABLED") != "true":
        raise ValueError("INTAKE_CLOUD_DISABLED")
    model_id = env.get("RN_INTAKE_STRUCTURED_MODEL", "").strip()
    if not model_id:
        raise ValueError("STRUCTURED_MODEL_REQUIRED")
    parser_model = env.get("RN_MINERU_MODEL", "vlm")
    transport = BailianTransport(env.get("MATCH_BAILIAN_BASE_URL", ""), api_key=env.get("DASHSCOPE_API_KEY", ""))
    raw_fallbacks = [
        x.strip()
        for x in str(env.get("RN_INTAKE_STRUCTURED_FALLBACK_MODELS", "") or "").split(",")
        if x.strip()
    ] or list(DEFAULT_FALLBACK_LLM_MODELS)
    ordered_models: list[str] = []
    for name in [model_id, *raw_fallbacks]:
        if name and name not in ordered_models:
            ordered_models.append(name)
    if len(ordered_models) > 1:
        model = FallbackStructuredModel(
            [BailianStructuredModel(transport.post, name, retries=1, temperature=0.0) for name in ordered_models]
        )
    else:
        model = BailianStructuredModel(transport.post, model_id, retries=1, temperature=0.0)
    client = MinerUClient(env.get("RN_MINERU_API_TOKEN", ""), model=parser_model)
    extractor = MinerUText(client)
    version = hashlib.sha256(
        canonical(["live-intake/6", "dkim/full-body/1", "mineru", parser_model, model_id]).encode("utf8")
    ).hexdigest()
    return {
        "verify_source": verify_boss_dkim,
        "model": model,
        "version": version,
        "extractor": extractor,
        "authorized_for_network": True,
    }
