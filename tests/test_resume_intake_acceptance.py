"""In-memory IMAP mailbox fixtures for offline intake tests."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from rn.resume_intake import mail_client


PDF = b"%PDF-1.7\r\n%%EOF\r\n"


def _resume_mail(uid):
    message = EmailMessage()
    message["Message-ID"] = f"<private-{uid}@example.invalid>"
    message["From"] = "private-sender@service.bosszhipin.com"
    message["Subject"] = f"私密主题 {uid}【BOSS直聘】应聘"
    message.set_content("private-body")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename=f"模拟简历-{uid}.pdf")
    return message.as_bytes(policy=policy.SMTP)


class Mailbox:
    def __init__(self):
        self.messages = {}
        self.seen = {}
        self.sessions = []
        self.on_body = None
        self.announce_uidnext = True
        self.received_at = datetime.now(timezone.utc)

    def add(self, uid, *, seen=False):
        self.messages[uid] = _resume_mail(uid)
        self.seen[uid] = seen

    def open(self, client, host, port, timeout):
        client.host, client.port = host, port
        wire = Wire(self)
        self.sessions.append(wire)
        client.file = wire
        client.sock = wire


class Wire:
    """Give imaplib tagged lines and literals without creating a socket."""

    def __init__(self, mailbox):
        self.mailbox = mailbox
        self.commands = []
        self.selected = False
        self.buffer = bytearray(b"* OK Mock IMAP mailbox\r\n")

    def readline(self, size):
        end = self.buffer.find(b"\n", 0, size)
        return self.read(end + 1 if end >= 0 else size)

    def read(self, size):
        chunk = bytes(self.buffer[:size])
        del self.buffer[:size]
        return chunk

    def sendall(self, raw):
        tag, command = raw.removesuffix(b"\r\n").split(b" ", 1)
        if not command.startswith(b"LOGIN "):
            self.commands.append(command)
        reply = self._reply(command)
        self.buffer.extend(reply + tag + b" OK done\r\n")

    def _reply(self, command):
        if command == b"CAPABILITY":
            return b"* CAPABILITY IMAP4rev1\r\n"
        if command.startswith(b"LOGIN "):
            return b""
        if command == b'EXAMINE "INBOX"':
            self.selected = True
            uidnext = max(self.mailbox.messages, default=0) + 1
            announce_uidnext = f"* OK [UIDNEXT {uidnext}] Mock next UID\r\n" if self.mailbox.announce_uidnext else ""
            return (
                f"* {len(self.mailbox.messages)} EXISTS\r\n"
                "* OK [UIDVALIDITY 78] Mock epoch\r\n"
                f"{announce_uidnext}"
                "* OK [READ-ONLY] Mock readonly\r\n"
            ).encode()
        if command == b"LOGOUT":
            return b"* BYE Mock logout\r\n"

        assert self.selected
        uid_only = re.fullmatch(rb"FETCH (\d+) \(UID\)", command)
        if uid_only:
            sequence = int(uid_only[1])
            uid = sorted(self.mailbox.messages)[sequence - 1]
            return b"* %d FETCH (UID %d)\r\n" % (sequence, uid)
        search = re.fullmatch(rb"UID SEARCH UID (\d+):(\d+)(?: SINCE .+)?", command)
        if search:
            start, end = map(int, search.groups())
            found = b" ".join(str(uid).encode() for uid in sorted(self.mailbox.messages) if start <= uid <= end)
            return b"* SEARCH" + (b" " + found if found else b"") + b"\r\n"
        batch = re.fullmatch(rb"UID FETCH ([0-9,]+) \(UID INTERNALDATE\)", command)
        if batch and b"," in batch[1]:
            now = self.mailbox.received_at
            month = mail_client.IMAP_MONTHS[now.month - 1]
            return b"".join(
                f'* 1 FETCH (UID {uid} INTERNALDATE "{now.day:02}-{month}-{now.year} {now:%H:%M:%S} +0000")\r\n'.encode()
                for uid in map(int, batch[1].split(b",")) if uid in self.mailbox.messages
            )
        fetch = re.fullmatch(rb"UID FETCH (\d+) \(UID (.+)\)", command)
        assert fetch is not None, f"Unexpected non-readonly command {command!r}"
        uid = int(fetch[1])
        payload = self.mailbox.messages.get(uid)
        if payload is None:
            return b""
        field = fetch[2]
        if field == b"FLAGS":
            flags = b"\\Seen" if self.mailbox.seen[uid] else b""
            return b"* 1 FETCH (UID %d FLAGS (%s))\r\n" % (uid, flags)
        if field == b"INTERNALDATE":
            now = self.mailbox.received_at
            month = mail_client.IMAP_MONTHS[now.month - 1]
            return f'* 1 FETCH (UID {uid} INTERNALDATE "{now.day:02}-{month}-{now.year} {now:%H:%M:%S} +0000")\r\n'.encode()
        if field == b"RFC822.SIZE":
            return b"* 1 FETCH (UID %d RFC822.SIZE %d)\r\n" % (uid, len(payload))
        if field == b"BODYSTRUCTURE":
            parsed = BytesParser(policy=policy.SMTP).parsebytes(payload)
            leaves = b"".join(b'("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 100 NIL NIL NIL)' for _ in parsed.iter_parts())
            return b"* 1 FETCH (UID %d BODYSTRUCTURE (" % uid + leaves + b' "MIXED" NIL NIL))\r\n'
        section = re.fullmatch(rb"BODY.PEEK\[([A-Z0-9.]+)\]", field)
        if section:
            name = section[1]
            if name == b"HEADER":
                data = payload.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            else:
                parsed = BytesParser(policy=policy.SMTP).parsebytes(payload)
                part = list(parsed.iter_parts())[int(name.split(b".")[0]) - 1].as_bytes(policy=policy.SMTP)
                headers, body = part.split(b"\r\n\r\n", 1)
                data = headers + b"\r\n\r\n" if name.endswith(b".MIME") else body
            return b"* 1 FETCH (UID %d BODY[%s] {%d}\r\n" % (uid, name, len(data)) + data + b")\r\n"
        assert field == b"BODY.PEEK[]<0.%d>" % len(payload)
        if self.mailbox.on_body:
            self.mailbox.on_body(uid)
        return b"* 1 FETCH (BODY[]<0> {%d}\r\n" % len(payload) + payload + b" UID %d)\r\n" % uid

    def shutdown(self, how):
        pass

    def close(self):
        pass
