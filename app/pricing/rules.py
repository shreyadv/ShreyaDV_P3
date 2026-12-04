"""Rule DSL: the JSON shape marketing publishes, validated with pydantic.

All money is integer minor units (paise / cents). Percentages are accepted as
numbers with at most two decimals and converted to basis points so that no
float ever touches a price.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

RULE_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,64}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Target(_Strict):
    """Which cart units a rule (or a rule role) can use: by SKU or by category."""

    skus: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _non_empty(self) -> "Target":
        if not self.skus and not self.categories:
            raise ValueError("target needs at least one sku or category")
        return self

    def matches(self, sku: str, category: str) -> bool:
        return sku in self.skus or category in self.categories


class Conditions(_Strict):
    # Applies only on exactly the Nth visit of the calendar month
    # (visit_number is supplied by the ordering channel in the quote request).
    nth_visit: int | None = Field(default=None, ge=1)


class Limit(_Strict):
    # "once per customer per N days": claimed atomically when an order is placed.
    once_per_days: int = Field(ge=1, le=366)


class _RuleBase(_Strict):
    id: str = Field(pattern=RULE_ID_PATTERN)
    name: str = ""
    priority: int = 0  # higher wins ties
    exclusivity_group: str | None = None
    conditions: Conditions = Conditions()
    limit: Limit | None = None
    max_applications: int | None = Field(default=None, ge=1)

    @property
    def effective_max_applications(self) -> int | None:
        """A customer-limited offer can be used once per order."""
        if self.limit is not None:
            return 1 if self.max_applications is None else min(1, self.max_applications)
        return self.max_applications

    @property
    def is_order_level(self) -> bool:
        return False


def _to_bps(v: float) -> int:
    bps = round(v * 100)
    if abs(bps - v * 100) > 1e-6:
        raise ValueError("percent allows at most two decimals")
    if not 0 < bps <= 10_000:
        raise ValueError("percent must be in (0, 100]")
    return bps


class PercentOff(_RuleBase):
    """Percentage off each qualifying unit.

    stackable=False (default): uses the unit; each unit gets at most one
    non-stackable item promotion. stackable=True: applied AFTER those, on the
    unit's remaining price, compounding with other stackable rules (e.g. a 5%
    staff discount on top of a promotion). Stackable rules cannot sit in an
    exclusivity group or carry limits/caps: they always apply when eligible."""

    kind: Literal["percent_off"]
    target: Target
    percent: float
    stackable: bool = False

    @field_validator("percent")
    @classmethod
    def _check(cls, v: float) -> float:
        _to_bps(v)
        return v

    @model_validator(mode="after")
    def _stackable_is_simple(self) -> "PercentOff":
        if self.stackable and (self.exclusivity_group or self.limit or self.max_applications):
            raise ValueError("a stackable rule cannot have exclusivity_group, limit or max_applications")
        return self

    @property
    def bps(self) -> int:
        return _to_bps(self.percent)

    def unit_saving(self, unit_price: int) -> int:
        return pct_of(unit_price, self.bps)


class FixedOff(_RuleBase):
    """Fixed amount off each qualifying unit (never below zero)."""

    kind: Literal["fixed_off"]
    target: Target
    amount: int = Field(gt=0)

    def unit_saving(self, unit_price: int) -> int:
        return min(self.amount, unit_price)


class BuyXGetY(_RuleBase):
    """Buy `buy_qty` units from `buy`, get `get_qty` units from `get` free.

    When buy and get overlap, the cheapest qualifying units in the group are
    the free ones (retailer-favourable, as the problem states).
    """

    kind: Literal["buy_x_get_y"]
    buy: Target
    get: Target
    buy_qty: int = Field(ge=1, le=10)
    get_qty: int = Field(ge=1, le=10)


class BundleComponent(_Strict):
    target: Target
    qty: int = Field(ge=1, le=10)


class Bundle(_RuleBase):
    """These components together cost `bundle_price`."""

    kind: Literal["bundle"]
    components: tuple[BundleComponent, ...] = Field(min_length=1, max_length=6)
    bundle_price: int = Field(ge=0)


class OrderThreshold(_RuleBase):
    """Order-level: spend at least `min_subtotal`, get `percent` or `amount`
    off the order. Applied after item-level promotions, spread across lines.

    threshold_on="gross" (default): checked on the subtotal before any
    discount. "net": checked on the subtotal AFTER item-level promotions, so
    the search may give up item discounts to keep the order above it."""

    kind: Literal["order_threshold"]
    min_subtotal: int = Field(ge=0)
    threshold_on: Literal["gross", "net"] = "gross"
    percent: float | None = None
    amount: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _one_of(self) -> "OrderThreshold":
        if (self.percent is None) == (self.amount is None):
            raise ValueError("order_threshold needs exactly one of percent or amount")
        if self.percent is not None:
            _to_bps(self.percent)
        return self

    @property
    def is_order_level(self) -> bool:
        return True

    def discount_on(self, running_total: int) -> int:
        if self.percent is not None:
            return pct_of(running_total, _to_bps(self.percent))
        return min(self.amount or 0, running_total)


Rule = Annotated[
    Union[PercentOff, FixedOff, BuyXGetY, Bundle, OrderThreshold],
    Field(discriminator="kind"),
]
ItemRule = Union[PercentOff, FixedOff, BuyXGetY, Bundle]


class RuleSetDoc(_Strict):
    rules: tuple[Rule, ...]

    @model_validator(mode="after")
    def _unique_ids(self) -> "RuleSetDoc":
        ids = [r.id for r in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("rule ids must be unique within a rule set")
        return self


RULESET_ADAPTER = TypeAdapter(RuleSetDoc)


def pct_of(amount: int, bps: int) -> int:
    """amount * bps / 10000, rounded half-up, in integers only."""
    return (amount * bps + 5_000) // 10_000


def parse_ruleset(data: dict) -> RuleSetDoc:
    return RULESET_ADAPTER.validate_python(data)
