"""API usage report sensors (one service device per config entry).

Counts are ``total`` sensors with ``last_reset`` so Home Assistant's long-term
statistics and statistics graphs work per day / per month. Local estimate only;
see usage.py.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .usage import (
    CATEGORIES,
    CATEGORY_COMMAND,
    CATEGORY_DATA,
    CATEGORY_OTHER,
    CATEGORY_WAKE,
    MONTHLY_DISCOUNT_USD,
    UsageTracker,
    after_discount_usd,
    gross_usd,
    other_as_data_usd,
)

CALLS_UNIT = "calls"
CURRENCY = "USD"
COST_DECIMALS = 4

# Categories shown by default; the others (unpriced state checks, token refresh)
# are diagnostic.
_MAIN_CATEGORIES = (CATEGORY_DATA, CATEGORY_COMMAND, CATEGORY_WAKE)


@dataclass(frozen=True, kw_only=True)
class UsageSensorDescription(SensorEntityDescription):
    """A usage sensor: value and reset time both come from the tracker."""

    value_fn: Callable[[UsageTracker], float | int]
    last_reset_fn: Callable[[UsageTracker], datetime]
    attrs_fn: Callable[[UsageTracker], dict[str, Any]]


def _count_description(category: str, period: str) -> UsageSensorDescription:
    today = period == "today"

    def bucket(tracker: UsageTracker):
        return tracker.today() if today else tracker.month()

    return UsageSensorDescription(
        key=f"usage_{category}_{period}",
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CALLS_UNIT,
        suggested_display_precision=0,
        entity_category=None if category in _MAIN_CATEGORIES else EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: bucket(t)[category].billable,
        last_reset_fn=(lambda t: t.today_start()) if today else (lambda t: t.month_start()),
        attrs_fn=lambda t: {
            # >= 500 responses (not billed) and requests with no response at all.
            "not_billed_5xx": bucket(t)[category].not_billed,
            "no_response": bucket(t)[category].no_response,
        },
    )


def _cost_attrs(bucket_fn: Callable[[UsageTracker], Any]) -> Callable[[UsageTracker], dict[str, Any]]:
    def attrs(tracker: UsageTracker) -> dict[str, Any]:
        bucket = bucket_fn(tracker)
        return {
            "other_unpriced_calls": bucket[CATEGORY_OTHER].billable,
            "if_other_billed_as_data_usd": round(other_as_data_usd(bucket), COST_DECIMALS),
            "monthly_discount_usd": MONTHLY_DISCOUNT_USD,
        }

    return attrs


def _cost_description(
    key: str,
    value_fn: Callable[[UsageTracker], float],
    last_reset_fn: Callable[[UsageTracker], datetime],
    bucket_fn: Callable[[UsageTracker], Any],
) -> UsageSensorDescription:
    return UsageSensorDescription(
        key=key,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda t: round(value_fn(t), COST_DECIMALS),
        last_reset_fn=last_reset_fn,
        attrs_fn=_cost_attrs(bucket_fn),
    )


USAGE_DESCRIPTIONS: tuple[UsageSensorDescription, ...] = (
    *(_count_description(c, "today") for c in CATEGORIES),
    *(_count_description(c, "month") for c in CATEGORIES),
    _cost_description(
        "usage_cost_today",
        lambda t: gross_usd(t.today()),
        lambda t: t.today_start(),
        lambda t: t.today(),
    ),
    _cost_description(
        "usage_cost_today_after_discount",
        lambda t: t.today_after_discount_usd(),
        lambda t: t.today_start(),
        lambda t: t.today(),
    ),
    _cost_description(
        "usage_cost_month",
        lambda t: gross_usd(t.month()),
        lambda t: t.month_start(),
        lambda t: t.month(),
    ),
    _cost_description(
        "usage_cost_month_after_discount",
        lambda t: after_discount_usd(gross_usd(t.month())),
        lambda t: t.month_start(),
        lambda t: t.month(),
    ),
)

# Keys used in tests and docs.
USAGE_KEYS: tuple[str, ...] = tuple(d.key for d in USAGE_DESCRIPTIONS)


class UsageSensor(SensorEntity):
    """One usage sensor. Pushed by the tracker on every counted response."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    entity_description: UsageSensorDescription

    def __init__(
        self,
        tracker: UsageTracker,
        device: DeviceInfo,
        entry_id: str,
        description: UsageSensorDescription,
    ) -> None:
        """Initialize."""
        self._tracker = tracker
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry_id}-{description.key}"
        self._attr_device_info = device

    async def async_added_to_hass(self) -> None:
        """Update whenever the tracker counts a response or rolls over."""
        self.async_on_remove(self._tracker.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> float | int:
        """Current total."""
        return self.entity_description.value_fn(self._tracker)

    @property
    def last_reset(self) -> datetime:
        """Start of the current day (daily counters) or UTC month (monthly counters)."""
        return self.entity_description.last_reset_fn(self._tracker)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Counts that are not part of the state (5xx responses, network errors, ...)."""
        return self.entity_description.attrs_fn(self._tracker)
