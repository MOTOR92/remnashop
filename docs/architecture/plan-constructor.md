# Configurable plan catalog

The constructor is an optional presentation of existing native plans. Each variant
references one plan ID and a set of named option IDs. Traffic and device limits,
durations, price overrides, availability, discounts and panel squads still belong to
that plan. A label does not grant an entitlement by itself.

An administrator with plan view/update permissions reads or replaces the complete
configuration at `GET/PUT /plans/constructor-settings`. The catalog has version 1,
an option list (ID and label), and variants (plan ID and option IDs). Enable it only
after creating the variants and their prices in Plans/Pricing. To remove an option
from sale, deactivate the corresponding plans; removing them from the constructor
alone leaves them as ordinary plans. Keep legacy plans and their prices intact;
`allow_renewal` is independent of `is_active`. For different entitlements create
a new plan rather than changing the terms of a plan already sold to customers.

Only the ordinary authenticated customer catalog adds `constructor_catalog`.
It contains the intersection with the plans that customer can buy, and only options
used by those variants. Renewal and public-code catalogs have no constructor metadata.
If plans disappear or their limits become invalid, they are excluded. If two remaining
variants have identical compositions, the constructor is omitted rather than choosing
one of them. The existing list remains available.

The cabinet resolves the chosen composition to a native plan ID and uses the existing
quote and checkout endpoints. The server still validates access, duration, discounts
and expected price, freezes the order's plan snapshot, and applies the verified
payment through the existing fulfillment path. No new payment entity or credit ledger
is introduced.

Disable the constructor to return to the ordinary plan list. This does not disable
sales or renewals, change prices, or alter pending orders. To discontinue sales of
a particular variant, use the existing plan activation switch.
