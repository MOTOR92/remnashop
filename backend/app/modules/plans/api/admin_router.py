from typing import Final

from dishka import FromDishka
from dishka.integrations.fastapi import inject
from fastapi import APIRouter, Depends, status

from app.api.dependencies.admin import require_admin
from app.api.errors import error_responses
from app.core.actor import Actor
from app.core.enums import Currency
from app.modules.plans.api.schemas import (
    AddOnListResponse,
    AddOnResponse,
    AdjustBasePricesRequest,
    ConstructorSettingsRequest,
    ConstructorSettingsResponse,
    CreateAddOnRequest,
    CreatePlanRequest,
    PlanListResponse,
    PlanPartsRequest,
    PlanResponse,
    PlanShareUrlsResponse,
    PlanTranslationRequest,
    PreviewPricingChangeRequest,
    PriceBookResponse,
    PricingDiffResponse,
    ReorderPlansRequest,
    SetMatrixPricesRequest,
    SwitchAnchorRequest,
    UpdateAddOnRequest,
    UpdateCurrencyRateRequest,
    UpdatePlanDiscountRequest,
    UpdatePlanRequest,
)
from app.modules.plans.constructor import ConstructorSettingsDto
from app.modules.plans.dto import (
    AdjustBasePricesDto,
    CreateAddOnDto,
    CreatePlanDto,
    PlanAccessDto,
    PlanPartsDto,
    PlanSquadsDto,
    PlanTranslationDto,
    PricingChangePreviewDto,
    ReorderPlansDto,
    SetAddOnBasePriceDto,
    SetAddOnPriceOverrideDto,
    SetMatrixPricesDto,
    SetPlanDurationBasePriceDto,
    SetPlanDurationDto,
    SetPlanPriceOverrideDto,
    SwitchAnchorCurrencyDto,
    UpdateAddOnDto,
    UpdatePlanDiscountDto,
    UpdatePlanDto,
)
from app.modules.plans.usecases import (
    AdjustBasePricesUseCase,
    CreateAddOnUseCase,
    CreatePlanUseCase,
    DeleteAddOnUseCase,
    DeletePlanUseCase,
    GetAddOnUseCase,
    GetConstructorSettingsUseCase,
    GetPlanShareUrlsUseCase,
    GetPlanUseCase,
    GetPriceBookUseCase,
    ListAddOnsUseCase,
    ListPlansUseCase,
    PreviewPricingChangeUseCase,
    ReorderPlansUseCase,
    SetConstructorSettingsUseCase,
    SetMatrixPricesUseCase,
    SwitchAnchorCurrencyUseCase,
    UpdateAddOnUseCase,
    UpdateCurrencyRateUseCase,
    UpdatePlanDiscountUseCase,
    UpdatePlanUseCase,
)
from app.modules.pricing import UpdateCurrencyRateDto

# optional texts an admin can empty by sending null
_CLEARABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {"description", "tag", "badge", "icon_emoji_id", "icon_emoji_fallback"}
)


def _translations(items: list[PlanTranslationRequest]) -> list[PlanTranslationDto]:
    return [
        PlanTranslationDto(locale=item.locale, name=item.name, description=item.description)
        for item in items
    ]


def _parts(payload: PlanPartsRequest) -> PlanPartsDto:
    return PlanPartsDto(
        durations=(
            [
                SetPlanDurationDto(
                    days=duration.days,
                    order_index=duration.order_index,
                    base_price=duration.base_price,
                )
                for duration in payload.durations
            ]
            if payload.durations is not None
            else None
        ),
        squads=(
            PlanSquadsDto(
                internal_squads=payload.squads.internal_squads,
                external_squad=payload.squads.external_squad,
            )
            if payload.squads is not None
            else None
        ),
        access=(
            PlanAccessDto(
                availability=payload.access.availability,
                allowed_telegram_ids=payload.access.allowed_telegram_ids,
                allowed_emails=payload.access.allowed_emails,
            )
            if payload.access is not None
            else None
        ),
    )


router = APIRouter(prefix="/plans", tags=["plans"])
addons_router = APIRouter(prefix="/addons", tags=["addons"])
pricing_router = APIRouter(prefix="/pricing", tags=["pricing"])


@router.get("/constructor-settings", response_model=ConstructorSettingsResponse)
@inject
async def get_constructor_settings(
    use_case: FromDishka[GetConstructorSettingsUseCase],
    actor: Actor = Depends(require_admin),
) -> ConstructorSettingsResponse:
    return ConstructorSettingsResponse.model_validate(await use_case(actor), from_attributes=True)


@router.put(
    "/constructor-settings",
    response_model=ConstructorSettingsResponse,
    responses=error_responses(400),
)
@inject
async def set_constructor_settings(
    payload: ConstructorSettingsRequest,
    use_case: FromDishka[SetConstructorSettingsUseCase],
    actor: Actor = Depends(require_admin),
) -> ConstructorSettingsResponse:
    result = await use_case(
        actor, ConstructorSettingsDto(enabled=payload.enabled, catalog=payload.catalog)
    )
    return ConstructorSettingsResponse.model_validate(result, from_attributes=True)


@router.get("", response_model=PlanListResponse)
@inject
async def list_plans(
    use_case: FromDishka[ListPlansUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanListResponse:
    plans = await use_case(actor)
    items = [PlanResponse.model_validate(plan, from_attributes=True) for plan in plans]
    return PlanListResponse(items=items, total=len(items))


@router.post(
    "",
    response_model=PlanResponse,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(400, 409),
)
@inject
async def create_plan(
    payload: CreatePlanRequest,
    use_case: FromDishka[CreatePlanUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanResponse:
    plan = await use_case(
        actor,
        CreatePlanDto(
            name=payload.name,
            description=payload.description,
            tag=payload.tag,
            badge=payload.badge,
            icon_emoji_id=payload.icon_emoji_id,
            icon_emoji_fallback=payload.icon_emoji_fallback,
            type=payload.type,
            traffic_limit_strategy=payload.traffic_limit_strategy,
            traffic_limit=payload.traffic_limit,
            device_limit=payload.device_limit,
            is_trial=payload.is_trial,
            allow_bonus_days=payload.allow_bonus_days,
            allow_promocodes=payload.allow_promocodes,
            allow_renewal=payload.allow_renewal,
            translations=_translations(payload.translations),
            parts=_parts(payload),
        ),
    )
    return PlanResponse.model_validate(plan, from_attributes=True)


@router.post("/actions/reorder", response_model=PlanListResponse, responses=error_responses(400))
@inject
async def reorder_plans(
    payload: ReorderPlansRequest,
    use_case: FromDishka[ReorderPlansUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanListResponse:
    plans = await use_case(actor, ReorderPlansDto(plan_ids=payload.plan_ids))
    items = [PlanResponse.model_validate(plan, from_attributes=True) for plan in plans]
    return PlanListResponse(items=items, total=len(items))


@router.patch(
    "/{plan_id:int}", response_model=PlanResponse, responses=error_responses(400, 404, 409)
)
@inject
async def update_plan(
    plan_id: int,
    payload: UpdatePlanRequest,
    use_case: FromDishka[UpdatePlanUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanResponse:
    plan = await use_case(
        actor,
        UpdatePlanDto(
            plan_id=plan_id,
            name=payload.name,
            description=payload.description,
            tag=payload.tag,
            badge=payload.badge,
            icon_emoji_id=payload.icon_emoji_id,
            icon_emoji_fallback=payload.icon_emoji_fallback,
            type=payload.type,
            traffic_limit_strategy=payload.traffic_limit_strategy,
            traffic_limit=payload.traffic_limit,
            device_limit=payload.device_limit,
            is_active=payload.is_active,
            is_trial=payload.is_trial,
            allow_bonus_days=payload.allow_bonus_days,
            allow_promocodes=payload.allow_promocodes,
            allow_renewal=payload.allow_renewal,
            translations=(
                _translations(payload.translations) if payload.translations is not None else None
            ),
            cleared=frozenset(
                name
                for name in _CLEARABLE_FIELDS & payload.model_fields_set
                if getattr(payload, name) is None
            ),
            parts=_parts(payload),
        ),
    )
    return PlanResponse.model_validate(plan, from_attributes=True)


@router.delete(
    "/{plan_id:int}", status_code=status.HTTP_204_NO_CONTENT, responses=error_responses(404, 409)
)
@inject
async def delete_plan(
    plan_id: int,
    use_case: FromDishka[DeletePlanUseCase],
    actor: Actor = Depends(require_admin),
) -> None:
    await use_case(actor, plan_id)


@router.put(
    "/{plan_id:int}/discount", response_model=PlanResponse, responses=error_responses(400, 404)
)
@inject
async def update_plan_discount(
    plan_id: int,
    payload: UpdatePlanDiscountRequest,
    use_case: FromDishka[UpdatePlanDiscountUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanResponse:
    plan = await use_case(
        actor,
        UpdatePlanDiscountDto(
            plan_id=plan_id,
            discount_percent=payload.discount_percent,
            discount_starts_at=payload.discount_starts_at,
            discount_ends_at=payload.discount_ends_at,
            discount_purchase_limit=payload.discount_purchase_limit,
        ),
    )
    return PlanResponse.model_validate(plan, from_attributes=True)


@router.get("/{plan_id:int}", response_model=PlanResponse, responses=error_responses(404))
@inject
async def get_plan(
    plan_id: int,
    use_case: FromDishka[GetPlanUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanResponse:
    return PlanResponse.model_validate(await use_case(actor, plan_id), from_attributes=True)


@router.get(
    "/{plan_id:int}/share", response_model=PlanShareUrlsResponse, responses=error_responses(404)
)
@inject
async def get_plan_share_urls(
    plan_id: int,
    use_case: FromDishka[GetPlanShareUrlsUseCase],
    actor: Actor = Depends(require_admin),
) -> PlanShareUrlsResponse:
    return PlanShareUrlsResponse.model_validate(
        await use_case(actor, plan_id), from_attributes=True
    )


@addons_router.get("", response_model=AddOnListResponse)
@inject
async def list_addons(
    use_case: FromDishka[ListAddOnsUseCase],
    actor: Actor = Depends(require_admin),
) -> AddOnListResponse:
    addons = await use_case(actor)
    items = [AddOnResponse.model_validate(addon, from_attributes=True) for addon in addons]
    return AddOnListResponse(items=items, total=len(items))


@addons_router.post(
    "",
    response_model=AddOnResponse,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
)
@inject
async def create_addon(
    payload: CreateAddOnRequest,
    use_case: FromDishka[CreateAddOnUseCase],
    actor: Actor = Depends(require_admin),
) -> AddOnResponse:
    addon = await use_case(
        actor,
        CreateAddOnDto(
            name=payload.name,
            type=payload.type,
            amount=payload.amount,
            base_price=payload.base_price,
        ),
    )
    return AddOnResponse.model_validate(addon, from_attributes=True)


@addons_router.patch(
    "/{addon_id:int}", response_model=AddOnResponse, responses=error_responses(404, 409)
)
@inject
async def update_addon(
    addon_id: int,
    payload: UpdateAddOnRequest,
    use_case: FromDishka[UpdateAddOnUseCase],
    actor: Actor = Depends(require_admin),
) -> AddOnResponse:
    addon = await use_case(
        actor,
        UpdateAddOnDto(
            addon_id=addon_id,
            name=payload.name,
            type=payload.type,
            amount=payload.amount,
            is_active=payload.is_active,
        ),
    )
    return AddOnResponse.model_validate(addon, from_attributes=True)


@addons_router.delete(
    "/{addon_id:int}", status_code=status.HTTP_204_NO_CONTENT, responses=error_responses(404, 409)
)
@inject
async def delete_addon(
    addon_id: int,
    use_case: FromDishka[DeleteAddOnUseCase],
    actor: Actor = Depends(require_admin),
) -> None:
    await use_case(actor, addon_id)


@addons_router.get("/{addon_id:int}", response_model=AddOnResponse, responses=error_responses(404))
@inject
async def get_addon(
    addon_id: int,
    use_case: FromDishka[GetAddOnUseCase],
    actor: Actor = Depends(require_admin),
) -> AddOnResponse:
    return AddOnResponse.model_validate(await use_case(actor, addon_id), from_attributes=True)


@pricing_router.get("/book", response_model=PriceBookResponse)
@inject
async def get_price_book(
    use_case: FromDishka[GetPriceBookUseCase],
    actor: Actor = Depends(require_admin),
) -> PriceBookResponse:
    book = await use_case(actor)
    return PriceBookResponse.model_validate(book, from_attributes=True)


@pricing_router.put(
    "/rates/{currency}", response_model=PriceBookResponse, responses=error_responses(400)
)
@inject
async def update_currency_rate(
    currency: Currency,
    payload: UpdateCurrencyRateRequest,
    use_case: FromDishka[UpdateCurrencyRateUseCase],
    actor: Actor = Depends(require_admin),
) -> PriceBookResponse:
    book = await use_case(
        actor,
        UpdateCurrencyRateDto(
            currency=currency,
            rate=payload.rate,
            rounding_mode=payload.rounding_mode,
            charm_ending=payload.charm_ending,
            min_amount=payload.min_amount,
        ),
    )
    return PriceBookResponse.model_validate(book, from_attributes=True)


@pricing_router.post(
    "/actions/switch-anchor", response_model=PriceBookResponse, responses=error_responses(400)
)
@inject
async def switch_anchor_currency(
    payload: SwitchAnchorRequest,
    use_case: FromDishka[SwitchAnchorCurrencyUseCase],
    actor: Actor = Depends(require_admin),
) -> PriceBookResponse:
    book = await use_case(actor, SwitchAnchorCurrencyDto(new_anchor=payload.new_anchor))
    return PriceBookResponse.model_validate(book, from_attributes=True)


@pricing_router.post(
    "/actions/preview", response_model=PricingDiffResponse, responses=error_responses(400)
)
@inject
async def preview_pricing_change(
    payload: PreviewPricingChangeRequest,
    use_case: FromDishka[PreviewPricingChangeUseCase],
    actor: Actor = Depends(require_admin),
) -> PricingDiffResponse:
    rate = None
    if payload.rate is not None:
        rate = UpdateCurrencyRateDto(
            currency=payload.rate.currency,
            rate=payload.rate.rate,
            rounding_mode=payload.rate.rounding_mode,
            charm_ending=payload.rate.charm_ending,
            min_amount=payload.rate.min_amount,
        )
    adjust = None
    if payload.adjust is not None:
        adjust = AdjustBasePricesDto(
            scope=payload.adjust.scope,
            mode=payload.adjust.mode,
            factor=payload.adjust.factor,
            price=payload.adjust.price,
            ladder_base_days=payload.adjust.ladder_base_days,
            ladder_discounts=payload.adjust.ladder_discounts,
            pinned=payload.adjust.pinned,
            plan_duration_ids=payload.adjust.plan_duration_ids,
            addon_ids=payload.adjust.addon_ids,
        )
    diff = await use_case(
        actor, PricingChangePreviewDto(rate=rate, anchor=payload.anchor, adjust=adjust)
    )
    return PricingDiffResponse.model_validate(diff, from_attributes=True)


@pricing_router.post(
    "/bulk/set-prices", response_model=PriceBookResponse, responses=error_responses(400, 404)
)
@inject
async def set_matrix_prices(
    payload: SetMatrixPricesRequest,
    use_case: FromDishka[SetMatrixPricesUseCase],
    actor: Actor = Depends(require_admin),
) -> PriceBookResponse:
    book = await use_case(
        actor,
        SetMatrixPricesDto(
            plan_base_prices=[
                SetPlanDurationBasePriceDto(
                    plan_id=item.plan_id, days=item.days, base_price=item.base_price
                )
                for item in payload.plan_base_prices
            ],
            plan_overrides=[
                SetPlanPriceOverrideDto(
                    plan_id=item.plan_id, days=item.days, currency=item.currency, price=item.price
                )
                for item in payload.plan_overrides
            ],
            addon_base_prices=[
                SetAddOnBasePriceDto(addon_id=item.addon_id, base_price=item.base_price)
                for item in payload.addon_base_prices
            ],
            addon_overrides=[
                SetAddOnPriceOverrideDto(
                    addon_id=item.addon_id, currency=item.currency, price=item.price
                )
                for item in payload.addon_overrides
            ],
        ),
    )
    return PriceBookResponse.model_validate(book, from_attributes=True)


@pricing_router.post("/actions/adjust-base-prices", response_model=PriceBookResponse)
@inject
async def adjust_base_prices(
    payload: AdjustBasePricesRequest,
    use_case: FromDishka[AdjustBasePricesUseCase],
    actor: Actor = Depends(require_admin),
) -> PriceBookResponse:
    book = await use_case(
        actor,
        AdjustBasePricesDto(
            scope=payload.scope,
            mode=payload.mode,
            factor=payload.factor,
            price=payload.price,
            ladder_base_days=payload.ladder_base_days,
            ladder_discounts=payload.ladder_discounts,
            pinned=payload.pinned,
            plan_duration_ids=payload.plan_duration_ids,
            addon_ids=payload.addon_ids,
        ),
    )
    return PriceBookResponse.model_validate(book, from_attributes=True)
