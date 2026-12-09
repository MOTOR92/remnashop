from decimal import Decimal
from typing import Optional
from uuid import UUID

from remnapy.enums import TrafficLimitStrategy

from app.core.dto import ResponseModel
from app.core.enums import Currency


# outside api/: transactions returns it too, and subscriptions.api would pull in the routers
class PlanSnapshotResponse(ResponseModel):
    plan_id: int
    public_code: str
    name: str
    price_paid: Decimal
    currency: Currency
    duration_days: int
    traffic_limit: int
    device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy
    traffic_reset_by_core: bool = False
    is_trial: bool
    internal_squads: list[UUID]
    external_squad: Optional[UUID] = None
    tag: Optional[str] = None
