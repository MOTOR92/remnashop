from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1065"
down_revision: Union[str, None] = "1064"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_currency_rates_min_amount_nonneg"), "currency_rates", type_="check")
    op.drop_column("currency_rates", "min_amount")


def downgrade() -> None:
    op.add_column(
        "currency_rates",
        sa.Column(
            "min_amount", sa.Numeric(precision=10, scale=2), server_default="0", nullable=False
        ),
    )
    # the seeded floors: the dashboard never let a shop change them
    op.execute(
        "UPDATE currency_rates SET min_amount = CASE currency "
        "WHEN 'USD' THEN 0.01 WHEN 'RUB' THEN 10 WHEN 'XTR' THEN 1 ELSE 0 END"
    )
    op.alter_column("currency_rates", "min_amount", server_default=None)
    op.create_check_constraint(
        op.f("ck_currency_rates_min_amount_nonneg"), "currency_rates", "min_amount >= 0"
    )
