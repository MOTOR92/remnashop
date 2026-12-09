from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1066"
down_revision: Union[str, None] = "1065"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "renewal_pin_resolutions",
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("subscription_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("panel_id", sa.Integer(), nullable=False),
        sa.Column("order_status", sa.String(), nullable=False),
        sa.Column("pinned_expire_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pinned_added_days", sa.Integer(), nullable=True),
        sa.Column("paid_expire_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("panel_expire_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("panel_expire_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("panel_status_after", sa.String(), nullable=False),
        sa.Column("observed_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_before", sa.BigInteger(), nullable=False),
        sa.Column("used_after", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("order_id", "claimed_at", name="pk_renewal_pin_resolutions"),
        sa.CheckConstraint(
            "order_status IN ('REFUNDED', 'CANCELED', 'FAILED')",
            name=op.f("ck_renewal_pin_resolutions_terminal_order"),
        ),
        sa.CheckConstraint(
            "action IN ('verify', 'restore_expiry', 'disable_expired')",
            name=op.f("ck_renewal_pin_resolutions_action"),
        ),
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM renewal_pin_resolutions) THEN
        RAISE EXCEPTION 'Preserve resolved renewal claims before downgrading';
      END IF;
    END $$;""")
    op.drop_table("renewal_pin_resolutions")
