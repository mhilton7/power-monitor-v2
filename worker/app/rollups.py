from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise

from backend.app.db import make_engine, make_session_factory
from backend.app.models import (
    CalculationRun,
    Device,
    HourlyRollupDirtyBucket,
    HourlyRollupRebuild,
    NormalizedInterval,
    RawReading,
    Rollup,
    aware_utc,
)
from backend.app.rollup_queue_schema import ROLLUP_INTERVAL_INPUT_COLUMNS
from sqlalchemy import and_, delete, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from worker.app.lease import acquire_worker_lease

ROLLUP_ALGORITHM_VERSION = "rollup-v2"
DIRTY_BATCH_SIZE = 32
REBUILD_PAGE_HOURS = 24
REBUILD_LOOKBACK = timedelta(days=40)
HOUR = timedelta(hours=1)
MICROSECOND = timedelta(microseconds=1)

BucketKey = tuple[str, datetime]


def hour_start(value: datetime) -> datetime:
    return aware_utc(value).replace(minute=0, second=0, microsecond=0)


def _input_sha256(values: list[NormalizedInterval]) -> str:
    rows = [[getattr(row, column) for column in ROLLUP_INTERVAL_INPUT_COLUMNS] for row in values]

    # Normalize offsets and SQLite's naive timestamps before hashing; decimals retain exact text.
    def canonical(value: datetime | Decimal) -> str:
        return aware_utc(value).isoformat() if isinstance(value, datetime) else str(value)

    digest_input = json.dumps(
        [ROLLUP_ALGORITHM_VERSION, rows], default=canonical, separators=(",", ":")
    )
    return hashlib.sha256(digest_input.encode()).hexdigest()


def _completeness(start: datetime, values: list[NormalizedInterval]) -> Decimal:
    stops: dict[datetime, list[tuple[str, Decimal | None]]] = defaultdict(list)
    for row in values:
        stops[aware_utc(row.start_utc)].append((row.id, row.completeness))
        stops[min(aware_utc(row.end_utc), start + HOUR)].append((row.id, None))
    active: dict[str, Decimal] = {}
    covered_us = Decimal(0)
    for left, right in pairwise(sorted(stops)):
        for row_id, completeness in stops[left]:
            if completeness is None:
                active.pop(row_id)
            else:
                active[row_id] = completeness
        # Different History settings can produce overlapping buckets at cutover. Count the
        # best observed fraction for the overlap once, while retaining energy's existing scope.
        covered_us += max(active.values(), default=Decimal(0)) * ((right - left) // MICROSECOND)
    return (covered_us / (HOUR // MICROSECOND)).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP
    )


async def _next_rebuild_page(session: AsyncSession, now: datetime) -> set[BucketKey]:
    rebuild = HourlyRollupRebuild
    candidate = (
        await session.execute(
            select(Device.id, Device.reset_generation, rebuild)
            .outerjoin(rebuild, Device.id == rebuild.device_id)
            .where(
                or_(
                    rebuild.device_id.is_(None),
                    rebuild.algorithm_version != ROLLUP_ALGORITHM_VERSION,
                    rebuild.reset_generation != Device.reset_generation,
                    rebuild.next_start_utc < rebuild.end_utc,
                )
            )
            .order_by(rebuild.next_start_utc.asc().nulls_first(), Device.id)
            .limit(1)
            .with_for_update(of=Device, read=True, key_share=True, skip_locked=True)
        )
    ).one_or_none()
    if candidate is None:
        return set()
    device_id, reset_generation, state = candidate
    if (
        state is None
        or state.algorithm_version != ROLLUP_ALGORITHM_VERSION
        or state.reset_generation != reset_generation
    ):
        if state is None:
            state = HourlyRollupRebuild(device_id=device_id)
            session.add(state)
        state.algorithm_version = ROLLUP_ALGORITHM_VERSION
        state.reset_generation = reset_generation
        state.next_start_utc = hour_start(now - REBUILD_LOOKBACK)
        state.end_utc = hour_start(now) + HOUR
    begin = aware_utc(state.next_start_utc)
    stop = aware_utc(state.end_utc)
    # Jump over empty periods using the existing (device_id, start_utc) index.
    first = await session.scalar(
        select(NormalizedInterval.start_utc)
        .where(
            NormalizedInterval.device_id == device_id,
            NormalizedInterval.start_utc >= begin,
            NormalizedInterval.start_utc < stop,
            NormalizedInterval.finalized.is_(True),
            NormalizedInterval.energy_mwh.is_not(None),
        )
        .order_by(NormalizedInterval.start_utc)
        .limit(1)
    )
    if first is None:
        state.next_start_utc = stop
        return set()
    begin = hour_start(first)
    end = min(begin + timedelta(hours=REBUILD_PAGE_HOURS), stop)
    count = (end - begin) // HOUR
    state.next_start_utc = end
    return {(device_id, begin + offset * HOUR) for offset in range(count)}


async def _refresh_buckets(
    session: AsyncSession,
    keys: set[BucketKey],
    dirty_keys: set[BucketKey],
    now: datetime,
) -> int:
    if not keys:
        return 0
    # Coalesce adjacent hour searches to keep both query size and indexed ranges bounded.
    ranges: list[tuple[str, datetime, datetime]] = []
    for device_id, start in sorted(keys):
        if ranges and (ranges[-1][0], ranges[-1][2]) == (device_id, start):
            ranges[-1] = (device_id, ranges[-1][1], start + HOUR)
        else:
            ranges.append((device_id, start, start + HOUR))
    groups: dict[BucketKey, list[NormalizedInterval]] = defaultdict(list)
    obsolete_generation_keys: set[BucketKey] = set()
    for row, reading_generation, device_generation in await session.execute(
        select(NormalizedInterval, RawReading.reset_generation, Device.reset_generation)
        .outerjoin(RawReading, RawReading.id == NormalizedInterval.raw_reading_id)
        .join(Device, Device.id == NormalizedInterval.device_id)
        .where(
            NormalizedInterval.finalized.is_(True),
            NormalizedInterval.energy_mwh.is_not(None),
            or_(
                *(
                    and_(
                        NormalizedInterval.device_id == device_id,
                        NormalizedInterval.start_utc >= start,
                        NormalizedInterval.start_utc < stop,
                    )
                    for device_id, start, stop in ranges
                )
            ),
        )
        .order_by(NormalizedInterval.device_id, NormalizedInterval.start_utc, NormalizedInterval.id)
        .execution_options(populate_existing=True)
    ):
        key = (row.device_id, hour_start(row.start_utc))
        if row.source_kind == "stateless_v2" or reading_generation == device_generation:
            groups[key].append(row)
        else:
            obsolete_generation_keys.add(key)
    existing_by_key = {
        (row.device_id, aware_utc(row.start_utc)): row
        for row in await session.scalars(
            select(Rollup).where(
                Rollup.bucket == "hour", tuple_(Rollup.device_id, Rollup.start_utc).in_(keys)
            )
        )
    }
    updates = 0
    new_runs: list[tuple[Rollup, CalculationRun]] = []
    for key in sorted(keys):
        device_id, start = key
        existing = existing_by_key.get(key)
        values = groups.get(key)
        if not values:
            if (
                existing is not None
                and existing.invalidated_at is None
                and (key in dirty_keys or key in obsolete_generation_keys)
            ):
                # A reset or correction removed the last active input. Keep the old summary
                # and its provenance while marking it ineligible as a current rollup.
                existing.invalidated_at = now
                updates += 1
            continue
        input_sha256 = _input_sha256(values)
        energy = sum(row.energy_mwh or 0 for row in values)
        completeness = _completeness(start, values)
        end = start + HOUR
        if (
            existing is not None
            and existing.input_sha256 == input_sha256
            and existing.invalidated_at is None
            and aware_utc(existing.end_utc) == end
            and existing.energy_mwh == energy
            and existing.completeness == completeness
            and existing.interval_count == len(values)
        ):
            continue
        run = CalculationRun(
            algorithm_version=ROLLUP_ALGORITHM_VERSION,
            state="succeeded",
            started_at=now,
            completed_at=now,
        )
        session.add(run)
        if existing is None:
            existing = Rollup(device_id=device_id, bucket="hour", start_utc=start)
        existing.end_utc = end
        existing.energy_mwh = energy
        existing.completeness = completeness
        existing.interval_count = len(values)
        existing.input_sha256 = input_sha256
        existing.invalidated_at = None
        new_runs.append((existing, run))
        updates += 1
    if new_runs:
        # Flush only provenance first, so SQLAlchemy doesn't attempt a summary update with
        # its previous run ID and then write the same summary a second time.
        await session.flush([run for _, run in new_runs])
        for rollup, run in new_runs:
            rollup.calculation_run_id = run.id
            session.add(rollup)
    return updates


async def update_rollups(
    session: AsyncSession, *, now: datetime | None = None, allow_rebuild: bool = True
) -> int:
    """Refresh bounded dirty/rebuild pages inside the caller's transaction-scoped worker lease."""
    instant = aware_utc(now or datetime.now(UTC))
    # The worker session disables autoflush. Finalization and its queue trigger must be
    # visible in this transaction before claiming work.
    await session.flush()
    queue = HourlyRollupDirtyBucket
    dirty = (
        await session.execute(
            select(queue.device_id, queue.start_utc, queue.revision)
            .order_by(queue.enqueued_at, queue.device_id, queue.start_utc)
            .limit(DIRTY_BATCH_SIZE)
        )
    ).all()
    if dirty:
        devices = {device_id for device_id, _, _ in dirty}
        locked_devices = set(
            await session.scalars(
                select(Device.id)
                .where(Device.id.in_(devices))
                .order_by(Device.id)
                .with_for_update(read=True, key_share=True, skip_locked=True)
            )
        )
        if locked_devices != devices:
            # Defer a busy device. A dangling queue entry for a removed device can still
            # be acknowledged. The queue has no FK so its trigger doesn't lock the device
            # after a finalizer has locked a History interval.
            busy_devices = set(
                await session.scalars(
                    select(Device.id).where(Device.id.in_(devices - locked_devices))
                )
            )
            dirty = [row for row in dirty if row[0] not in busy_devices]
    rebuild_keys = await _next_rebuild_page(session, instant) if allow_rebuild else set()
    dirty_keys = {(device_id, aware_utc(start)) for device_id, start, _ in dirty}
    updated = await _refresh_buckets(session, dirty_keys | rebuild_keys, dirty_keys, instant)
    await session.flush()
    if dirty:
        # A correction that commits after our queue read changes the revision, so we cannot
        # acknowledge it as processed. One transaction owns the summaries and acknowledgement.
        await session.execute(
            delete(queue).where(
                tuple_(queue.device_id, queue.start_utc, queue.revision).in_(
                    [
                        (device_id, aware_utc(start), revision)
                        for device_id, start, revision in dirty
                    ]
                )
            )
        )
    return updated


async def request_hourly_rollup_rebuild(
    session: AsyncSession, device_id: str, start: datetime, end: datetime
) -> None:
    """Request one bounded repair range after the automatic rebuild, under the worker lease."""
    if (
        start.tzinfo is None
        or end.tzinfo is None
        or hour_start(start) != start
        or hour_start(end) != end
        or not timedelta() < end - start <= REBUILD_LOOKBACK
    ):
        raise ValueError("use timezone-aware whole-hour bounds spanning up to 40 days")
    device = await session.get(Device, device_id)
    if device is None:
        raise ValueError("unknown device")
    state = await session.get(HourlyRollupRebuild, device_id)
    if (
        state is None
        or state.algorithm_version != ROLLUP_ALGORITHM_VERSION
        or state.reset_generation != device.reset_generation
        or state.next_start_utc < state.end_utc
    ):
        raise ValueError("the device already has an automatic or operator rebuild pending")
    state.next_start_utc = aware_utc(start)
    state.end_utc = aware_utc(end)


async def _schedule_rebuild(device_id: str, start: datetime, end: datetime) -> None:
    engine = make_engine()
    try:
        async with make_session_factory(engine).begin() as session:
            if not await acquire_worker_lease(session):
                raise ValueError("worker lease is busy; retry after the current cycle")
            await request_hourly_rollup_rebuild(session, device_id, start, end)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Queue a bounded hourly rollup rebuild")
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--start", required=True, type=datetime.fromisoformat)
    parser.add_argument("--end", required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    try:
        asyncio.run(_schedule_rebuild(args.device_id, args.start, args.end))
    except ValueError as exc:
        parser.error(str(exc))
    print("Hourly rollup rebuild queued")


if __name__ == "__main__":
    main()
