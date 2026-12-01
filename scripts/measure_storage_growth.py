"""Measure PowerMeter writes on a fresh loopback PostgreSQL lab database."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

TABLES = (
    "calculation_runs",
    "rollups",
    "application_logs",
    "normalized_intervals",
    "stateless_telemetry_samples",
    "billing_estimates",
    "cost_runs",
    "interval_costs",
    "hourly_rollup_dirty_buckets",
    "hourly_rollup_rebuilds",
)


async def measure(session: AsyncSession) -> dict[str, Any]:
    rows = await session.execute(
        text("""
            SELECT relname, pg_table_size(relid) AS table_bytes,
                   pg_indexes_size(relid) AS index_bytes,
                   n_tup_ins AS inserts, n_tup_upd AS updates, n_tup_del AS deletes
            FROM pg_stat_user_tables WHERE relname = ANY(:names) ORDER BY relname
        """),
        {"names": list(TABLES)},
    )
    return {
        "relations": {row["relname"]: dict(row) for row in rows.mappings()},
        "database_bytes": await session.scalar(text("SELECT pg_database_size(current_database())")),
        "wal_insert_lsn": await session.scalar(text("SELECT pg_current_wal_insert_lsn()::text")),
    }


async def benchmark(source: Path, passes: int) -> dict[str, Any]:
    url = make_url(os.environ["PM_DATABASE_URL"])
    if (
        url.host not in {"127.0.0.1", "::1", "localhost"}
        or url.username != "pm_worker"
        or not (url.database or "").startswith("pm_storage_")
    ):
        raise ValueError("use a local disposable pm_storage_* database as pm_worker")
    sys.path.insert(0, str(source.resolve()))
    from backend.app.config import Settings
    from backend.app.db import make_engine, make_session_factory
    from backend.app.models import Device, Home, NormalizedInterval, StatelessTelemetrySample
    from worker.app.jobs import run_jobs

    engine = make_engine(Settings(env="test"))
    sessions = make_session_factory(engine)
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=24)
    try:
        async with sessions.begin() as session:
            if await session.scalar(select(func.count(Home.id))):
                raise ValueError("benchmark requires an empty migrated database")
            version = await session.scalar(text("SHOW server_version"))
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
            empty = await measure(session)
            home = Home(name="Storage benchmark")
            session.add(home)
            await session.flush()
            for index in range(2):
                device = Device(
                    home_id=home.id,
                    friendly_name=f"Lab {index}",
                    ct_rating_a=100,
                    pzem_variant="PZEM-004T",
                    monitoring_enabled=False,
                )
                session.add(device)
                await session.flush()
                for hour in range(24):
                    base = start + timedelta(hours=hour)
                    await session.execute(
                        insert(StatelessTelemetrySample),
                        [
                            {
                                "device_id": device.id,
                                "boot_id": "40000000-0000-4000-8000-000000000001",
                                "sample_sequence": hour * 720 + offset + 1,
                                "telemetry_protocol": "pm-telemetry/2.0.0",
                                "sampled_at": base + timedelta(seconds=offset * 5),
                                "received_at": base + timedelta(seconds=offset * 5),
                                "effective_at": base + timedelta(seconds=offset * 5),
                                "sensor_time_trusted": True,
                                "uptime_ms": offset * 5000,
                                "voltage_v": 120,
                                "current_a": 9,
                                "active_power_w": 1080,
                                "frequency_hz": 60,
                                "power_factor": 1,
                                "pzem_energy_wh": 1000 + hour * 720 + offset,
                                "pzem_status": "ok",
                                "firmware_version": "lab",
                                "firmware_build_id": "storage-benchmark",
                                "time_status": "trusted",
                                "payload_sha256": "0" * 64,
                            }
                            for offset in range(720)
                        ],
                    )
                    await session.execute(
                        insert(NormalizedInterval),
                        [
                            {
                                "device_id": device.id,
                                "start_utc": base + timedelta(minutes=minute),
                                "end_utc": base + timedelta(minutes=minute + 1),
                                "last_received_at": base + timedelta(minutes=minute, seconds=55),
                                "energy_mwh": 12000 if minute == 0 else None,
                                "average_power_mw": 1080000,
                                "completeness": 1,
                                "algorithm_version": "server-bucket-v2",
                                "source_kind": "stateless_v2",
                                "energy_selection": "pzem_delta",
                                "received_sample_count": 12,
                                "expected_sample_count": 12,
                            }
                            for minute in range(60)
                        ],
                    )
            await session.execute(text("SELECT pg_stat_force_next_flush()"))
        with TemporaryDirectory(prefix="pm-storage-benchmark-") as temporary:
            settings = Settings(env="test", firmware_dir=Path(temporary))
            for _ in range(4):
                async with sessions() as session:
                    await run_jobs(session, settings=settings, backup_status_dir=Path(temporary))
                    await session.execute(text("SELECT pg_stat_force_next_flush()"))
                    await session.commit()
            async with sessions() as session:
                before = await measure(session)
            durations = []
            work: dict[str, int] = {}
            for _ in range(passes):
                started = perf_counter()
                async with sessions() as session:
                    result = await run_jobs(
                        session, settings=settings, backup_status_dir=Path(temporary)
                    )
                    if any(key.endswith("_failed") and value for key, value in result.items()):
                        raise RuntimeError(f"benchmark worker pass failed: {result}")
                    await session.execute(text("SELECT pg_stat_force_next_flush()"))
                    await session.commit()
                durations.append(perf_counter() - started)
                for key, value in result.items():
                    work[key] = work.get(key, 0) + value
            async with sessions() as session:
                after = await measure(session)
                wal_difference = await session.scalar(
                    text(
                        "SELECT pg_wal_lsn_diff("
                        "CAST(CAST(:end AS text) AS pg_lsn), CAST(CAST(:start AS text) AS pg_lsn))"
                    ),
                    {"start": before["wal_insert_lsn"], "end": after["wal_insert_lsn"]},
                )
        return {
            "server_version": version,
            "schema_revision": revision,
            "devices": 2,
            "seeded_samples": 34560,
            "seeded_intervals": 2880,
            "seeded_hours": 48,
            "passes": passes,
            "median_seconds": median(durations),
            "total_seconds": sum(durations),
            "cluster_wal_bytes": int(wal_difference or 0),
            "worker_counters": work,
            "empty": empty,
            "before": before,
            "after": after,
        }
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--passes", type=int, default=100)
    args = parser.parse_args()
    if args.passes < 1:
        parser.error("--passes must be positive")
    print(json.dumps(asyncio.run(benchmark(args.source, args.passes)), indent=2))


if __name__ == "__main__":
    main()
