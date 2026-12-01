"""Inspect or delete one bounded batch of explicitly allowlisted worker artifacts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from backend.app.db import make_engine, make_session_factory
from backend.app.models import ApplicationLog, CalculationRun, Rollup
from sqlalchemy import Table, func, select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from worker.app.lease import acquire_worker_lease

CleanupCategory = Literal["orphan-rollups", "worker-success-logs"]
CLEANUP_GRACE = timedelta(days=7)
MAX_BATCH_SIZE = 1000


class CleanupBlocked(RuntimeError):
    """The current database or request does not satisfy the apply guards."""


async def _verify_references(session: AsyncSession, table: str) -> None:
    # Fail closed if a deployment adds another inbound FK or changes its delete action.
    references = await session.execute(
        text("""
            SELECT ns.nspname, child.relname, source_column.attname,
                   target_column.attname, fk.confdeltype::text
            FROM pg_constraint AS fk
            JOIN pg_class AS child ON child.oid = fk.conrelid
            JOIN pg_namespace AS ns ON ns.oid = child.relnamespace
            LEFT JOIN pg_attribute AS source_column
              ON source_column.attrelid = fk.conrelid
             AND ARRAY[source_column.attnum] = fk.conkey
            LEFT JOIN pg_attribute AS target_column
              ON target_column.attrelid = fk.confrelid
             AND ARRAY[target_column.attnum] = fk.confkey
            WHERE fk.contype = 'f' AND fk.confrelid = to_regclass(:table)
        """),
        {"table": f"public.{table}"},
    )
    expected = (
        {("public", "rollups", "calculation_run_id", "id", "a")}
        if table == "calculation_runs"
        else set()
    )
    if set(references.tuples().all()) != expected:
        raise CleanupBlocked(f"unexpected foreign keys referencing {table}")


async def _identity(session: AsyncSession) -> RowMapping:
    return (
        (
            await session.execute(
                text("""
                SELECT current_database() AS database, current_user AS role,
                       current_setting('server_version') AS server_version,
                       inet_server_addr()::text AS server_address,
                       inet_server_port() AS server_port,
                       pg_postmaster_start_time()::text AS server_started_at,
                       (SELECT version_num FROM public.alembic_version) AS schema_revision
            """)
            )
        )
        .mappings()
        .one()
    )


async def clean_storage_batch(
    session: AsyncSession,
    *,
    category: CleanupCategory,
    cutoff: datetime,
    limit: int = 250,
    expected_token: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Dry-run by default. The caller controls commit and uses a fresh transaction."""
    if cutoff.utcoffset() is None or cutoff > (now or datetime.now(UTC)) - CLEANUP_GRACE:
        raise ValueError("cutoff must include an offset and be at least seven days old")
    if not 1 <= limit <= MAX_BATCH_SIZE:
        raise ValueError(f"batch size must be between 1 and {MAX_BATCH_SIZE}")
    if session.get_bind().dialect.name != "postgresql":
        raise CleanupBlocked("cleanup requires PostgreSQL")
    cutoff = cutoff.astimezone(UTC)
    apply = expected_token is not None
    if not apply:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
    await session.execute(text("SET LOCAL statement_timeout = '10s'"))
    identity = dict(await _identity(session))
    fingerprint = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    token = hashlib.sha256(
        f"{fingerprint}:{category}:{cutoff.isoformat()}:{limit}".encode()
    ).hexdigest()
    if apply and token != expected_token:
        raise CleanupBlocked("database or cleanup parameters differ from the reviewed dry run")

    candidate_class: tuple[ColumnElement[bool], ...]
    eligible: tuple[ColumnElement[bool], ...]
    order_by: tuple[InstrumentedAttribute[Any], ...]
    if category == "orphan-rollups":
        table = cast(Table, CalculationRun.__table__)
        candidate_class = (
            CalculationRun.algorithm_version == "rollup-v1",
            CalculationRun.state == "succeeded",
            CalculationRun.started_at < cutoff,
            CalculationRun.completed_at < cutoff,
            CalculationRun.input_first_sequence.is_(None),
            CalculationRun.input_last_sequence.is_(None),
        )
        eligible = (
            ~select(Rollup.id).where(Rollup.calculation_run_id == CalculationRun.id).exists(),
        )
        order_by = (CalculationRun.id,)
        if apply:
            await session.execute(text("LOCK TABLE public.calculation_runs IN ROW EXCLUSIVE MODE"))
    elif category == "worker-success-logs":
        table = cast(Table, ApplicationLog.__table__)
        candidate_class = (
            ApplicationLog.event_code == "WORKER_CYCLE_COMPLETED",
            ApplicationLog.created_at < cutoff,
        )
        eligible = (
            ApplicationLog.level == "info",
            ApplicationLog.home_id.is_not(None),
            ApplicationLog.correlation_id.is_(None),
            ApplicationLog.device_id.is_(None),
            ApplicationLog.command_id.is_(None),
            ApplicationLog.sync_id.is_(None),
            ApplicationLog.details["operation"].as_string() == "worker_cycle",
            ApplicationLog.details["state"].as_string() == "succeeded",
        )
        order_by = (ApplicationLog.created_at, ApplicationLog.id)
        if apply:
            await session.execute(text("LOCK TABLE public.application_logs IN ROW EXCLUSIVE MODE"))
    else:
        raise ValueError("unknown cleanup category")
    if apply and not await acquire_worker_lease(session):
        raise CleanupBlocked("worker lease is active; retry this batch later")
    await _verify_references(session, table.name)
    report = {
        "identity": identity,
        "identity_sha256": fingerprint,
        "apply_token": token,
        "category": category,
        "cutoff": cutoff.isoformat(),
        "batch_limit": limit,
        "mode": "apply" if apply else "dry-run",
    }
    if not apply:
        counts = (
            await session.execute(
                select(func.count(), func.count().filter(*eligible))
                .select_from(table)
                .where(*candidate_class)
            )
        ).one()
        allocation = (
            await session.execute(
                text("""
                    SELECT pg_total_relation_size(to_regclass(:table)), n_live_tup
                    FROM pg_stat_user_tables WHERE relid = to_regclass(:table)
                """),
                {"table": f"public.{table.name}"},
            )
        ).one()
        return {
            **report,
            "eligible_rows": counts[1],
            "protected_rows_within_candidate_class": counts[0] - counts[1],
            "maximum_rows_per_apply": min(counts[1], limit),
            "relation_bytes": allocation[0],
            "estimated_live_rows": allocation[1],
            "eligible_allocated_share_bytes_estimate": (
                min(allocation[0], int(allocation[0] * counts[1] / allocation[1]))
                if allocation[1] > 0
                else None
            ),
            "deleted_rows": 0,
        }

    ids = (
        await session.scalars(
            select(table.c.id)
            .where(*candidate_class, *eligible)
            .order_by(*order_by)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    deleted_rows = (
        (
            await session.scalars(
                table.delete()
                .where(table.c.id.in_(ids), *candidate_class, *eligible)
                .returning(table.c.id)
            )
        ).all()
        if ids
        else []
    )
    return {**report, "deleted_rows": len(deleted_rows)}


async def _main(args: argparse.Namespace) -> None:
    engine = make_engine()
    try:
        async with make_session_factory(engine).begin() as session:
            report = await clean_storage_batch(
                session,
                category=args.category,
                cutoff=datetime.fromisoformat(args.cutoff),
                limit=args.limit,
                expected_token=args.expect_token if args.apply else None,
            )
        print(json.dumps(report, sort_keys=True))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("category", choices=("orphan-rollups", "worker-success-logs"))
    parser.add_argument("--cutoff", required=True, help="ISO 8601 timestamp with an offset")
    parser.add_argument("--limit", type=int, default=250)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect-token", help="apply_token from the reviewed dry run")
    args = parser.parse_args()
    if args.apply != bool(args.expect_token):
        parser.error("--apply requires --expect-token from a dry run")
    try:
        asyncio.run(_main(args))
    except (CleanupBlocked, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except SQLAlchemyError as exc:
        parser.exit(1, f"Database rejected or timed out the transaction ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
