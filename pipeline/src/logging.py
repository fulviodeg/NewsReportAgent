"""Centralized logging setup. Supports plain-text (default) and JSON output.

JSON mode is enabled via LOG_FORMAT=json env var. No extra dependencies:
the JSON formatter uses stdlib json.dumps.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from typing import Optional


class _JSONFormatter(logging.Formatter):
    """One JSON object per log record, with optional extra_fields dict."""

    def format(self, record: logging.LogRecord) -> str:
        obj: dict = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "name": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            obj.update(extra)
        if record.exc_info and record.exc_info[1] is not None:
            obj["exception"] = "".join(
                traceback.format_exception(*record.exc_info)
            )
        return json.dumps(obj, ensure_ascii=False, default=str)


def setup_logging(level: Optional[int] = None) -> None:
    """Configure root logger with a single stdout handler.

    Reads LOG_FORMAT from env: "json" produces structured JSON lines;
    anything else (or unset) keeps the existing plain-text format.
    Reads LOG_LEVEL from env (default "INFO").
    """
    if level is None:
        level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)

    fmt = os.environ.get("LOG_FORMAT", "text").lower()

    # Clear any previously set handlers so this is idempotent.
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)

    if fmt == "json":
        handler.setFormatter(_JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s"
            )
        )

    root.addHandler(handler)