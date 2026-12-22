"""Explicitly authorized cloud bindings for the independent intake Worker."""
import hashlib
import os
from match.llm.bailian import BailianStructuredModel, BailianTransport
from .db.facts import canonical
from .processing import local_text
from .source_auth import verify_boss_dkim
from .mineru_api import MinerUClient, MinerUText


def factory(env=None):
    """Use the pinned model and a separately authorized original parser."""
    env = os.environ if env is None else env
    if env.get("RN_INTAKE_LIVE_STRUCTURED_AUTHORIZED") != "true":
        raise ValueError("STRUCTURED_EXTERNAL_NOT_AUTHORIZED")
    model_id = env.get("RN_INTAKE_STRUCTURED_MODEL","").strip()
    if not model_id:
        raise ValueError("STRUCTURED_MODEL_REQUIRED")
    transport = BailianTransport(env.get("MATCH_BAILIAN_BASE_URL",""),
                                api_key=env.get("DASHSCOPE_API_KEY",""))
    model = BailianStructuredModel(transport.post,model_id,retries=0)
    mode = env.get("RN_INTAKE_TEXT_PROVIDER","mineru")
    parser_model = None
    if mode == "local":
        extractor = local_text
    elif mode == "mineru":
        if env.get("RN_INTAKE_ORIGINAL_PARSER_AUTHORIZED") != "true":
            raise ValueError("ORIGINAL_PARSER_NOT_AUTHORIZED")
        if env.get("RN_INTAKE_MINERU_FULL_TEXT_VERIFIED") != "true":
            raise ValueError("PARSER_FULL_TEXT_CONTRACT_UNVERIFIED")
        parser_model = env.get("RN_MINERU_MODEL","vlm")
        client = MinerUClient(env.get("RN_MINERU_API_TOKEN",""),model=parser_model)
        extractor = MinerUText(client,authorized_for_original=True,full_text_contract_verified=True)
    else:
        raise ValueError("TEXT_PROVIDER_UNKNOWN")
    version=hashlib.sha256(canonical(["live-intake/5","dkim/full-body/1","full-text-identity",mode,parser_model,model_id]).encode("utf8")).hexdigest()
    return {"verify_source":verify_boss_dkim,"model":model,"version":version,
            "extractor":extractor,"authorized_for_network":True,
            "redact_for_model":False,"include_identity":True}
