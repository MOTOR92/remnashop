from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.enums import TrafficLimitStrategy, UserStatus
from remnapy.models import UpdateUserRequestDto, UpdateUserResponseDto

from app.core.actor import Actor
from app.core.constants import ZERO_AMOUNT
from app.core.db.uow import UnitOfWork
from app.core.enums import CreditSegmentKind, SubscriptionStatus
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.core.ports import EventPublisher
from app.core.utils.time import datetime_now
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.change_credit import ChangeCreditCalculator
from app.modules.subscriptions.domain import SupersededError
from app.modules.subscriptions.dto import PlanSnapshot, PurchaseSubscriptionDto, SubscriptionDto
from app.modules.subscriptions.eligibility import get_owned_target
from app.modules.subscriptions.events import SubscriptionChangedEvent
from app.modules.subscriptions.idempotency_repository import PurchaseIdempotencyRepository
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import (
    configure_for_plan,
    panel_update,
    reset_traffic_if_paid,
    restore,
    restore_expiry_switch_off,
    revert_panel_to_owner,
    subscription_row,
)
from app.modules.subscriptions.ports import RecurringPaymentCloser
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.traffic_grid import assert_cycle_purchase_compatible
from app.modules.subscriptions.unlimited import expiry_after, term_anchor, term_days


class _TargetMovedError(Exception):
    """The target moved after its panel user was configured from it: a renewal
    shifted expire_at (the credit is stale), or an addon grant pushed its own
    limits over this change's."""

    def __init__(self, current: SubscriptionDto, *, switched_on: bool) -> None:
        self.current = current
        # turned on what the expiry rule switched off: the give-up switches it back off
        self.switched_on = switched_on


@dataclass(frozen=True, kw_only=True)
class _NewTerm:
    starts_at: datetime
    # where the new plan's own term ends; the carried credit runs on to expire_at
    term_end: datetime
    expire_at: datetime
    carried: Decimal = ZERO_AMOUNT
    credit_days: int = 0
    anchor_day: Optional[int] = None
    # the new term's own days, for the event; the credit came from the old one
    own_days: int = 0


class ChangePurchase:
    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        idempotency_repository: PurchaseIdempotencyRepository,
        remnawave_sdk: RemnawaveSDK,
        uow: UnitOfWork,
        event_publisher: EventPublisher,
        recurring_closer: RecurringPaymentCloser,
        change_credit_calculator: ChangeCreditCalculator,
        lifecycle_service: SubscriptionLifecycleService,
        settings_repository: SettingsRepository,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._idempotency = idempotency_repository
        self._remnawave_sdk = remnawave_sdk
        self._uow = uow
        self._event_publisher = event_publisher
        self._recurring_closer = recurring_closer
        self._change_credit_calculator = change_credit_calculator
        self._lifecycle_service = lifecycle_service
        self._settings_repository = settings_repository

    async def run(self, actor: Actor, data: PurchaseSubscriptionDto) -> SubscriptionDto:
        if data.target_subscription_id is None:
            raise ValidationError(
                "target_subscription_id is required for a CHANGE",
                code=ErrorCode.TARGET_SUBSCRIPTION_REQUIRED,
            )
        if data.duration_days < 0:
            raise ValidationError(
                "duration_days can't be negative", code=ErrorCode.DURATION_NOT_POSITIVE
            )
        # the retry's update_user overwrites the stale expire_at the first one set
        with suppress(_TargetMovedError):
            return await self._attempt(actor, data, data.target_subscription_id)
        try:
            return await self._attempt(actor, data, data.target_subscription_id)
        except _TargetMovedError as moved:
            with suppress(Exception):
                await self._remnawave_sdk.users.update_user(await self._restore(moved.current))
            if moved.switched_on:
                await restore_expiry_switch_off(
                    self._remnawave_sdk,
                    self._subscription_repository,
                    self._lifecycle_service,
                    self._uow,
                    moved.current,
                )
            raise SupersededError(
                "Subscription kept changing while this request was in flight",
                code=ErrorCode.PURCHASE_SUPERSEDED,
            ) from None

    async def _attempt(
        self, actor: Actor, data: PurchaseSubscriptionDto, target_id: int
    ) -> SubscriptionDto:
        async with self._uow:
            old = await get_owned_target(self._subscription_repository, target_id, data.user_id)
            if old.status is SubscriptionStatus.DELETED:
                raise ValidationError(
                    "Cannot change a deleted subscription", code=ErrorCode.SUBSCRIPTION_DELETED
                )

        data = _cycle_change_data(old, data)
        term = await self._new_term(old, data)
        plan, final_expire_at, credit_days = data.plan_snapshot, term.expire_at, term.credit_days

        # keeps old's panel user (same id, same subscription_url the client
        # already has) and changes only the plan config (limits, squads,
        # expiry); the local row is replaced below
        panel_user = await self._remnawave_sdk.users.update_user(
            await self._plan_config(old, plan, final_expire_at)
        )

        try:
            async with self._uow:
                # a second plan change or a delete may have raced this one

                # Keep order/mandate/subscription locking consistent with the debit worker.
                await self._recurring_closer.close_for_plan_change(old.id)
                locked_old = await self._subscription_repository.get_by_id_for_update(old.id)
                if locked_old.status is SubscriptionStatus.DELETED:
                    raise SupersededError(
                        "Subscription was already changed or deleted while this request "
                        "was in flight",
                        code=ErrorCode.PURCHASE_SUPERSEDED,
                    )
                if (
                    locked_old.expire_at != old.expire_at
                    or locked_old.addon_entitlements != old.addon_entitlements
                ):
                    raise _TargetMovedError(locked_old, switched_on=old.disabled_by_expiry)
                panel_user = await self._past_switch_off(old, locked_old, panel_user)
                old_paid = await self._subscription_repository.is_paid(old.id)
                await self._subscription_repository.mark_deleted(old.id)
                updated = await self._subscription_repository.create(
                    subscription_row(
                        data,
                        panel_user,
                        expire_at=final_expire_at,
                        # an admin change can reach a disabled or expired panel user,
                        # which configure_for_plan leaves as it is
                        status=SubscriptionStatus(panel_user.status),
                        term_anchor_day=term.anchor_day,
                        replaced_paid=old_paid,
                        cycle_anchor_at=locked_old.traffic_cycle_anchor_at,
                        cycle_period_days=locked_old.traffic_cycle_period_days,
                        cycle_next_at=locked_old.traffic_cycle_next_at,
                        cycle_last_reset_at=locked_old.traffic_cycle_last_reset_at,
                    )
                )
                await self._record_credit(old, updated, data, term)
                if data.idempotency_key is not None:
                    await self._idempotency.link(data.idempotency_key, updated.id, data.claim_token)
                if data.publish_event:
                    await self._event_publisher.publish(
                        SubscriptionChangedEvent(
                            user=actor,
                            subscription_id=updated.id,
                            previous_subscription_id=old.id,
                            previous_plan_snapshot=old.plan_snapshot.to_json(),
                            payment_key=data.idempotency_key,
                            added_days=None if data.keep_expire_at else term.own_days,
                        )
                    )
        except SupersededError:
            # the row that replaced old owns the panel user now; give it its config back
            await revert_panel_to_owner(
                self._remnawave_sdk, self._subscription_repository, self._uow, old
            )
            raise
        except _TargetMovedError:
            raise
        except Exception:
            await self._revert_failed_change(old)
            raise

        if data.duration_days == 0 and old.is_unlimited and data.price_paid == ZERO_AMOUNT:
            # the credit paid for it all: switching back and forth mustn't buy a reset
            data = replace(data, reset_traffic=False)
        updated = await reset_traffic_if_paid(
            self._remnawave_sdk, self._lifecycle_service, self._uow, data, updated
        )

        logger.info(
            f"{actor.log} Changed subscription '{old.id}' to plan '{plan.plan_id}' "
            f"({credit_days}d credit applied)"
        )
        return updated

    async def _past_switch_off(
        self, old: SubscriptionDto, locked_old: SubscriptionDto, panel_user: UpdateUserResponseDto
    ) -> UpdateUserResponseDto:
        if not locked_old.disabled_by_expiry or old.disabled_by_expiry:
            return panel_user
        if panel_user.expire_at <= datetime_now():
            return panel_user
        # the expiry rule switched it off after the push above, and is done with this
        # expiry: on again before the new row is written from the panel's answer, under the
        # row lock so the two can't part
        return await self._remnawave_sdk.users.update_user(
            panel_update(id=old.remnawave_user_id, status=UserStatus.ACTIVE)
        )

    async def _revert_failed_change(self, old: SubscriptionDto) -> None:
        # no orphan: update_user changed old's own panel user. Best-effort
        # revert, so a DB failure doesn't leave the still-ACTIVE `old` on a
        # plan config nobody paid for, nor the rule's switch-off undone
        with suppress(Exception):
            await self._remnawave_sdk.users.update_user(await self._restore(old))
        if old.disabled_by_expiry:
            await restore_expiry_switch_off(
                self._remnawave_sdk,
                self._subscription_repository,
                self._lifecycle_service,
                self._uow,
                old,
            )

    async def _restore(self, row: SubscriptionDto) -> UpdateUserRequestDto:
        """The config a failed change puts back: the grace one while the row is in grace."""
        if row.grace_until is None:
            return restore(row)
        try:
            async with self._uow:
                grace = await self._settings_repository.get_grace_settings()
        except Exception:
            # the rollback may follow a database failure: the row's own config still
            # beats the new plan's
            logger.exception(f"Failed to read the grace settings to put back '{row.id}'")
            return restore(row)
        return restore(row, grace=grace)

    async def _plan_config(
        self, old: SubscriptionDto, plan: PlanSnapshot, expire_at: datetime
    ) -> UpdateUserRequestDto:
        # the expiry rule's switch-off ends with a change that gives it a term, as with a
        # renewal; an expired one too, as the rule may switch it off while this call is on
        # its way. One that keeps a past expiry stays off
        request = configure_for_plan(
            old.remnawave_user_id,
            plan,
            expire_at,
            enable=_turns_on(old, expire_at),
        )
        if old.managed_traffic_cycle:
            request = request.model_copy(
                update={"traffic_limit_strategy": TrafficLimitStrategy.NO_RESET}
            )
        if old.grace_until is None:
            return request
        async with self._uow:
            grace = await self._settings_repository.get_grace_settings()
        if not grace.internal_squads:
            return request
        # left out, a plan without squads would keep the grace ones
        return request.model_copy(update={"active_internal_squads": plan.internal_squads})

    async def _new_term(self, old: SubscriptionDto, data: PurchaseSubscriptionDto) -> _NewTerm:
        """The new row's expiry, what it carries over from the old one and the day of
        the month its terms land on."""
        now = datetime_now()
        if data.keep_expire_at:
            return _NewTerm(
                starts_at=now,
                term_end=old.expire_at,
                expire_at=old.expire_at,
                anchor_day=old.term_anchor_day,
            )
        if data.duration_days == 0:
            unlimited = expiry_after(now, 0, exact_days=True)
            # checkout took what an unlimited one was paid off the price; carried
            # on, so the next change to unlimited credits all of it again
            carried = data.change_credit
            if carried is None:
                carried = await self._change_credit_calculator.unlimited_credit(old, data.currency)
            return _NewTerm(starts_at=now, term_end=unlimited, expire_at=unlimited, carried=carried)
        # depends on `old` alone, so the panel gets the final expire_at on the first call
        credit, credit_days = await self._change_credit_calculator.credit(
            old,
            currency=data.currency,
            list_price=data.base_price if data.base_price is not None else data.price_paid,
            duration_days=data.duration_days,
            now=now,
        )
        term_end = expiry_after(now, data.duration_days, exact_days=data.exact_days)
        return _NewTerm(
            starts_at=now,
            term_end=term_end,
            expire_at=term_end + timedelta(days=credit_days),
            carried=credit if credit_days > 0 else ZERO_AMOUNT,
            credit_days=credit_days,
            # credited days push the end off the calendar date; it anchors itself
            anchor_day=(
                term_anchor(now, data.duration_days, exact_days=data.exact_days)
                if credit_days == 0
                else None
            ),
            own_days=term_days(now, term_end, data.duration_days),
        )

    async def _record_credit(
        self,
        old: SubscriptionDto,
        new: SubscriptionDto,
        data: PurchaseSubscriptionDto,
        term: _NewTerm,
    ) -> None:
        """The new row's segments: its own term, then what it carries from the old row
        at the end of it."""
        if data.keep_expire_at:
            # the term didn't change, so neither did the money paid for it
            await self._lifecycle_service.carry_credit(old.id, new.id)
            return
        # an admin's change leaves the counter running from the reset before
        reset_at, pace = (
            (None, Decimal(1))
            if data.reset_traffic
            else await self._lifecycle_service.last_traffic_reset(old.id, term.starts_at)
        )
        await self._lifecycle_service.add_term(
            new.id,
            starts_at=term.starts_at,
            expire_at=term.term_end,
            paid=data.price_paid,
            currency=data.currency,
            payment_key=data.idempotency_key,
            traffic_reset_at=reset_at,
            traffic_pace=pace,
        )
        if term.carried > 0:
            await self._lifecycle_service.add_term(
                new.id,
                starts_at=term.term_end,
                expire_at=term.expire_at,
                paid=term.carried,
                currency=data.currency,
                payment_key=None,
                kind=CreditSegmentKind.CARRIED,
            )


def _cycle_change_data(
    old: SubscriptionDto, data: PurchaseSubscriptionDto
) -> PurchaseSubscriptionDto:
    assert_cycle_purchase_compatible(old, data.plan_snapshot, renewal=False, now=datetime_now())
    if not old.managed_traffic_cycle:
        return data
    if data.duration_days <= 0 and not data.keep_expire_at:
        raise ValidationError(
            "Core reset cannot change to an unlimited term", code=ErrorCode.PLAN_NOT_AVAILABLE
        )
    return replace(data, exact_days=True, reset_traffic=False)


def _turns_on(old: SubscriptionDto, expire_at: datetime) -> bool:
    return (
        old.disabled_by_expiry or old.status is SubscriptionStatus.EXPIRED
    ) and expire_at > datetime_now()
