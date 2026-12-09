from decimal import Decimal

from app.core.db.uow import UnitOfWork
from app.core.enums import Currency, PlanType, Role
from app.modules.plans.constructor import ConstructorSettingsDto, ConstructorVariantDto
from app.modules.plans.dto import CreatePlanDto, UpdatePlanDto
from app.modules.plans.repository import PlanRepository
from app.modules.plans.usecases import SetConstructorSettingsUseCase
from app.modules.pricing import PricingRepository
from app.modules.subscriptions.dto import ListActivePlansDto
from app.modules.subscriptions.usecases import ListActivePlansUseCase
from app.modules.transactions.repository import TransactionRepository
from app.modules.users import UserDto
from tests.fakes.events import RecordingEventPublisher
from tests.modules.plans.test_constructor import catalog, variant_plan
from tests.modules.subscriptions.factories import make_eligibility


async def test_catalog_keeps_native_prices_and_omits_inactive_options(
    plan_repository: PlanRepository, uow: UnitOfWork
) -> None:
    owner = UserDto(id=1, name="owner", role=Role.OWNER)
    buyer = UserDto(id=2, name="buyer", role=Role.USER)
    base = await variant_plan(plan_repository, "basic")
    lte = await variant_plan(plan_repository, "lte")
    old = await plan_repository.create(
        CreatePlanDto(
            public_code="legacy",
            name="legacy",
            type=PlanType.BOTH,
            traffic_limit=200,
            device_limit=5,
        )
    )
    await SetConstructorSettingsUseCase(plan_repository, uow, RecordingEventPublisher())(
        owner,
        ConstructorSettingsDto(
            enabled=True,
            catalog=catalog(
                ConstructorVariantDto(plan_id=base.id, option_ids=[]),
                ConstructorVariantDto(plan_id=lte.id, option_ids=["lte"]),
            ),
        ),
    )
    list_catalog = ListActivePlansUseCase(
        plan_repository,
        PricingRepository(plan_repository.session),
        make_eligibility(plan_repository.session),
        uow,
        TransactionRepository(plan_repository.session),
    )
    normal = await list_catalog(buyer)
    assert normal.constructor_catalog is None
    enabled = await list_catalog(buyer, ListActivePlansDto(include_constructor=True))
    assert enabled.plans == normal.plans
    assert enabled.constructor_catalog is not None
    assert {v.plan_id for v in enabled.constructor_catalog.variants} == {base.id, lte.id}
    usd = next(p for p in enabled.plans[0].durations[0].prices if p.currency is Currency.USD)
    assert usd.price == Decimal("10")
    by_code = await list_catalog(
        buyer, ListActivePlansDto(plan_code=base.public_code, include_constructor=True)
    )
    assert by_code.constructor_catalog is None
    await plan_repository.update(UpdatePlanDto(plan_id=lte.id, is_active=False))
    reduced = await list_catalog(buyer, ListActivePlansDto(include_constructor=True))
    assert reduced.constructor_catalog is not None
    assert reduced.constructor_catalog.options == []
    assert [v.plan_id for v in reduced.constructor_catalog.variants] == [base.id]
    assert (await plan_repository.get_by_id(old.id)) == old
    assert (await plan_repository.get_by_id(lte.id)).allow_renewal
