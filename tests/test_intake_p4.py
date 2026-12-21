"""P4 integration uses disposable MySQL, local artifacts and a synthetic evaluator."""
import json
import os
from datetime import datetime,timezone,timedelta
from dataclasses import asdict
import pytest

from test_intake_mysql import server,store,submit,query,BASE
from test_screening_v5 import FakeProfileRepo, FakeEvaluator, request as screening_request
from rn.resume_intake.recruitment import IntakeScreeningSource, ScopedResumes, PositionRequired
from rn.resume_intake.storage import store_attachment
from rn.resume_screening.decision.screening_v5 import HiringDecisionScreeningService
from rn.resume_screening.decision.vector_recall import _route_key,MODEL
from rn.hiring_requests import HiringRequestRepository
from rn.resume_delivery import SelectedResumeDeliveryService,ResumeDeliveryError

pytestmark=pytest.mark.skipif(not os.getenv("RN_TEST_MYSQLD"),reason="local isolated mysql")
NOW=datetime.now(timezone.utc)


def recorded(store,title,text,phone,filename="sample.pdf"):
    ref=submit(store,title,instant=NOW,raw_text=text,name="Synthetic",phone=phone,email=None,
               education_objs=[{"school":"Synthetic college","degree":"本科"}],degree="本科",
               college="Synthetic college",current_city="杭州")
    blob=store_attachment(store.artifacts.root,filename.encode())
    query(store,"UPDATE mail_attachments SET original_filename=%s,storage_key=%s,file_sha256=%s,file_size=%s WHERE id=%s",
          filename,blob.relative_path.as_posix(),blob.sha256,blob.size_bytes,ref.attachment_id)
    return store.recorded(int(ref.application_id))


def test_scoped_screen_delivery_and_replay(store,tmp_path):
    text="本科 医学检验技术 持检验师证 杭州 检验科3年"
    old=recorded(store,"检验技术员",text,"13900000001")
    new=recorded(store,"检验技术员",text,"13900000001","sample.doc")
    other=recorded(store,"其他岗位",text,"13900000002")
    assert old.resume_id==new.resume_id and old.application_id!=new.application_id
    repo=HiringRequestRepository(tmp_path/"requests.sqlite")
    req=screening_request()
    row=repo.create("owner",{"fields":req["request"]["fields"],"profile_match":req["request"]["profile_match"],"status":"JD_READY"})
    row=repo.update_for_owner("owner",row["request_id"],jd=req["jd"],status="SCREENING")
    source=IntakeScreeningSource(store,repo)
    class ForbiddenLegacy:
        def count(self): raise AssertionError("legacy read")
        def search_candidates(self,*a,**k): raise AssertionError("legacy read")
        def get_candidate(self,*a,**k): raise AssertionError("legacy read")
    svc=HiringDecisionScreeningService(resume_repo=ForbiddenLegacy(),profile_repo=FakeProfileRepo(),jd_repo=None,
                evaluator=FakeEvaluator(),engine="v5_legacy",run_root=tmp_path/"runs",intake_source=source)
    result=svc.screen_request(row)
    assert result["resume_count"]==1 and result["pass_count"]==1
    binding=result["intake_binding"]
    snapshot=store.restore(binding["task_id"],binding["key"])
    assert snapshot.members==(new,)
    assert "pool_refs" in binding
    rec=result["recommendations"][0]
    repo.set_recommendations_for_owner("owner",row["request_id"],[rec],resume_count=1,intake_binding=binding)
    repo.next_batch("owner",row["request_id"],3)
    stored=repo.get_for_owner("owner",row["request_id"])
    stored["selected_candidate_id"]=rec["candidate_id"]
    stored["recommended_candidate_ids"]=[rec["candidate_id"]]
    delivery=SelectedResumeDeliveryService(ForbiddenLegacy(),allowed_roots=[store.artifacts.root],intake_source=source)
    prepared=delivery.prepare(stored)
    assert prepared["filename"]=="sample.doc"
    assert prepared["fingerprint_sha256"]==new.file_sha256
    # Foreign namespace / legacy numeric id cannot silently resolve to same number.
    stored["ranking"][0]["source_resume_ref"]=str(new.resume_id)
    with pytest.raises(ResumeDeliveryError,match="LEGACY_SOURCE_UNVERIFIED"):
        delivery.prepare(stored)
    stored["ranking"][0]["source_resume_ref"]=rec["source_resume_ref"]
    raw=store.artifacts.read(new.fact_sha256)
    raw.update(complete=True,validated=True,parser_version="next",raw_text=text+" corrected")
    updated=store.reparse(new,raw)
    assert updated.fact_sha256!=new.fact_sha256 and store.artifacts.read(new.fact_sha256)["raw_text"]==text
    assert delivery.prepare(stored)["fingerprint_sha256"]==new.file_sha256
    later=recorded(store,"检验技术员",text+" extra","13900000003")
    retry=svc.screen_request(repo.get_for_owner("owner",row["request_id"]),retry_only=[rec])
    assert retry["resume_count"]==1 and retry["recommendations"][0]["source_resume_ref"]==rec["source_resume_ref"]
    # Explicit new round receives new valid candidate; old snapshot remains independent.
    row=repo.update_for_owner("owner",row["request_id"],status="WAITING_HR_SOURCING")
    refreshed=svc.screen_request(row)
    assert refreshed["resume_count"]==2 and refreshed["intake_binding"]["key"]!=binding["key"]
    assert refreshed["candidate_pool_count"]==1
    assert store.restore(binding["task_id"],binding["key"]).members==(new,)
    path=store.artifacts.root / store.resolve(store.recorded(int(new.application_id)))["storage_key"]
    path.write_bytes(b"corrupt")
    with pytest.raises(ResumeDeliveryError):
        delivery.prepare(stored)


def test_vector_scope_and_missing_coverage(store,tmp_path):
    a=recorded(store,"vector target","vector target skill","13900001001")
    b=recorded(store,"vector target","vector target skill2","13900001002")
    other=recorded(store,"vector other","other","13900001003")
    src=IntakeScreeningSource(store)
    policy={"policy_id":"synthetic","role_name":"vector target","snapshot_sha256":"a"*64,"sources":[{"kind":"jd","content":"synthetic"}]}
    req={"request_id":"vector","request":{"fields":{"position_title":"vector target"}}}
    scoped=src.scope(req,policy)
    path=tmp_path/"index.json"
    index={"schema_version":"rn-intake-vector/1","model":MODEL,"namespace":store.namespace,
           "fingerprints":{r.resume_id:r.fact_sha256 for r in (a,b,other)},
           "rankings":{_route_key(policy):[other.resume_id,b.resume_id,a.resume_id]}}
    path.write_text(json.dumps(index),encoding="utf8")
    assert scoped.vectors(path,policy,1)[0]["resume_id"]==b.resume_id
    index["fingerprints"].pop(a.resume_id)
    path.write_text(json.dumps(index),encoding="utf8")
    with pytest.raises(ValueError,match="COVERAGE_INCOMPLETE"):
        scoped.vectors(path,policy,1)
    assert len(scoped.search_candidates("",10))==2
    from types import SimpleNamespace
    svc=HiringDecisionScreeningService(resume_repo=scoped,profile_repo=FakeProfileRepo(),jd_repo=None,
                evaluator=FakeEvaluator(),engine="v5_legacy",pool_limit=1,keyword_slots=0,run_root=tmp_path/"vector")
    svc.vector_index=path
    recall={}
    selected=svc._pool(req,None,route=SimpleNamespace(default_location="",retrieval_queries=["vector"]),
                       policy_snapshot=policy,recall=recall)
    assert selected and selected[0]["position_id"]==a.position_id
    assert recall["vector_fallback_reason"]=="VECTOR_COVERAGE_INCOMPLETE:1" and recall["mode"]=="keyword"
    store.position("empty role",create=True)
    assert src.scope({"request_id":"empty","position_title":"empty role"},policy).count()==0
    with pytest.raises(PositionRequired):
        src.scope({"request_id":"unknown","position_title":"unknown role"},policy)


def test_verified_legacy_replay(tmp_path):
    from hashlib import sha256
    original=tmp_path/"historical.pdf"
    original.write_bytes(b"historical")
    class Legacy:
        def get_candidate(self,ref):
            assert ref=="42"
            return {"_mysql_uid":42,"resume_id":"legacy-id","_mysql_source_file_path":str(original)}
    request={"request_id":"old","owner_staff_id":"owner","selected_candidate_id":"legacy-id",
             "recommended_candidate_ids":["legacy-id"],"ranking":[{"candidate_id":"legacy-id","source_resume_ref":"42"}]}
    manifest=tmp_path/"manifest.json"
    service=SelectedResumeDeliveryService(Legacy(),allowed_roots=[tmp_path],strict_legacy=True,legacy_manifest=manifest)
    proof={"request_id":"old","owner_staff_id":"owner","candidate_id":"legacy-id","source_resume_ref":"42",
           "source_namespace":"legacy/mysql","source_file_sha256":sha256(b"historical").hexdigest()}
    manifest.write_text(json.dumps([proof]),encoding="utf8")
    assert service.prepare(request)["fingerprint_sha256"]==proof["source_file_sha256"]
    request["owner_staff_id"]="another"
    with pytest.raises(ResumeDeliveryError,match="LEGACY_SOURCE_UNVERIFIED"):
        service.prepare(request)
    request["owner_staff_id"]="owner"
    original.write_bytes(b"wrong")
    with pytest.raises(ResumeDeliveryError,match="HASH_MISMATCH"):
        service.prepare(request)


def test_mapping_preserves_precision_and_unknown():
    from rn.resume_intake.recruitment import project
    from rn.resume_intake.db.snapshot import Reference
    ref=Reference("intake/v1/test","1","2","3","4","5","a"*64,1,"b"*64)
    raw={"raw_text":"Full original", "work_year":"2.75","education_objs":[{"school":"S","graduation_date":"2020"}],
         "grad_time":"2020","skills_objs":[{"value":"旧技能"},{"skill_name":"新技能"}],
         "cert_objs":[{"cert_name":"证书"}]}
    data=project(ref,raw,"source")
    assert data["total_work_years"]==2.75 and data["education"]["graduation_date"]=="2020"
    assert data["skills"]==["旧技能","新技能"] and data["certifications"]==["证书"]
    assert data["raw_text"]=="Full original" and data["current_company"] is None

def test_actual_policy_engine_on_intake(store,tmp_path):
    from test_policy_evidence_integration import _MockPolicyModel,_FakeProfileRepo,_FakeJDRepo,_request
    text="本科学历，医学检验技术专业，持有检验师资格证，杭州。"
    a=recorded(store,"检验技术员（社招）",text,"13900002001")
    recorded(store,"other actual policy",text,"13900002002")
    def respond(payload):
        return {"assessments":[{"criterion_id":c["criterion_id"],"criterion_result":"unknown",
                "evidence_status":"none","evidence":[],"reasoning_summary":"合成测试待核实"} for c in payload["criteria"]]}
    model=_MockPolicyModel(respond)
    source=IntakeScreeningSource(store)
    req=_request()
    svc=HiringDecisionScreeningService(resume_repo=None,profile_repo=_FakeProfileRepo(),jd_repo=_FakeJDRepo(),
            policy_model=model,intake_source=source,run_root=tmp_path/"policy")
    result=svc.screen_request(req)
    assert result["resume_count"]==1 and result["candidate_pool_count"]==1
    assert result["evaluated_count"]==1 and result["technical_failure_count"]==0
    assert model.requests
    assert result["recall"]["vector_fallback_reason"]=="VECTOR_INDEX_NOT_CONFIGURED"
    assert store.restore(result["intake_binding"]["task_id"],result["intake_binding"]["key"]).members==(a,)


def test_education_summary_contract():
    from copy import deepcopy
    from test_resume_intake_extract import GOOD_OUTPUT,SYNTHETIC_TEXT
    from rn.resume_intake.processing import Pipeline
    fixture=deepcopy(GOOD_OUTPUT)
    text=SYNTHETIC_TEXT.replace("样例大学 | 计算机科学","样例大学 | 计算机科学 | 本科 | 2020年")
    fixture["education"][0].update(quote="样例大学 | 计算机科学 | 本科 | 2020年",degree="本科",graduation_date="2020年")
    pipe=Pipeline.__new__(Pipeline)
    pipe.version="synthetic"
    facts=pipe.facts({"complete":True,"text":text},fixture)
    assert (facts["degree"],facts["college"],facts["major"],facts["grad_time"])==("本科","样例大学","计算机科学","2020年")
    assert facts["skills_objs"]==[{"skill_name":"Python"}]
