"""Explicit opt-in benchmark on disposable local mysqld, no production connection."""
import json
import math
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

import pytest
from test_intake_mysql import server
from rn.resume_intake.db.migration import migrate
from rn.resume_intake.db.store import JOIN, pool_query

pytestmark = pytest.mark.skipif(not os.getenv("RN_TEST_MYSQLD") or not os.getenv("RN_INTAKE_BENCHMARK"),reason="explicit local benchmark only")
DB = "hr_recruiting_bench"
POOL = "WITH eligible AS ("+JOIN+" AND a.position_id=1 AND a.submitted_at BETWEEN '2026-06-01' AND '2026-12-31'), ranked AS (SELECT eligible.*,ROW_NUMBER() OVER(PARTITION BY position_id,candidate_id ORDER BY submitted_at DESC,application_id DESC) rn FROM eligible) SELECT * FROM ranked WHERE rn=1 ORDER BY submitted_at DESC,application_id DESC"
QUERIES = {
    "single": "SELECT id FROM candidate_resume WHERE id=5000",
    "identity": "SELECT id FROM candidates WHERE phone='13900005000' UNION SELECT candidate_id FROM candidate_resume WHERE phone='13900005000'",
    "pool": POOL,
    "pool_optimized": pool_query() % ("1", "'2026-12-31'", "'2026-06-01'"),
    "claim": "SELECT id FROM mail_attachments WHERE process_status='PENDING' AND next_retry_at<=UTC_TIMESTAMP(6) ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
}


def seed(cur, lo, hi):
    cur.execute("CREATE TEMPORARY TABLE seq(n INT PRIMARY KEY)")
    cur.execute("INSERT INTO seq SELECT n FROM (SELECT 1+a.n+10*b.n+100*c.n+1000*d.n+10000*e.n+100000*f.n n FROM digit a CROSS JOIN digit b CROSS JOIN digit c CROSS JOIN digit d CROSS JOIN digit e CROSS JOIN digit f) x WHERE n BETWEEN %s AND %s",(lo,hi))
    cur.execute("INSERT INTO candidates(id,name,name_norm,phone,phone_observed_at,identity_status,first_seen_at,last_seen_at) SELECT n,'Synthetic','synthetic',CONCAT('139',LPAD(n,8,'0')),'2026-12-01','NORMAL','2026-12-01','2026-12-01' FROM seq")
    cur.execute("INSERT INTO candidate_resume(id,candidate_id,content_sha256,current_text_sha256,hash_version,current_hash_version,phone,raw_text,raw_json,proj_exp_objs,quality_status,parser_engine,parser_version,schema_version,resume_parse_time,fact_sha256,initial_artifact_key,artifact_key) SELECT n,n,SHA2(n,256),SHA2(n,256),'lines/1','lines/1',CONCAT('139',LPAD(n,8,'0')),CONCAT('Synthetic resume ',n),'{}','[{\"name\":\"synthetic project\"}]','VALID','mock','1','1','2026-12-01',SHA2(n,256),'synthetic','synthetic' FROM seq")
    cur.execute("INSERT INTO mail_receive_log(id,mailbox_id,folder,uid_validity,mail_uid,receive_time,source_channel,attachment_count,fetch_status,eml_storage_key,eml_sha256,eml_storage_status,fetched_at) SELECT n,'bench','INBOX',1,n,'2026-12-01','boss',1,'FETCHED','synthetic',SHA2(n,256),'AVAILABLE','2026-12-01' FROM seq")
    cur.execute("INSERT INTO applications(id,resume_id,position_id,source_mail_id,source_channel,source_account_id,event_key,event_key_version,event_evidence,position_evidence,status,submitted_at,submitted_at_source) SELECT n,n,IF(MOD(n,100)=0,1,2),n,'boss','bench',SHA2(n,256),'event/1','[]','{}','RECORDED','2026-12-01','MAIL_DATE' FROM seq")
    cur.execute("INSERT INTO mail_attachments(id,mail_id,application_id,resume_id,mime_part_number,is_primary,attachment_type,storage_key,file_sha256,file_size,storage_status,process_status,process_stage,completed_at) SELECT n,n,n,n,'1',1,'RESUME','synthetic',SHA2(n,256),20,'AVAILABLE','COMPLETED','DONE','2026-12-01' FROM seq")
    cur.execute("DROP TEMPORARY TABLE seq")


def test_benchmark(server):
    output = Path(os.environ["RN_INTAKE_BENCHMARK"])
    result = {"environment":{},"scales":[]}
    queries = {k:v for k,v in QUERIES.items() if k != "pool"} if os.getenv("RN_INTAKE_BENCH_OPTIMIZED_ONLY") else QUERIES
    with server() as db:
        migrate(db,DB,"up")
    with server(DB) as db, db.cursor() as cur:
        cur.execute("SELECT VERSION(),@@innodb_buffer_pool_size")
        result["environment"]["mysql"],result["environment"]["buffer_pool"] = cur.fetchone()
        cur.execute("CREATE TABLE digit(n INT PRIMARY KEY)")
        cur.execute("INSERT INTO digit VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)")
        cur.execute("INSERT INTO positions(id,position_name,normalized_name,aliases) VALUES (1,'target','target','[]'),(2,'other','other','[]')")
        cur.execute("INSERT INTO mail_receive_log(id,mailbox_id,folder,uid_validity,mail_uid,receive_time) VALUES (1000001,'bench','INBOX',1,1000001,'2026-12-01')")
        cur.execute("INSERT INTO mail_attachments(id,mail_id,mime_part_number,process_status) VALUES (1000001,1000001,'1','PENDING')")
        old=0
        for scale in (10000,100000,1000000):
            if scale > int(os.getenv("RN_INTAKE_BENCH_MAX","1000000")):
                break
            began=perf_counter()
            # Keep large transactions bounded while preserving all constraints.
            for low in range(old+1,scale+1,100000):
                seed(cur,low,min(scale,low+99999))
            old=scale
            current={"rows":scale,"target_rows":scale//100,"seed_s":round(perf_counter()-began,2),"plans":{},"runs":[]}
            for name,sql in queries.items():
                cur.execute("EXPLAIN FORMAT=JSON "+sql)
                current["plans"][name]=json.loads(cur.fetchone()[0])
            for workers in (1,5,10):
                for name,sql in queries.items():
                    gate=Barrier(workers)
                    def work(_):
                        with server(DB) as c,c.cursor() as q:
                            gate.wait()
                            times=[]
                            for _ in range(5):
                                start=perf_counter()
                                if name=="claim": c.begin()
                                q.execute(sql)
                                rows=q.fetchall()
                                if name=="claim": c.rollback()
                                times.append((perf_counter()-start)*1000)
                                if name.startswith("pool"):
                                    assert len(rows)==scale//100
                            return times
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        values=sorted(t for group in pool.map(work,range(workers)) for t in group)
                    current["runs"].append({"query":name,"concurrency":workers,"samples":len(values),
                                            "p50_ms":round(values[math.ceil(len(values)*.5)-1],3),
                                            "p95_ms":round(values[math.ceil(len(values)*.95)-1],3)})
            result["scales"].append(current)
            output.write_text(json.dumps(result,indent=2),encoding="utf8")
            print("scale",scale,"complete",flush=True)
