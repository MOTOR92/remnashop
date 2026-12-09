from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1064"
down_revision: Union[str, None] = "1063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "plans",
        sa.Column("traffic_reset_by_core", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_check_constraint(
        op.f("ck_plans_core_reset_strategy"),
        "plans",
        "NOT traffic_reset_by_core OR "
        "(traffic_limit_strategy = 'MONTH_ROLLING' AND traffic_limit > 0 AND NOT is_trial)",
    )
    op.add_column(
        "subscriptions", sa.Column("grace_traffic_limit_bytes", sa.BigInteger(), nullable=True)
    )
    for name in (
        "traffic_cycle_anchor_at",
        "traffic_cycle_next_at",
        "traffic_cycle_last_reset_at",
        "traffic_cycle_scan_at",
    ):
        op.add_column("subscriptions", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "subscriptions", sa.Column("traffic_cycle_period_days", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_subscriptions_traffic_cycle_grid"),
        "subscriptions",
        "(traffic_cycle_anchor_at IS NULL AND traffic_cycle_period_days IS NULL"
        " AND traffic_cycle_next_at IS NULL AND traffic_cycle_last_reset_at IS NULL"
        " AND traffic_cycle_scan_at IS NULL)"
        " OR (traffic_cycle_anchor_at IS NOT NULL AND traffic_cycle_period_days IS NOT NULL"
        " AND traffic_cycle_period_days IN (1, 7, 30)"
        " AND traffic_cycle_next_at IS NOT NULL"
        " AND traffic_cycle_next_at >= traffic_cycle_anchor_at)",
    )
    op.create_index(
        "ix_subscriptions_traffic_cycle_due",
        "subscriptions",
        ["traffic_cycle_next_at"],
        postgresql_where=sa.text("traffic_cycle_next_at IS NOT NULL AND status <> 'DELETED'"),
    )
    op.create_table(
        "traffic_cycle_resets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("subscription_id", sa.Integer(), nullable=False),
        sa.Column("remnawave_user_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("failure_code", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_traffic_cycle_resets"),
        sa.ForeignKeyConstraint(
            ["subscription_id"],
            ["subscriptions.id"],
            ondelete="CASCADE",
            name="fk_traffic_cycle_resets_subscription_id_subscriptions",
        ),
        sa.UniqueConstraint("remnawave_user_id", "due_at", name="ux_traffic_cycle_reset_due"),
        sa.CheckConstraint(
            "state IN ('attempted', 'confirmed', 'applied', 'review')",
            name=op.f("ck_traffic_cycle_resets_traffic_cycle_reset_state"),
        ),
        sa.CheckConstraint(
            "state NOT IN ('confirmed', 'applied') OR confirmed_at IS NOT NULL",
            name=op.f("ck_traffic_cycle_resets_traffic_cycle_reset_confirmed"),
        ),
    )
    op.create_index(
        "ix_traffic_cycle_resets_subscription_id", "traffic_cycle_resets", ["subscription_id"]
    )
    op.create_index(
        "ux_traffic_cycle_reset_open",
        "traffic_cycle_resets",
        ["remnawave_user_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('attempted', 'confirmed', 'review')"),
    )


def downgrade() -> None:
    # Old code would allow the panel's calendar strategy to take over managed rows.
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM plans WHERE traffic_reset_by_core)
         OR EXISTS (SELECT 1 FROM subscriptions WHERE traffic_cycle_anchor_at IS NOT NULL)
         OR EXISTS (SELECT 1 FROM traffic_cycle_resets) THEN
        RAISE EXCEPTION 'Reconcile managed quota cycles before downgrading';
      END IF;
    END $$;""")
    op.drop_constraint(op.f("ck_plans_core_reset_strategy"), "plans", type_="check")
    op.drop_column("plans", "traffic_reset_by_core")
    op.drop_table("traffic_cycle_resets")
    op.drop_column("subscriptions", "grace_traffic_limit_bytes")
    op.drop_index("ix_subscriptions_traffic_cycle_due", table_name="subscriptions")
    op.drop_constraint(op.f("ck_subscriptions_traffic_cycle_grid"), "subscriptions", type_="check")
    for name in (
        "traffic_cycle_period_days",
        "traffic_cycle_scan_at",
        "traffic_cycle_last_reset_at",
        "traffic_cycle_next_at",
        "traffic_cycle_anchor_at",
    ):
        op.drop_column("subscriptions", name)
