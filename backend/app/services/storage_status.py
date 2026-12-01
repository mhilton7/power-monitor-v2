from __future__ import annotations

import os
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import HomeTelemetrySetting

STATUS_FILE = "storage-health.json"
SAMPLE_SECONDS = 900
FILE_SCAN_LIMIT = 2000
MAX_STATUS_BYTES = 8192


class StorageStatus(BaseModel):
    sampled_at: AwareDatetime
    pressure: Literal["normal", "warning", "critical", "unavailable"]
    database_bytes: int | None
    database_delta_bytes: int | None
    database_delta_seconds: int | None
    visible_free_bytes: dict[str, int]
    warning_free_bytes: int
    critical_free_bytes: int
    application_log_bytes: int | None
    backup_archive_bytes: int | None
    backup_staging_bytes: int | None = None
    history_retention_days: list[int | None]
    last_history_cleanup_at: datetime | None
    last_history_cleanup_deleted: int | None
    last_history_cleanup_failed: bool


class BackupStorage(BaseModel):
    format: Literal["pm-backup-storage/1.0.0"]
    sampled_at: AwareDatetime
    archive_bytes: int = Field(ge=0)
    staging_bytes: int = Field(ge=0)
    available_bytes: int = Field(ge=0)


def _read_backup_storage(directory: Path, now: datetime) -> BackupStorage | None:
    try:
        with (directory / "archive-storage.json").open("rb") as handle:
            contents = handle.read(MAX_STATUS_BYTES + 1)
        if len(contents) > MAX_STATUS_BYTES:
            return None
        sample = BackupStorage.model_validate_json(contents)
        if timedelta() <= now - sample.sampled_at <= timedelta(hours=2):
            return sample
    except (OSError, ValidationError):
        return None
    return None


def read_storage_status(directory: Path | None) -> StorageStatus | None:
    if directory is None:
        return None
    try:
        with (directory / STATUS_FILE).open("rb") as handle:
            contents = handle.read(MAX_STATUS_BYTES + 1)
        if len(contents) <= MAX_STATUS_BYTES:
            return StorageStatus.model_validate_json(contents)
    except (OSError, ValidationError):
        return None
    return None


def _category_bytes(directory: Path | None, names: tuple[str, ...]) -> int | None:
    if directory is None:
        return None
    size = 0
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= FILE_SCAN_LIMIT:
                    return None
                if entry.name.startswith(names) and entry.is_file(follow_symlinks=False):
                    size += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return None
    return size


async def sample_storage_status(
    session: AsyncSession,
    settings: Settings,
    previous: StorageStatus | None,
    cleanup: tuple[datetime, int, bool] | None,
) -> StorageStatus:
    now = datetime.now(UTC)
    database_bytes = None
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SET LOCAL statement_timeout = '3s'"))
        database_bytes = await session.scalar(text("SELECT pg_database_size(current_database())"))
    elapsed = int((now - previous.sampled_at).total_seconds()) if previous else 0
    previous_bytes = previous.database_bytes if previous else None
    growth = (
        database_bytes - previous_bytes
        if database_bytes is not None and previous_bytes is not None and 0 < elapsed <= 3600
        else None
    )
    visible_free = {}
    for name, path in (("application", settings.log_dir), ("backup", settings.storage_backup_dir)):
        if path is not None:
            try:
                visible_free[name] = shutil.disk_usage(path).free
            except OSError:
                continue
    backup_storage = _read_backup_storage(settings.backup_status_dir, now)
    if backup_storage is not None:
        visible_free["backup"] = backup_storage.available_bytes
    pressure: Literal["normal", "warning", "critical", "unavailable"] = "unavailable"
    if visible_free:
        free = min(visible_free.values())
        if free < settings.storage_critical_free_bytes:
            pressure = "critical"
        elif free < settings.storage_warning_free_bytes:
            pressure = "warning"
        else:
            pressure = "normal"
    retention = (
        await session.scalars(
            select(HomeTelemetrySetting.retention_days)
            .distinct()
            .order_by(HomeTelemetrySetting.retention_days)
        )
    ).all()
    return StorageStatus(
        sampled_at=now,
        pressure=pressure,
        database_bytes=database_bytes,
        database_delta_bytes=growth,
        database_delta_seconds=elapsed if growth is not None else None,
        visible_free_bytes=visible_free,
        warning_free_bytes=settings.storage_warning_free_bytes,
        critical_free_bytes=settings.storage_critical_free_bytes,
        application_log_bytes=_category_bytes(
            settings.log_dir, ("power-meter-v2-api.jsonl", "power-meter-v2-worker.jsonl")
        ),
        backup_archive_bytes=backup_storage.archive_bytes if backup_storage else None,
        backup_staging_bytes=backup_storage.staging_bytes if backup_storage else None,
        history_retention_days=list(retention),
        last_history_cleanup_at=(
            cleanup[0] if cleanup else previous.last_history_cleanup_at if previous else None
        ),
        last_history_cleanup_deleted=(
            cleanup[1] if cleanup else previous.last_history_cleanup_deleted if previous else None
        ),
        last_history_cleanup_failed=(
            cleanup[2] if cleanup else previous.last_history_cleanup_failed if previous else False
        ),
    )


def storage_status_fresh(status: StorageStatus | None, now: datetime) -> bool:
    return status is not None and timedelta() <= now - status.sampled_at < timedelta(
        seconds=SAMPLE_SECONDS * 3
    )


def publish_storage_status(directory: Path, status: StorageStatus) -> None:
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=".storage-health-", delete_on_close=False, mode="wb"
    ) as output:
        path = Path(output.name)
        try:
            output.write(status.model_dump_json().encode())
            output.close()
            path.replace(directory / STATUS_FILE)
        finally:
            output.close()
            path.unlink(missing_ok=True)
