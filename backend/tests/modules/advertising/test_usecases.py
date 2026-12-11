from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.ad_link_attribution import AdLinkAttribution
from app.core.db.models.transaction import Transaction
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    AdLinkChannel,
    Currency,
    DiscountSource,
    Locale,
    PaymentGatewayType,
    PromocodeRewardType,
    PurchaseChannel,
    PurchaseType,
    Role,
    RoundingMode,
    TransactionStatus,
)
from app.core.error_codes import ErrorCode
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from app.core.security.permissions import Permission
from app.core.utils.time import datetime_now
from app.modules.advertising.dto import (
    ActivateAdLinkPromocodeDto,
    CreateAdLinkDto,
    GetAdLinkPayoutDto,
    GetAdLinkStatsDto,
    GetAdvertisingSummaryDto,
    ListAdLinkAttributedUsersDto,
    ListAdLinksDto,
    UpdateAdLinkDto,
)
from app.modules.advertising.repository import AdLinkRepository
from app.modules.advertising.usecases import (
    ActivateAdLinkPromocodeUseCase,
    CreateAdLinkUseCase,
    DeleteAdLinkUseCase,
    GenerateAdLinkCodeUseCase,
    GetAdLinkPayoutUseCase,
    GetAdLinkStatsUseCase,
    GetAdvertisingSummaryUseCase,
    ListAdLinkAttributedUsersUseCase,
    ListAdLinksUseCase,
    UpdateAdLinkUseCase,
)
from app.modules.pricing.dto import UpdateCurrencyRateDto
from app.modules.pricing.repository import PricingRepository
from app.modules.promocodes.dto import ActivatePromocodeByLinkDto, CreatePromocodeDto
from app.modules.promocodes.repository import PromocodeRepository
from app.modules.settings.repository import SettingsRepository
from app.modules.transactions.dto import CreateTransactionDto
from app.modules.transactions.repository import TransactionRepository
from app.modules.users.dto import CreateUserDto, UserDto
from app.modules.users.repository import UserRepository
from tests.fakes.events import RecordingEventPublisher
from tests.modules.subscriptions.factories import make_plan_snapshot

# id 0: no users row, so the ad link records no author (created_by is a real FK)
OWNER = UserDto(id=0, login="owner", name="owner", role=Role.OWNER, language=Locale.EN)
REGULAR_USER = UserDto(id=2, name="Bob", role=Role.USER, language=Locale.EN)


async def test_owner_can_create_ad_link(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    use_case = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )

    ad_link = await use_case(OWNER, CreateAdLinkDto(name="YouTube", code="yt-1"))

    assert ad_link.code == "yt-1"
    assert ad_link.is_active is True


async def test_regular_user_cannot_create_ad_link(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    use_case = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )

    with pytest.raises(PermissionDeniedError):
        await use_case(REGULAR_USER, CreateAdLinkDto(name="YouTube", code="yt-2"))


async def test_create_ad_link_duplicate_code_raises_conflict(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    use_case = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    await use_case(OWNER, CreateAdLinkDto(name="A", code="dup-uc"))

    with pytest.raises(ConflictError):
        await use_case(OWNER, CreateAdLinkDto(name="B", code="dup-uc"))


async def test_update_ad_link(ad_link_repository: AdLinkRepository, uow: UnitOfWork) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    update = UpdateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Before", code="upd-1"))

    updated = await update(
        OWNER, UpdateAdLinkDto(ad_link_id=ad_link.id, name="After", cost=Decimal("25"))
    )

    assert updated.name == "After"
    assert updated.cost == Decimal("25")


async def test_delete_ad_link_without_attributions_succeeds(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    delete = DeleteAdLinkUseCase(ad_link_repository, uow, RecordingEventPublisher())
    ad_link = await create(OWNER, CreateAdLinkDto(name="Del", code="del-1"))

    await delete(OWNER, ad_link.id)

    with pytest.raises(NotFoundError):
        await ad_link_repository.get_by_id(ad_link.id)


async def test_delete_active_ad_link_with_attributions_raises_conflict(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork, user_repository: UserRepository
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    delete = DeleteAdLinkUseCase(ad_link_repository, uow, RecordingEventPublisher())
    ad_link = await create(OWNER, CreateAdLinkDto(name="Keep", code="del-2"))
    user = await user_repository.create(CreateUserDto(name="Attr", telegram_id=930_001))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
    )

    with pytest.raises(ConflictError):
        await delete(OWNER, ad_link.id)


async def test_delete_paused_ad_link_with_attributions_keeps_the_users(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork, user_repository: UserRepository
) -> None:
    promocode_repository = PromocodeRepository(ad_link_repository.session)
    create = CreateAdLinkUseCase(
        ad_link_repository, promocode_repository, uow, RecordingEventPublisher()
    )
    update = UpdateAdLinkUseCase(
        ad_link_repository, promocode_repository, uow, RecordingEventPublisher()
    )
    delete = DeleteAdLinkUseCase(ad_link_repository, uow, RecordingEventPublisher())
    ad_link = await create(OWNER, CreateAdLinkDto(name="Paused", code="del-3"))
    user = await user_repository.create(CreateUserDto(name="Attr", telegram_id=930_002))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
    )
    await update(OWNER, UpdateAdLinkDto(ad_link_id=ad_link.id, is_active=False))

    await delete(OWNER, ad_link.id)

    with pytest.raises(NotFoundError):
        await ad_link_repository.get_by_id(ad_link.id)
    assert await user_repository.find_by_id(user.id) is not None


async def test_list_ad_links_filters_by_is_active(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    update = UpdateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    list_use_case = ListAdLinksUseCase(ad_link_repository, uow)
    active = await create(OWNER, CreateAdLinkDto(name="Active", code="list-active"))
    inactive = await create(OWNER, CreateAdLinkDto(name="Inactive", code="list-inactive"))
    await update(OWNER, UpdateAdLinkDto(ad_link_id=inactive.id, is_active=False))

    ad_links, total = await list_use_case(OWNER, ListAdLinksDto(is_active=True))

    codes = {link.code for link in ad_links}
    assert active.code in codes
    assert inactive.code not in codes
    assert total >= 1


async def test_generate_ad_link_code_returns_unused_code(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
) -> None:
    use_case = GenerateAdLinkCodeUseCase(ad_link_repository, uow)

    code = await use_case(OWNER)

    assert await ad_link_repository.find_by_code(code) is None
    assert len(code) == 12


def _paid_order_dto(
    *, user_id: int, plan_id: int, idempotency_key: str, is_trial: bool = False
) -> CreateTransactionDto:
    return CreateTransactionDto(
        channel=PurchaseChannel.CABINET,
        user_id=user_id,
        plan_id=plan_id,
        plan_snapshot=make_plan_snapshot(plan_id=plan_id, is_trial=is_trial),
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.NEW,
        target_subscription_id=None,
        gateway_type=PaymentGatewayType.YOOKASSA,
        base_price=Decimal("500"),
        discount_percent=0,
        discount_source=DiscountSource.NONE,
        final_price=Decimal("500"),
        anchor_base_price=Decimal("500"),
        anchor_final_price=Decimal("500"),
        customer_email=None,
        idempotency_key=idempotency_key,
        expires_at=datetime_now() + timedelta(minutes=30),
    )


async def test_get_ad_link_stats_zero_attributions_has_no_division_by_zero(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Empty", code="stats-empty"))
    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )

    stats = await use_case(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))

    assert stats.attributions_count == 0
    assert stats.conversion_rate == Decimal(0)
    assert stats.cpa is None


async def test_get_ad_link_stats_zero_cost_has_no_roi(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Free", code="stats-free-cost"))
    user = await user_repository.create(CreateUserDto(name="Free User", telegram_id=940_001))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
    )
    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )

    stats = await use_case(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))

    assert stats.attributions_count == 1
    assert stats.cost == Decimal(0)
    assert stats.roi is None
    # attributed but nobody paid yet
    assert stats.cpa is None


async def test_get_ad_link_stats_computes_conversion_and_revenue(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(
        OWNER, CreateAdLinkDto(name="Paid Campaign", code="stats-paid", cost=Decimal("100"))
    )
    payer = await user_repository.create(CreateUserDto(name="Payer", telegram_id=940_002))
    non_payer = await user_repository.create(CreateUserDto(name="NonPayer", telegram_id=940_003))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=payer.id, channel=AdLinkChannel.BOT
    )
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=non_payer.id, channel=AdLinkChannel.BOT
    )
    async with uow:
        order = await transaction_repository.create(
            _paid_order_dto(user_id=payer.id, plan_id=plan_id, idempotency_key="stats-paid-1")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )
    stats = await use_case(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))

    assert stats.attributions_count == 2
    assert stats.paid_count == 1
    assert stats.conversion_rate == Decimal("0.5")
    assert stats.revenue == Decimal("500")
    assert stats.cost == Decimal("100")
    assert stats.roi == Decimal("4")
    assert stats.cpa == Decimal("100")


async def test_get_ad_link_stats_counts_free_and_paid_trials(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    ad_link = await CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )(OWNER, CreateAdLinkDto(name="Trial Campaign", code="stats-trial", cost=Decimal("0")))
    free_trialist = await user_repository.create(CreateUserDto(name="Free", telegram_id=940_102))
    buyer = await user_repository.create(CreateUserDto(name="Buyer", telegram_id=940_103))
    visitor = await user_repository.create(CreateUserDto(name="Visitor", telegram_id=940_104))
    for user in (free_trialist, buyer, visitor):
        await ad_link_repository.create_attribution(
            ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
        )
    async with uow:
        await user_repository.spend_trial(free_trialist.id)
        await user_repository.spend_trial(buyer.id)
        for key, is_trial in (("stats-trial-1", True), ("stats-trial-2", False)):
            order = await transaction_repository.create(
                _paid_order_dto(
                    user_id=buyer.id, plan_id=plan_id, idempotency_key=key, is_trial=is_trial
                )
            )
            await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    stats = await GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        user_repository,
    )(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))

    # the paid trial is a trial, not a purchase; its money is still revenue
    assert stats.trial_count == 2
    assert stats.trial_conversion_rate == Decimal(2) / 3
    assert stats.paid_count == 1
    assert stats.conversion_rate == Decimal(1) / 3
    assert stats.revenue == Decimal("1000")


async def test_get_ad_link_stats_converts_revenue_with_a_non_unit_rate(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    await pricing_repository.get_rate_table()
    await pricing_repository.update_rate(
        UpdateCurrencyRateDto(
            currency=Currency.RUB,
            rate=Decimal("90"),
            rounding_mode=RoundingMode.INTEGER,
            charm_ending=None,
        )
    )

    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="FX Campaign", code="stats-fx"))
    rub_payer = await user_repository.create(CreateUserDto(name="RubPayer", telegram_id=941_001))
    usd_payer = await user_repository.create(CreateUserDto(name="UsdPayer", telegram_id=941_002))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=rub_payer.id, channel=AdLinkChannel.BOT
    )
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=usd_payer.id, channel=AdLinkChannel.BOT
    )
    async with uow:
        rub_order = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_paid_order_dto(
                        user_id=rub_payer.id, plan_id=plan_id, idempotency_key="stats-fx-rub"
                    ).__dict__,
                    "currency": Currency.RUB,
                    "base_price": Decimal("900"),
                    "final_price": Decimal("900"),
                    "anchor_base_price": Decimal("10"),
                    "anchor_final_price": Decimal("10"),
                },
            )
        )
        usd_order = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_paid_order_dto(
                        user_id=usd_payer.id, plan_id=plan_id, idempotency_key="stats-fx-usd"
                    ).__dict__,
                    "currency": Currency.USD,
                    "base_price": Decimal("5"),
                    "final_price": Decimal("5"),
                    "anchor_base_price": Decimal("5"),
                    "anchor_final_price": Decimal("5"),
                },
            )
        )
    await transaction_repository.mark_status(rub_order.id, TransactionStatus.PAID)
    await transaction_repository.mark_status(usd_order.id, TransactionStatus.PAID)

    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )
    stats = await use_case(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))

    # RUB 900 / 90 -> 10 USD, plus the 5 USD order, in the USD anchor.
    assert stats.report_currency == Currency.USD
    assert stats.revenue == Decimal("15")


async def test_get_ad_link_stats_unknown_id_raises_not_found(
    ad_link_repository: AdLinkRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    uow: UnitOfWork,
) -> None:
    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )

    with pytest.raises(NotFoundError):
        await use_case(OWNER, GetAdLinkStatsDto(ad_link_id=999_999))


async def test_list_ad_link_attributed_users_reports_paid_flag(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="List", code="list-users"))
    payer = await user_repository.create(CreateUserDto(name="Payer2", telegram_id=940_004))
    non_payer = await user_repository.create(CreateUserDto(name="NonPayer2", telegram_id=940_005))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=payer.id, channel=AdLinkChannel.BOT
    )
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=non_payer.id, channel=AdLinkChannel.WEBCABINET
    )
    async with uow:
        order = await transaction_repository.create(
            _paid_order_dto(user_id=payer.id, plan_id=plan_id, idempotency_key="list-users-1")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    use_case = ListAdLinkAttributedUsersUseCase(
        ad_link_repository, user_repository, transaction_repository, uow
    )
    users, total = await use_case(OWNER, ListAdLinkAttributedUsersDto(ad_link_id=ad_link.id))

    assert total == 2
    by_id = {user.user_id: user for user in users}
    assert by_id[payer.id].has_paid is True
    assert by_id[non_payer.id].has_paid is False
    assert by_id[non_payer.id].channel == AdLinkChannel.WEBCABINET


async def test_list_ad_link_attributed_users_unknown_id_raises_not_found(
    ad_link_repository: AdLinkRepository,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    use_case = ListAdLinkAttributedUsersUseCase(
        ad_link_repository, user_repository, transaction_repository, uow
    )

    with pytest.raises(NotFoundError):
        await use_case(OWNER, ListAdLinkAttributedUsersDto(ad_link_id=999_999))


async def test_get_ad_link_stats_created_from_excludes_older_attributions(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Period", code="stats-period"))
    user = await user_repository.create(CreateUserDto(name="Period User", telegram_id=942_001))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
    )
    use_case = GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )

    future = await use_case(
        OWNER,
        GetAdLinkStatsDto(ad_link_id=ad_link.id, created_from=datetime_now() + timedelta(days=1)),
    )
    past = await use_case(
        OWNER,
        GetAdLinkStatsDto(ad_link_id=ad_link.id, created_from=datetime_now() - timedelta(days=1)),
    )

    assert future.attributions_count == 0
    assert future.daily_registrations == []
    assert past.attributions_count == 1


async def test_get_advertising_summary_aggregates_links(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    paid_link = await create(
        OWNER, CreateAdLinkDto(name="Paid", code="summary-paid", cost=Decimal("100"))
    )
    free_link = await create(OWNER, CreateAdLinkDto(name="Free", code="summary-free"))
    payer = await user_repository.create(CreateUserDto(name="Payer", telegram_id=943_001))
    non_payer = await user_repository.create(CreateUserDto(name="NonPayer", telegram_id=943_002))
    web_user = await user_repository.create(CreateUserDto(name="Web", telegram_id=943_003))
    await ad_link_repository.create_attribution(
        ad_link_id=paid_link.id, user_id=payer.id, channel=AdLinkChannel.BOT
    )
    await ad_link_repository.create_attribution(
        ad_link_id=paid_link.id, user_id=non_payer.id, channel=AdLinkChannel.BOT
    )
    await ad_link_repository.create_attribution(
        ad_link_id=free_link.id, user_id=web_user.id, channel=AdLinkChannel.WEBCABINET
    )
    async with uow:
        order = await transaction_repository.create(
            _paid_order_dto(user_id=payer.id, plan_id=plan_id, idempotency_key="summary-paid-1")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    use_case = GetAdvertisingSummaryUseCase(
        ad_link_repository, transaction_repository, pricing_repository, uow
    )
    summary = await use_case(OWNER, GetAdvertisingSummaryDto())

    assert summary.attributions_count == 3
    assert summary.attributions_by_channel == {
        AdLinkChannel.BOT: 2,
        AdLinkChannel.WEBCABINET: 1,
    }
    assert summary.paid_count == 1
    assert summary.revenue == Decimal("500")
    assert summary.cost == Decimal("100")
    assert summary.roi == Decimal("4")
    assert summary.cpa == Decimal("100")
    metrics = {link.ad_link_id: link for link in summary.links}
    assert metrics[paid_link.id].attributions_count == 2
    assert metrics[paid_link.id].paid_count == 1
    assert metrics[paid_link.id].roi == Decimal("4")
    assert metrics[free_link.id].attributions_count == 1
    assert metrics[free_link.id].roi is None

    inactive_only = await use_case(OWNER, GetAdvertisingSummaryDto(is_active=False))
    assert inactive_only.links == []
    assert inactive_only.cpa is None


async def test_regular_user_cannot_get_advertising_summary(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
) -> None:
    use_case = GetAdvertisingSummaryUseCase(
        ad_link_repository, transaction_repository, pricing_repository, uow
    )
    with pytest.raises(PermissionDeniedError):
        await use_case(REGULAR_USER, GetAdvertisingSummaryDto())


async def test_get_advertising_summary_created_to_is_a_snapshot(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Snapshot", code="summary-snapshot"))
    old = await user_repository.create(CreateUserDto(name="Old", telegram_id=944_001))
    new = await user_repository.create(CreateUserDto(name="New", telegram_id=944_002))
    for user in (old, new):
        await ad_link_repository.create_attribution(
            ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
        )
    await session.execute(
        update(AdLinkAttribution)
        .where(AdLinkAttribution.user_id == old.id)
        .values(created_at=datetime_now() - timedelta(days=10))
    )
    # attributed before the snapshot, paid after it
    async with uow:
        order = await transaction_repository.create(
            _paid_order_dto(user_id=old.id, plan_id=plan_id, idempotency_key="summary-snapshot-1")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
    use_case = GetAdvertisingSummaryUseCase(
        ad_link_repository, transaction_repository, pricing_repository, uow
    )

    snapshot = await use_case(
        OWNER,
        GetAdvertisingSummaryDto(created_to=datetime_now() - timedelta(days=1)),
    )
    live = await use_case(OWNER, GetAdvertisingSummaryDto())

    assert snapshot.attributions_count == 1
    assert snapshot.paid_count == 0
    assert snapshot.revenue == Decimal("0")
    assert live.attributions_count == 2
    assert live.paid_count == 1


async def test_list_ad_link_attributed_users_hides_staff_without_admins_manage(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    user_repository: UserRepository,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(OWNER, CreateAdLinkDto(name="Hide", code="hide-staff"))
    customer = await user_repository.create(CreateUserDto(name="Cust", telegram_id=940_101))
    staff = await user_repository.create(
        CreateUserDto(name="Staff", telegram_id=940_102, role=Role.ADMIN)
    )
    for user in (customer, staff):
        await ad_link_repository.create_attribution(
            ad_link_id=ad_link.id, user_id=user.id, channel=AdLinkChannel.BOT
        )
    use_case = ListAdLinkAttributedUsersUseCase(
        ad_link_repository, user_repository, transaction_repository, uow
    )
    query = ListAdLinkAttributedUsersDto(ad_link_id=ad_link.id)
    admin = UserDto(id=customer.id + staff.id, name="admin", role=Role.ADMIN, language=Locale.EN)

    hidden, hidden_total = await use_case(admin, query)
    shown, shown_total = await use_case(OWNER, query)

    assert ([u.user_id for u in hidden], hidden_total) == ([customer.id], 1)
    assert shown_total == 2 and {u.user_id for u in shown} == {customer.id, staff.id}


async def test_revenue_share_is_added_to_the_cost(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(
        OWNER,
        CreateAdLinkDto(
            name="Share",
            code="share-cost",
            cost=Decimal("100"),
            revenue_share_percent=Decimal("10"),
        ),
    )
    payer = await user_repository.create(CreateUserDto(name="Payer", telegram_id=945_001))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=payer.id, channel=AdLinkChannel.BOT
    )
    async with uow:
        order = await transaction_repository.create(
            _paid_order_dto(user_id=payer.id, plan_id=plan_id, idempotency_key="share-cost-1")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    stats = await GetAdLinkStatsUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
        UserRepository(pricing_repository.session),
    )(OWNER, GetAdLinkStatsDto(ad_link_id=ad_link.id))
    summary = await GetAdvertisingSummaryUseCase(
        ad_link_repository, transaction_repository, pricing_repository, uow
    )(OWNER, GetAdvertisingSummaryDto())

    assert stats.fixed_cost == Decimal("100")
    assert stats.revenue_share == Decimal("50")
    assert stats.cost == Decimal("150")
    assert stats.cpa == Decimal("150")
    assert summary.cost == Decimal("150")
    assert {link.ad_link_id: link.cost for link in summary.links}[ad_link.id] == Decimal("150")


async def test_get_ad_link_payout_counts_payments_inside_the_window(
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    user_repository: UserRepository,
    session: AsyncSession,
    plan_id: int,
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )
    ad_link = await create(
        OWNER,
        CreateAdLinkDto(name="Payout", code="payout", revenue_share_percent=Decimal("12.5")),
    )
    payer = await user_repository.create(CreateUserDto(name="Payer", telegram_id=946_001))
    stranger = await user_repository.create(CreateUserDto(name="Stranger", telegram_id=946_002))
    await ad_link_repository.create_attribution(
        ad_link_id=ad_link.id, user_id=payer.id, channel=AdLinkChannel.BOT
    )
    now = datetime_now()
    window_from, window_to = now - timedelta(days=30), now - timedelta(days=1)
    orders = [
        # (user, status, paid at)
        (payer, TransactionStatus.PAID, now - timedelta(days=10)),
        (payer, TransactionStatus.PAID, now - timedelta(days=20)),
        (payer, TransactionStatus.PAID, now),  # after the window
        (payer, TransactionStatus.REFUNDED, now - timedelta(days=10)),
        (stranger, TransactionStatus.PAID, now - timedelta(days=10)),  # not from this link
    ]
    for index, (user, status, paid_at) in enumerate(orders):
        async with uow:
            order = await transaction_repository.create(
                _paid_order_dto(user_id=user.id, plan_id=plan_id, idempotency_key=f"payout-{index}")
            )
        await transaction_repository.mark_status(order.id, status)
        await session.execute(
            update(Transaction).where(Transaction.id == order.id).values(paid_at=paid_at)
        )

    payout = await GetAdLinkPayoutUseCase(
        ad_link_repository,
        transaction_repository,
        pricing_repository,
        uow,
        SettingsRepository(pricing_repository.session),
    )(OWNER, GetAdLinkPayoutDto(ad_link_id=ad_link.id, paid_from=window_from, paid_to=window_to))

    assert payout.payments_count == 2
    assert payout.revenue == Decimal("1000")
    assert payout.revenue_share_percent == Decimal("12.5")
    assert payout.payout == Decimal("125")


async def _promocode_id(ad_link_repository: AdLinkRepository, code: str) -> int:
    promo = await PromocodeRepository(ad_link_repository.session).create(
        CreatePromocodeDto(code=code, reward_type=PromocodeRewardType.PURCHASE_DISCOUNT, reward=20)
    )
    return promo.id


async def test_an_ad_link_carries_a_promocode_until_it_is_unlinked(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    promocodes = PromocodeRepository(ad_link_repository.session)
    create = CreateAdLinkUseCase(ad_link_repository, promocodes, uow, RecordingEventPublisher())
    update = UpdateAdLinkUseCase(ad_link_repository, promocodes, uow, RecordingEventPublisher())
    promocode_id = await _promocode_id(ad_link_repository, "ADPROMO1")

    ad_link = await create(
        OWNER, CreateAdLinkDto(name="Promo", code="promo-link", promocode_id=promocode_id)
    )
    kept = await update(OWNER, UpdateAdLinkDto(ad_link_id=ad_link.id, name="Renamed"))
    cleared = await update(OWNER, UpdateAdLinkDto(ad_link_id=ad_link.id, clear_promocode=True))

    assert ad_link.promocode_id == promocode_id
    assert kept.promocode_id == promocode_id
    assert cleared.promocode_id is None


async def test_an_ad_link_refuses_a_missing_promocode(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    create = CreateAdLinkUseCase(
        ad_link_repository,
        PromocodeRepository(ad_link_repository.session),
        uow,
        RecordingEventPublisher(),
    )

    with pytest.raises(NotFoundError):
        await create(OWNER, CreateAdLinkDto(name="Ghost", code="ghost-promo", promocode_id=999_999))


def _activate_ad_promo(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork, by_link: AsyncMock
) -> ActivateAdLinkPromocodeUseCase:
    return ActivateAdLinkPromocodeUseCase(
        ad_link_repository, PromocodeRepository(ad_link_repository.session), uow, by_link
    )


@pytest.mark.parametrize(
    ("is_active", "allow_bot", "with_promocode"),
    [(False, True, True), (True, False, True), (True, True, False)],
    ids=["inactive", "channel-off", "no-promocode"],
)
async def test_an_ad_link_gives_no_promocode_it_may_not(
    is_active: bool,
    allow_bot: bool,
    with_promocode: bool,
    ad_link_repository: AdLinkRepository,
    uow: UnitOfWork,
) -> None:
    promocode_id = await _promocode_id(ad_link_repository, "ADPROMO2") if with_promocode else None
    ad_link = await ad_link_repository.create(
        CreateAdLinkDto(
            name="Gate", code="gate-link", allow_bot=allow_bot, promocode_id=promocode_id
        )
    )
    if not is_active:
        await ad_link_repository.update(UpdateAdLinkDto(ad_link_id=ad_link.id, is_active=False))
    by_link = AsyncMock()

    result = await _activate_ad_promo(ad_link_repository, uow, by_link)(
        OWNER, ActivateAdLinkPromocodeDto(ad_link_code="gate-link", channel=AdLinkChannel.BOT)
    )

    assert result is None
    by_link.assert_not_awaited()


async def test_an_ad_link_applies_its_promocode_as_a_promocode_link(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    promocode_id = await _promocode_id(ad_link_repository, "ADPROMO3")
    await ad_link_repository.create(
        CreateAdLinkDto(name="Give", code="give-link", promocode_id=promocode_id)
    )
    by_link = AsyncMock(return_value="applied")

    result = await _activate_ad_promo(ad_link_repository, uow, by_link)(
        OWNER, ActivateAdLinkPromocodeDto(ad_link_code="give-link", channel=AdLinkChannel.BOT)
    )

    assert result == "applied"
    by_link.assert_awaited_once_with(OWNER, ActivatePromocodeByLinkDto(code="ADPROMO3"))


async def test_a_refused_ad_link_promocode_keeps_its_code_out_of_the_error(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    promocode_id = await _promocode_id(ad_link_repository, "SECRETAD")
    await ad_link_repository.create(
        CreateAdLinkDto(name="Hush", code="hush-link", promocode_id=promocode_id)
    )
    refusal = ValidationError(
        "Promocode 'SECRETAD' is for new users only", code=ErrorCode.PROMOCODE_NOT_AVAILABLE
    )

    with pytest.raises(ValidationError) as error:
        await _activate_ad_promo(ad_link_repository, uow, AsyncMock(side_effect=refusal))(
            OWNER, ActivateAdLinkPromocodeDto(ad_link_code="hush-link", channel=AdLinkChannel.BOT)
        )

    assert error.value.code is ErrorCode.PROMOCODE_NOT_AVAILABLE
    assert "SECRETAD" not in str(error.value)


async def test_linking_a_promocode_needs_the_promocodes_permission(
    ad_link_repository: AdLinkRepository, uow: UnitOfWork
) -> None:
    promocodes = PromocodeRepository(ad_link_repository.session)
    create = CreateAdLinkUseCase(ad_link_repository, promocodes, uow, RecordingEventPublisher())
    promocode_id = await _promocode_id(ad_link_repository, "NOPERM")
    # an admin with ad links but not promocodes
    admin = UserDto(
        id=0,
        name="ads",
        role=Role.ADMIN,
        language=Locale.EN,
        permission_revokes=[Permission.PROMOCODES_VIEW.value],
    )

    with pytest.raises(PermissionDeniedError):
        await create(admin, CreateAdLinkDto(name="X", code="noperm", promocode_id=promocode_id))
    assert (await create(admin, CreateAdLinkDto(name="Y", code="noperm-2"))).promocode_id is None
