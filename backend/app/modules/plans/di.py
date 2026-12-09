from dishka import Provider, Scope, provide_all

from app.modules.plans.addon_repository import AddOnRepository
from app.modules.plans.repository import PlanRepository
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


class PlansProvider(Provider):
    scope = Scope.REQUEST

    repositories = provide_all(
        PlanRepository,
        AddOnRepository,
    )
    use_cases = provide_all(
        ListPlansUseCase,
        GetPlanUseCase,
        GetConstructorSettingsUseCase,
        GetPlanShareUrlsUseCase,
        CreatePlanUseCase,
        UpdatePlanUseCase,
        DeletePlanUseCase,
        UpdatePlanDiscountUseCase,
        ReorderPlansUseCase,
        CreateAddOnUseCase,
        DeleteAddOnUseCase,
        GetAddOnUseCase,
        ListAddOnsUseCase,
        UpdateAddOnUseCase,
        UpdateCurrencyRateUseCase,
        AdjustBasePricesUseCase,
        SetConstructorSettingsUseCase,
        SetMatrixPricesUseCase,
        GetPriceBookUseCase,
        PreviewPricingChangeUseCase,
        SwitchAnchorCurrencyUseCase,
    )


def get_plans_providers() -> list[Provider]:
    return [PlansProvider()]
