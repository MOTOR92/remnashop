from typing import Protocol

from app.core.enums import Currency, PaymentGatewayType


class GatewayCurrencies(Protocol):
    # the currency the gateway charges in: the admin's override or the gateway's own
    def currency_of(self, gateway_type: PaymentGatewayType, values: dict[str, str]) -> Currency: ...
