"""Store the live billing estimate clock projection separately from immutable evidence.

Revision ID: 20261130_0022
Revises: 20261130_0021
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261130_0022"
down_revision = "20261130_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "billing_estimate_selections", sa.Column("live_billing_estimate_id", sa.String(36))
    )
    op.add_column("billing_estimate_selections", sa.Column("live_evidence_sha256", sa.String(64)))
    op.add_column(
        "billing_estimate_selections", sa.Column("live_scope_end_utc", sa.DateTime(timezone=True))
    )
    op.add_column("billing_estimate_selections", sa.Column("live_completeness", sa.Numeric(7, 6)))
    op.add_column("billing_estimate_selections", sa.Column("live_missing_intervals", sa.Integer()))


def downgrade() -> None:
    op.drop_column("billing_estimate_selections", "live_missing_intervals")
    op.drop_column("billing_estimate_selections", "live_completeness")
    op.drop_column("billing_estimate_selections", "live_scope_end_utc")
    op.drop_column("billing_estimate_selections", "live_evidence_sha256")
    op.drop_column("billing_estimate_selections", "live_billing_estimate_id")
