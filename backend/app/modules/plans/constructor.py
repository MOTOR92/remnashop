from typing import Annotated, Literal, Optional, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.plans.dto import PlanDto

OptionId: TypeAlias = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]


class ConstructorOptionDto(BaseModel):
    model_config = ConfigDict(extra="ignore", json_schema_serialization_defaults_required=True)

    id: OptionId
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ConstructorVariantDto(BaseModel):
    model_config = ConfigDict(extra="ignore", json_schema_serialization_defaults_required=True)

    plan_id: int = Field(gt=0, strict=True)
    option_ids: list[OptionId] = Field(max_length=64)


class ConstructorCatalogDto(BaseModel):
    model_config = ConfigDict(extra="ignore", json_schema_serialization_defaults_required=True)

    version: Literal[1]
    options: list[ConstructorOptionDto] = Field(max_length=64)
    variants: list[ConstructorVariantDto] = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def check_references(self) -> "ConstructorCatalogDto":
        options = {option.id for option in self.options}
        if len(options) != len(self.options):
            raise ValueError("Duplicate constructor option")
        plans = set()
        for variant in self.variants:
            ids = set(variant.option_ids)
            if variant.plan_id in plans:
                raise ValueError("Duplicate constructor plan")
            if len(ids) != len(variant.option_ids) or not ids <= options:
                raise ValueError("Invalid constructor option references")
            plans.add(variant.plan_id)
        return self


class ConstructorSettingsDto(BaseModel):
    model_config = ConfigDict(extra="ignore", json_schema_serialization_defaults_required=True)

    enabled: bool = Field(strict=True)
    catalog: Optional[ConstructorCatalogDto]

    @model_validator(mode="after")
    def check_enabled(self) -> "ConstructorSettingsDto":
        if self.enabled and self.catalog is None:
            raise ValueError("An enabled constructor needs a catalog")
        return self


def is_constructor_plan(plan: PlanDto) -> bool:
    return not plan.is_trial and plan.traffic_limit > 0 and plan.device_limit > 0


def _composition(plan: PlanDto, variant: ConstructorVariantDto) -> tuple[int, int, tuple[str, ...]]:
    return plan.traffic_limit, plan.device_limit, tuple(sorted(variant.option_ids))


def validate_constructor_plans(catalog: ConstructorCatalogDto, plans: list[PlanDto]) -> None:
    by_id = {plan.id: plan for plan in plans}
    seen: set[tuple[int, int, tuple[str, ...]]] = set()
    for variant in catalog.variants:
        plan = by_id.get(variant.plan_id)
        if plan is None or not is_constructor_plan(plan):
            raise ValidationError(
                f"Plan '{variant.plan_id}' is not a constructor variant",
                code=ErrorCode.PLAN_CONSTRUCTOR_INVALID,
            )
        composition = _composition(plan, variant)
        if composition in seen:
            raise ValidationError(
                "Constructor variants have the same composition",
                code=ErrorCode.PLAN_CONSTRUCTOR_INVALID,
            )
        seen.add(composition)


def project_constructor_catalog(
    settings: ConstructorSettingsDto, purchasable: list[PlanDto]
) -> Optional[ConstructorCatalogDto]:
    if not settings.enabled or settings.catalog is None:
        return None
    by_id = {
        plan.id: plan
        for plan in purchasable
        if is_constructor_plan(plan) and plan.sellable_durations()
    }
    variants = [v for v in settings.catalog.variants if v.plan_id in by_id]
    if not variants:
        return None
    # A subsequent plan edit can make two variants indistinguishable. Keep
    # the ordinary catalog usable rather than choosing an arbitrary plan.
    if len({_composition(by_id[v.plan_id], v) for v in variants}) != len(variants):
        return None
    used = {option_id for v in variants for option_id in v.option_ids}
    return ConstructorCatalogDto(
        version=1,
        options=[option for option in settings.catalog.options if option.id in used],
        variants=variants,
    )
