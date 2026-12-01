"""Track changed hourly rollup inputs without rewriting source evidence.

Revision ID: 20261130_0021
Revises: 20260829_0020
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from backend.app.rollup_queue_schema import postgres_rollup_triggers, sqlite_rollup_triggers

from alembic import op

revision = "20261130_0021"
down_revision = "20260829_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rollups", sa.Column("input_sha256", sa.String(64), nullable=True))
    op.add_column("rollups", sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "hourly_rollup_dirty_buckets",
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("device_id", "start_utc"),
    )
    op.create_index(
        "ix_hourly_rollup_dirty_buckets_enqueued_at",
        "hourly_rollup_dirty_buckets",
        ["enqueued_at", "device_id", "start_utc"],
    )
    op.create_table(
        "hourly_rollup_rebuilds",
        sa.Column("device_id", sa.String(36), nullable=False),
        sa.Column("algorithm_version", sa.String(40), nullable=False),
        sa.Column("reset_generation", sa.Integer(), nullable=False),
        sa.Column("next_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("device_id"),
    )
    # Bootstrap/rebuild work is pulled in worker batches after deploy. This schema migration
    # intentionally neither scans source history nor queues or deletes historical records.
    if op.get_bind().dialect.name == "postgresql":
        statements = postgres_rollup_triggers()
    else:
        statements = sqlite_rollup_triggers()
    for statement in statements:
        op.execute(sa.DDL(statement))


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER normalized_intervals_rollup_dirty ON public.normalized_intervals")
        op.execute("DROP FUNCTION public.pm_mark_hourly_rollup_dirty()")
    else:
        op.execute("DROP TRIGGER normalized_intervals_rollup_update")
        op.execute("DROP TRIGGER normalized_intervals_rollup_insert")
    op.drop_table("hourly_rollup_rebuilds")
    op.drop_table("hourly_rollup_dirty_buckets")
    op.drop_column("rollups", "invalidated_at")
    op.drop_column("rollups", "input_sha256")
