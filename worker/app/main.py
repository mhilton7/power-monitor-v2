from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

import structlog
from backend.app.config import get_settings
from backend.app.db import make_engine, make_session_factory
from backend.app.logging_config import configure_logging
from backend.app.services.storage_status import (
    SAMPLE_SECONDS,
    publish_storage_status,
    read_storage_status,
    sample_storage_status,
    storage_status_fresh,
)
from sqlalchemy.exc import SQLAlchemyError

from worker.app.jobs import run_jobs

HEALTH_FILE = Path(os.environ.get("PM_WORKER_HEALTH_FILE", "/data/worker-health.json"))


async def run() -> None:
    settings = get_settings()
    configure_logging(
        level_name=settings.log_level,
        log_dir=settings.log_dir,
        retention_days=settings.log_retention_days,
        max_bytes=settings.log_file_max_bytes,
        archive_count=settings.log_archive_count,
        service_name="worker",
    )
    logger = structlog.get_logger("worker")
    HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings)
    sessions = make_session_factory(engine)
    next_summary = 0.0
    next_error = 0.0
    last_error: str | None = None
    next_retention = 0.0
    next_sample = 0.0
    next_maintenance_log = 0.0
    last_maintenance_failure = False
    storage = read_storage_status(settings.log_dir)
    last_cleanup: tuple[datetime, int, bool] | None = None
    try:
        while True:
            try:
                if settings.log_dir is not None and monotonic() >= next_sample:
                    next_sample = monotonic() + SAMPLE_SECONDS
                    try:
                        async with sessions() as session:
                            sample = await sample_storage_status(
                                session, settings, storage, last_cleanup
                            )
                        if sample.pressure in ("warning", "critical") and (
                            storage is None or storage.pressure != sample.pressure
                        ):
                            logger.warning(
                                "worker_storage_pressure",
                                pressure=sample.pressure,
                                visible_free_bytes=sample.visible_free_bytes,
                            )
                        storage = sample
                        publish_storage_status(settings.log_dir, sample)
                    except (OSError, SQLAlchemyError) as exc:
                        logger.warning(
                            "worker_storage_sample_failed", error_code=type(exc).__name__
                        )
                critical = storage_status_fresh(storage, datetime.now(UTC)) and (
                    storage is not None and storage.pressure == "critical"
                )
                check_ready = settings.log_dir is None or storage_status_fresh(
                    storage, datetime.now(UTC)
                )
                async with sessions() as session:
                    result = await run_jobs(
                        session,
                        backup_status_dir=settings.backup_status_dir,
                        settings=settings,
                        run_history_retention=check_ready
                        and not critical
                        and monotonic() >= next_retention,
                        allow_rollup_rebuild=check_ready and not critical,
                    )
                cleanup_failed = bool(result.get("stateless_history_retention_failed"))
                cleaned = result.get("stateless_history_retained_cleanup")
                if cleanup_failed or cleaned is not None:
                    next_retention = monotonic() + 300
                    last_cleanup = (datetime.now(UTC), cleaned or 0, cleanup_failed)
                maintenance_failed = cleanup_failed or bool(result.get("rollup_refresh_failed"))
                if maintenance_failed:
                    if not last_maintenance_failure or monotonic() >= next_maintenance_log:
                        logger.warning("worker_storage_maintenance_failed", result=result)
                        next_maintenance_log = monotonic() + 900
                    last_maintenance_failure = True
                elif last_maintenance_failure and cleaned is not None:
                    logger.info("worker_storage_maintenance_recovered", result=result)
                    last_maintenance_failure = False
                HEALTH_FILE.write_text(
                    json.dumps(
                        {
                            "state": "healthy",
                            "completed_at": datetime.now(UTC).isoformat(),
                            "result": result,
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
                if last_error is not None:
                    logger.info("worker_recovered", result=result)
                    last_error = None
                    next_summary = monotonic() + 3600
                elif monotonic() >= next_summary:
                    logger.info("worker_cycle_summary", result=result)
                    next_summary = monotonic() + 3600
            except Exception as exc:
                HEALTH_FILE.write_text(
                    json.dumps(
                        {
                            "state": "degraded",
                            "completed_at": datetime.now(UTC).isoformat(),
                            "error_code": type(exc).__name__,
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
                error = type(exc).__name__
                if error != last_error or monotonic() >= next_error:
                    logger.exception("worker_cycle_failed", error_code=error)
                    last_error = error
                    next_error = monotonic() + 300
            await asyncio.sleep(15)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
