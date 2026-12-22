"""MinerU v4 authenticated local-file upload and asynchronous extraction."""
import hashlib
import html
import io
import json
import re
import time
import unicodedata
from threading import Lock
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from zipfile import ZipFile, BadZipFile

import requests

from .queue import StageFailure

BASE = "https://mineru.net/api/v4"
MAX_FILE = 10 * 1024**2  # existing intake limit
MAX_ZIP = 64 * 1024**2
MAX_TEXT = 8 * 1024**2
MAX_PAGES = 200

_YEAR_MONTH_RE = re.compile(
    r"(?<!\d)(19[5-9]\d|20\d{2})\s*[-./年]\s*(0?[1-9]|1[0-2])(?:\s*月)?(?!\d)"
)
_DATE_RANGE_RE = re.compile(
    r"(?<!\d)(?P<sy>19[5-9]\d|20\d{2})\s*[-./年]\s*(?P<sm>0?[1-9]|1[0-2])(?:\s*月)?"
    r"\s*(?:[-–—~～至到]|\bto\b)\s*"
    r"(?:(?P<ey>19[5-9]\d|20\d{2})\s*[-./年]\s*(?P<em>0?[1-9]|1[0-2])(?:\s*月)?(?!\d)"
    r"|(?P<present>至今|今|(?:\bpresent\b|\bnow\b|\bcurrent\b)))",
    re.IGNORECASE,
)


def extract_year_months(text: str) -> set[str]:
    """Extract normalized YYYY-MM tokens from text."""
    if not isinstance(text, str) or not text:
        return set()
    return {f"{y}-{int(m):02d}" for y, m in _YEAR_MONTH_RE.findall(text)}


def extract_date_ranges(text: str) -> set[tuple[str, str]]:
    """Extract normalized (YYYY-MM, YYYY-MM|PRESENT) ranges from text."""
    if not isinstance(text, str) or not text:
        return set()
    ranges: set[tuple[str, str]] = set()
    for match in _DATE_RANGE_RE.finditer(text):
        start = f"{match.group('sy')}-{int(match.group('sm')):02d}"
        if match.group("present"):
            end = "PRESENT"
        else:
            end = f"{match.group('ey')}-{int(match.group('em')):02d}"
        ranges.add((start, end))
    return ranges


def verify_source_date_ranges(source_text: str, parsed_text: str) -> int:
    """Verify date ranges present in a source text layer survive parsing."""
    source_ranges = extract_date_ranges(source_text)
    if not source_ranges:
        return 0
    parsed_ranges = extract_date_ranges(parsed_text)
    parsed_yms = extract_year_months(parsed_text)
    for start_ym, end_token in source_ranges:
        if (start_ym, end_token) in parsed_ranges:
            continue
        if start_ym not in parsed_yms or (end_token != "PRESENT" and end_token not in parsed_yms):
            raise StageFailure("AMBIGUOUS", "MINERU_DATE_INCOMPLETE")
    return len(source_ranges)


verify_pdf_date_ranges = verify_source_date_ranges


def _docx_text(raw: bytes) -> str:
    """Extract paragraph text from a DOCX XML body in memory."""
    from xml.etree import ElementTree as ET
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            if "word/document.xml" not in archive.namelist():
                return ""
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_TEXT:
                return ""
            root = ET.fromstring(archive.read(info))
    except (BadZipFile, KeyError, ET.ParseError, OSError, RuntimeError):
        return ""
    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = []
    for p in root.iter(ns_w + "p"):
        texts = [t.text for t in p.iter(ns_w + "t") if t.text]
        if texts:
            paragraphs.append("".join(texts))
    return "\n".join(paragraphs)


def _url(value, *, upload):
    if not isinstance(value,str):
        raise StageFailure("AMBIGUOUS","MINERU_URL_INVALID")
    p=urlsplit(value)
    host=p.hostname or ""
    oss=bool(re.fullmatch(r"mineru\.oss-[a-z0-9-]+\.aliyuncs\.com",host))
    if p.scheme!="https" or p.netloc!=host or not p.path or not (
            oss if upload else oss or host=="cdn-mineru.openxlab.org.cn"):
        raise StageFailure("AMBIGUOUS","MINERU_URL_UNTRUSTED")
    return value


_MD_ESCAPE_RE = re.compile(r"\\([_\-*#.|\[\]()+&/~])")
_HTML_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_HTML_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL_RE = re.compile(r"<(?:td|th)\b[^>]*>(.*?)</(?:td|th)>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def normalize_mineru_markdown(text: str) -> str:
    """Normalize MinerU Markdown escapes and HTML tables into clean plain text."""
    if not isinstance(text, str) or not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    def _convert_table(match: re.Match) -> str:
        rows = []
        for tr in _HTML_TR_RE.findall(match.group(1)):
            cells = []
            for cell in _HTML_CELL_RE.findall(tr):
                cleaned = html.unescape(_HTML_TAG_RE.sub(" ", cell))
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
                if cleaned:
                    cells.append(cleaned)
            if cells:
                rows.append(" | ".join(cells))
        return "\n" + "\n".join(rows) + "\n" if rows else "\n"

    text = _HTML_TABLE_RE.sub(_convert_table, text)
    text = _MD_ESCAPE_RE.sub(r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _read_zip(raw, expected_pages=None):
    """Read only expected bounded members in memory. Never extract ZIP paths."""
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            files = archive.infolist()
            if len(files)>4096 or len({x.filename for x in files}) != len(files):
                raise ValueError
            def read_one(names=(), *, suffix=None):
                matches=[x for x in files if not x.is_dir() and
                         (PurePosixPath(x.filename).name in names or
                          (suffix and PurePosixPath(x.filename).name.endswith(suffix)))]
                if len(matches)!=1 or matches[0].file_size>MAX_TEXT:
                    raise ValueError
                return archive.read(matches[0])
            text=read_one({"full.md","markdown.md"}).decode("utf8").strip()
            meta=json.loads(read_one({"layout.json","middle_json.json"}))
            # The provider's Markdown can omit recognized headers and footers.
            content=json.loads(read_one({"content_list.json"},suffix="_content_list.json"))
        pages=meta.get("pdf_info",meta.get("pages")) if isinstance(meta,dict) else None
        if not text or not isinstance(pages,list) or not pages:
            raise ValueError
        ids=[p["page_idx"] for p in pages]
        if any(type(x) is not int for x in ids) or ids!=list(range(len(ids))) or len(ids)>MAX_PAGES:
            raise ValueError
        if meta.get("is_full_document") is False or (expected_pages is not None and len(ids)!=expected_pages):
            raise ValueError
        if not isinstance(content,list):
            raise ValueError
        # A numeric percent expression has an equivalent plain-text form.
        # Leave other formulas and all other punctuation as received.
        text=re.sub(r"\$\s*([+-]?\d+(?:\.\d+)?)\s*\\?%\s*\$",r"\1%",text)
        def normalized(value):
            return re.sub(r"\s+","",unicodedata.normalize("NFKC",value))
        # Preserve page furniture once in a stable order. MinerU may label
        # the same recurring header/footer as either plain text or furniture
        # on different pages and in converted Word documents.
        furniture={"header":[],"footer":[]}
        seen=set()
        for item in content:
            if not isinstance(item,dict):
                raise ValueError
            kind=item.get("type")
            if kind not in furniture:
                continue
            value=item.get("text")
            if not isinstance(value,str):
                raise ValueError
            value=value.strip()
            key=normalized(value)
            if key and key not in seen:
                furniture[kind].append(value)
                seen.add(key)
        if seen:
            body="\n".join(line for line in text.splitlines() if normalized(line) not in seen).strip()
            # Collapse only blank-line runs introduced by removing duplicate
            # furniture; retain each original nonempty line and its text.
            body=re.sub(r"\n{3,}","\n\n",body)
            text="\n\n".join([body,*furniture["header"],*furniture["footer"]]).strip()
        text=normalize_mineru_markdown(text)
        return text,len(ids)
    except (ValueError,KeyError,TypeError,UnicodeError,BadZipFile,RuntimeError,OSError):
        raise StageFailure("AMBIGUOUS","MINERU_RESULT_INCOMPLETE") from None


class MinerUClient:
    def __init__(self, token, *, model="vlm", session=None, wait=time.sleep, clock=time.monotonic,
                 timeout_seconds=600):
        if not isinstance(token,str) or not token or not token.isascii() or any(c.isspace() for c in token):
            raise ValueError("MINERU_TOKEN_REQUIRED")
        if model not in ("vlm","pipeline"):
            raise ValueError("MINERU_MODEL_UNSUPPORTED")
        self._token=token
        self.model=model
        self.session=session if session is not None else requests.Session()
        self.wait,self.clock,self.timeout_seconds=wait,clock,timeout_seconds

    def _request(self, method,url,*,authenticated=False,phase,limit=MAX_TEXT,**kwargs):
        headers={"Authorization":"Bearer "+self._token} if authenticated else {}
        try:
            with self.session.request(method,url,headers=headers,timeout=(8,45),verify=True,
                                      allow_redirects=False,stream=True,**kwargs) as res:
                if res.status_code not in (200,201,204):
                    if phase=="reserve" and res.status_code==429:
                        delay=res.headers.get("Retry-After","")
                        if not delay or (delay.isdecimal() and int(delay)<=60):
                            raise StageFailure("TRANSIENT","MINERU_RATE_LIMITED")
                    if phase=="reserve" and res.status_code in (401,403,404):
                        raise StageFailure("DEPENDENCY","MINERU_AUTH_REJECTED")
                    if phase=="reserve" and 400<=res.status_code<500:
                        raise StageFailure("PERMANENT","MINERU_REQUEST_REJECTED")
                    raise StageFailure("REMOTE_UNKNOWN","MINERU_"+phase.upper()+"_UNCONFIRMED")
                data=bytearray()
                for part in res.iter_content(65536):
                    data.extend(part)
                    if len(data)>limit:
                        raise StageFailure("AMBIGUOUS","MINERU_RESPONSE_TOO_LARGE")
                return bytes(data)
        except requests.ConnectTimeout:
            if phase=="reserve":
                raise StageFailure("TRANSIENT","MINERU_CONNECT_TIMEOUT") from None
            raise StageFailure("REMOTE_UNKNOWN","MINERU_"+phase.upper()+"_UNCONFIRMED") from None
        except requests.RequestException:
            raise StageFailure("REMOTE_UNKNOWN","MINERU_"+phase.upper()+"_UNCONFIRMED") from None

    def _data(self,*args,**kwargs):
        try:
            response=json.loads(self._request(*args,**kwargs))
            if type(response.get("code")) is not int or response["code"] != 0 or not isinstance(response["data"],dict):
                raise ValueError
            return response["data"]
        except (ValueError,TypeError,KeyError,AttributeError):
            raise StageFailure("AMBIGUOUS","MINERU_RESPONSE_INVALID") from None

    def parse(self, raw, fmt, digest, *, expected_pages=None, record_batch=lambda _:None):
        filename=f"resume-{digest[:16]}.{fmt}"
        data=self._data("POST",BASE+"/file-urls/batch",authenticated=True,phase="reserve",
                        json={"files":[{"name":filename,"data_id":digest,"is_ocr":True}],
                              "model_version":self.model,"language":"ch","enable_table":True})
        batch=data.get("batch_id")
        urls=data.get("file_urls")
        if not isinstance(batch,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",batch) or not isinstance(urls,list) or len(urls)!=1:
            raise StageFailure("AMBIGUOUS","MINERU_RESERVATION_INVALID")
        record_batch(batch)
        self._request("PUT",_url(urls[0],upload=True),phase="upload",data=raw,limit=65536)
        end=self.clock()+self.timeout_seconds
        poll_errors=0
        while self.clock()<end:
            try:
                status=self._data("GET",BASE+"/extract-results/batch/"+batch,authenticated=True,phase="poll")
            except StageFailure as exc:
                if exc.kind!="REMOTE_UNKNOWN" or poll_errors>=3:
                    raise
                poll_errors+=1
                self.wait(5)
                continue
            poll_errors=0
            if status.get("batch_id")!=batch or not isinstance(status.get("extract_result"),list):
                raise StageFailure("AMBIGUOUS","MINERU_RESULT_MISMATCH")
            results=status["extract_result"]
            if results and (len(results)!=1 or not isinstance(results[0],dict) or results[0].get("data_id")!=digest):
                raise StageFailure("AMBIGUOUS","MINERU_RESULT_MISMATCH")
            item=results[0] if results else {}
            state=item.get("state")
            if state=="done":
                result=self._request("GET",_url(item.get("full_zip_url"),upload=False),phase="download",limit=MAX_ZIP)
                text,pages=_read_zip(result,expected_pages)
                return {"text":text,"complete":True,"engines":["mineru-v4/"+self.model],"pages":pages,"batch_id":batch}
            if state=="failed":
                raise StageFailure("AMBIGUOUS","MINERU_PARSE_FAILED")
            if state not in (None,"waiting-file","pending","running","converting"):
                raise StageFailure("AMBIGUOUS","MINERU_STATE_UNKNOWN")
            self.wait(5)
        raise StageFailure("REMOTE_UNKNOWN","MINERU_POLL_TIMEOUT")


class MinerUText:
    uses_network=True
    records_batch=True

    def __init__(self,client,*,authorized_for_original=False,full_text_contract_verified=False):
        if authorized_for_original is not True:
            raise ValueError("ORIGINAL_PARSER_NOT_AUTHORIZED")
        self.client=client
        self._lock=Lock()
        self.full_text_contract_verified=full_text_contract_verified is True

    def __call__(self,row,raw,*,record_batch=lambda _:None):
        fmt=row["detected_file_type"]
        if fmt not in ("pdf","doc","docx"):
            raise StageFailure("PERMANENT","MINERU_FORMAT_UNSUPPORTED")
        digest=hashlib.sha256(raw).hexdigest()
        if digest!=row["file_sha256"]:
            raise StageFailure("PERMANENT","PARSER_SOURCE_HASH_MISMATCH")
        if not self.full_text_contract_verified:
            raise StageFailure("AMBIGUOUS","PARSER_FULL_TEXT_CONTRACT_UNVERIFIED")
        if not raw or len(raw)>MAX_FILE:
            raise StageFailure("PERMANENT","MINERU_FILE_SIZE")
        pages=None
        source_text=""
        if fmt=="pdf":
            from pypdf import PdfReader
            from pypdf.errors import PdfReadError
            try:
                reader=PdfReader(io.BytesIO(raw))
                pages=len(reader.pages)
                source_text="\n".join(page.extract_text() or "" for page in reader.pages)
            except (PdfReadError,ValueError,TypeError,KeyError):
                raise StageFailure("AMBIGUOUS","MINERU_PDF_UNREADABLE") from None
            if not 1<=pages<=MAX_PAGES:
                raise StageFailure("PERMANENT","MINERU_PAGE_LIMIT")
        elif fmt=="docx":
            source_text=_docx_text(raw)
        with self._lock:
            result=self.client.parse(raw,fmt,digest,expected_pages=pages,record_batch=record_batch)
        if fmt in ("pdf","docx"):
            result["date_ranges_checked"]=verify_source_date_ranges(source_text,result["text"])
        return result

def synthetic_pdf():
    """A deterministic one-page test document, entirely invented."""
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer=PdfWriter()
    page=writer.add_blank_page(width=595,height=842)
    font=DictionaryObject({NameObject("/Type"):NameObject("/Font"),
                           NameObject("/Subtype"):NameObject("/Type1"),
                           NameObject("/BaseFont"):NameObject("/Helvetica")})
    page[NameObject("/Resources")]=DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):writer._add_object(font)})})
    content=DecodedStreamObject()
    content.set_data(b"BT /F1 15 Tf 50 760 Td (Synthetic Test Resume) Tj 0 -35 Td (Education: Example University) Tj 0 -35 Td (Project: Quality Control Demo) Tj 0 -35 Td (Skills: Python and SQL) Tj ET")
    page[NameObject("/Contents")]=writer._add_object(content)
    out=io.BytesIO()
    writer.write(out)
    return out.getvalue()


def synthetic_docx():
    """A minimal valid DOCX with a 1x1 embedded PNG image and date range."""
    import base64
    out=io.BytesIO()
    png_1x1=base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    content_types=(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels=(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        '</Relationships>'
    )
    doc_rels=(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rIdImg1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        'Target="media/image1.png"/>'
        '</Relationships>'
    )
    document=(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<w:body>'
        '<w:p><w:r><w:t>Synthetic DOCX Resume</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Education: Example University</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Experience: 2021.03 - 2023.06 Quality Engineer</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Skills: Python and SQL</w:t></w:r></w:p>'
        '<w:sectPr/>'
        '</w:body></w:document>'
    )
    with ZipFile(out,"w") as z:
        z.writestr("[Content_Types].xml",content_types)
        z.writestr("_rels/.rels",rels)
        z.writestr("word/_rels/document.xml.rels",doc_rels)
        z.writestr("word/document.xml",document)
        z.writestr("word/media/image1.png",png_1x1)
    return out.getvalue()


def main(argv=None):
    """Explicit one-shot synthetic smoke test; no mailbox or database."""
    import argparse
    import os
    from pathlib import Path
    parser=argparse.ArgumentParser(description="MinerU synthetic PDF interface probe")
    parser.add_argument("--smoke",action="store_true",required=True)
    parser.add_argument("--env-file",type=Path,default=Path(".env.mineru"))
    args=parser.parse_args(argv)
    env=dict(os.environ)
    for line in args.env_file.read_text(encoding="utf-8-sig").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key,value=line.split("=",1)
            if key.strip() in {"RN_MINERU_API_TOKEN","RN_MINERU_MODEL"}:
                env[key.strip()]=value.strip().strip('"').strip("'")
    client=MinerUClient(env.get("RN_MINERU_API_TOKEN",""),model=env.get("RN_MINERU_MODEL","vlm"))
    raw=synthetic_pdf()
    try:
        result=client.parse(raw,"pdf",hashlib.sha256(raw).hexdigest(),expected_pages=1)
    except StageFailure as exc:
        print(json.dumps({"status":"failed","kind":exc.kind,"code":exc.code}))
        return 1
    markers=("Synthetic Test Resume","Example University","Quality Control Demo","Python and SQL")
    matched=sum(marker.lower() in result["text"].lower() for marker in markers)
    print(json.dumps({"status":"ok" if matched==len(markers) else "review",
                      "pages":result["pages"],"markers_matched":matched,"markers_expected":len(markers)}))
    return int(matched!=len(markers))


if __name__=="__main__":
    raise SystemExit(main())
