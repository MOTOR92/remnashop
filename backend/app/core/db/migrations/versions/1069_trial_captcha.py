from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1069"
down_revision: Union[str, None] = "1068"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bot_requirements",
        sa.Column("trial_captcha_enabled", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column(
        "bot_requirements",
        sa.Column(
            "trial_captcha_mode",
            postgresql.ENUM("ALWAYS", "SURGE", name="captchamode", create_type=False),
            server_default="SURGE",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("bot_requirements", "trial_captcha_mode")
    op.drop_column("bot_requirements", "trial_captcha_enabled")
