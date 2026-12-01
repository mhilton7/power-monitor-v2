from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import structlog
from backend.app.logging_config import BoundedLogFileHandler, configure_logging


def test_json_file_logging_and_retention(tmp_path: Path) -> None:
    log_dir = tmp_path
    configure_logging(level_name="INFO", log_dir=log_dir, retention_days=90)
    structlog.get_logger("test").info(
        "verified_event",
        secret="must-not-escape",
        authorization="Bearer must-not-escape",
        state="healthy",
        result={"costs": 2, "password": "must-not-escape"},
    )
    logging.getLogger("foreign-library").info("safe foreign event")

    records = (log_dir / "power-meter-v2-api.jsonl").read_text(encoding="utf-8").splitlines()
    event = json.loads(records[-2])
    assert event["event"] == "verified_event"
    assert event["level"] == "info"
    assert event["logger"] == "test"
    assert event["state"] == "healthy"
    assert event["result"] == {"costs": 2}
    assert "secret" not in event
    assert "authorization" not in event
    assert "must-not-escape" not in "\n".join(records)
    foreign_event = json.loads(records[-1])
    assert foreign_event["event"] == "safe foreign event"
    assert foreign_event["logger"] == "foreign-library"

    rotating_handlers = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, BoundedLogFileHandler)
    ]
    assert len(rotating_handlers) == 1
    assert rotating_handlers[0].retention_days == 90


def test_file_log_burst_is_byte_and_count_bounded(tmp_path: Path) -> None:
    log = tmp_path / "power-meter-v2-worker.jsonl"
    handler = BoundedLogFileHandler(log, retention_days=90, max_bytes=1024, archive_count=2)
    try:
        for _ in range(100):
            handler.handle(logging.LogRecord("worker", logging.INFO, "", 0, "µ" * 250, (), None))
        paths = list(tmp_path.iterdir())
        assert len(paths) == 3
        assert all(path.stat().st_size <= 1024 for path in paths)
    finally:
        handler.close()


def test_expiring_logs_leaves_legacy_logs_and_control_state_in_place(tmp_path: Path) -> None:
    log = tmp_path / "power-meter-v2-worker.jsonl"
    expired = log.with_name(f"{log.name}.20260101T000000000000Z")
    legacy = log.with_name(f"{log.name}.2026-01-01")
    cursor = tmp_path / "pending-cost-cursor.json"
    old = time.time() - 3 * 86400
    for path in (expired, legacy, cursor):
        path.write_text("example", encoding="utf-8")
        os.utime(path, (old, old))
    handler = BoundedLogFileHandler(log, retention_days=2, max_bytes=1024, archive_count=2)
    try:
        assert handler.retention_days == 2
    finally:
        handler.close()
    assert not expired.exists()
    assert legacy.is_file() and cursor.is_file()
