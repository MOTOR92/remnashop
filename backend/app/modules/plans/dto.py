from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Final, Literal, Optional
from uuid import UUID

from pydantic import Field
from remnapy.enums import TrafficLimitStrategy

from app.core.dto import BaseDto, TimestampMixin
from app.core.enums import AddOnType, Currency, Locale, PlanAvailability, PlanBadge, PlanType
from app.modules.pricing import (
    CurrencyRateDto,
    PinnedPriceAction,
    PriceAdjustMode,
    PriceAdjustScope,
    PricingSettingsDto,
    UpdateCurrencyRateDto,
)

# lucide_dev's "box", given to a plan created without an icon
DEFAULT_PLAN_ICON_EMOJI_ID: Final[str] = "5429613693287578957"
DEFAULT_PLAN_ICON_EMOJI_FALLBACK: Final[str] = "📦"


class PlanPriceOverrideDto(BaseDto):
    currency: Currency
    price: Decimal


class PlanDurationDto(BaseDto):
    id: int
    days: int
    order_index: int = 0
    base_price: Decimal
    overrides: list[PlanPriceOverrideDto] = Field(default_factory=list)

    @property
    def is_free(self) -> bool:
        return self.base_price == 0 and all(o.price == 0 for o in self.overrides)


@dataclass(frozen=True, kw_only=True)
class PlanTranslationDto:
    locale: Locale
    name: str
    description: Optional[str] = None


class PlanDto(BaseDto, TimestampMixin):
    public_code: str
    name: str
    description: Optional[str] = None
    tag: Optional[str] = None
    badge: Optional[PlanBadge] = None
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None
    type: PlanType
    availability: PlanAvailability = PlanAvailability.ALL
    traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET
    traffic_reset_by_core: bool = False
    traffic_limit: int
    device_limit: int
    allowed_telegram_ids: list[int] = Field(default_factory=list)
    allowed_emails: list[str] = Field(default_factory=list)
    internal_squads: list[UUID] = Field(default_factory=list)
    external_squad: Optional[UUID] = None
    order_index: int = 0
    is_active: bool = False
    is_trial: bool = False
    allow_bonus_days: bool = True
    allow_promocodes: bool = True
    allow_renewal: bool = True
    discount_percent: int = 0
    discount_starts_at: Optional[datetime] = None
    discount_ends_at: Optional[datetime] = None
    discount_purchase_limit: Optional[int] = None
    durations: list[PlanDurationDto] = Field(default_factory=list)
    translations: list[PlanTranslationDto] = Field(default_factory=list)

    def _translation(self, locale: Locale) -> Optional[PlanTranslationDto]:
        return next((item for item in self.translations if item.locale == locale), None)

    def display_name(self, locale: Locale) -> str:
        translation = self._translation(locale)
        return translation.name if translation is not None else self.name

    def display_description(self, locale: Locale) -> Optional[str]:
        translation = self._translation(locale)
        # an empty one shows the plan's own, as an untranslated name does
        if translation is not None and translation.description:
            return translation.description
        return self.description

    def localized_names(self) -> dict[Locale, str]:
        return {item.locale: item.name for item in self.translations}

    def sellable_durations(self) -> list[PlanDurationDto]:
        # a trial plan offers only its one duration; a 0 base price with a pinned price
        # (a migrated duration without an anchor price) would sell free in the anchor
        if self.is_trial:
            return self.durations[:1]
        return [d for d in self.durations if d.base_price > 0 or d.is_free]

    def renewable_durations(self) -> list[PlanDurationDto]:
        # renewing a free duration would extend it for nothing, again and again
        return [d for d in self.sellable_durations() if not d.is_free]

    def free_trial_duration(self) -> Optional[PlanDurationDto]:
        # what a "get trial" button activates; a paid trial is bought at checkout
        durations = self.sellable_durations() if self.is_trial else []
        return durations[0] if durations and durations[0].base_price == 0 else None

    def active_discount(self, now: datetime, used: int = 0) -> int:
        if self.discount_purchase_limit is not None and used >= self.discount_purchase_limit:
            return 0
        if self.discount_starts_at is not None and now < self.discount_starts_at:
            return 0
        if self.discount_ends_at is not None and now >= self.discount_ends_at:
            return 0
        return self.discount_percent


@dataclass(frozen=True, kw_only=True)
class SetPlanDurationDto:
    days: int
    order_index: int
    base_price: Decimal


@dataclass(frozen=True, kw_only=True)
class PlanSquadsDto:
    internal_squads: list[UUID]
    external_squad: Optional[UUID]


@dataclass(frozen=True, kw_only=True)
class PlanAccessDto:
    availability: PlanAvailability
    allowed_telegram_ids: list[int]
    allowed_emails: list[str]


@dataclass(frozen=True, kw_only=True)
class PlanPartsDto:
    """Parts of a plan with permissions of their own, saved with its fields;
    None leaves a part as it is."""

    durations: Optional[list[SetPlanDurationDto]] = None
    squads: Optional[PlanSquadsDto] = None
    access: Optional[PlanAccessDto] = None


@dataclass(frozen=True, kw_only=True)
class CreatePlanDto:
    name: str
    type: PlanType
    traffic_limit: int
    device_limit: int
    description: Optional[str] = None
    tag: Optional[str] = None
    badge: Optional[PlanBadge] = None
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None
    traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET
    traffic_reset_by_core: bool = False
    is_trial: bool = False
    allow_bonus_days: bool = True
    allow_promocodes: bool = True
    allow_renewal: bool = True
    translations: list[PlanTranslationDto] = field(default_factory=list)
    # left unset by the API: CreatePlanUseCase generates it
    public_code: Optional[str] = None
    parts: PlanPartsDto = field(default_factory=PlanPartsDto)


@dataclass(frozen=True, kw_only=True)
class UpdatePlanDto:
    plan_id: int
    name: Optional[str] = None
    description: Optional[str] = None
    tag: Optional[str] = None
    badge: Optional[PlanBadge] = None
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None
    type: Optional[PlanType] = None
    traffic_limit_strategy: Optional[TrafficLimitStrategy] = None
    traffic_reset_by_core: Optional[bool] = None
    traffic_limit: Optional[int] = None
    device_limit: Optional[int] = None
    is_active: Optional[bool] = None
    is_trial: Optional[bool] = None
    allow_bonus_days: Optional[bool] = None
    allow_promocodes: Optional[bool] = None
    allow_renewal: Optional[bool] = None
    # replaces every translation when set
    translations: Optional[list[PlanTranslationDto]] = None
    # fields sent as null: None above means "leave as is", these are emptied
    cleared: frozenset[str] = frozenset()
    parts: PlanPartsDto = field(default_factory=PlanPartsDto)


@dataclass(frozen=True, kw_only=True)
class SetPlanPriceOverrideDto:
    plan_id: int
    days: int
    currency: Currency
    price: Optional[Decimal]


@dataclass(frozen=True, kw_only=True)
class SetPlanDurationBasePriceDto:
    plan_id: int
    days: int
    base_price: Decimal


@dataclass(frozen=True, kw_only=True)
class UpdatePlanDiscountDto:
    plan_id: int
    discount_percent: int
    discount_starts_at: Optional[datetime]
    discount_ends_at: Optional[datetime]
    discount_purchase_limit: Optional[int]


@dataclass(frozen=True, kw_only=True)
class ReorderPlansDto:
    plan_ids: list[int]


class AddOnPriceOverrideDto(BaseDto):
    currency: Currency
    price: Decimal


class AddOnDto(BaseDto, TimestampMixin):
    name: str
    type: AddOnType
    amount: int
    order_index: int = 0
    is_active: bool = False
    base_price: Decimal
    overrides: list[AddOnPriceOverrideDto] = Field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class CreateAddOnDto:
    name: str
    type: AddOnType
    amount: int
    base_price: Decimal


@dataclass(frozen=True, kw_only=True)
class UpdateAddOnDto:
    addon_id: int
    name: Optional[str] = None
    type: Optional[AddOnType] = None
    amount: Optional[int] = None
    is_active: Optional[bool] = None


@dataclass(frozen=True, kw_only=True)
class SetAddOnBasePriceDto:
    addon_id: int
    base_price: Decimal


@dataclass(frozen=True, kw_only=True)
class SetAddOnPriceOverrideDto:
    addon_id: int
    currency: Currency
    price: Optional[Decimal]


@dataclass(frozen=True, kw_only=True)
class SetMatrixPricesDto:
    plan_base_prices: list[SetPlanDurationBasePriceDto]
    plan_overrides: list[SetPlanPriceOverrideDto]
    addon_base_prices: list[SetAddOnBasePriceDto]
    addon_overrides: list[SetAddOnPriceOverrideDto]


class PriceBookCell(BaseDto):
    currency: Currency
    amount: Decimal
    is_pinned: bool


class PriceBookRow(BaseDto):
    kind: Literal["plan_duration", "addon"]
    ref_id: int
    plan_id: Optional[int] = None
    # plain plan/add-on name; the client adds the duration from `days` in its own language
    name: str
    days: Optional[int]
    base_price: Decimal
    cells: list[PriceBookCell]
    # a trial plan's duration at 0: nothing to price, every currency is 0
    is_free_trial: bool = False


class PriceBookDto(BaseDto):
    rate_table: list[CurrencyRateDto]
    settings: PricingSettingsDto
    plans: list[PriceBookRow]
    addons: list[PriceBookRow]


@dataclass(frozen=True, kw_only=True)
class SwitchAnchorCurrencyDto:
    new_anchor: Currency


@dataclass(frozen=True, kw_only=True)
class AdjustBasePricesDto:
    scope: PriceAdjustScope
    mode: PriceAdjustMode = PriceAdjustMode.MULTIPLY
    # MULTIPLY takes the factor; SET the new price, LADDER the base duration's price
    factor: Optional[Decimal] = None
    price: Optional[Decimal] = None
    ladder_base_days: int = 30
    # LADDER: percent off by duration in days (negative is a markup), none for one not listed
    ladder_discounts: dict[int, Decimal] = field(default_factory=dict)
    pinned: PinnedPriceAction = PinnedPriceAction.KEEP
    plan_duration_ids: list[int] = field(default_factory=list)
    addon_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class BasePriceAdjustmentDto:
    plan_prices: dict[int, Decimal] = field(default_factory=dict)
    addon_prices: dict[int, Decimal] = field(default_factory=dict)
    # every pinned price an affected entry ends up with, only for entries whose pins change
    plan_overrides: dict[int, dict[Currency, Decimal]] = field(default_factory=dict)
    addon_overrides: dict[int, dict[Currency, Decimal]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class AnchorSwitchDto:
    factor: Decimal
    rates: dict[Currency, Decimal]
    plan_base_prices: dict[int, Decimal]
    addon_base_prices: dict[int, Decimal]
    # the pins left on entries that had one in the new anchor currency
    plan_overrides: dict[int, dict[Currency, Decimal]] = field(default_factory=dict)
    addon_overrides: dict[int, dict[Currency, Decimal]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class PricingChangePreviewDto:
    # exactly one of the three is set; the usecase checks it
    rate: Optional[UpdateCurrencyRateDto] = None
    anchor: Optional[Currency] = None
    adjust: Optional[AdjustBasePricesDto] = None


class PricingDiffRow(BaseDto):
    # plain plan/add-on name; `days` is set for plan durations, None for add-ons
    name: str
    days: Optional[int] = None
    currency: Currency
    old: Decimal
    new: Decimal


class ScaledAmountDto(BaseDto):
    old: Decimal
    new: Decimal


class PricingDiffDto(BaseDto):
    changes: list[PricingDiffRow]
    affected_count: int
    # set only for an anchor switch, which rescales these along with the prices
    loyalty_thresholds: list[ScaledAmountDto] = Field(default_factory=list)
    rescaled_transactions: int = 0


@dataclass(frozen=True, kw_only=True)
class PlanShareUrlsDto:
    # None = the bot isn't configured or the cabinet's address isn't set
    bot_url: Optional[str] = None
    webcabinet_url: Optional[str] = None
