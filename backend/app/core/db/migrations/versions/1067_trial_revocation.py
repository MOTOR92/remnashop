from typing import Optional, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1067"
down_revision: Optional[str] = "1066"
branch_labels: Optional[Union[str, Sequence[str]]] = None
depends_on: Optional[Union[str, Sequence[str]]] = None


def upgrade() -> None:
    op.add_column(
        "bot_requirements",
        sa.Column(
            "revoke_trial_on_channel_leave", sa.Boolean(), server_default="false", nullable=False
        ),
    )
    op.add_column(
        "bot_requirements",
        sa.Column(
            "revoke_trial_on_bot_block", sa.Boolean(), server_default="false", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("bot_requirements", "revoke_trial_on_bot_block")
    op.drop_column("bot_requirements", "revoke_trial_on_channel_leave")
