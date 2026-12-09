from typing import Any, Optional

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.base import BaseSql
from app.core.db.timestamp import TimestampMixin


class PlanConstructorSettings(BaseSql, TimestampMixin):
    __tablename__ = "plan_constructor_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False, server_default="false")
    catalog: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB(none_as_null=True))
