"""Verify BOSS delivery locally using a full-body, aligned DKIM signature."""
from email import policy
from email.parser import BytesHeaderParser
import logging
import os
import re
import subprocess
import unicodedata

DOMAINS = ("bosszhipin.com", "zhipin.com")
_BOSS_SUFFIX_RE = re.compile(
    r"\s*[【\[]\s*BOSS\s*直聘\s*[】\]](?:\s*[（(][^）)]{1,20}[)）])?\s*$",
    re.IGNORECASE,
)
_BOSS_APPLIED_RE = re.compile(
    r"^\s*[^|｜]+[|｜][^|｜]*?[，,]\s*应聘\s*(?P<title>.+?)\s*(?:[|｜][^|｜]+)?$"
)


def extract_boss_title(subject: str | None) -> str | None:
    """Deterministically extract applied job title from a BOSS application subject."""
    if not isinstance(subject, str) or not subject.strip():
        return None
    normalized = unicodedata.normalize("NFKC", subject).strip()
    if not _BOSS_SUFFIX_RE.search(normalized):
        return None
    body = _BOSS_SUFFIX_RE.sub("", normalized).strip()
    if body.count("应聘") != 1:
        return None
    match = _BOSS_APPLIED_RE.match(body)
    if not match:
        return None
    title = re.sub(r"\s+", " ", match.group("title")).strip()
    if not title or len(title) > 120:
        return None
    return title


def boss_domain(domain):
    return any(domain == d or domain.endswith("." + d) for d in DOMAINS)


def system_dns_txt(name, timeout=5):
    """Use configured DNS, with Windows' native resolver as a local fallback."""
    import dns.exception
    import dns.resolver
    try:
        records = dns.resolver.resolve(name.decode("ascii"), "TXT",lifetime=timeout)
        return b"".join(records[0].strings) if len(records)==1 else None
    except (dns.exception.DNSException,OSError):
        if os.name != "nt":
            return None
    hostname = name.decode("ascii").rstrip(".")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}",hostname):
        return None
    script = ("$r=@(Resolve-DnsName -Name '"+hostname+".' -Type TXT -DnsOnly -ErrorAction Stop "
              "| Where-Object Type -eq 'TXT'); if ($r.Count -eq 1) { $r[0].Strings -join '' }")
    try:
        result = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",script],
                capture_output=True,timeout=timeout+3,check=True)
        value = result.stdout.strip()
        return value if value.isascii() and value else None
    except (OSError,subprocess.SubprocessError):
        return None


def verify_boss_dkim(mail, raw, *, dnsfunc=None):
    """No trust in self-asserted Authentication-Results or unsigned headers."""
    import dkim
    header = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    for key in ("From", "Subject", "Date", "MIME-Version", "Content-Type", "Content-Transfer-Encoding"):
        if len(header.get_all(key, [])) > 1:
            return None
    sender = header.get("From")
    addresses = getattr(sender, "addresses", ())
    if len(addresses) != 1:
        return None
    domain = (addresses[0].domain or "").lower()
    if mail and (mail.get("sender") != addresses[0].addr_spec or (mail.get("subject") or "") != str(header.get("Subject",""))):
        return None
    if not boss_domain(domain):
        return None
    required = {"from", "subject"} | {k.lower() for k in ("Date","MIME-Version","Content-Type","Content-Transfer-Encoding") if header.get(k)}
    for i, signature in enumerate(header.get_all("DKIM-Signature", [])):
        tags = {}
        for pair in str(signature).split(";"):
            key, sep, value = pair.partition("=")
            if not sep:
                continue
            key = key.strip().lower()
            if key in tags:
                tags = {}
                break
            tags[key] = value.strip()
        signer = tags.get("d", "").lower()
        signed = {x.strip().lower() for x in tags.get("h", "").split(":")}
        if ("l" in tags or not boss_domain(signer) or
                not (domain == signer or domain.endswith("." + signer)) or not required <= signed):
            continue
        try:
            verifier = dkim.DKIM(raw, logger=logging.getLogger("rn.dkim"), timeout=5)
            if verifier.verify(idx=i, dnsfunc=dnsfunc or system_dns_txt):
                proof = {"method":"dkim/full-body/1", "signing_domain":signer,
                         "signed_headers":sorted(required)}
                title = extract_boss_title(str(header.get("Subject", "")))
                if title:
                    proof["title"] = title
                    proof["title_source"] = "boss_subject/1"
                return proof
        except (dkim.DKIMException, ValueError, OSError):
            continue
    return None
