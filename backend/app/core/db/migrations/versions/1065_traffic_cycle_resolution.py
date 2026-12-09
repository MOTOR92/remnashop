from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1065"
down_revision: Union[str, None] = "1064"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _state_constraint(*, retired: bool) -> None:
    op.drop_constraint(
        op.f("ck_traffic_cycle_resets_traffic_cycle_reset_state"),
        "traffic_cycle_resets",
        type_="check",
    )
    states = "'attempted', 'confirmed', 'applied', 'review'"
    if retired:
        states += ", 'retired'"
    op.create_check_constraint(
        op.f("ck_traffic_cycle_resets_traffic_cycle_reset_state"),
        "traffic_cycle_resets",
        f"state IN ({states})",
    )


def upgrade() -> None:
    _state_constraint(retired=True)
    op.create_table(
        "traffic_cycle_resolutions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("reset_id", sa.UUID(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("previous_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("previous_failure_code", sa.String(), nullable=True),
        sa.Column("observed_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_traffic_cycle_resolutions"),
        sa.ForeignKeyConstraint(
            ["reset_id"],
            ["traffic_cycle_resets.id"],
            ondelete="CASCADE",
            name="fk_traffic_cycle_resolutions_reset_id_traffic_cycle_resets",
        ),
        sa.CheckConstraint(
            "action IN ('accept', 'retry', 'retire')",
            name=op.f("ck_traffic_cycle_resolutions_traffic_cycle_resolution_action"),
        ),
    )
    op.create_index(
        "ix_traffic_cycle_resolutions_reset_id", "traffic_cycle_resolutions", ["reset_id"]
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM traffic_cycle_resolutions)
         OR EXISTS (SELECT 1 FROM traffic_cycle_resets WHERE state = 'retired') THEN
        RAISE EXCEPTION 'Preserve quota resolution audit before downgrading';
      END IF;
    END $$;""")
    op.drop_table("traffic_cycle_resolutions")
    _state_constraint(retired=False)
