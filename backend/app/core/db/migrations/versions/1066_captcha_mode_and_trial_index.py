from typing import Final, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1066"
down_revision: Union[str, None] = "1065"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CAPTCHA_MODE: Final[sa.Enum] = sa.Enum("ALWAYS", "SURGE", name="captchamode")


def upgrade() -> None:
    _CAPTCHA_MODE.create(op.get_bind())
    op.add_column(
        "cabinet_auth_settings",
        sa.Column("captcha_mode", _CAPTCHA_MODE, server_default="ALWAYS", nullable=False),
    )
    op.create_index(
        "ix_subscriptions_trial_created_at",
        "subscriptions",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("is_trial"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_subscriptions_trial_created_at",
        table_name="subscriptions",
        postgresql_where=sa.text("is_trial"),
    )
    op.drop_column("cabinet_auth_settings", "captcha_mode")
    _CAPTCHA_MODE.drop(op.get_bind())
