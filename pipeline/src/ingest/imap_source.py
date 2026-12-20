"""IMAP implementation of IngestSource. Uses stdlib imaplib/email. No LLM.

Connects to the dedicated mailbox and fetches only messages newer than the last successful
poll (via IMAP SEARCH SINCE). Idempotency downstream is guaranteed by the item content
hash, so exact UID tracking is not required.
"""

from __future__ import annotations

import email
import imaplib
import logging
from datetime import datetime
from email.policy import default as default_policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterable, Optional

log = logging.getLogger(__name__)

from .base import IngestSource, RawMessage


def _imap_since(since_iso: str) -> str:
    """Convert an ISO-8601 timestamp to IMAP SEARCH date format (DD-Mon-YYYY)."""
    dt = datetime.strptime(since_iso[:10], "%Y-%m-%d")
    return dt.strftime("%d-%b-%Y")


def _to_record(msg) -> RawMessage:
    name, addr = parseaddr(msg["From"] or "")
    try:
        date_iso = parsedate_to_datetime(msg["Date"]).isoformat()
    except (TypeError, ValueError):
        date_iso = ""
        log.debug("date parse failed for msg %s", msg["Subject"])
    return RawMessage(
        from_address=addr,
        from_name=name,
        subject=str(msg["Subject"] or ""),
        date=date_iso,
        message_id=str(msg["Message-ID"] or ""),
        message=msg,
    )


class ImapSource(IngestSource):
    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        mailbox: str = "INBOX",
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.mailbox = mailbox

    def fetch_new(self, since: Optional[str] = None) -> Iterable[RawMessage]:
        log.info("connecting to IMAP %s:%d as %s", self.host, self.port, self.username)
        conn = imaplib.IMAP4_SSL(self.host, self.port)
        try:
            conn.login(self.username, self.password)
            log.info("IMAP logged in, selecting mailbox %s", self.mailbox)
            conn.select(self.mailbox)
            if since:
                log.debug("IMAP search SINCE %s", since)
                typ, data = conn.search(None, "SINCE", _imap_since(since))
            else:
                log.debug("IMAP search ALL")
                typ, data = conn.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                log.warning("IMAP search returned %s, no messages found", typ)
                return
            uids = data[0].split()
            log.info("IMAP search: %d messages found", len(uids))
            fetched = 0
            for num in uids:
                typ, msgdata = conn.fetch(num, "(RFC822)")
                if typ != "OK" or not msgdata or not msgdata[0]:
                    log.warning("IMAP fetch failed for message %s: typ=%s", num.decode(), typ)
                    continue
                raw_bytes = msgdata[0][1]
                msg = email.message_from_bytes(raw_bytes, policy=default_policy)
                record = _to_record(msg)
                log.debug("fetched message %s: %s | %s", num.decode(), record.from_address, record.subject)
                fetched += 1
                yield record
            log.info("IMAP fetch complete: %d messages fetched", fetched)
        finally:
            try:
                conn.close()
            except Exception as exc:
                log.warning("IMAP close failed (ignored): %s", exc)
            conn.logout()
            log.debug("IMAP logged out")
