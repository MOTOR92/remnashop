import math
from dataclasses import asdict, replace
from datetime import datetime
from html import escape
from typing import Final, Optional

from loguru import logger
from redis.asyncio import Redis

from app.core.actor import Actor
from app.core.config import AppConfig
from app.core.constants import (
    CUSTOMER_NOTIFICATION_BUY_CALLBACK,
    CUSTOMER_NOTIFICATION_CLOSE_CALLBACK,
    CUSTOMER_NOTIFICATION_MENU_CALLBACK,
    CUSTOMER_NOTIFICATION_RENEW_PREFIX,
    CUSTOMER_NOTIFICATION_REVOKE_SESSIONS_CALLBACK,
    ICON_ID_KEY_SUFFIX,
    ICON_KEY_SUFFIX,
    REDIS_KEY_PREFIX,
    TTL_1D,
    TTL_7D,
    TTL_15M,
)
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    Locale,
    PaymentOutcome,
    PurchaseChannel,
    SessionAudience,
    SubscriptionStatus,
)
from app.core.exceptions import NotFoundError, RetryableTaskError
from app.core.ports import BotSignals
from app.core.usecase import UseCase
from app.core.utils.telegram_text import (
    compose_button_text,
    premium_emoji_glyphs,
    premium_emoji_html,
)
from app.core.utils.time import datetime_now
from app.modules.account_merge import AccountsMergedEvent
from app.modules.cabinet_auth import CabinetNewDeviceSignInEvent
from app.modules.customer_notifications.dispatch import SendCustomerTelegramDispatch
from app.modules.customer_notifications.dto import NotifyCustomerDto
from app.modules.customer_notifications.links import customer_url
from app.modules.customer_notifications.metrics import CUSTOMER_NOTIFICATIONS
from app.modules.customer_notifications.render_args import (
    NAMES_PLAN,
    customer_render_args,
    shop_dates,
)
from app.modules.customer_notifications.repository import CustomerNotificationRepository
from app.modules.customer_notifications.routing import (
    CustomerChannel,
    channels_for,
    should_notify_customer,
)
from app.modules.customer_notifications.waitlist import PAYMENTS_RESTORED
from app.modules.email import SendEmailDispatch, load_email_brand, render_email
from app.modules.notifications import (
    BotTokenSource,
    NotificationRenderer,
    NotificationRendererFactory,
    NotificationRepository,
    PushMessage,
    WebPushSender,
    plan_summary_block,
    telegram_card,
)
from app.modules.plans import PlanRepository
from app.modules.promocodes import PromocodeDiscountExpiringEvent
from app.modules.recurring_payments import (
    RecurringDebitChecks,
    RecurringPaymentExhaustedEvent,
    RecurringPaymentFailedEvent,
    RecurringPaymentPausedEvent,
)
from app.modules.settings import SettingsRepository
from app.modules.subscriptions import (
    SubscriptionChangedEvent,
    SubscriptionDto,
    SubscriptionExpiredAgoEvent,
    SubscriptionExpiredEvent,
    SubscriptionExpiringEvent,
    SubscriptionExpiryDisableWarningEvent,
    SubscriptionGraceStartedEvent,
    SubscriptionGrantedEvent,
    SubscriptionNotConnectedEvent,
    SubscriptionPurchasedEvent,
    SubscriptionRenewedEvent,
    SubscriptionRepository,
    SubscriptionTrafficLimitedEvent,
    SubscriptionTrafficThresholdEvent,
    TorrentBlockerReportEvent,
    can_renew,
    current_plan_snapshots,
    next_traffic_reset,
)
from app.modules.transactions import (
    PaidOrderNotFulfilledEvent,
    TransactionRepository,
)
from app.modules.users import UserDto, UserRepository

# outlives the sweep's retries of one outbox row
_DEDUP_TTL_S: Final[int] = TTL_7D
# a lagging queue delivers reports of blocks already over; they must not all go out
_MIN_COOLDOWN_S: Final[int] = TTL_15M
# a long block an admin lifts early must not silence the next one for weeks
_MAX_COOLDOWN_S: Final[int] = TTL_1D
# a bot order shows these in the bot's own window instead of a Telegram text
_OUTCOMES: Final[dict[str, PaymentOutcome]] = {
    SubscriptionPurchasedEvent.__name__: PaymentOutcome.SUCCEEDED,
    SubscriptionChangedEvent.__name__: PaymentOutcome.SUCCEEDED,
    SubscriptionRenewedEvent.__name__: PaymentOutcome.SUCCEEDED,
    PaidOrderNotFulfilledEvent.__name__: PaymentOutcome.NOT_FULFILLED,
}

# a subscription running out gets a way to pay for more right under the message
_RENEWABLE: Final[frozenset[str]] = frozenset(
    event.__name__
    for event in (
        SubscriptionExpiringEvent,
        SubscriptionExpiredEvent,
        SubscriptionGraceStartedEvent,
        SubscriptionExpiryDisableWarningEvent,
        SubscriptionExpiredAgoEvent,
        SubscriptionTrafficLimitedEvent,
        RecurringPaymentFailedEvent,
        RecurringPaymentPausedEvent,
        RecurringPaymentExhaustedEvent,
    )
)
# the subscription page is where a customer connects a device
_CONNECT: Final[frozenset[str]] = frozenset(
    {
        SubscriptionPurchasedEvent.__name__,
        SubscriptionGrantedEvent.__name__,
        SubscriptionNotConnectedEvent.__name__,
    }
)
_SUPPORT: Final[frozenset[str]] = frozenset(
    {
        SubscriptionNotConnectedEvent.__name__,
        TorrentBlockerReportEvent.__name__,
        PaidOrderNotFulfilledEvent.__name__,
        RecurringPaymentFailedEvent.__name__,
        RecurringPaymentPausedEvent.__name__,
        RecurringPaymentExhaustedEvent.__name__,
        CabinetNewDeviceSignInEvent.__name__,
        AccountsMergedEvent.__name__,
    }
)
# a customer with a subscription may want to renew it rather than buy another: the menu offers both
_MENU: Final[frozenset[str]] = frozenset(
    {PromocodeDiscountExpiringEvent.__name__, PAYMENTS_RESTORED}
)
# a sign-in the customer doesn't recognize is one tap from being thrown out
_REVOKE_SESSIONS: Final[frozenset[str]] = frozenset({CabinetNewDeviceSignInEvent.__name__})
_SHOWS_PLAN: Final[frozenset[str]] = frozenset({SubscriptionChangedEvent.__name__})
# a trial is told to buy a subscription, not to renew it
_TRIAL_AWARE: Final[frozenset[str]] = _RENEWABLE | {SubscriptionTrafficThresholdEvent.__name__}


def _cooldown_s(until: Optional[str]) -> int:
    if until is None:
        return 0
    try:
        remaining = math.ceil((datetime.fromisoformat(until) - datetime_now()).total_seconds())
    except (TypeError, ValueError):
        return _MIN_COOLDOWN_S
    return min(max(remaining, _MIN_COOLDOWN_S), _MAX_COOLDOWN_S)


class NotifyCustomerUseCase(UseCase[NotifyCustomerDto, None]):
    required_permission = None

    def __init__(
        self,
        user_repository: UserRepository,
        settings_repository: SettingsRepository,
        transaction_repository: TransactionRepository,
        subscription_repository: SubscriptionRepository,
        plan_repository: PlanRepository,
        renderer_factory: NotificationRendererFactory,
        token_source: BotTokenSource,
        bot_signals: BotSignals,
        send_telegram: SendCustomerTelegramDispatch,
        send_email: SendEmailDispatch,
        feed_repository: CustomerNotificationRepository,
        notification_repository: NotificationRepository,
        web_push: WebPushSender,
        redis: Redis,
        config: AppConfig,
        uow: UnitOfWork,
        recurring_debit_checks: RecurringDebitChecks,
    ) -> None:
        self._user_repository = user_repository
        self._settings_repository = settings_repository
        self._transaction_repository = transaction_repository
        self._subscription_repository = subscription_repository
        self._plan_repository = plan_repository
        self._renderer_factory = renderer_factory
        self._token_source = token_source
        self._bot_signals = bot_signals
        self._send_telegram = send_telegram
        self._send_email = send_email
        self._feed_repository = feed_repository
        self._notification_repository = notification_repository
        self._web_push = web_push
        self._redis = redis
        self._config = config
        self._uow = uow
        self._recurring_debit_checks = recurring_debit_checks

    async def _execute(self, actor: Actor, data: NotifyCustomerDto) -> None:
        # the outbox row is already processed, so only a retry can save a failed run;
        # channels sent earlier are skipped by the dedup key
        try:
            await self._notify(data)
        except Exception as error:
            raise RetryableTaskError(str(error)) from error

    async def _renews_automatically(self, data: NotifyCustomerDto) -> bool:
        # "renew in advance" is wrong advice while auto-renewal will charge for it
        if data.event_type != SubscriptionExpiringEvent.__name__ or data.subscription_id is None:
            return False
        async with self._uow:
            return await self._recurring_debit_checks.will_renew(data.subscription_id)

    async def _notify(self, data: NotifyCustomerDto) -> None:
        if not should_notify_customer(data.event_type, data.args):
            return
        async with self._uow:
            user = await self._user_repository.find_by_id(data.user_id)
        if (
            user is None
            or user.is_blocked
            or user.deleted_at is not None
            or await self._renews_automatically(data)
        ):
            return
        if data.event_type in _TRIAL_AWARE and data.subscription_id is not None:
            with_subscription = await self._with_subscription_args(data, data.subscription_id)
            if with_subscription is None:
                return
            data = with_subscription
        if data.event_type in NAMES_PLAN:
            data = await self._with_plan_name(data, user.language)
        async with self._uow:
            zone = (await self._settings_repository.get_shop_settings()).zone
        data = replace(data, args=shop_dates(data.args, zone))
        renderer = await self._renderer_factory.build()
        title, body = renderer.render(
            user.language,
            f"Customer{data.event_type}",
            customer_render_args(data.args, user.language, data.event_type),
        )
        if not body:
            logger.error(f"No customer notification text for {data.event_type}")
            return
        # taken before the channels: the feed row obeys it too; a requeue after
        # Telegram refused already holds the slot
        cooldown_s = 0 if data.telegram_refused else _cooldown_s(data.cooldown_until)
        cooldown_key = f"{REDIS_KEY_PREFIX}customer_cooldown:{data.event_type}:{user.id}"
        if cooldown_s > 0 and not await self._redis.set(cooldown_key, "1", nx=True, ex=cooldown_s):
            return
        try:
            await self._send(data, user, renderer, title, body)
        except Exception:
            # the retry must not find its own cooldown and give up
            if cooldown_s > 0:
                await self._redis.delete(cooldown_key)
            raise

    async def _send(
        self,
        data: NotifyCustomerDto,
        user: UserDto,
        renderer: NotificationRenderer,
        title: str,
        body: str,
    ) -> None:
        # the bell shows every event, even to a customer we cannot reach
        async with self._uow:
            await self._feed_repository.add(
                user_id=user.id,
                outbox_id=data.outbox_id,
                event_type=data.event_type,
                args=data.args,
                subscription_id=data.subscription_id,
            )
            has_push = bool(
                await self._notification_repository.list_push_subscriptions(
                    user.id, SessionAudience.CABINET
                )
            )
        token, _ = await self._token_source.get_bot_token()
        channels = channels_for(
            data.event_type,
            telegram_id=user.telegram_id if token and not user.is_bot_blocked else None,
            # a mailbox that refused us for good is skipped until the address is proven again
            email=user.email if user.email_undeliverable_at is None else None,
        )
        # push adds to Telegram/email, it never replaces them
        if has_push:
            channels.append(CustomerChannel.PUSH)
        if not channels:
            logger.info(f"No channel to notify {user.log} about {data.event_type}")
            return
        first_error: Optional[Exception] = None
        for channel in channels:
            # one outbox event can notify many customers (the payment waitlist)
            key = f"{REDIS_KEY_PREFIX}customer_notified:{data.outbox_id}:{user.id}:{channel}"
            if not await self._redis.set(key, "1", nx=True, ex=_DEDUP_TTL_S):
                continue
            try:
                result = await self._deliver(data, channel, user, renderer, title, body)
            except Exception as error:
                # a lost mark would silence this channel for the whole TTL
                await self._redis.delete(key)
                first_error = first_error or error
                continue
            CUSTOMER_NOTIFICATIONS.labels(channel=channel.value, result=result).inc()
        if first_error is not None:
            raise first_error

    async def _deliver(
        self,
        data: NotifyCustomerDto,
        channel: CustomerChannel,
        user: UserDto,
        renderer: NotificationRenderer,
        title: str,
        body: str,
    ) -> str:
        if channel is CustomerChannel.TELEGRAM and await self._show_window(data, user):
            return "window"
        await self._queue(data, channel, user, renderer, title, body)
        return "queued"

    async def _show_window(self, data: NotifyCustomerDto, user: UserDto) -> bool:
        outcome = _OUTCOMES.get(data.event_type)
        if data.payment_key is None or outcome is None or user.telegram_id is None:
            return False
        async with self._uow:
            order = await self._transaction_repository.find_by_idempotency_key(data.payment_key)
        if order is None or order.channel is not PurchaseChannel.BOT:
            return False
        # no bot process listening: the text is the fallback
        return await self._bot_signals.payment_outcome(user.telegram_id, order.id, outcome) > 0

    async def _with_plan_name(self, data: NotifyCustomerDto, locale: Locale) -> NotifyCustomerDto:
        # the event carries the plan id only; stored with the feed row for the bell, in the
        # language the customer had when it came
        if data.subscription_id is None:
            return data
        subscription = await self._find_subscription(data.subscription_id)
        if subscription is None:
            return data
        async with self._uow:
            (snapshot,) = await current_plan_snapshots(
                [subscription.plan_snapshot], self._plan_repository
            )
        name = snapshot.display_name(locale)
        return replace(data, args={**data.args, "plan_name": name})

    async def _queue(
        self,
        data: NotifyCustomerDto,
        channel: CustomerChannel,
        user: UserDto,
        renderer: NotificationRenderer,
        title: str,
        body: str,
    ) -> None:
        if channel is CustomerChannel.TELEGRAM:
            args = customer_render_args(data.args, user.language, data.event_type)
            emoji = renderer.emoji(user.language, f"Customer{data.event_type}", args) or "🔔"
            subscription = (
                await self._find_subscription(data.subscription_id)
                if data.subscription_id is not None
                else None
            )
            blocks = (
                [plan_summary_block(renderer, user.language, subscription)]
                if subscription is not None and data.event_type in _SHOWS_PLAN
                else []
            )
            text = (
                # a one-line notice, like the bot's own "payments are off"
                premium_emoji_html(f"<i>{escape(f'{emoji} {body}')}</i>")
                if data.event_type == PAYMENTS_RESTORED
                else telegram_card(title, body, emoji=emoji, blocks=blocks)
            )
            await self._send_telegram.kiq(
                user_id=user.id,
                text=text,
                buttons=await self._telegram_buttons(data, user, renderer, subscription),
                notification=asdict(data),
                html=True,
            )
            return
        if channel is CustomerChannel.PUSH:
            # already in the worker: per-device failures are swallowed by the sender
            await self._web_push.send(
                user.id,
                PushMessage(
                    title=title,
                    body=body,
                    url=customer_url(data.event_type, data.subscription_id, data.args),
                    tag=data.event_type,
                ),
                SessionAudience.CABINET,
            )
            return
        assert user.email is not None
        async with self._uow:
            brand = await load_email_brand(self._settings_repository)
        text, html = render_email(
            brand=brand.brand,
            color=brand.color,
            has_logo=brand.has_logo,
            title=title,
            body=body,
            cabinet_url=_cabinet_link(
                self._config.cabinet.url,
                customer_url(data.event_type, data.subscription_id, data.args),
            ),
            button=renderer.text(user.language, "ntf-customer-open-cabinet"),
        )
        await self._send_email.kiq(
            to=user.email, subject=premium_emoji_glyphs(title), text=text, html=html
        )

    async def _telegram_buttons(
        self,
        data: NotifyCustomerDto,
        user: UserDto,
        renderer: NotificationRenderer,
        subscription: Optional[SubscriptionDto],
    ) -> list[dict[str, str]]:
        # (label key, "callback_data" or "url", value)
        buttons: list[tuple[str, str, str]] = []
        # the traffic warning offers it only where its text does
        renewable = data.event_type in _RENEWABLE or (
            data.event_type == SubscriptionTrafficThresholdEvent.__name__
            and (data.args.get("is_trial") == "yes" or data.args.get("can_renew") == "yes")
        )
        if renewable and data.subscription_id is not None:
            # a trial isn't renewed: a purchase replaces it and keeps its link
            if subscription is not None and subscription.is_trial:
                buttons.append(
                    (
                        "btn-customer-notification.buy",
                        "callback_data",
                        CUSTOMER_NOTIFICATION_BUY_CALLBACK,
                    )
                )
            else:
                buttons.append(
                    (
                        "btn-customer-notification.renew",
                        "callback_data",
                        f"{CUSTOMER_NOTIFICATION_RENEW_PREFIX}{data.subscription_id}",
                    )
                )
        if data.event_type in _REVOKE_SESSIONS:
            buttons.append(
                (
                    "btn-customer-notification.revoke-sessions",
                    "callback_data",
                    CUSTOMER_NOTIFICATION_REVOKE_SESSIONS_CALLBACK,
                )
            )
        if data.event_type in _MENU:
            buttons.append(
                (
                    "btn-customer-notification.menu",
                    "callback_data",
                    CUSTOMER_NOTIFICATION_MENU_CALLBACK,
                )
            )
        if data.event_type in _CONNECT and subscription is not None and subscription.url:
            buttons.append(("btn-customer-notification.connect", "url", subscription.url))
        if data.event_type in _SUPPORT:
            async with self._uow:
                support = (await self._settings_repository.get_shop_settings()).support_link
            if support:
                buttons.append(("btn-customer-notification.support", "url", support))
        buttons.append(
            (
                "btn-customer-notification.close",
                "callback_data",
                CUSTOMER_NOTIFICATION_CLOSE_CALLBACK,
            )
        )
        return [
            button
            for key, kind, value in buttons
            if (button := _telegram_button(renderer, user.language, key, kind, value))
        ]

    async def _with_subscription_args(
        self, data: NotifyCustomerDto, subscription_id: int
    ) -> Optional[NotifyCustomerDto]:
        """None when the event no longer applies to the subscription."""
        subscription = await self._find_subscription(subscription_id)
        # stored with the feed row, the bell renders it again later
        args = {**data.args, "is_trial": "yes" if subscription and subscription.is_trial else "no"}
        if data.event_type == SubscriptionTrafficLimitedEvent.__name__ and subscription:
            args["traffic_strategy"] = (
                "MANAGED"
                if subscription.managed_traffic_cycle
                else subscription.traffic_limit_strategy.value
            )
            reset = (
                subscription.traffic_reset_at
                if subscription.managed_traffic_cycle
                else next_traffic_reset(
                    subscription.traffic_limit_strategy,
                    subscription.panel_created_at,
                    datetime_now(),
                )
            )
            args["reset_at"] = reset.isoformat() if reset is not None else "none"
        if data.event_type == SubscriptionExpiryDisableWarningEvent.__name__ and (
            # renewed or switched off since: nothing left to warn about
            subscription is None or subscription.status is not SubscriptionStatus.EXPIRED
        ):
            return None
        if data.event_type == SubscriptionTrafficThresholdEvent.__name__:
            # limited, expired or gone since the panel sent it: nothing left to warn about
            if subscription is None or subscription.status is not SubscriptionStatus.ACTIVE:
                return None
            args |= await self._traffic_threshold_args(subscription)
        return replace(data, args=args)

    async def _traffic_threshold_args(self, subscription: SubscriptionDto) -> dict[str, str]:
        anchor = subscription.panel_created_at
        reset = (
            subscription.traffic_reset_at
            if subscription.managed_traffic_cycle
            else next_traffic_reset(subscription.traffic_limit_strategy, anchor, datetime_now())
        )
        # Native renewals reset traffic; a managed renewal only extends the paid term.
        plan = None
        if not subscription.is_trial and not subscription.is_unlimited:
            async with self._uow:
                try:
                    plan = await self._plan_repository.get_by_id(subscription.plan_snapshot.plan_id)
                except NotFoundError:
                    plan = None
        return {
            "reset_date": reset.isoformat() if reset is not None else "none",
            "can_renew": "yes"
            if (not subscription.managed_traffic_cycle and can_renew(subscription, plan))
            else "no",
        }

    async def _find_subscription(self, subscription_id: int) -> Optional[SubscriptionDto]:
        async with self._uow:
            try:
                return await self._subscription_repository.get_by_id(subscription_id)
            except NotFoundError:
                return None


def _cabinet_link(cabinet: str, path: str) -> Optional[str]:
    # the same place the push and the feed open
    return f"{cabinet}{path}" if cabinet else None


def _telegram_button(
    renderer: NotificationRenderer, locale: Locale, key: str, kind: str, value: str
) -> Optional[dict[str, str]]:
    icon = renderer.text(locale, f"{key}{ICON_KEY_SUFFIX}")
    icon_id = renderer.text(locale, f"{key}{ICON_ID_KEY_SUFFIX}")
    text, icon_custom_emoji_id = compose_button_text(
        renderer.text(locale, key) or "",
        (icon or "").strip() or None,
        (icon_id or "").strip() or None,
    )
    # Telegram refuses the whole message over one empty label
    if not text:
        return None
    button = {"text": text, kind: value}
    if icon_custom_emoji_id:
        button["icon_custom_emoji_id"] = icon_custom_emoji_id
    return button
