"""Persist the independent LIMITED reserve claim and its immutable projection."""

from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1064"
down_revision: Union[str, None] = "1063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _claim_columns() -> tuple[sa.Column[Any], ...]:
    return (
        sa.Column("limited_grace_limit_bytes", sa.BigInteger(), nullable=True),
        sa.Column("traffic_grace_claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("traffic_grace_last_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("grace_traffic_squads", sa.ARRAY(sa.UUID()), nullable=True),
        sa.Column("grace_traffic_external_squad", sa.UUID(), nullable=True),
        sa.Column("grace_traffic_tag", sa.String(), nullable=True),
        sa.Column("grace_traffic_budget_mb", sa.Integer(), nullable=True),
        sa.Column("grace_traffic_paid_limit_bytes", sa.BigInteger(), nullable=True),
    )


def upgrade() -> None:
    op.add_column(
        "grace_settings",
        sa.Column(
            "traffic_grace_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    for column in _claim_columns():
        op.add_column("subscriptions", column)


def downgrade() -> None:
    # Old code interprets every non-null grace_until as expired-term grace.
    # A downgrade with active LIMITED claims is unsafe; restore them first.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM subscriptions WHERE limited_grace_limit_bytes IS NOT NULL) THEN
            RAISE EXCEPTION 'Finish LIMITED grace before downgrading';
          END IF;
        END $$;
    """)
    for column in reversed(_claim_columns()):
        op.drop_column("subscriptions", column.name)
    op.drop_column("grace_settings", "traffic_grace_enabled")
