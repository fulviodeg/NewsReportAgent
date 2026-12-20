"""Tests for the logging module."""

from __future__ import annotations

import json
import logging
import os

from src.logging import _JSONFormatter, setup_logging


def test_setup_logging_text_format():
    """Default format is plain text."""
    os.environ.pop("LOG_FORMAT", None)
    setup_logging()
    root = logging.getLogger()
    handler = root.handlers[0]
    assert isinstance(handler.formatter, logging.Formatter)
    assert not isinstance(handler.formatter, _JSONFormatter)


def test_setup_logging_json_format():
    """LOG_FORMAT=json produces JSON output."""
    os.environ["LOG_FORMAT"] = "json"
    try:
        setup_logging()
        root = logging.getLogger()
        handler = root.handlers[0]
        assert isinstance(handler.formatter, _JSONFormatter)
    finally:
        os.environ.pop("LOG_FORMAT", None)


def test_setup_logging_level():
    """LOG_LEVEL env var sets the level."""
    os.environ.pop("LOG_FORMAT", None)
    os.environ["LOG_LEVEL"] = "DEBUG"
    try:
        setup_logging()
        root = logging.getLogger()
        assert root.level == logging.DEBUG
    finally:
        os.environ.pop("LOG_LEVEL", None)


def test_json_formatter_emits_valid_json():
    """JSONFormatter output is valid JSON with expected keys."""
    fmt = _JSONFormatter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=1, msg="hello", args=(), exc_info=None
    )
    result = fmt.format(record)
    parsed = json.loads(result)
    assert parsed["level"] == "INFO"
    assert parsed["name"] == "test"
    assert parsed["message"] == "hello"
    assert "timestamp" in parsed


def test_json_formatter_includes_exception():
    """JSONFormatter includes exception traceback when present."""
    fmt = _JSONFormatter()
    try:
        raise ValueError("boom")
    except ValueError:
        import sys
        record = logging.LogRecord(
            name="test", level=logging.ERROR, pathname="", lineno=1, msg="error", args=(), exc_info=sys.exc_info()
        )
    result = fmt.format(record)
    parsed = json.loads(result)
    assert "exception" in parsed
    assert "ValueError" in parsed["exception"]
    assert "boom" in parsed["exception"]


def test_json_formatter_includes_extra_fields():
    """JSONFormatter picks up extra_fields from the record."""
    fmt = _JSONFormatter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=1, msg="extra test", args=(), exc_info=None
    )
    record.extra_fields = {"source": "techdaily", "count": 5}
    result = fmt.format(record)
    parsed = json.loads(result)
    assert parsed["source"] == "techdaily"
    assert parsed["count"] == 5


def test_setup_logging_idempotent():
    """Calling setup_logging twice does not add duplicate handlers."""
    os.environ.pop("LOG_FORMAT", None)
    setup_logging()
    setup_logging()
    root = logging.getLogger()
    # Should have exactly one handler
    assert len(root.handlers) == 1