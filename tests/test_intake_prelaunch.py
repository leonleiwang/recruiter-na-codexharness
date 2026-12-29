"""Live bindings tested with injected transports and synthetic documents only."""
import hashlib
import json
import pytest

from rn.resume_intake.cloud_adapter import factory
from rn.resume_intake.mineru_api import MinerUText, MinerUClient, _read_zip
from rn.resume_intake.processing import Pipeline
from rn.resume_intake.queue import StageFailure
from rn.resume_intake.recognition.extract import extract_structured, ExtractionContractError
from test_resume_intake_extract import GOOD_OUTPUT, SYNTHETIC_TEXT


class NetworkModel:
    uses_network = True
    def __init__(self):
        self.calls = 0
    def generate(self, task, payload, schema, **kwargs):
        self.calls += 1
        assert "测试某甲" in payload["resume_text"]
        assert "mock-candidate@example.test" in payload["resume_text"]
        return GOOD_OUTPUT


def test_explicit_network_boundary():
    model = NetworkModel()
    with pytest.raises(ExtractionContractError):
        extract_structured(SYNTHETIC_TEXT, model=model)
    with pytest.raises(ValueError, match="EXTERNAL_PROVIDER_NOT_AUTHORIZED"):
        Pipeline(None, verify_source=lambda *args: None, model=model, version="test", extractor=lambda r, b: {})
    assert model.calls == 0
    assert extract_structured(SYNTHETIC_TEXT, model=model, authorized_for_network=True) == GOOD_OUTPUT
    pipe = Pipeline(
        None, verify_source=lambda *args: None, model=model, version="test",
        extractor=lambda r, b: {}, authorized_for_network=True,
    )
    assert pipe.response({"text": SYNTHETIC_TEXT}) == GOOD_OUTPUT
    assert model.calls == 2


def pdf_bytes():
    from pypdf import PdfWriter
    import io
    out=io.BytesIO()
    writer=PdfWriter()
    writer.add_blank_page(width=200,height=200)
    writer.write(out)
    return out.getvalue()


def result_zip(text=SYNTHETIC_TEXT,pages=1):
    import io
    from zipfile import ZipFile
    out=io.BytesIO()
    with ZipFile(out,"w") as archive:
        archive.writestr("full.md",text)
        archive.writestr("layout.json",json.dumps({"pdf_info":[{"page_idx":i} for i in range(pages)]}))
        archive.writestr("synthetic_content_list.json",json.dumps([]))
    return out.getvalue()


class Reply:
    def __init__(self, body=None, status=200):
        self.body = body if isinstance(body,bytes) else json.dumps(body).encode()
        self.status_code=status
        self.headers={}
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def iter_content(self,size): yield self.body


class MinerUSession:
    def __init__(self, raw, *, url="https://mineru.oss-cn-shanghai.aliyuncs.com/upload", result=None):
        self.raw=raw
        self.digest=hashlib.sha256(raw).hexdigest()
        self.url=url
        self.result=result if result is not None else result_zip()
        self.calls=[]
        self.polls=0
    def request(self,method,url,**kwargs):
        self.calls.append((method,url,kwargs["headers"]))
        assert kwargs["verify"] and not kwargs["allow_redirects"]
        if method=="POST":
            assert kwargs["json"]["model_version"]=="vlm"
            assert kwargs["json"]["files"][0]["data_id"]==self.digest
            return Reply({"code":0,"data":{"batch_id":"batch-1","file_urls":[self.url]}})
        if method=="PUT":
            assert kwargs["headers"]=={} and kwargs["data"]==self.raw
            return Reply(b"")
        if "extract-results" in url:
            self.polls+=1
            state="running" if self.polls==1 else "done"
            return Reply({"code":0,"data":{"batch_id":"batch-1","extract_result":[{"data_id":self.digest,
                        "state":state,"full_zip_url":"https://cdn-mineru.openxlab.org.cn/result.zip"}]}})
        assert kwargs["headers"]=={}
        return Reply(self.result)


def test_mineru_boundary_and_async_response():
    raw=pdf_bytes()
    row={"detected_file_type":"pdf","file_sha256":hashlib.sha256(raw).hexdigest()}
    session=MinerUSession(raw)
    client=MinerUClient("fake-token",session=session,wait=lambda _:None)
    adapter=MinerUText(client)
    batches=[]
    result=adapter(row,raw,record_batch=batches.append)
    assert result["complete"] and result["pages"]==1 and result["text"]==SYNTHETIC_TEXT.strip()
    assert batches==["batch-1"]
    assert [x[0] for x in session.calls]==["POST","PUT","GET","GET","GET"]
    assert [x[2] for x in session.calls if x[1].startswith("https://mineru.net")]==[{"Authorization":"Bearer fake-token"}]*3
    with pytest.raises(StageFailure,match="HASH_MISMATCH"):
        adapter(row,b"changed")


def test_mineru_archive_and_untrusted_upload():
    with pytest.raises(StageFailure,match="RESULT_INCOMPLETE"):
        _read_zip(result_zip(pages=1),expected_pages=2)
    raw=pdf_bytes()
    session=MinerUSession(raw,url="https://example.invalid/upload")
    client=MinerUClient("fake-token",session=session,wait=lambda _:None)
    with pytest.raises(StageFailure,match="URL_UNTRUSTED"):
        client.parse(raw,"pdf",session.digest)
    assert len(session.calls)==1
    timeout=MinerUClient("fake-token",session=MinerUSession(raw),wait=lambda _:None,timeout_seconds=0)
    with pytest.raises(StageFailure,match="POLL_TIMEOUT") as err:
        timeout.parse(raw,"pdf",session.digest)
    assert err.value.kind=="REMOTE_UNKNOWN"


def test_factory_disabled_and_no_fallback():
    with pytest.raises(ValueError,match="INTAKE_CLOUD_DISABLED"):
        factory({})
    with pytest.raises(ValueError,match="STRUCTURED_MODEL_REQUIRED"):
        factory({"RN_INTAKE_CLOUD_ENABLED":"true"})


def test_dkim_signed_body_and_domain():
    import dkim
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    from base64 import b64encode
    from rn.resume_intake.source_auth import verify_boss_dkim

    key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
    private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.TraditionalOpenSSL,serialization.NoEncryption())
    public=b64encode(key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo))
    def dnsfunc(name,**kwargs):
        return b"v=DKIM1; k=rsa; p="+public
    raw=(b"From: mock@service.bosszhipin.com\r\nSubject: test\r\nDate: Mon, 21 Dec 2026 01:00:00 +0000\r\n"
         b"MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nSynthetic body\r\n")
    required=[b"from",b"subject",b"date",b"mime-version",b"content-type"]
    sign=lambda data,domain=b"service.bosszhipin.com",headers=required,**kwargs: dkim.sign(
        data,b"test",domain,private,include_headers=headers,**kwargs)+data
    proof=verify_boss_dkim({},sign(raw),dnsfunc=dnsfunc)
    assert proof and proof["signing_domain"]=="service.bosszhipin.com"
    assert not verify_boss_dkim({},sign(raw).replace(b"Synthetic body",b"changed body"),dnsfunc=dnsfunc)
    assert not verify_boss_dkim({},sign(raw,domain=b"example.invalid"),dnsfunc=dnsfunc)
    assert not verify_boss_dkim({},sign(raw,headers=[b"from"]),dnsfunc=dnsfunc)
    assert not verify_boss_dkim({},sign(raw,length=True),dnsfunc=dnsfunc)
    assert not verify_boss_dkim({},b"Authentication-Results: forged; dkim=pass\r\n"+raw,dnsfunc=dnsfunc)

from test_intake_p2 import runner, database
from test_intake_mysql import server


@pytest.mark.skipif(not __import__("os").getenv("RN_TEST_MYSQLD"),reason="isolated MySQL only")
def test_cloud_pipeline_dispatch_fencing(runner):
    from rn.resume_intake.queue import work_once
    from rn.resume_intake.processing import SCHEMA
    from test_intake_p2 import first
    runner.box.add(1)
    runner.run(initialize=True)
    # Mock the provider transport, including recording the external batch before upload.
    from rn.resume_intake.queue import StageFailure
    class Provider:
        def parse(self,raw,fmt,digest,**kwargs):
            row=first(runner,"mail_attachments")
            assert row["process_stage"]=="TEXT_EXTRACTION"
            assert row["failure_kind"]=="REMOTE_UNKNOWN"
            kwargs["record_batch"]("mock-mineru-batch")
            return {"text":SYNTHETIC_TEXT,"complete":True,"engines":["mineru-v4/vlm"]}
    # The historical IMAP mock's PDF body is a signature-only fixture.
    # Exercise the pipeline stage fencing with an explicitly mocked extractor.
    class Extractor(MinerUText):
        def __call__(self,row,raw,*,record_batch=lambda _:None):
            return self.client.parse(raw,row["detected_file_type"],row["file_sha256"],record_batch=record_batch)
    extractor=Extractor(Provider())
    model=NetworkModel()
    pipe=Pipeline(runner.store,verify_source=lambda mail,eml:{"title":"synthetic role","external_id":"synthetic event"},
                  model=model,version="cloud-mock",extractor=extractor,authorized_for_network=True)
    for _ in range(5):
        assert work_once(runner.store,"mock",pipe.handlers,pipe.version,SCHEMA)
    assert first(runner,"mail_attachments")["process_status"]=="COMPLETED"
    assert json.loads(first(runner,"mail_attachments")["checkpoint_meta"])["mineru_batch_id"]=="mock-mineru-batch"
    assert first(runner,"applications")["status"]=="RECORDED"
    assert model.calls==1


def test_mineru_preserves_recognized_header_footer_and_numeric_percent():
    import io
    from zipfile import ZipFile
    out=io.BytesIO()
    with ZipFile(out,"w") as archive:
        archive.writestr("full.md",r"项目结果：$97.5\%$")
        archive.writestr("layout.json",json.dumps({"pdf_info":[{"page_idx":0},{"page_idx":1}]}))
        archive.writestr("synthetic_content_list.json",json.dumps([
            {"type":"header","text":"姓名：合成甲","page_idx":0},
            {"type":"footer","text":"邮箱：synthetic@example.invalid","page_idx":0},
            {"type":"footer","text":"邮箱：synthetic@example.invalid","page_idx":1}]))
    result,pages=_read_zip(out.getvalue(),expected_pages=2)
    assert "97.5%" in result and "$" not in result
    assert "姓名：合成甲" in result and result.count("synthetic@example.invalid")==1 and pages==2

def test_mineru_furniture_order_stable_across_renderings():
    import io
    from zipfile import ZipFile
    from rn.resume_intake.db.facts import content_hash
    def archive(text):
        out=io.BytesIO()
        with ZipFile(out,"w") as z:
            z.writestr("full.md",text)
            z.writestr("layout.json",json.dumps({"pdf_info":[{"page_idx":0},{"page_idx":1}]}))
            z.writestr("synthetic_content_list.json",json.dumps([
                {"type":"footer","text":"页脚 001","page_idx":0},
                {"type":"header","text":"姓名：合成甲","page_idx":0},
                {"type":"header","text":"姓名：合成甲","page_idx":1}]))
        return _read_zip(out.getvalue(),2)[0]
    first=archive("姓名：合成甲\n\n经历 A\n\n页脚 001\n\n经历 B")
    second=archive("经历 A\n\n经历 B\n\n姓名：合成甲")
    assert first==second
    assert content_hash(first)==content_hash(second)


def _pdf_with_text(line: str) -> bytes:
    import io
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 50 760 Td ({line}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_mineru_pdf_date_range_completeness():
    # PDF text layer contains 2021.03 - 2023.06, MinerU drops it -> fail
    raw = _pdf_with_text("Experience 2021.03 - 2023.06 Engineer")
    row = {"detected_file_type": "pdf", "file_sha256": hashlib.sha256(raw).hexdigest()}
    session_missing = MinerUSession(raw, result=result_zip(text="Experience Engineer"))
    adapter_missing = MinerUText(
        MinerUClient("fake-token", session=session_missing, wait=lambda _: None),
    )
    with pytest.raises(StageFailure, match="MINERU_DATE_INCOMPLETE"):
        adapter_missing(row, raw)

    # Normalized equivalent date format survives -> pass
    session_ok = MinerUSession(raw, result=result_zip(text="Experience 2021-03 至 2023-06 Engineer"))
    adapter_ok = MinerUText(
        MinerUClient("fake-token", session=session_ok, wait=lambda _: None),
    )
    parsed = adapter_ok(row, raw)
    assert parsed["date_ranges_checked"] == 1

    # Blank/scanned PDF without text layer -> pass (0 checked)
    blank = pdf_bytes()
    blank_row = {"detected_file_type": "pdf", "file_sha256": hashlib.sha256(blank).hexdigest()}
    session_blank = MinerUSession(blank, result=result_zip(text=SYNTHETIC_TEXT))
    adapter_blank = MinerUText(
        MinerUClient("fake-token", session=session_blank, wait=lambda _: None),
    )
    assert adapter_blank(blank_row, blank)["date_ranges_checked"] == 0


def test_pipeline_date_completeness_checks():
    from copy import deepcopy
    pipe = Pipeline.__new__(Pipeline)
    pipe.version = "synthetic"

    # Single year "2021年" with end_date=None -> pass
    assert pipe.facts({"complete": True, "text": SYNTHETIC_TEXT}, GOOD_OUTPUT)["validated"] is True

    # Valid complete date range -> pass
    valid_text = SYNTHETIC_TEXT.replace("2021年", "2021.03 - 2023.06")
    valid_out = deepcopy(GOOD_OUTPUT)
    valid_out["work_experiences"][0].update(
        quote="甲样例公司 | 测试开发 | 2021.03 - 2023.06",
        start_date="2021.03",
        end_date="2023.06",
    )
    assert pipe.facts({"complete": True, "text": valid_text}, valid_out)["validated"] is True

    # Rule A: quote contains range but end_date missing -> DATE_EXTRACTION_INCOMPLETE
    missing_end = deepcopy(valid_out)
    missing_end["work_experiences"][0]["end_date"] = None
    with pytest.raises(StageFailure, match="DATE_EXTRACTION_INCOMPLETE"):
        pipe.facts({"complete": True, "text": valid_text}, missing_end)

    # Rule B: inverted start_date > end_date clears that row's dates instead of rejecting the resume
    from datetime import datetime, timezone
    from rn.resume_intake.db.facts import prepare
    inverted_text = SYNTHETIC_TEXT.replace("2021年", "2024.03 - 2022.01")
    inverted_out = deepcopy(GOOD_OUTPUT)
    inverted_out["work_experiences"][0].update(
        quote="甲样例公司 | 测试开发 | 2024.03 - 2022.01",
        start_date="2024.03",
        end_date="2022.01",
    )
    inverted_facts = pipe.facts({"complete": True, "text": inverted_text}, inverted_out)
    assert inverted_facts["validated"] is True
    assert inverted_facts["job_exp_objs"][0]["start"] is None
    assert inverted_facts["job_exp_objs"][0]["end"] is None
    prepared_inverted = prepare(inverted_facts, datetime(2026, 6, 1, tzinfo=timezone.utc).replace(tzinfo=None))
    assert prepared_inverted["work_year"] is None
    assert prepared_inverted["work_year_basis"]["uncertain_rows"] == [0]

    # Inverted date in a project does not reject the resume or corrupt valid work experience years
    proj_inverted_text = valid_text + "\n某项目 | 2026.03 - 2025.05\n"
    proj_inverted_out = deepcopy(valid_out)
    proj_inverted_out["projects"] = [{
        "name": "某项目",
        "role": None,
        "start_date": "2026.03",
        "end_date": "2025.05",
        "description": None,
        "quote": "某项目 | 2026.03 - 2025.05",
    }]
    proj_inverted_facts = pipe.facts({"complete": True, "text": proj_inverted_text}, proj_inverted_out)
    assert proj_inverted_facts["validated"] is True
    assert proj_inverted_facts["proj_exp_objs"][0]["start"] is None
    assert proj_inverted_facts["proj_exp_objs"][0]["end"] is None
    proj_inverted_facts["job_exp_objs"][0]["nature"] = "全职"
    prepared_proj_inv = prepare(proj_inverted_facts, datetime(2026, 6, 1, tzinfo=timezone.utc).replace(tzinfo=None))
    assert prepared_proj_inv["work_year"] is not None
    assert prepared_proj_inv["work_year_basis"]["uncertain_rows"] == []

    # Rule C: unattributed range in full text while work experience has no dates passes with uncertain work_year
    detached_text = SYNTHETIC_TEXT.replace("2021年", "2020.01 - 2022.06") + "\n2021.03 - 2023.06\n"
    detached_out = deepcopy(GOOD_OUTPUT)
    detached_out["work_experiences"][0].update(
        quote="甲样例公司 | 测试开发",
        start_date=None,
        end_date=None,
    )
    detached_facts = pipe.facts({"complete": True, "text": detached_text}, detached_out)
    assert detached_facts["validated"] is True
    prepared_detached = prepare(detached_facts, datetime(2026, 6, 1, tzinfo=timezone.utc).replace(tzinfo=None))
    assert prepared_detached["work_year"] is None
    assert prepared_detached["work_year_basis"]["uncertain_rows"] == [0]


def test_extract_boss_title_and_dkim_proof():
    import dkim
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    from base64 import b64encode
    from rn.resume_intake.source_auth import extract_boss_title, verify_boss_dkim

    assert extract_boss_title("测试某甲 | 3年经验，应聘检验技术员-生化方向（应届可投） | 杭州-8-10K【BOSS直聘】") == "检验技术员-生化方向(应届可投)"
    assert extract_boss_title("测试乙 | 5年工作经验，应聘高级质量工程师 | 杭州-15-20K【BOSS直聘】") == "高级质量工程师"
    assert extract_boss_title("测试丙 | 应届，应聘检验员/质检 | 杭州-6-8K【BOSS直聘】") == "检验员/质检"
    assert extract_boss_title("测试丙 | 应届，应聘检验技术员 | 杭州-6-8K【BOSS直聘】(系统转发标识)") == "检验技术员"
    assert extract_boss_title("测试丁 | 3年经验，应聘【BOSS直聘】") is None
    assert extract_boss_title("普通邮件通知 | 无模板") is None
    assert extract_boss_title("测试戊 | 应聘A，应聘B | 杭州-8K【BOSS直聘】") is None

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    public = b64encode(key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
    dnsfunc = lambda name, **kwargs: b"v=DKIM1; k=rsa; p=" + public
    subj = "测试某甲 | 3年经验，应聘检验技术员 | 杭州-8-10K【BOSS直聘】"
    from email.message import EmailMessage
    from email import policy
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "mock@service.bosszhipin.com"
    msg["Subject"] = subj
    msg["Date"] = "Mon, 21 Dec 2026 01:00:00 +0000"
    msg["MIME-Version"] = "1.0"
    msg.set_content("Synthetic body")
    raw = msg.as_bytes()
    signed = dkim.sign(
        raw, b"s1", b"service.bosszhipin.com", private,
        include_headers=[b"from", b"subject", b"date", b"mime-version", b"content-type", b"content-transfer-encoding"],
    ) + raw
    proof = verify_boss_dkim({}, signed, dnsfunc=dnsfunc)
    assert proof is not None
    assert proof["title"] == "检验技术员"
    assert proof["title_source"] == "boss_subject/1"


def test_mineru_docx_date_range_completeness():
    from rn.resume_intake.mineru_api import synthetic_docx
    raw = synthetic_docx()
    row = {"detected_file_type": "docx", "file_sha256": hashlib.sha256(raw).hexdigest()}

    session_missing = MinerUSession(raw, result=result_zip(text="Synthetic DOCX Resume\nExperience Quality Engineer"))
    adapter_missing = MinerUText(
        MinerUClient("fake-token", session=session_missing, wait=lambda _: None),
    )
    with pytest.raises(StageFailure, match="MINERU_DATE_INCOMPLETE"):
        adapter_missing(row, raw)

    session_ok = MinerUSession(raw, result=result_zip(text="Synthetic DOCX Resume\nExperience 2021-03 至 2023-06 Quality Engineer"))
    adapter_ok = MinerUText(
        MinerUClient("fake-token", session=session_ok, wait=lambda _: None),
    )
    parsed = adapter_ok(row, raw)
    assert parsed["date_ranges_checked"] == 1


def test_full_text_identity_and_present_date_handling():
    from copy import deepcopy
    from rn.resume_intake.processing import identity_from_text
    from rn.resume_intake.recognition import extract

    # Unlabeled phone/email + BOSS subject cross-checked name
    raw_text = "# 张三\n男 | 13812345678 | zhangsan@example.com\n工作经历\n甲公司 | 工程师 | 2025.08 - 至今\n"
    ident = identity_from_text(raw_text, subject="张三 | 3年经验，应聘检验员 | 杭州-8-10K【BOSS直聘】")
    assert ident == {"name": "张三", "phone": "13812345678", "email": "zhangsan@example.com"}

    # Whitespace-collapsed quote match succeeds; fabricated word still rejected
    extract._quote("甲公司 | 工程师 | 2025.08 - 至今", raw_text.replace(" | ", "\n  |  "), "work_experiences")
    with pytest.raises(extract.ExtractionContractError, match="QUOTE_NOT_IN_SOURCE"):
        extract._quote("不存在的公司 | 2025.08 - 至今", raw_text, "work_experiences")

    # Full-text (no redaction) + identity extraction + PRESENT ongoing normalization
    class FullMockModel:
        uses_network = False
        def generate(self, prompt, payload, schema, **kwargs):
            assert "张三" in payload["resume_text"] and "13812345678" in payload["resume_text"]
            out = deepcopy(GOOD_OUTPUT)
            out["name"] = {"value": "张三", "quote": "# 张三"}
            out["phone"] = {"value": "13812345678", "quote": "男 | 13812345678 | zhangsan@example.com"}
            out["email"] = {"value": "zhangsan@example.com", "quote": "男 | 13812345678 | zhangsan@example.com"}
            out["work_experiences"] = [{
                "quote": "甲公司 | 工程师 | 2025.08 - 至今",
                "company": "甲公司", "position": "工程师",
                "start_date": "2025.08", "end_date": None,
                "department": None, "industry": None, "nature": None, "description": None,
            }]
            out["education"] = []
            out["expected_city"] = None
            out["target_position"] = None
            out["skills"] = []
            return out

    pipe = Pipeline(
        None, verify_source=lambda *a: None, model=FullMockModel(), version="full-mock",
        extractor=lambda r, b: {},
    )
    resp = pipe.response({"text": raw_text})
    facts = pipe.facts({"complete": True, "text": raw_text}, resp)
    assert facts["name"] == "张三" and facts["phone"] == "13812345678" and facts["email"] == "zhangsan@example.com"
    assert facts["job_exp_objs"][0]["end"] is None and facts["job_exp_objs"][0]["ongoing"] is True


def test_mineru_markdown_and_table_normalization():
    from rn.resume_intake.mineru_api import normalize_mineru_markdown
    from rn.resume_intake.recognition import extract

    raw_escaped = r"邮箱：demo\_1996@example.com"
    cleaned = normalize_mineru_markdown(raw_escaped)
    assert cleaned == "邮箱：demo_1996@example.com"
    extract._value("demo_1996@example.com", raw_escaped, "email")

    raw_table = "<table><tr><td>2020.09-2024.06</td><td>样例大学</td></tr></table>"
    norm_table = normalize_mineru_markdown(raw_table)
    assert "2020.09-2024.06 | 样例大学" == norm_table
    extract._quote("2020.09-2024.06 样例大学", raw_table, "education")

    with pytest.raises(extract.ExtractionContractError, match="QUOTE_NOT_IN_SOURCE"):
        extract._quote("编造大学", raw_table, "education")

    raw_img = "2017.06 - 2019.06\n甲样例生物科技有限公司\n![](images/abc123.jpg)\n实验技术员 | 肿瘤IVD"
    norm_img = normalize_mineru_markdown(raw_img)
    assert "![](images/" not in norm_img
    assert "甲样例生物科技有限公司" in norm_img
    assert "实验技术员 | 肿瘤IVD" in norm_img
    extract._quote("甲样例生物科技有限公司 实验技术员 | 肿瘤IVD", norm_img, "work_experiences")


def test_fragmented_education_summary():
    from rn.resume_intake.processing import summarize_education

    fragmented = [
        {"degree": None, "school": None, "major": None, "graduation_date": "2026年12月"},
        {"degree": "理学博士", "school": None, "major": None, "graduation_date": None},
        {"degree": None, "school": "样例大学", "major": "分子生物学", "graduation_date": None},
        {"degree": "本科", "school": "旧学院", "major": "生物技术", "graduation_date": "2018年06月"},
    ]
    assert summarize_education(fragmented) == {
        "degree": "理学博士",
        "college": "样例大学",
        "major": "分子生物学",
        "grad_time": "2026年12月",
    }
    assert summarize_education([]) == {"degree": None, "college": None, "major": None, "grad_time": None}


def test_identity_from_text_deduplicates_and_detects_real_conflict():
    from rn.resume_intake.db.facts import ReviewRequired
    from rn.resume_intake.processing import identity_from_text

    # Same phone/email formatted differently or with trailing pipe metadata -> single identity
    dup_text = (
        "姓名：张三\n"
        "电话：138 1234 5678 | 邮箱：ZhangSan@Example.COM | 现居城市：杭州\n"
        "手机：138-1234-5678\n"
        "邮箱：zhangsan@example.com\n"
        "姓名：张三 | 杭州\n"
    )
    assert identity_from_text(dup_text) == {
        "name": "张三",
        "phone": "13812345678",
        "email": "zhangsan@example.com",
    }

    # Truly distinct phone numbers -> IDENTITY_AMBIGUOUS
    conflict_phone = "电话：13812345678\n联系电话：13987654321\n"
    with pytest.raises(ReviewRequired, match="IDENTITY_AMBIGUOUS"):
        identity_from_text(conflict_phone)

    # Truly distinct emails -> IDENTITY_AMBIGUOUS
    conflict_email = "邮箱：a@example.com\n电子邮箱：b@example.com\n"
    with pytest.raises(ReviewRequired, match="IDENTITY_AMBIGUOUS"):
        identity_from_text(conflict_email)
