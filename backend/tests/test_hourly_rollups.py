from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from backend.app.db import make_session_factory
from backend.app.main import engine, session_factory
from backend.app.models import (
    CalculationRun,
    Device,
    Home,
    HourlyRollupDirtyBucket,
    HourlyRollupRebuild,
    NormalizedInterval,
    RawReading,
    Rollup,
    aware_utc,
)
from backend.app.services.stateless_telemetry import finalize_stateless_history
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from worker.app import rollups
from worker.app.jobs import acquire_worker_lease

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest_asyncio.fixture
async def rollup_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    worker_url = os.environ.get("PM_TEST_WORKER_DATABASE_URL")
    if worker_url is None:
        yield session_factory
        return
    worker_engine = create_async_engine(worker_url)
    try:
        yield make_session_factory(worker_engine)
    finally:
        await worker_engine.dispose()


async def _device(session: AsyncSession) -> Device:
    home = Home(name="Rollup test home")
    session.add(home)
    await session.flush()
    device = Device(
        home_id=home.id,
        friendly_name="Rollup test device",
        pzem_variant="pzem004t-v4-classic-candidate",
        ct_rating_a=100,
    )
    session.add(device)
    await session.flush()
    return device


def _interval(
    device_id: str,
    start: datetime,
    *,
    seconds: int = 60,
    energy: int = 250,
    completeness: Decimal = Decimal(1),
    finalized: bool = True,
) -> NormalizedInterval:
    return NormalizedInterval(
        device_id=device_id,
        start_utc=start,
        end_utc=start + timedelta(seconds=seconds),
        energy_mwh=energy,
        completeness=completeness,
        energy_selection="pzem_delta",
        algorithm_version="server-bucket-v2",
        source_kind="stateless_v2",
        received_sample_count=1,
        expected_sample_count=2 if completeness == Decimal("0.5") else 1,
        finalized=finalized,
        last_received_at=NOW,
    )


async def _run_pass(sessions: async_sessionmaker[AsyncSession], *, rebuild: bool = True) -> int:
    async with sessions.begin() as session:
        assert await acquire_worker_lease(session)
        return await rollups.update_rollups(session, now=NOW, allow_rebuild=rebuild)


async def _snapshot(session: AsyncSession) -> dict[datetime, tuple[str, int, Decimal, str | None]]:
    return {
        aware_utc(bucket.start_utc): (
            bucket.calculation_run_id,
            bucket.energy_mwh,
            bucket.completeness,
            bucket.input_sha256,
        )
        for bucket in (await session.scalars(select(Rollup))).all()
    }


async def test_100_unchanged_passes_do_not_create_runs_or_rewrite_rollups(
    rollup_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with rollup_sessions.begin() as session:
        device = await _device(session)
        for hour in range(1, 97):
            for minute in (0, 15, 30, 45):
                session.add(_interval(device.id, NOW - hour * HOUR + timedelta(minutes=minute)))
    # Initial rebuild and the durable queue both drain using fixed public limits.
    for _ in range(10):
        await _run_pass(rollup_sessions)
    async with rollup_sessions() as session:
        before = await _snapshot(session)
        assert len(before) == 96
        assert await session.scalar(select(func.count(CalculationRun.id))) == 96
        assert await session.scalar(select(func.count(HourlyRollupDirtyBucket.device_id))) == 0
        versions = None
        if engine.dialect.name == "postgresql":
            versions = (
                await session.execute(text("SELECT id, xmin FROM rollups ORDER BY id"))
            ).all()
    for _ in range(100):
        assert await _run_pass(rollup_sessions) == 0
    async with rollup_sessions() as session:
        assert await _snapshot(session) == before
        assert await session.scalar(select(func.count(CalculationRun.id))) == 96
        if versions is not None:
            assert (
                await session.execute(text("SELECT id, xmin FROM rollups ORDER BY id"))
            ).all() == versions


async def test_incremental_rollups_cover_late_arrival_correction_and_restart(
    rollup_sessions: async_sessionmaker[AsyncSession],
) -> None:
    current = NOW - HOUR
    late = NOW - timedelta(days=70)
    async with rollup_sessions.begin() as session:
        device = await _device(session)
        device_id = device.id
        session.add(_interval(device_id, current))
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions() as session:
        original = (await _snapshot(session))[current]

    async with rollup_sessions.begin() as session:
        session.add(_interval(device_id, late, seconds=300))
    async with rollup_sessions() as session:
        assert await acquire_worker_lease(session)
        assert await rollups.update_rollups(session, now=NOW) == 1
        await session.rollback()
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions.begin() as session:
        updated = await _snapshot(session)
        assert updated[current] == original
        assert sorted(updated) == [late, current]
        await session.execute(
            update(NormalizedInterval)
            .where(NormalizedInterval.start_utc == late)
            .values(energy_selection="corrected_pzem_delta")
        )
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions() as session:
        corrected = await _snapshot(session)
        assert corrected[current] == original
        assert corrected[late][1:3] == updated[late][1:3]
        assert corrected[late][0] != updated[late][0]
        assert corrected[late][3] != updated[late][3]
        assert await session.scalar(select(func.count(CalculationRun.id))) == 3


async def test_open_and_mixed_duration_buckets_use_observed_time_coverage(
    rollup_sessions: async_sessionmaker[AsyncSession],
) -> None:
    start = NOW - HOUR
    async with rollup_sessions.begin() as session:
        device = await _device(session)
        device_id = device.id
        for offset, seconds, completeness in (
            (0, 900, "0.5"),
            (840, 60, "1"),  # mixed History settings, inside the old 15-minute bucket
            (900, 300, "0.5"),
            (1200, 30, "1"),
            (1230, 15, "1"),
        ):
            session.add(
                _interval(
                    device_id,
                    start + timedelta(seconds=offset),
                    seconds=seconds,
                    completeness=Decimal(completeness),
                    finalized=False,
                )
            )
    assert await _run_pass(rollup_sessions) == 0
    async with rollup_sessions.begin() as session:
        assert await finalize_stateless_history(session, now=NOW) == 5
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions() as session:
        current = (await _snapshot(session))[start]
        # 675 covered seconds. The overlap contributes 60 once, at full completeness.
        assert current[1:3] == (1250, Decimal("0.187500"))


async def test_generation_and_algorithm_rebuild_preserve_previous_provenance(
    rollup_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = NOW - HOUR
    async with rollup_sessions.begin() as session:
        device = await _device(session)
        device_id = device.id
        raw = RawReading(
            device_id=device_id,
            sequence=1,
            interval_start_utc=start,
            interval_end_utc=NOW,
            sample_count=10,
            expected_sample_count=10,
            monotonic_start_us=0,
            monotonic_end_us=3_600_000_000,
            interval_energy_mwh=250,
            energy_selection="pzem_delta",
            pzem_status="ok",
            time_trusted=True,
            record_crc32=1,
            payload_sha256="1" * 64,
        )
        session.add(raw)
        await session.flush()
        legacy = _interval(device_id, start, seconds=3600)
        legacy.raw_reading_id = raw.id
        legacy.source_kind = "legacy_durable"
        session.add(legacy)
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions.begin() as session:
        old = (await _snapshot(session))[start]
        await session.execute(
            update(Device).where(Device.id == device_id).values(reset_generation=1)
        )
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions.begin() as session:
        archived = await session.scalar(select(Rollup))
        assert archived is not None and archived.invalidated_at is not None
        assert archived.calculation_run_id == old[0]
        session.add(_interval(device_id, start))
    assert await _run_pass(rollup_sessions) == 1
    monkeypatch.setattr(rollups, "ROLLUP_ALGORITHM_VERSION", "rollup-test-next")
    assert await _run_pass(rollup_sessions, rebuild=False) == 0
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions.begin() as session:
        newest = await session.scalar(select(Rollup))
        assert newest is not None and newest.invalidated_at is None and newest.energy_mwh == 250
        run = await session.get(CalculationRun, newest.calculation_run_id)
        assert run is not None and run.algorithm_version == "rollup-test-next"
        assert await session.get(CalculationRun, old[0]) is not None
        await rollups.request_hourly_rollup_rebuild(session, device_id, start, NOW)
    assert await _run_pass(rollup_sessions) == 0
    async with rollup_sessions() as session:
        state = await session.get(HourlyRollupRebuild, device_id)
        assert state is not None and state.next_start_utc == state.end_utc


@pytest.mark.integration
async def test_concurrent_correction_survives_queue_acknowledgement(
    rollup_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("Concurrent queue and advisory lock contract requires PostgreSQL")
    start = NOW - HOUR
    async with rollup_sessions.begin() as session:
        device = await _device(session)
        interval = _interval(device.id, start)
        session.add(interval)
        await session.flush()
        interval_id = interval.id
    computed = asyncio.Event()
    corrected = asyncio.Event()
    refresh = rollups._refresh_buckets

    async def pause_after_read(*args, **kwargs):  # type: ignore[no-untyped-def]
        result = await refresh(*args, **kwargs)
        computed.set()
        await corrected.wait()
        return result

    async def correct_source() -> None:
        await computed.wait()
        try:
            async with rollup_sessions.begin() as session:
                assert not await acquire_worker_lease(session)
                await session.execute(
                    update(NormalizedInterval)
                    .where(NormalizedInterval.id == interval_id)
                    .values(energy_mwh=399)
                )
        finally:
            corrected.set()

    with monkeypatch.context() as patch:
        patch.setattr(rollups, "_refresh_buckets", pause_after_read)
        updated, _ = await asyncio.wait_for(
            asyncio.gather(_run_pass(rollup_sessions), correct_source()), timeout=10
        )
    assert updated == 1
    async with rollup_sessions() as session:
        assert await session.scalar(select(func.count(HourlyRollupDirtyBucket.device_id))) == 1
    assert await _run_pass(rollup_sessions) == 1
    async with rollup_sessions() as session:
        assert (await _snapshot(session))[start][1] == 399
        assert await session.scalar(select(func.count(HourlyRollupDirtyBucket.device_id))) == 0
