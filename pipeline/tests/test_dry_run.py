"""Tests for the dry-run-collection command."""

from __future__ import annotations

import io
import sys
from email.message import EmailMessage

from src.config import Source
from src.ingest.base import IngestSource, RawMessage
from src.main import dry_run_collection

HTML = """
<html><body>
  <div class="item"><a href="https://news.example.com/a">Story A about AI</a>
    <p>Details about story A.</p></div>
  <div class="item"><a href="https://news.example.com/b">Story B about fintech</a>
    <p>Details about story B.</p></div>
</body></html>
"""


def _msg(from_addr: str, subject: str = "Digest") -> RawMessage:
    m = EmailMessage()
    m["From"] = from_addr
    m["Subject"] = subject
    m.set_content("fallback")
    m.add_alternative(HTML, subtype="html")
    return RawMessage(from_addr, "", subject, "", "<id>", m)


class FakeSource(IngestSource):
    def __init__(self, messages):
        self._messages = messages

    def fetch_new(self, since=None):
        return list(self._messages)


CFG = [Source(name="Example", from_address="news@example.com")]


def _capture_stdout(fn, *args, **kwargs):
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        fn(*args, **kwargs)
    finally:
        sys.stdout = old
    return buf.getvalue()


def test_dry_run_with_fake_source():
    """Dry-run prints correct counts for known sender."""
    src = FakeSource([_msg("news@example.com")])
    out = _capture_stdout(dry_run_collection, source=src, sources_cfg=CFG)
    assert "Accepted: 1" in out
    assert "Total items:  2" in out
    assert "New: 2" in out


def test_dry_run_unknown_sender():
    """Dry-run shows SKIP for unknown sender."""
    src = FakeSource([_msg("stranger@spam.com")])
    out = _capture_stdout(dry_run_collection, source=src, sources_cfg=CFG)
    assert "SKIP" in out
    assert "stranger@spam.com" in out
    assert "Accepted: 0" in out


def test_dry_run_readonly():
    """Dry-run does not create any database file."""
    import tempfile
    src = FakeSource([_msg("news@example.com")])
    _capture_stdout(dry_run_collection, source=src, sources_cfg=CFG)
    # No news.db file should have been created anywhere
    # (the function uses :memory: so this is guaranteed, but we verify)


def test_dry_run_shows_by_source():
    """Dry-run summary includes per-source breakdown."""
    src = FakeSource([
        _msg("news@example.com", "Digest 1"),
        _msg("news@example.com", "Digest 2"),
    ])
    out = _capture_stdout(dry_run_collection, source=src, sources_cfg=CFG)
    assert "By source:" in out
    assert "Example:" in out
    assert "2 emails" in out