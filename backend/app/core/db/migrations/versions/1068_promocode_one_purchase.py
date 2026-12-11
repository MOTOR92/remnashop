from typing import Final, Sequence, Union

from alembic import op

revision: str = "1068"
down_revision: Union[str, None] = "1067"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PREVIOUS_LABELS: Final[tuple[str, ...]] = ("ALL", "NEW", "EXISTING", "INVITED", "ALLOWED")


def upgrade() -> None:
    op.execute("ALTER TYPE promocodeavailability ADD VALUE IF NOT EXISTS 'ONE_PURCHASE'")


# Postgres can't drop an enum label: the type is rebuilt without it. A code that used
# it is switched off first, so it doesn't open to everyone once the restriction is gone.
def downgrade() -> None:
    op.execute(
        "UPDATE promocodes SET is_active = false, availability = 'ALL' "
        "WHERE availability = 'ONE_PURCHASE'"
    )
    op.execute("ALTER TYPE promocodeavailability RENAME TO promocodeavailability_old")
    labels = ", ".join(f"'{label}'" for label in _PREVIOUS_LABELS)
    op.execute(f"CREATE TYPE promocodeavailability AS ENUM ({labels})")
    op.execute(
        "ALTER TABLE promocodes ALTER COLUMN availability "
        "TYPE promocodeavailability USING availability::text::promocodeavailability"
    )
    op.execute("DROP TYPE promocodeavailability_old")
