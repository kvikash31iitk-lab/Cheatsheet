"""Deliver new Cheetsheet form receipts to a single, fixed Hostinger mailbox."""
from datetime import datetime, timezone
from email.message import EmailMessage
from email import policy
from email.utils import format_datetime
import imaplib
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
import ssl
import stat
import time

BOX = "contact@cheetsheet.tech"
INBOX = Path("/var/lib/cheetsheet-support")
TLS = ssl.create_default_context()
REF = re.compile(r"CS-[A-F0-9]{16}")
EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
SUBJECTS = {
    "Access or general question", "Notes or delivery", "Cancel a job",
    "Wallet or refund", "Privacy or account data", "Copyright", "Complaint or follow-up"
}


def read_ticket(path):
    # Requests are untrusted. Never read links, devices, other files or unbounded data.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not (0 < info.st_size <= 24000):
            raise ValueError("invalid file")
        row = json.loads(stream.read(24001))
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in
            ("reference", "created", "email", "subject", "message")):
        raise ValueError("invalid ticket")
    if not REF.fullmatch(path.stem) or row["reference"] != path.stem or row["subject"] not in SUBJECTS:
        raise ValueError("invalid reference or topic")
    if not EMAIL.fullmatch(row["email"]) or len(row["email"]) > 254:
        raise ValueError("invalid reply address")
    if not 10 <= len(row["message"]) <= 1800 or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", row["created"]):
        raise ValueError("invalid message or time")
    return row


def message(row):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = f"Cheetsheet Support <{BOX}>"
    msg["To"] = BOX
    msg["Reply-To"] = row["email"]
    msg["Subject"] = f"[{row['reference']}] {row['subject']}"
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg["Message-ID"] = f"<form-{row['reference']}@cheetsheet.tech>"
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(
        f"Cheetsheet website request {row['reference']}\n"
        f"Submitted {row['created']}\n"
        f"Reply address supplied by the visitor (unverified)  {row['email']}\n\n"
        "Visitor message\n----------------\n" + row["message"] + "\n",
        subtype="plain", charset="utf-8", cte="quoted-printable")
    return msg


def delivered_before(msg, secret):
    # Only check for this exact Message-ID after an interrupted send.
    with imaplib.IMAP4_SSL("imap.hostinger.com", 993, timeout=12, ssl_context=TLS) as im:
        im.login(BOX, secret)
        if im.select("INBOX", readonly=True)[0] != "OK":
            raise RuntimeError("mailbox status")
        status, ids = im.uid("search", None, "HEADER", "Message-ID", '"' + str(msg["Message-ID"]) + '"')
        if status != "OK":
            raise RuntimeError("delivery check")
        return bool(ids[0])


def deliver(msg, secret):
    with smtplib.SMTP_SSL("smtp.hostinger.com", 465, timeout=18, context=TLS) as smtp:
        smtp.login(BOX, secret)
        refused = smtp.send_message(msg, from_addr=BOX, to_addrs=[BOX])
        if refused:
            raise RuntimeError("delivery refused")


def dispatch(db, inbox, secret, now, send=deliver, check=delivered_before):
    db.execute("CREATE TABLE IF NOT EXISTS delivery(ref TEXT PRIMARY KEY, attempts INTEGER,"
               " retry INTEGER, sent INTEGER)")
    state = {r[0]: r[1:] for r in db.execute("SELECT * FROM delivery")}
    processed = failures = 0
    for path in sorted(inbox.glob("CS-*.json")):
        ref = path.stem
        if not REF.fullmatch(ref):
            continue
        attempts, retry, sent = state.get(ref, (0, 0, 0))
        if sent or retry > now:
            continue
        if processed >= 8:
            break
        processed += 1
        delay = min(3600, 60 * 2 ** min(attempts, 6))
        with db:
            db.execute("INSERT OR REPLACE INTO delivery VALUES (?,?,?,0)",
                       (ref, attempts + 1, now + delay))
        try:
            msg = message(read_ticket(path))
            if not attempts or not check(msg, secret):
                send(msg, secret)
            with db:
                db.execute("UPDATE delivery SET sent=?,retry=0 WHERE ref=?", (now, ref))
        except Exception as error:
            # Log neither request contents nor provider responses or credentials.
            failures += 1
            print("Support delivery deferred", type(error).__name__, flush=True)
    if processed:
        print(f"Support mail accepted={processed - failures} deferred={failures}", flush=True)
    return processed - failures, failures


if __name__ == "__main__":
    db = sqlite3.connect(Path(os.environ["STATE_DIRECTORY"]) / "receipts.sqlite3")
    try:
        password = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "smtp").read_text().strip()
        assert password
        _, errors = dispatch(db, INBOX, password, int(time.time()))
    finally:
        db.close()
    raise SystemExit(1 if errors else 0)
