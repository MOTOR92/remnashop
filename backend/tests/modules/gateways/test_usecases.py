from decimal import Decimal
from typing import Optional

import pytest

from app.core.db.uow import UnitOfWork
from app.core.enums import Locale, PaymentGatewayType, PaymentMethodKind, Role
from app.core.error_codes import ErrorCode
from app.core.exceptions import PermissionDeniedError, ValidationError
from app.core.ports import EventPublisher
from app.modules.gateways.dto import (
    GatewayMarkupDto,
    ReorderGatewaysDto,
    SetGatewayActiveDto,
    SetGatewayMarkupsDto,
    SetRecommendedGatewayDto,
    UpdateGatewayChannelsDto,
    UpdateGatewaySettingsDto,
)
from app.modules.gateways.events import GatewayChangedEvent
from app.modules.gateways.repository import GatewayRepository
from app.modules.gateways.usecases import (
    ClearRecommendedGatewayUseCase,
    ListGatewaysUseCase,
    ListMarkupsUseCase,
    ReorderGatewaysUseCase,
    SetGatewayActiveUseCase,
    SetGatewayMarkupsUseCase,
    SetRecommendedGatewayUseCase,
    UpdateGatewayChannelsUseCase,
    UpdateGatewaySettingsUseCase,
)
from app.modules.pricing import PricingRepository
from app.modules.transactions.gateways.registry import RegistryGatewayCurrencies
from app.modules.users.dto import UserDto
from tests.fakes.events import RecordingEventPublisher

OWNER = UserDto(login="admin", name="admin", role=Role.OWNER, language=Locale.EN)
REGULAR_USER = UserDto(id=2, name="Bob", role=Role.USER, language=Locale.EN)


async def test_owner_can_list_gateways(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
) -> None:
    use_case = ListGatewaysUseCase(gateway_repository, uow)
    gateways = await use_case(OWNER)
    assert len(gateways) == len(list(PaymentGatewayType))


async def test_regular_user_cannot_list_gateways(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
) -> None:
    use_case = ListGatewaysUseCase(gateway_repository, uow)
    with pytest.raises(PermissionDeniedError):
        await use_case(REGULAR_USER)


async def test_update_gateway_settings_rejects_unknown_field(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    with pytest.raises(ValidationError):
        await use_case(
            OWNER,
            UpdateGatewaySettingsDto(type=PaymentGatewayType.CRYPTOMUS, values={"bogus": "x"}),
        )


async def test_update_gateway_settings_persists_values(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    gateway = await use_case(
        OWNER,
        UpdateGatewaySettingsDto(
            type=PaymentGatewayType.CRYPTOMUS, values={"merchant_id": "m1", "api_key": "secret"}
        ),
    )
    assert gateway.is_configured


async def test_a_switch_saved_before_its_fields_is_refused_on_a_working_gateway(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    yookassa = PaymentGatewayType.YOOKASSA
    await use_case(
        OWNER, UpdateGatewaySettingsDto(type=yookassa, values={"shop_id": "1", "api_key": "k"})
    )

    with pytest.raises(ValidationError) as refused:
        await use_case(
            OWNER, UpdateGatewaySettingsDto(type=yookassa, values={"relay_enabled": "true"})
        )

    assert refused.value.code is ErrorCode.GATEWAY_SETTINGS_INCOMPLETE
    async with uow:
        assert "relay_enabled" not in await gateway_repository.get_raw_settings(yookassa)


@pytest.mark.parametrize(
    ("values", "refused"),
    [
        # 0 h notice against the default 24 h charge lead
        ({"recurring_notice_lead_hours": "0"}, True),
        ({"recurring_notice_lead_hours": "12", "recurring_lead_hours": "12"}, False),
        ({"recurring_notice_lead_hours": "12", "recurring_lead_hours": "6"}, False),
        # the notice's default of 48 h covers any charge lead (24 h at most)
        ({"recurring_lead_hours": "24"}, False),
    ],
)
async def test_the_auto_renewal_notice_may_not_come_after_the_charge(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher, values, refused
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    yookassa = PaymentGatewayType.YOOKASSA
    data = UpdateGatewaySettingsDto(type=yookassa, values=values)
    if not refused:
        await use_case(OWNER, data)
        return
    with pytest.raises(ValidationError) as error:
        await use_case(OWNER, data)
    assert error.value.code is ErrorCode.GATEWAY_NOTICE_AFTER_CHARGE


async def test_a_notice_lead_lowered_below_the_stored_charge_lead_is_refused(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    yookassa = PaymentGatewayType.YOOKASSA
    await use_case(
        OWNER, UpdateGatewaySettingsDto(type=yookassa, values={"recurring_lead_hours": "20"})
    )
    with pytest.raises(ValidationError) as error:
        await use_case(
            OWNER,
            UpdateGatewaySettingsDto(type=yookassa, values={"recurring_notice_lead_hours": "10"}),
        )
    assert error.value.code is ErrorCode.GATEWAY_NOTICE_AFTER_CHARGE


async def test_a_gateway_being_set_up_may_be_saved_incomplete(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )

    gateway = await use_case(
        OWNER,
        UpdateGatewaySettingsDto(
            type=PaymentGatewayType.YOOKASSA, values={"relay_enabled": "true"}
        ),
    )

    assert not gateway.is_configured


async def test_regular_user_cannot_update_gateway_settings(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    with pytest.raises(PermissionDeniedError):
        await use_case(
            REGULAR_USER,
            UpdateGatewaySettingsDto(
                type=PaymentGatewayType.CRYPTOMUS, values={"merchant_id": "m1"}
            ),
        )


async def test_set_active_rejects_activating_unconfigured_gateway(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = SetGatewayActiveUseCase(gateway_repository, event_publisher, uow)
    with pytest.raises(ValidationError):
        await use_case(OWNER, SetGatewayActiveDto(type=PaymentGatewayType.WATA, is_active=True))


async def test_set_active_activates_configured_gateway(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    settings_use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    await settings_use_case(
        OWNER,
        UpdateGatewaySettingsDto(type=PaymentGatewayType.WATA, values={"api_key": "secret"}),
    )

    set_active_use_case = SetGatewayActiveUseCase(gateway_repository, event_publisher, uow)
    gateway = await set_active_use_case(
        OWNER, SetGatewayActiveDto(type=PaymentGatewayType.WATA, is_active=True)
    )
    assert gateway.is_active


async def test_set_active_disables_gateway_and_is_idempotent(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = SetGatewayActiveUseCase(gateway_repository, event_publisher, uow)
    disable = SetGatewayActiveDto(type=PaymentGatewayType.WATA, is_active=False)

    first = await use_case(OWNER, disable)
    second = await use_case(OWNER, disable)

    assert not first.is_active
    assert not second.is_active


async def test_reorder_rejects_incomplete_list(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = ReorderGatewaysUseCase(gateway_repository, event_publisher, uow)
    with pytest.raises(ValidationError):
        await use_case(OWNER, ReorderGatewaysDto(ordered_types=[PaymentGatewayType.WATA]))


async def test_reorder_accepts_full_permutation(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher
) -> None:
    use_case = ReorderGatewaysUseCase(gateway_repository, event_publisher, uow)
    reversed_types = list(reversed(list(PaymentGatewayType)))
    gateways = await use_case(OWNER, ReorderGatewaysDto(ordered_types=reversed_types))
    assert [g.type for g in gateways] == reversed_types


class _RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def publish(self, event: object) -> None:
        self.events.append(event)


async def test_settings_change_is_audited_by_field_name_only(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    publisher = _RecordingPublisher()
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )  # type: ignore[arg-type]

    await use_case(
        OWNER,
        UpdateGatewaySettingsDto(
            type=PaymentGatewayType.YOOKASSA, values={"shop_id": "42", "api_key": "secret-key"}
        ),
    )

    (event,) = publisher.events
    assert isinstance(event, GatewayChangedEvent)
    assert (event.action, event.gateway_type) == ("settings", "YOOKASSA")
    assert event.changed_fields == ["api_key", "shop_id"]
    assert "secret-key" not in repr(event)


async def test_saved_recurring_only_mode_can_be_changed_to_single(
    gateway_repository,
    uow,
    event_publisher,
):
    use_case = UpdateGatewaySettingsUseCase(
        gateway_repository,
        event_publisher,
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(gateway_repository.session),
    )
    await use_case(
        OWNER,
        UpdateGatewaySettingsDto(
            type=PaymentGatewayType.YOOKASSA,
            values={"shop_id": "1", "api_key": "key", "payment_mode": "recurring"},
        ),
    )
    result = await use_case(
        OWNER,
        UpdateGatewaySettingsDto(
            type=PaymentGatewayType.YOOKASSA, values={"payment_mode": "single"}
        ),
    )
    assert result.values["payment_mode"] == "single"
    raw = await gateway_repository.get_raw_settings(PaymentGatewayType.YOOKASSA)
    assert raw["payment_mode"] == "single"


async def test_channels_change_is_audited(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    publisher = _RecordingPublisher()
    use_case = UpdateGatewayChannelsUseCase(gateway_repository, publisher, uow)  # type: ignore[arg-type]

    gateway = await use_case(
        OWNER, UpdateGatewayChannelsDto(type=PaymentGatewayType.YOOKASSA, telegram_enabled=True)
    )

    assert gateway.telegram_enabled and gateway.cabinet_enabled
    (event,) = publisher.events
    assert isinstance(event, GatewayChangedEvent)
    assert (event.action, event.changed_fields) == ("channels", ["telegram_enabled"])


async def test_stars_cannot_be_offered_in_the_cabinet(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    use_case = UpdateGatewayChannelsUseCase(gateway_repository, _RecordingPublisher(), uow)  # type: ignore[arg-type]

    with pytest.raises(ValidationError) as error:
        await use_case(
            OWNER,
            UpdateGatewayChannelsDto(type=PaymentGatewayType.TELEGRAM_STARS, cabinet_enabled=True),
        )

    assert error.value.code is ErrorCode.GATEWAY_CABINET_UNSUPPORTED
    assert not (
        await gateway_repository.get_by_type(PaymentGatewayType.TELEGRAM_STARS)
    ).cabinet_enabled


async def test_regular_user_cannot_change_channels(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    use_case = UpdateGatewayChannelsUseCase(gateway_repository, _RecordingPublisher(), uow)  # type: ignore[arg-type]

    with pytest.raises(PermissionDeniedError):
        await use_case(
            REGULAR_USER,
            UpdateGatewayChannelsDto(type=PaymentGatewayType.YOOKASSA, telegram_enabled=True),
        )


def _recommend(
    gateway_repository: GatewayRepository, uow: UnitOfWork, publisher: EventPublisher
) -> SetRecommendedGatewayUseCase:
    return SetRecommendedGatewayUseCase(gateway_repository, publisher, uow)


async def _offer_yookassa_methods(gateway_repository: GatewayRepository, methods: str) -> None:
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA, {"payment_methods": methods}
    )


async def test_set_recommended_moves_the_flag(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher: EventPublisher
) -> None:
    use_case = _recommend(gateway_repository, uow, event_publisher)
    await use_case(OWNER, SetRecommendedGatewayDto(type=PaymentGatewayType.PLATEGA))

    gateways = await use_case(OWNER, SetRecommendedGatewayDto(type=PaymentGatewayType.CRYPTOMUS))

    assert [g.type for g in gateways if g.is_recommended] == [PaymentGatewayType.CRYPTOMUS]


async def test_set_recommended_twice_is_idempotent(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher: EventPublisher
) -> None:
    await _offer_yookassa_methods(gateway_repository, "SBP,BANK_CARD")
    use_case = _recommend(gateway_repository, uow, event_publisher)
    data = SetRecommendedGatewayDto(type=PaymentGatewayType.YOOKASSA, method=PaymentMethodKind.SBP)
    await use_case(OWNER, data)

    gateways = await use_case(OWNER, data)

    assert [(g.type, g.recommended_method) for g in gateways if g.is_recommended] == [
        (PaymentGatewayType.YOOKASSA, PaymentMethodKind.SBP)
    ]


async def test_set_recommended_refuses_method_outside_yookassa_list(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher: EventPublisher
) -> None:
    await _offer_yookassa_methods(gateway_repository, "SBP,BANK_CARD")
    use_case = _recommend(gateway_repository, uow, event_publisher)

    with pytest.raises(ValidationError) as refused:
        await use_case(
            OWNER,
            SetRecommendedGatewayDto(
                type=PaymentGatewayType.YOOKASSA, method=PaymentMethodKind.SBERPAY
            ),
        )
    assert refused.value.code is ErrorCode.GATEWAY_RECOMMENDED_METHOD_INVALID


async def test_set_recommended_refuses_full_page_missing_from_yookassa_list(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher: EventPublisher
) -> None:
    await _offer_yookassa_methods(gateway_repository, "SBP")
    use_case = _recommend(gateway_repository, uow, event_publisher)

    with pytest.raises(ValidationError) as refused:
        await use_case(OWNER, SetRecommendedGatewayDto(type=PaymentGatewayType.YOOKASSA))
    assert refused.value.code is ErrorCode.GATEWAY_RECOMMENDED_METHOD_INVALID


async def test_set_recommended_refuses_method_for_other_gateway(
    gateway_repository: GatewayRepository, uow: UnitOfWork, event_publisher: EventPublisher
) -> None:
    use_case = _recommend(gateway_repository, uow, event_publisher)

    with pytest.raises(ValidationError) as refused:
        await use_case(
            OWNER,
            SetRecommendedGatewayDto(type=PaymentGatewayType.PLATEGA, method=PaymentMethodKind.SBP),
        )
    assert refused.value.code is ErrorCode.GATEWAY_RECOMMENDED_METHOD_INVALID


@pytest.mark.parametrize("methods", ["SBP,ALL", ""])
async def test_set_recommended_accepts_yookassa_full_page(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    event_publisher: EventPublisher,
    methods: str,
) -> None:
    await _offer_yookassa_methods(gateway_repository, methods)
    use_case = _recommend(gateway_repository, uow, event_publisher)

    gateways = await use_case(OWNER, SetRecommendedGatewayDto(type=PaymentGatewayType.YOOKASSA))

    assert [g.type for g in gateways if g.is_recommended] == [PaymentGatewayType.YOOKASSA]


async def test_recommend_and_clear_publish_events(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    publisher = RecordingEventPublisher()
    await _recommend(gateway_repository, uow, publisher)(
        OWNER, SetRecommendedGatewayDto(type=PaymentGatewayType.PLATEGA)
    )
    gateways = await ClearRecommendedGatewayUseCase(gateway_repository, publisher, uow)(OWNER)

    assert not any(g.is_recommended for g in gateways)
    assert [(e.action, e.gateway_type) for e in publisher.events] == [  # type: ignore[attr-defined]
        ("recommend", PaymentGatewayType.PLATEGA),
        ("recommend", None),
    ]


def _set_markups(
    repository: GatewayRepository, uow: UnitOfWork, publisher: EventPublisher
) -> SetGatewayMarkupsUseCase:
    return SetGatewayMarkupsUseCase(repository, publisher, uow)


def _markups(
    gateway_type: PaymentGatewayType, *markups: tuple[Optional[PaymentMethodKind], str]
) -> SetGatewayMarkupsDto:
    return SetGatewayMarkupsDto(
        gateway_type=gateway_type,
        markups=[GatewayMarkupDto(method=method, percent=Decimal(p)) for method, p in markups],
    )


async def test_set_markups_writes_and_publishes(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    publisher = RecordingEventPublisher()
    markups = await _set_markups(gateway_repository, uow, publisher)(
        OWNER, _markups(PaymentGatewayType.YOOKASSA, (PaymentMethodKind.BANK_CARD, "3.5"))
    )

    assert [(m.gateway_type, m.method, m.percent) for m in markups] == [
        (PaymentGatewayType.YOOKASSA, PaymentMethodKind.BANK_CARD, Decimal("3.50"))
    ]
    assert markups == await ListMarkupsUseCase(gateway_repository, uow)(OWNER)
    event = publisher.events[-1]
    assert isinstance(event, GatewayChangedEvent)
    assert event.action == "markup"
    assert event.method is PaymentMethodKind.BANK_CARD
    # a JSONB payload has no Decimal
    assert event.percent == "3.5"


async def test_set_markups_takes_off_what_is_left_out_and_keeps_other_gateways(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    use_case = _set_markups(gateway_repository, uow, RecordingEventPublisher())
    await use_case(OWNER, _markups(PaymentGatewayType.PLATEGA, (None, "2")))
    await use_case(
        OWNER,
        _markups(
            PaymentGatewayType.YOOKASSA,
            (PaymentMethodKind.BANK_CARD, "1"),
            (PaymentMethodKind.SBP, "2"),
        ),
    )
    publisher = RecordingEventPublisher()

    markups = await _set_markups(gateway_repository, uow, publisher)(
        OWNER, _markups(PaymentGatewayType.YOOKASSA, (PaymentMethodKind.SBP, "2"))
    )

    assert {(m.gateway_type, m.method) for m in markups} == {
        (PaymentGatewayType.PLATEGA, None),
        (PaymentGatewayType.YOOKASSA, PaymentMethodKind.SBP),
    }
    # the unchanged row is not recorded again
    assert [(e.method, e.percent) for e in publisher.events] == [  # type: ignore[attr-defined]
        (PaymentMethodKind.BANK_CARD, None)
    ]


@pytest.mark.parametrize(
    "percent", [Decimal("0"), Decimal("500.01"), Decimal("-1"), Decimal("1.005")]
)
async def test_set_markups_rejects_out_of_range(
    gateway_repository: GatewayRepository, uow: UnitOfWork, percent: Decimal
) -> None:
    use_case = _set_markups(gateway_repository, uow, RecordingEventPublisher())
    with pytest.raises(ValidationError) as error:
        await use_case(OWNER, _markups(PaymentGatewayType.PLATEGA, (None, str(percent))))
    assert error.value.code is ErrorCode.MARKUP_PERCENT_INVALID


async def test_set_markups_ignores_method_for_other_gateway(
    gateway_repository: GatewayRepository, uow: UnitOfWork
) -> None:
    markups = await _set_markups(gateway_repository, uow, RecordingEventPublisher())(
        OWNER, _markups(PaymentGatewayType.PLATEGA, (PaymentMethodKind.SBP, "1"))
    )

    assert [(m.gateway_type, m.method) for m in markups] == [(PaymentGatewayType.PLATEGA, None)]


@pytest.mark.parametrize(
    ("gateway_type", "methods"),
    [
        (PaymentGatewayType.YOOKASSA, (PaymentMethodKind.SBP, PaymentMethodKind.SBP)),
        # both are the gateway as a whole outside YooKassa
        (PaymentGatewayType.PLATEGA, (None, PaymentMethodKind.SBP)),
    ],
)
async def test_set_markups_rejects_two_markups_for_one_method(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    gateway_type: PaymentGatewayType,
    methods: tuple[Optional[PaymentMethodKind], Optional[PaymentMethodKind]],
) -> None:
    use_case = _set_markups(gateway_repository, uow, RecordingEventPublisher())
    with pytest.raises(ValidationError) as error:
        await use_case(OWNER, _markups(gateway_type, (methods[0], "1"), (methods[1], "2")))
    assert error.value.code is ErrorCode.MARKUP_METHOD_DUPLICATE
