from dishka import FromDishka
from dishka.integrations.fastapi import inject
from fastapi import APIRouter, Depends

from app.api.dependencies.admin import require_admin, require_admin_user
from app.api.errors import error_responses
from app.core.actor import Actor
from app.core.config import AppConfig
from app.core.enums import PaymentGatewayType
from app.modules.gateways.api.schemas import (
    GatewayCatalogEntryResponse,
    GatewayCatalogResponse,
    GatewayFieldConditionResponse,
    GatewayFieldSpecResponse,
    GatewayListResponse,
    GatewayMarkupListResponse,
    GatewayMarkupResponse,
    GatewayResponse,
    ReorderGatewaysRequest,
    SetGatewayMarkupsRequest,
    SetRecommendedGatewayRequest,
    UpdateGatewayRequest,
    UpdateGatewaySettingsRequest,
)
from app.modules.gateways.dto import (
    GatewayMarkupDto,
    PaymentGatewayDto,
    PaymentMethodMarkupDto,
    ReorderGatewaysDto,
    SetGatewayActiveDto,
    SetGatewayMarkupsDto,
    SetRecommendedGatewayDto,
    UpdateGatewayChannelsDto,
    UpdateGatewaySettingsDto,
)
from app.modules.gateways.field_catalog import GATEWAY_FIELD_CATALOG
from app.modules.gateways.gateway_settings import gateway_defaults
from app.modules.gateways.ports import GatewayCurrencies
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
from app.modules.users import UserDto

router = APIRouter(prefix="/gateways", tags=["gateways"])


def _gateway(gateway: PaymentGatewayDto, currencies: GatewayCurrencies) -> GatewayResponse:
    currency = currencies.currency_of(gateway.type, gateway.values)
    return GatewayResponse.model_validate(
        {
            **gateway.model_dump(),
            "currency": currency,
            "defaults": gateway_defaults(currency),
        }
    )


def _gateway_list(
    gateways: list[PaymentGatewayDto], currencies: GatewayCurrencies
) -> GatewayListResponse:
    items = [_gateway(gateway, currencies) for gateway in gateways]
    return GatewayListResponse(items=items, total=len(items))


def _markup_list(markups: list[PaymentMethodMarkupDto]) -> GatewayMarkupListResponse:
    items = [GatewayMarkupResponse.model_validate(m, from_attributes=True) for m in markups]
    return GatewayMarkupListResponse(items=items, total=len(items))


@router.get("/markups", response_model=GatewayMarkupListResponse)
@inject
async def list_gateway_markups(
    use_case: FromDishka[ListMarkupsUseCase],
    actor: Actor = Depends(require_admin),
) -> GatewayMarkupListResponse:
    return _markup_list(await use_case(actor))


# every markup of the gateway at once; one left out is taken off
@router.put(
    "/markups/{gateway_type}",
    response_model=GatewayMarkupListResponse,
    responses=error_responses(400),
)
@inject
async def set_gateway_markups(
    gateway_type: PaymentGatewayType,
    payload: SetGatewayMarkupsRequest,
    use_case: FromDishka[SetGatewayMarkupsUseCase],
    actor: Actor = Depends(require_admin),
) -> GatewayMarkupListResponse:
    markups = await use_case(
        actor,
        SetGatewayMarkupsDto(
            gateway_type=gateway_type,
            markups=[
                GatewayMarkupDto(method=item.method, percent=item.percent) for item in payload.items
            ],
        ),
    )
    return _markup_list(markups)


@router.get("", response_model=GatewayListResponse)
@inject
async def list_gateways(
    use_case: FromDishka[ListGatewaysUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayListResponse:
    gateways = await use_case(actor)
    return _gateway_list(gateways, currencies)


@router.get("/catalog", response_model=GatewayCatalogResponse)
@inject
async def get_gateway_catalog(
    config: FromDishka[AppConfig],
    actor: UserDto = Depends(require_admin_user),
) -> GatewayCatalogResponse:
    # static schema metadata, no secrets: no usecase or Permission, dashboard
    # sessions only (like GET /permissions/catalog)
    items = [
        GatewayCatalogEntryResponse(
            type=gateway_type,
            # payments go through the bot, not an inbound callback
            webhook_url=(
                None
                if gateway_type == PaymentGatewayType.TELEGRAM_STARS
                else config.get_webhook(gateway_type)
            ),
            fields=[
                GatewayFieldSpecResponse(
                    key=field_spec.key,
                    kind=field_spec.kind.value,
                    required=field_spec.required,
                    options=list(field_spec.options),
                    hidden_when=(
                        GatewayFieldConditionResponse(
                            field=field_spec.hidden_when[0], value=field_spec.hidden_when[1]
                        )
                        if field_spec.hidden_when is not None
                        else None
                    ),
                    group=field_spec.group,
                    requires_all_channels=field_spec.requires_all_channels,
                    required_unless=field_spec.required_unless,
                )
                for field_spec in field_specs
            ],
        )
        for gateway_type, field_specs in GATEWAY_FIELD_CATALOG.items()
    ]
    return GatewayCatalogResponse(items=items, total=len(items))


@router.put(
    "/{gateway_type}/settings", response_model=GatewayResponse, responses=error_responses(400)
)
@inject
async def update_gateway_settings(
    gateway_type: PaymentGatewayType,
    payload: UpdateGatewaySettingsRequest,
    use_case: FromDishka[UpdateGatewaySettingsUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayResponse:
    gateway = await use_case(
        actor, UpdateGatewaySettingsDto(type=gateway_type, values=payload.values)
    )
    return _gateway(gateway, currencies)


@router.patch("/{gateway_type}", response_model=GatewayResponse, responses=error_responses(400))
@inject
async def update_gateway(
    gateway_type: PaymentGatewayType,
    payload: UpdateGatewayRequest,
    use_case: FromDishka[UpdateGatewayChannelsUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayResponse:
    gateway = await use_case(
        actor,
        UpdateGatewayChannelsDto(
            type=gateway_type,
            telegram_enabled=payload.telegram_enabled,
            cabinet_enabled=payload.cabinet_enabled,
        ),
    )
    return _gateway(gateway, currencies)


@router.post(
    "/{gateway_type}/actions/enable", response_model=GatewayResponse, responses=error_responses(400)
)
@inject
async def enable_gateway(
    gateway_type: PaymentGatewayType,
    use_case: FromDishka[SetGatewayActiveUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayResponse:
    gateway = await use_case(actor, SetGatewayActiveDto(type=gateway_type, is_active=True))
    return _gateway(gateway, currencies)


@router.post("/{gateway_type}/actions/disable", response_model=GatewayResponse)
@inject
async def disable_gateway(
    gateway_type: PaymentGatewayType,
    use_case: FromDishka[SetGatewayActiveUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayResponse:
    gateway = await use_case(actor, SetGatewayActiveDto(type=gateway_type, is_active=False))
    return _gateway(gateway, currencies)


@router.post("/actions/reorder", response_model=GatewayListResponse, responses=error_responses(400))
@inject
async def reorder_gateways(
    payload: ReorderGatewaysRequest,
    use_case: FromDishka[ReorderGatewaysUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayListResponse:
    gateways = await use_case(actor, ReorderGatewaysDto(ordered_types=payload.types))
    return _gateway_list(gateways, currencies)


@router.put("/recommended", response_model=GatewayListResponse, responses=error_responses(400))
@inject
async def set_recommended_gateway(
    payload: SetRecommendedGatewayRequest,
    use_case: FromDishka[SetRecommendedGatewayUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayListResponse:
    gateways = await use_case(
        actor, SetRecommendedGatewayDto(type=payload.gateway_type, method=payload.method)
    )
    return _gateway_list(gateways, currencies)


@router.delete("/recommended", response_model=GatewayListResponse)
@inject
async def clear_recommended_gateway(
    use_case: FromDishka[ClearRecommendedGatewayUseCase],
    currencies: FromDishka[GatewayCurrencies],
    actor: Actor = Depends(require_admin),
) -> GatewayListResponse:
    gateways = await use_case(actor)
    return _gateway_list(gateways, currencies)
