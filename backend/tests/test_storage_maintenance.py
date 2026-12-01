from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from backend.app.config import Settings
from backend.app.main import engine, session_factory
from backend.app.models import (
    ApplicationLog,
    CalculationRun,
    CostRun,
    Device,
    Home,
    HomeTelemetrySetting,
    HourlyRollupDirtyBucket,
    IntervalCost,
    IntervalCostSelection,
    NormalizedInterval,
    RatePlan,
    RatePlanVersion,
    Rollup,
)
from backend.app.services.stateless_telemetry import apply_stateless_history_retention
from backend.app.services.storage_status import (
    publish_storage_status,
    read_storage_status,
    sample_storage_status,
)
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from worker.app import jobs
from worker.app.lease import acquire_worker_lease
from worker.app.storage_cleanup import CleanupBlocked, clean_storage_batch

INSTANT = datetime(2026, 11, 30, tzinfo=UTC)


async def _device(session: AsyncSession) -> Device:
    home = Home(name="Storage test")
    session.add(home)
    await session.flush()
    device = Device(
        home_id=home.id,
        friendly_name="Test sensor",
        pzem_variant="PZEM-004T",
        ct_rating_a=Decimal(100),
        monitoring_enabled=False,
    )
    session.add(device)
    await session.flush()
    return device


def _interval(device_id: str, end: datetime, received: datetime) -> NormalizedInterval:
    return NormalizedInterval(
        device_id=device_id,
        start_utc=end - timedelta(minutes=1),
        end_utc=end,
        source_kind="stateless_v2",
        energy_mwh=1000,
        last_received_at=received,
        completeness=Decimal(1),
        energy_selection="pzem_delta",
        algorithm_version="server-bucket-v2",
    )


async def test_history_retention_preserves_all_costs_dirty_and_recent_evidence() -> None:
    cutoff = INSTANT - timedelta(days=30)
    ancient = cutoff - timedelta(days=2)
    async with session_factory.begin() as session:
        device = await _device(session)
        settings = await session.get(HomeTelemetrySetting, device.home_id)
        if settings is None:
            session.add(HomeTelemetrySetting(home_id=device.home_id, retention_days=30))
        else:
            settings.retention_days = 30
        intervals = [
            _interval(device.id, ancient + timedelta(minutes=offset), ancient)
            for offset in range(1, 5)
        ]
        received_late = _interval(device.id, ancient + timedelta(minutes=5), INSTANT)
        exactly_at_cutoff = _interval(device.id, cutoff, ancient)
        dirty = _interval(device.id, ancient + timedelta(hours=1, minutes=1), ancient)
        session.add_all([*intervals, received_late, exactly_at_cutoff, dirty])
        await session.flush()
        # Simulate completed rollup work except for the explicitly dirty hour.
        pending = (await session.scalars(select(HourlyRollupDirtyBucket))).all()
        for bucket in pending:
            if bucket.start_utc.hour == ancient.hour:
                await session.delete(bucket)
        plan = RatePlan(name="Test plan", utility_name="SCE", rate_class="residential")
        session.add(plan)
        await session.flush()
        version = RatePlanVersion(
            rate_plan_id=plan.id,
            version=1,
            effective_start=ancient,
            source_hash="a" * 64,
            algorithm_version="cost-v1",
            state="draft",
            timezone="America/Los_Angeles",
            pricing_model="time_of_use",
        )
        session.add(version)
        await session.flush()
        run = CostRun(
            rate_plan_version_id=version.id,
            algorithm_version="cost-v1",
            interval_start_utc=ancient,
            interval_end_utc=cutoff,
            cost_scope="energy_only",
            state="succeeded",
        )
        session.add(run)
        await session.flush()
        for index, interval in enumerate(intervals[:2]):
            cost = IntervalCost(
                normalized_interval_id=interval.id,
                cost_run_id=run.id,
                rate_plan_version_id=version.id,
                energy_mwh=1000,
                energy_cost_microdollars=100,
                period_name="flat",
            )
            session.add(cost)
            await session.flush()
            if index == 0:
                session.add(
                    IntervalCostSelection(
                        normalized_interval_id=interval.id, interval_cost_id=cost.id
                    )
                )
    for expected in (1, 1, 0):
        async with session_factory.begin() as session:
            assert await acquire_worker_lease(session)
            assert (
                await apply_stateless_history_retention(session, now=INSTANT, limit=1) == expected
            )
    async with session_factory() as session:
        assert set(await session.scalars(select(NormalizedInterval.id))) == {
            intervals[0].id,
            intervals[1].id,
            received_late.id,
            exactly_at_cutoff.id,
            dirty.id,
        }
        assert len((await session.scalars(select(IntervalCost.id))).all()) == 2


async def test_maintenance_failure_does_not_rollback_primary_worker_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def fail(_session: AsyncSession) -> int:
        raise SQLAlchemyError("retention test failure")

    monkeypatch.setattr(jobs, "apply_stateless_history_retention", fail)
    async with session_factory() as session:
        home = Home(name="Committed by primary worker transaction")
        session.add(home)
        await session.flush()
        home_id = home.id
        result = await jobs.run_jobs(
            session,
            settings=Settings(env="test", firmware_dir=tmp_path),
            backup_status_dir=tmp_path,
        )
        assert result["stateless_history_retention_failed"] == 1
    async with session_factory() as session:
        assert await session.get(Home, home_id) is not None
        assert (
            await session.scalar(
                select(ApplicationLog.id).where(
                    ApplicationLog.event_code == "WORKER_CYCLE_COMPLETED"
                )
            )
            is None
        )


async def test_postgres_cleanup_dry_run_lock_crash_and_retry() -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL lock and FK evidence")
    cutoff = INSTANT - timedelta(days=7)
    old = cutoff - timedelta(seconds=1)
    async with session_factory.begin() as session:
        device = await _device(session)
        referenced, orphan, second_orphan, ineligible, recent = [
            CalculationRun(
                algorithm_version=version,
                state="succeeded",
                started_at=created,
                completed_at=created,
            )
            for version, created in [
                ("rollup-v1", old),
                ("rollup-v1", old),
                ("rollup-v1", old),
                ("rollup-v2", old),
                ("rollup-v1", cutoff),
            ]
        ]
        session.add_all([referenced, orphan, second_orphan, ineligible, recent])
        await session.flush()
        session.add(
            Rollup(
                device_id=device.id,
                bucket="hour",
                start_utc=old,
                end_utc=old + timedelta(hours=1),
                energy_mwh=1000,
                completeness=Decimal(1),
                interval_count=1,
                calculation_run_id=referenced.id,
            )
        )
        session.add_all(
            [
                ApplicationLog(
                    event_code="WORKER_CYCLE_COMPLETED",
                    level=level,
                    home_id=device.home_id,
                    created_at=old,
                    details={"operation": "worker_cycle", "state": "succeeded"},
                )
                for level in ("info", "warning")
            ]
        )
    async with session_factory.begin() as session:
        report = await clean_storage_batch(
            session, category="orphan-rollups", cutoff=cutoff, limit=1, now=INSTANT
        )
        assert report["eligible_rows"] == 2
        assert report["protected_rows_within_candidate_class"] == 1
        assert report["deleted_rows"] == 0
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
    token = report["apply_token"]
    async with session_factory.begin() as session:
        with pytest.raises(CleanupBlocked, match="parameters differ"):
            await clean_storage_batch(
                session,
                category="orphan-rollups",
                cutoff=cutoff,
                limit=2,
                expected_token=token,
                now=INSTANT,
            )
    async with session_factory.begin() as locking, session_factory.begin() as competitor:
        assert await acquire_worker_lease(locking)
        with pytest.raises(CleanupBlocked, match="lease is active"):
            await clean_storage_batch(
                competitor,
                category="orphan-rollups",
                cutoff=cutoff,
                limit=1,
                expected_token=token,
                now=INSTANT,
            )
    async with session_factory() as session:
        deleted = await clean_storage_batch(
            session,
            category="orphan-rollups",
            cutoff=cutoff,
            limit=1,
            expected_token=token,
            now=INSTANT,
        )
        assert deleted["deleted_rows"] == 1
        await session.rollback()
    for expected in (1, 1, 0):
        async with session_factory.begin() as session:
            result = await clean_storage_batch(
                session,
                category="orphan-rollups",
                cutoff=cutoff,
                limit=1,
                expected_token=token,
                now=INSTANT,
            )
            assert result["deleted_rows"] == expected
    async with session_factory.begin() as session:
        logs = await clean_storage_batch(
            session, category="worker-success-logs", cutoff=cutoff, now=INSTANT
        )
        assert logs["eligible_rows"] == logs["protected_rows_within_candidate_class"] == 1
    async with session_factory.begin() as session:
        result = await clean_storage_batch(
            session,
            category="worker-success-logs",
            cutoff=cutoff,
            expected_token=logs["apply_token"],
            now=INSTANT,
        )
        assert result["deleted_rows"] == 1
    async with session_factory() as session:
        assert set(await session.scalars(select(CalculationRun.id))) == {
            referenced.id,
            recent.id,
            ineligible.id,
        }
        assert (await session.scalars(select(ApplicationLog.level))).all() == ["warning"]


async def test_storage_status_reports_pressure_and_ignores_control_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(300, 250, 50))
    (tmp_path / "power-meter-v2-worker.jsonl").write_bytes(b"a" * 12)
    (tmp_path / "worker-cost-scan-cursor.json").write_bytes(b"cursor")
    settings = Settings(
        env="test", log_dir=tmp_path, storage_warning_free_bytes=120, storage_critical_free_bytes=60
    )
    async with session_factory() as session:
        sample = await sample_storage_status(session, settings, None, (INSTANT, 2, False))
    publish_storage_status(tmp_path, sample)
    assert read_storage_status(tmp_path) == sample
    assert sample.pressure == "critical"
    assert sample.application_log_bytes == 12
    assert sample.backup_archive_bytes is None
    assert sample.last_history_cleanup_deleted == 2
    assert (tmp_path / "worker-cost-scan-cursor.json").read_bytes() == b"cursor"
