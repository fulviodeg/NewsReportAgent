"""EmlFolderSource: reads *.eml files from a folder, drop-in IngestSource for local testing.

Extracted from local_demo.py so it can be imported by main.py without depending on demo code.
"""

from __future__ import annotations

import email
from email.policy import default as default_policy
from email.utils import parseaddr
from pathlib import Path
from typing import Optional

from .base import IngestSource, RawMessage


class EmlFolderSource(IngestSource):
    """Reads *.eml files from a folder — a drop-in IngestSource for local testing."""

    def __init__(self, folder: Path):
        self.folder = folder

    def fetch_new(self, since: Optional[str] = None) -> list[RawMessage]:
        messages: list[RawMessage] = []
        for path in sorted(self.folder.glob("*.eml")):
            msg = email.message_from_bytes(path.read_bytes(), policy=default_policy)
            name, addr = parseaddr(msg["From"] or "")
            messages.append(
                RawMessage(
                    from_address=addr,
                    from_name=name,
                    subject=str(msg["Subject"] or ""),
                    date="",
                    message_id=str(msg["Message-ID"] or path.name),
                    message=msg,
                )
            )
        return messages