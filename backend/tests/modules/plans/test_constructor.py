from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.db.uow import UnitOfWork
from app.core.enums import PlanType, Role
from app.core.error_codes import ErrorCode
from app.core.exceptions import PermissionDeniedError, ValidationError
from app.modules.plans.constructor import (
    ConstructorCatalogDto,
    ConstructorOptionDto,
    ConstructorSettingsDto,
    ConstructorVariantDto,
    project_constructor_catalog,
    validate_constructor_plans,
)
from app.modules.plans.dto import (
    CreatePlanDto,
    PlanDto,
    PlanSquadsDto,
    SetPlanDurationDto,
    UpdatePlanDto,
)
from app.modules.plans.repository import PlanRepository
from app.modules.plans.usecases import GetConstructorSettingsUseCase, SetConstructorSettingsUseCase
from app.modules.users import UserDto
from tests.fakes.events import RecordingEventPublisher


def catalog(*variants: ConstructorVariantDto) -> ConstructorCatalogDto:
    return ConstructorCatalogDto(
        version=1,
        options=[ConstructorOptionDto(id="lte", label="LTE")],
        variants=list(variants),
    )


async def variant_plan(
    repo: PlanRepository, name: str, *, gb: int = 100, devices: int = 3
) -> PlanDto:
    plan = await repo.create(
        CreatePlanDto(
            public_code=name,
            name=name,
            type=PlanType.BOTH,
            traffic_limit=gb,
            device_limit=devices,
        )
    )
    await repo.set_durations(
        plan.id, [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("10"))]
    )
    await repo.update_squads(plan.id, PlanSquadsDto(internal_squads=[uuid4()], external_squad=None))
    return await repo.update(UpdatePlanDto(plan_id=plan.id, is_active=True))


@pytest.mark.parametrize(
    "variants",
    [
        [ConstructorVariantDto(plan_id=1, option_ids=["missing"])],
        [ConstructorVariantDto(plan_id=1, option_ids=["lte", "lte"])],
        [
            ConstructorVariantDto(plan_id=1, option_ids=[]),
            ConstructorVariantDto(plan_id=1, option_ids=["lte"]),
        ],
    ],
)
def test_invalid_catalog_references(variants: list[ConstructorVariantDto]) -> None:
    with pytest.raises(PydanticValidationError):
        catalog(*variants)


async def test_settings_are_opt_in_and_replace_atomically(
    plan_repository: PlanRepository, uow: UnitOfWork
) -> None:
    owner = UserDto(id=1, name="owner", role=Role.OWNER)
    customer = UserDto(id=2, name="customer", role=Role.USER)
    read = GetConstructorSettingsUseCase(plan_repository, uow)
    write = SetConstructorSettingsUseCase(plan_repository, uow, RecordingEventPublisher())
    assert await read(owner) == ConstructorSettingsDto(enabled=False, catalog=None)
    base = await variant_plan(plan_repository, "base")
    lte = await variant_plan(plan_repository, "lte")
    config = ConstructorSettingsDto(
        enabled=True,
        catalog=catalog(
            ConstructorVariantDto(plan_id=base.id, option_ids=[]),
            ConstructorVariantDto(plan_id=lte.id, option_ids=["lte"]),
        ),
    )
    with pytest.raises(PermissionDeniedError):
        await write(customer, config)
    assert await write(owner, config) == config
    assert await read(owner) == config
    await write(owner, config.model_copy(update={"enabled": False}))
    disabled = await read(owner)
    assert not disabled.enabled and disabled.catalog == config.catalog
    assert project_constructor_catalog(disabled, [base, lte]) is None
    assert (await plan_repository.get_by_id(base.id)).is_active
    assert (await plan_repository.get_by_id(lte.id)).allow_renewal
    await write(owner, config)
    assert await read(owner) == config


async def test_projection_filters_inaccessible_and_deleted_variants(
    plan_repository: PlanRepository,
) -> None:
    base = await variant_plan(plan_repository, "base")
    lte = await variant_plan(plan_repository, "lte")
    config = ConstructorSettingsDto(
        enabled=True,
        catalog=catalog(
            ConstructorVariantDto(plan_id=base.id, option_ids=[]),
            ConstructorVariantDto(plan_id=lte.id, option_ids=["lte"]),
            ConstructorVariantDto(plan_id=999999, option_ids=["lte"]),
        ),
    )
    assert config.catalog is not None
    with pytest.raises(ValidationError) as error:
        validate_constructor_plans(config.catalog, [base, lte])
    assert error.value.code is ErrorCode.PLAN_CONSTRUCTOR_INVALID
    public = project_constructor_catalog(config, [base])
    assert public is not None
    assert public.options == []
    assert [v.plan_id for v in public.variants] == [base.id]
    assert project_constructor_catalog(config, []) is None


async def test_duplicate_compositions_are_rejected_and_later_edits_fail_closed(
    plan_repository: PlanRepository,
) -> None:
    first = await variant_plan(plan_repository, "first")
    second = await variant_plan(plan_repository, "second", gb=150)
    config = ConstructorSettingsDto(
        enabled=True,
        catalog=catalog(
            ConstructorVariantDto(plan_id=first.id, option_ids=[]),
            ConstructorVariantDto(plan_id=second.id, option_ids=[]),
        ),
    )
    assert config.catalog is not None
    validate_constructor_plans(config.catalog, [first, second])
    duplicate = await plan_repository.update(UpdatePlanDto(plan_id=second.id, traffic_limit=100))
    with pytest.raises(ValidationError):
        validate_constructor_plans(config.catalog, [first, duplicate])
    assert project_constructor_catalog(config, [first, duplicate]) is None
    assert project_constructor_catalog(config, [first]) is not None
