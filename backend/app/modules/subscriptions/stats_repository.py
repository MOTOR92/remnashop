from datetime import datetime, timezone
from decimal import Decimal
from typing import Final, Optional

from sqlalchemy import ColumnElement, Integer, Numeric, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import ZERO_AMOUNT
from app.core.db.filters import expired_subscription, in_ids
from app.core.db.models.subscription import Subscription
from app.core.dto import RecentCountsDto
from app.core.enums import Currency, SubscriptionStatus
from app.modules.subscriptions.domain import OWNED_STATUSES
from app.modules.subscriptions.dto import LiveSubscriptionDto, SubscriptionOverviewCountsDto
from app.modules.subscriptions.paid import is_paid_subscription
from app.modules.subscriptions.unlimited import UNLIMITED_EXPIRE_YEAR

_DEFAULT_TRIAL_DAYS: Final[int] = 7
_PAYING_STATUSES: Final[tuple[SubscriptionStatus, ...]] = (
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.LIMITED,
)


class SubscriptionStatsRepository:
    """Aggregates over subscriptions for overview, analytics and backups."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def overview_counts(
        self, expiring_from: datetime, expiring_to: datetime
    ) -> SubscriptionOverviewCountsDto:
        status = Subscription.status
        row = (
            await self.session.execute(
                select(
                    func.count().filter(status == SubscriptionStatus.ACTIVE),
                    func.count().filter(status == SubscriptionStatus.LIMITED),
                    # the expiry rule's switch-off counts with the expired, as the filters do
                    func.count().filter(expired_subscription()),
                    func.count().filter(
                        status == SubscriptionStatus.DISABLED,
                        Subscription.expiry_disabled_at.is_(None),
                    ),
                    func.count().filter(
                        status.in_(OWNED_STATUSES),
                        Subscription.expire_at >= expiring_from,
                        Subscription.expire_at < expiring_to,
                    ),
                    # every non-trial ACTIVE row, paid or not: the status rows add up
                    # to the total; count_paying is the paid count
                    func.count().filter(
                        status == SubscriptionStatus.ACTIVE, Subscription.is_trial.is_(False)
                    ),
                    func.count().filter(
                        status == SubscriptionStatus.ACTIVE, Subscription.is_trial.is_(True)
                    ),
                ).where(status != SubscriptionStatus.DELETED)
            )
        ).one()
        return SubscriptionOverviewCountsDto(
            active=row[0],
            limited=row[1],
            expired=row[2],
            disabled=row[3],
            expiring=row[4],
            paid_active=row[5],
            active_trials=row[6],
        )

    async def count_paying(self, *, status: Optional[SubscriptionStatus] = None) -> int:
        statuses = (status,) if status is not None else _PAYING_STATUSES
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(Subscription.status.in_(statuses), is_paid_subscription())
            )
            or 0
        )

    async def count_paying_never_connected(self) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(
                    Subscription.status.in_(_PAYING_STATUSES),
                    is_paid_subscription(),
                    Subscription.first_connected_at.is_(None),
                )
            )
            or 0
        )

    async def count_active_trials(self) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(
                    Subscription.status == SubscriptionStatus.ACTIVE,
                    Subscription.is_trial.is_(True),
                )
            )
            or 0
        )

    async def count_expiring_paid(
        self, now: datetime, until: datetime, urgent_until: datetime
    ) -> tuple[int, int]:
        # (expiring before until, of them before urgent_until)
        total, urgent = (
            await self.session.execute(
                select(
                    func.count(), func.count().filter(Subscription.expire_at < urgent_until)
                ).where(
                    Subscription.status.in_(_PAYING_STATUSES),
                    is_paid_subscription(),
                    Subscription.expire_at >= now,
                    Subscription.expire_at < until,
                )
            )
        ).one()
        return int(total), int(urgent)

    async def sum_active_mrr_by_currency(self) -> dict[Currency, Decimal]:
        currency_col = Subscription.plan_snapshot["currency"].astext
        price_col = Subscription.plan_snapshot["price_paid"].astext.cast(Numeric)
        duration_col = Subscription.plan_snapshot["duration_days"].astext.cast(Numeric)
        stmt = (
            select(currency_col, func.sum(price_col / duration_col * 30))
            .where(
                Subscription.status.in_(_PAYING_STATUSES),
                # a row paid only through its segments has 0 here: the filter adds nothing
                Subscription.is_trial.is_(False),
                duration_col > 0,
                # renewed into unlimited, the snapshot still holds the finite term
                Subscription.expire_at < datetime(UNLIMITED_EXPIRE_YEAR, 1, 1, tzinfo=timezone.utc),
            )
            .group_by(currency_col)
        )
        rows = (await self.session.execute(stmt)).tuples()
        return {Currency(currency): amount for currency, amount in rows.all()}

    async def list_user_ids_connected(self, user_ids: list[int]) -> set[int]:
        if not user_ids:
            return set()
        connected: set[int] = set()
        stmt = select(Subscription.user_id.distinct()).where(
            in_ids(Subscription.user_id, user_ids),
            Subscription.first_connected_at.is_not(None),
        )
        connected.update((await self.session.execute(stmt)).scalars().all())
        return connected

    async def list_user_ids_with_trial(self, user_ids: list[int]) -> set[int]:
        if not user_ids:
            return set()
        trial_users: set[int] = set()
        stmt = select(Subscription.user_id.distinct()).where(
            in_ids(Subscription.user_id, user_ids),
            Subscription.is_trial.is_(True),
        )
        result = await self.session.execute(stmt)
        trial_users.update(result.scalars().all())
        return trial_users

    async def count_trials_started(
        self, baseline_from: datetime, recent_from: datetime
    ) -> RecentCountsDto:
        row = (
            await self.session.execute(
                select(
                    func.count().filter(Subscription.created_at >= recent_from),
                    func.count().filter(Subscription.created_at < recent_from),
                ).where(Subscription.is_trial.is_(True), Subscription.created_at >= baseline_from)
            )
        ).one()
        return RecentCountsDto(recent=row[0], baseline=row[1])

    async def list_trials_started(
        self, start: datetime, end: datetime
    ) -> list[tuple[int, datetime, int]]:
        duration = func.coalesce(
            Subscription.plan_snapshot["duration_days"].astext.cast(Integer), _DEFAULT_TRIAL_DAYS
        )
        stmt = select(Subscription.user_id, Subscription.created_at, duration).where(
            Subscription.is_trial.is_(True),
            Subscription.created_at >= start,
            Subscription.created_at < end,
        )
        return list((await self.session.execute(stmt)).tuples().all())

    async def list_live(
        self,
        *,
        expiring_from: Optional[datetime] = None,
        expiring_before: Optional[datetime] = None,
    ) -> list[LiveSubscriptionDto]:
        snapshot = Subscription.plan_snapshot
        window: list[ColumnElement[bool]] = []
        if expiring_from is not None:
            window.append(Subscription.expire_at >= expiring_from)
        if expiring_before is not None:
            window.append(Subscription.expire_at < expiring_before)
        stmt = select(
            Subscription.user_id,
            Subscription.is_trial,
            is_paid_subscription(),
            Subscription.status,
            Subscription.expire_at,
            snapshot["name"].astext,
            snapshot["price_paid"].astext.cast(Numeric),
            snapshot["currency"].astext,
            func.coalesce(snapshot["duration_days"].astext.cast(Integer), 0),
        ).where(Subscription.status.in_(_PAYING_STATUSES), *window)
        rows = (await self.session.execute(stmt)).tuples().all()
        return [
            LiveSubscriptionDto(
                user_id=user_id,
                is_trial=is_trial,
                is_paid=is_paid,
                status=status,
                expire_at=expire_at,
                plan_name=name or "",
                price_paid=price or ZERO_AMOUNT,
                currency=Currency(currency),
                duration_days=duration,
            )
            for (
                user_id,
                is_trial,
                is_paid,
                status,
                expire_at,
                name,
                price,
                currency,
                duration,
            ) in rows
        ]
