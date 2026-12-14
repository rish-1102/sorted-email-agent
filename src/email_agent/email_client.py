"""Read emails over IMAP (or from a folder of .eml files) and save reply drafts to the Drafts folder."""
from __future__ import annotations

import email
import hashlib
import imaplib
import logging
import re
import time
from datetime import date, datetime
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from email.utils import getaddresses, make_msgid, parseaddr
from html.parser import HTMLParser
from pathlib import Path

from .attachments import extract_attachment
from .config import Settings
from .models import Draft, EmailRecord

log = logging.getLogger(__name__)

KEEP_HEADERS = ("List-Unsubscribe", "List-Id", "Precedence", "Auto-Submitted", "X-Auto-Response-Suppress", "Importance", "X-Priority")
SMALL_INLINE_IMAGE_BYTES = 15_000  # skip tiny inline images (logos, signatures)


# ---------------- parsing ----------------

class _HTMLToText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        if tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _HTMLToText()
    p.feed(html)
    return re.sub(r"\n\s*\n+", "\n\n", "".join(p.parts)).strip()


def _addr_list(msg: Message, header: str) -> list[str]:
    return [a.lower() for _, a in getaddresses(msg.get_all(header, [])) if a]


def parse_message(raw: bytes, settings: Settings, imap_uid: str | None = None) -> EmailRecord:
    msg = email.message_from_bytes(raw, policy=default_policy)
    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    message_id = str(msg.get("Message-ID", "")).strip()
    references = str(msg.get("References", "")).strip()
    in_reply_to = str(msg.get("In-Reply-To", "")).strip()

    body_plain, body_html, attachments = "", "", []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = part.get_content_disposition()  # 'attachment' | 'inline' | None
        filename = part.get_filename()
        if filename or disp == "attachment":
            data = part.get_payload(decode=True) or b""
            if disp == "inline" and ctype.startswith("image/") and len(data) < SMALL_INLINE_IMAGE_BYTES:
                continue
            attachments.append(extract_attachment(filename or "attachment", ctype, data, settings))
        elif ctype == "text/plain" and not body_plain:
            body_plain = part.get_content()
        elif ctype == "text/html" and not body_html:
            body_html = part.get_content()

    body = body_plain.strip() or html_to_text(body_html)
    thread_root = (references.split()[0] if references else in_reply_to) or message_id
    stable_id = message_id or (f"uid-{imap_uid}" if imap_uid else "sha-" + hashlib.sha1(raw).hexdigest()[:16])
    return EmailRecord(
        id=stable_id,
        imap_uid=imap_uid,
        message_id=message_id,
        references=(references + " " + message_id).strip() if message_id else references,
        thread_key=thread_root or stable_id,
        subject=str(msg.get("Subject", "")).strip(),
        from_name=from_name,
        from_addr=from_addr.lower(),
        reply_to=_addr_list(msg, "Reply-To"),
        to=_addr_list(msg, "To"),
        cc=_addr_list(msg, "Cc"),
        date=str(msg.get("Date", "")),
        body=body,
        headers={h: str(msg.get(h)) for h in KEEP_HEADERS if msg.get(h)},
        attachments=attachments,
    )


def load_eml_dir(folder: Path, settings: Settings) -> list[EmailRecord]:
    files = sorted(folder.glob("*.eml"))
    return [parse_message(f.read_bytes(), settings, imap_uid=None) for f in files][: settings.max_emails]


# ---------------- IMAP ----------------

def _connect(settings: Settings) -> imaplib.IMAP4_SSL:
    settings.validate_imap()
    conn = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
    conn.login(settings.imap_user, settings.imap_password)
    return conn


def fetch_imap(settings: Settings, since: date, unread_only: bool = False) -> list[EmailRecord]:
    """Fetch messages received on/after `since`. Uses BODY.PEEK so messages are NOT marked as read."""
    conn = _connect(settings)
    try:
        status, _ = conn.select(f'"{settings.imap_inbox}"', readonly=True)
        if status != "OK":
            raise RuntimeError(f"Cannot open mailbox {settings.imap_inbox}")
        criteria = ["SINCE", since.strftime("%d-%b-%Y")]
        if unread_only:
            criteria.append("UNSEEN")
        status, data = conn.uid("SEARCH", None, *criteria)
        uids = data[0].split() if status == "OK" and data and data[0] else []
        uids = uids[-settings.max_emails:]
        log.info("Found %d messages since %s", len(uids), since)
        records = []
        for uid in uids:
            status, msg_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            try:
                records.append(parse_message(msg_data[0][1], settings, imap_uid=uid.decode()))
            except Exception as e:
                log.warning("Failed to parse UID %s: %s", uid, e)
        return records
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _find_drafts_folder(conn: imaplib.IMAP4_SSL, configured: str) -> str:
    if configured:
        return configured
    status, folders = conn.list()
    if status == "OK":
        for line in folders or []:
            text = line.decode(errors="ignore")
            if "\\Drafts" in text:  # RFC 6154 special-use flag (Gmail: [Gmail]/Drafts)
                m = re.search(r'"([^"]+)"\s*$', text) or re.search(r"(\S+)\s*$", text)
                if m:
                    return m.group(1)
    return "Drafts"


def build_mime(draft: Draft, from_addr: str) -> EmailMessage:
    m = EmailMessage()
    if from_addr:
        m["From"] = from_addr
    if draft.to:
        m["To"] = ", ".join(draft.to)
    if draft.cc:
        m["Cc"] = ", ".join(draft.cc)
    m["Subject"] = draft.subject
    m["Date"] = email.utils.format_datetime(datetime.now().astimezone())
    m["Message-ID"] = make_msgid()
    if draft.in_reply_to:
        m["In-Reply-To"] = draft.in_reply_to
    if draft.references:
        m["References"] = draft.references
    m.set_content(draft.body)
    return m


def save_drafts(settings: Settings, drafts: list[Draft], to_mailbox: bool) -> list[Draft]:
    """Always writes .eml copies to output/drafts; also APPENDs to the IMAP Drafts folder if enabled."""
    out = settings.output_dir / "drafts"
    out.mkdir(parents=True, exist_ok=True)
    conn, folder = None, ""
    if to_mailbox and drafts:
        conn = _connect(settings)
        folder = _find_drafts_folder(conn, settings.imap_drafts_folder)
    try:
        for i, d in enumerate(drafts, 1):
            mime = build_mime(d, settings.imap_user)
            path = out / f"{i:03d}_{re.sub(r'[^A-Za-z0-9]+', '_', d.subject)[:60]}.eml"
            path.write_bytes(mime.as_bytes())
            d.saved_to = str(path)
            if conn:
                status, resp = conn.append(f'"{folder}"', "(\\Draft)", imaplib.Time2Internaldate(time.time()), mime.as_bytes())
                if status == "OK":
                    d.saved_to = f"{folder} (mailbox) + {path}"
                else:
                    log.warning("IMAP APPEND failed for draft '%s': %s", d.subject, resp)
    finally:
        if conn:
            conn.logout()
    return drafts
