from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.core.constants import MAX_MARKUP_PERCENT
from app.core.dto import ResponseModel
from app.core.enums import Currency, PaymentGatewayType, PaymentMethodKind


class GatewayResponse(ResponseModel):
    type: PaymentGatewayType
    order_index: int
    is_active: bool
    is_configured: bool
    flags: dict[str, bool]
    values: dict[str, str]
    splits_channels: bool
    telegram_enabled: bool
    cabinet_enabled: bool
    is_recommended: bool
    recommended_method: Optional[PaymentMethodKind]
    # what the gateway charges in, amount fields included
    currency: Currency
    # what a blank field stands for where that depends on the other settings, by key
    defaults: dict[str, str]


class UpdateGatewaySettingsRequest(BaseModel):
    values: dict[str, str] = Field(min_length=1)


class UpdateGatewayRequest(BaseModel):
    telegram_enabled: Optional[bool] = None
    cabinet_enabled: Optional[bool] = None


class SetRecommendedGatewayRequest(BaseModel):
    gateway_type: PaymentGatewayType
    # YooKassa's row of that method; None: its full payment page or another gateway's one row
    method: Optional[PaymentMethodKind] = None


class GatewayMarkupRequest(BaseModel):
    # null: the gateway as a whole, YooKassa's full payment page included
    method: Optional[PaymentMethodKind] = None
    percent: Decimal = Field(gt=0, le=MAX_MARKUP_PERCENT, decimal_places=2)


class SetGatewayMarkupsRequest(BaseModel):
    items: list[GatewayMarkupRequest]


class GatewayMarkupResponse(ResponseModel):
    gateway_type: PaymentGatewayType
    method: Optional[PaymentMethodKind]
    percent: Decimal


class GatewayMarkupListResponse(ResponseModel):
    items: list[GatewayMarkupResponse]
    total: int


class ReorderGatewaysRequest(BaseModel):
    types: list[PaymentGatewayType]


class GatewayFieldConditionResponse(ResponseModel):
    field: str
    value: str


class GatewayFieldSpecResponse(ResponseModel):
    key: str
    kind: Literal[
        "text", "secret", "number", "boolean", "url", "choice", "ordered_choices", "amount"
    ]
    options: list[str]
    required: bool
    group: Optional[str]
    requires_all_channels: bool
    required_unless: Optional[str]
    hidden_when: Optional[GatewayFieldConditionResponse]


class GatewayCatalogEntryResponse(ResponseModel):
    type: PaymentGatewayType
    webhook_url: Optional[str]
    fields: list[GatewayFieldSpecResponse]


class GatewayCatalogResponse(ResponseModel):
    items: list[GatewayCatalogEntryResponse]
    total: int


class GatewayListResponse(ResponseModel):
    items: list[GatewayResponse]
    total: int
