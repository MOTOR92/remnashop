from decimal import Decimal
from typing import Any

from app.core.constants import ZERO_AMOUNT
from app.modules.transactions.dto import TransactionDto
from tests.modules.subscriptions.factories import make_plan_snapshot


def _order(**values: Any) -> TransactionDto:
    fields: dict[str, Any] = {
        "plan_snapshot": make_plan_snapshot(price_paid=Decimal("30")),
        "method_markup_percent": ZERO_AMOUNT,
        "min_amount_raise": ZERO_AMOUNT,
        "final_price": Decimal("30"),
    }
    fields.update(values)
    return TransactionDto.model_construct(**fields)


def test_plan_paid_excludes_min_amount_raise() -> None:
    order = _order(final_price=Decimal("100"), min_amount_raise=Decimal("70"))

    assert order.plan_paid == Decimal("30")


def test_plan_paid_without_raise_or_markup_is_final_price() -> None:
    assert _order().plan_paid == Decimal("30")
