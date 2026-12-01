"""Index current rollup provenance for lookup during explicit orphan cleanup."""

from alembic import op

revision = "20261130_0023"
down_revision = "20261130_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_rollups_calculation_run_id", "rollups", ["calculation_run_id"])


def downgrade() -> None:
    op.drop_index("ix_rollups_calculation_run_id", table_name="rollups")
