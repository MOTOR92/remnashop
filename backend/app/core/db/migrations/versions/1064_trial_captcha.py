from typing import Optional, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1064"
down_revision: Optional[str] = "1063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bot_requirements",
        sa.Column("trial_captcha_enabled", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("bot_requirements", "trial_captcha_enabled")
