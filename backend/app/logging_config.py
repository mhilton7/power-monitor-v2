from __future__ import annotations

import logging
import os
import re
import stat
import time
from collections.abc import MutableMapping
from datetime import UTC, datetime
from logging.handlers import BaseRotatingHandler
from pathlib import Path
from typing import Any

import structlog

DEFAULT_LOG_FILE_MAX_BYTES = 10 * 1024**2
DEFAULT_LOG_ARCHIVE_COUNT = 14


class BoundedLogFileHandler(BaseRotatingHandler):
    """Rotate at UTC midnight or at the byte limit, with age and count limits."""

    def __init__(self, path: Path, *, retention_days: int, max_bytes: int, archive_count: int):
        super().__init__(path, mode="a", encoding="utf-8", delay=True)
        self.path = path
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.archive_count = archive_count
        self.archive_pattern = re.compile(rf"{re.escape(path.name)}\.\d{{8}}T\d{{12}}Z")
        initial = path.stat() if path.is_file() else None
        self.preserve_legacy = initial is not None and initial.st_size > max_bytes
        modified = initial.st_mtime if initial is not None else time.time()
        self.next_rollover = self._next_midnight(modified)
        self._prune(time.time())

    @staticmethod
    def _next_midnight(timestamp: float) -> int:
        return (int(timestamp) // 86_400 + 1) * 86_400

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self.stream is None:
            self.stream = self._open()
        written = self.stream.tell()
        if not written:
            return False
        line_size = len(f"{self.format(record)}{os.linesep}".encode())
        return time.time() >= self.next_rollover or written + line_size > self.max_bytes

    def doRollover(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]  # FileHandler supports a delayed stream.
        now = time.time()
        suffix = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%S%fZ")
        if self.preserve_legacy:
            # Keep an oversized file from the previous configuration outside the
            # new count/age policy until its contents have been reviewed.
            suffix = f"legacy.{suffix}"
        archive = self.path.with_name(f"{self.path.name}.{suffix}")
        self.rotate(self.baseFilename, str(archive))
        self.preserve_legacy = False
        self.next_rollover = self._next_midnight(now)
        self._prune(now)

    def _prune(self, now: float) -> None:
        archives = sorted(self.path.parent.iterdir(), reverse=True)
        oldest = now - self.retention_days * 86_400
        owner = getattr(os, "geteuid", lambda: None)()
        kept = 0
        for path in archives:
            if not self.archive_pattern.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                if owner is not None and info.st_uid != owner:
                    continue
                if kept >= self.archive_count or info.st_mtime < oldest:
                    path.unlink()
                else:
                    kept += 1
            except FileNotFoundError:
                continue


SAFE_LOG_FIELDS = frozenset(
    {
        "event",
        "level",
        "logger",
        "timestamp",
        "service",
        "version",
        "protocol",
        "correlation_id",
        "home_id",
        "device_id",
        "command_id",
        "sync_id",
        "event_code",
        "error_code",
        "state",
        "pressure",
        "visible_free_bytes",
        "result",
    }
)
SAFE_RESULT_FIELDS = frozenset(
    {
        "costs",
        "billing_estimates",
        "rollups",
        "alerts",
        "operational_alerts",
        "firmware_completed",
        "staged_rollouts_advanced",
        "prepare_tokens_expired",
        "nonces_removed",
        "rate_syncs",
        "lease_busy",
        "rollup_refresh_failed",
        "stateless_history_retention_failed",
        "stateless_history_retained_cleanup",
    }
)
SECRET_KEY = re.compile(
    r"authorization|cookie|password|passwd|secret|token|credential|private|session|csrf|key",
    re.IGNORECASE,
)
SECRET_VALUE = re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def _sanitize_logging_event(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in event_dict.items():
        if key in {"_record", "_from_structlog"}:
            # ProcessorFormatter removes these internal objects immediately before rendering.
            # Keeping them here is required for foreign stdlib records such as httpx access logs.
            sanitized[key] = value
            continue
        if key not in SAFE_LOG_FIELDS or SECRET_KEY.search(key):
            continue
        if key == "result":
            if isinstance(value, dict):
                sanitized[key] = {
                    nested_key: nested_value
                    for nested_key, nested_value in value.items()
                    if nested_key in SAFE_RESULT_FIELDS
                    and isinstance(nested_value, int | float | bool | type(None))
                }
            continue
        if isinstance(value, str):
            sanitized[key] = SECRET_VALUE.sub("[REDACTED]", value[:500])
        elif isinstance(value, int | float | bool | type(None)):
            sanitized[key] = value
    return sanitized


def configure_logging(
    *,
    level_name: str,
    log_dir: Path | None,
    retention_days: int,
    max_bytes: int = DEFAULT_LOG_FILE_MAX_BYTES,
    archive_count: int = DEFAULT_LOG_ARCHIVE_COUNT,
    service_name: str = "api",
) -> None:
    """Emit newline-delimited JSON to stdout and an optional bounded file."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _sanitize_logging_event,
    ]
    formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(sort_keys=True),
        foreign_pre_chain=shared_processors,
    )

    handlers: list[logging.Handler] = []
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    handlers.append(stream_handler)

    if log_dir is not None:
        log_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        file_handler = BoundedLogFileHandler(
            log_dir / f"power-meter-v2-{service_name}.jsonl",
            retention_days=retention_days,
            max_bytes=max_bytes,
            archive_count=archive_count,
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)

    root_logger = logging.getLogger()
    for existing_handler in root_logger.handlers[:]:
        root_logger.removeHandler(existing_handler)
        existing_handler.close()
    root_logger.setLevel(level)
    for handler in handlers:
        root_logger.addHandler(handler)

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
