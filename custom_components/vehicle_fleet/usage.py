"""Local Fleet API usage counter (mirrors mcp/vehicle-fleet/src/usage.ts).

Counts every HTTP response this integration receives from the Fleet API and
from the command proxy, by Tesla pricing category, and estimates the cost.

- ``data`` / ``command`` / ``wake``: Tesla's published pricing categories.
- ``other``: endpoints with no documented category here (vehicle list and
  vehicle summary state check, region lookup). Counted, not priced; the cost
  sensors show a "what if billed as data" attribute.
- ``auth``: OAuth token refresh. Authentication is not billed (info only).

Tesla's rule: every response with status < 500 is billable; >= 500 is not.
Both are counted, only < 500 goes into the estimate. A request that got no
response (network error, timeout) is counted separately as ``no_response``.

Counters are kept for the current local day (resets at local midnight) and for
the current UTC calendar month (Tesla bills per UTC calendar month). Totals
only: no VINs, tokens, URLs or vehicle data are stored.

This is a local estimate of what Home Assistant itself calls. It cannot see
calls from other apps, and the Tesla developer portal billing page is the
source of truth.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final

from aiohttp import ClientError, ClientResponseError
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER, STORAGE_VERSION

CATEGORY_DATA: Final = "data"
CATEGORY_COMMAND: Final = "command"
CATEGORY_WAKE: Final = "wake"
CATEGORY_OTHER: Final = "other"
CATEGORY_AUTH: Final = "auth"
CATEGORIES: Final = (
    CATEGORY_DATA,
    CATEGORY_COMMAND,
    CATEGORY_WAKE,
    CATEGORY_OTHER,
    CATEGORY_AUTH,
)

# Tesla's published Fleet API rates (same as DEFAULT_RATES in usage.ts).
DATA_PER_USD: Final = 500
COMMANDS_PER_USD: Final = 1000
WAKES_PER_USD: Final = 50
MONTHLY_DISCOUNT_USD: Final = 10.0

# Months kept in storage (same as KEEP_MONTHS in usage.ts).
KEEP_MONTHS: Final = 13
SAVE_DELAY_SECONDS: Final = 10
STORAGE_SUFFIX: Final = "usage"

FIELDS: Final = ("billable", "not_billed", "no_response")


@dataclass
class Counter:
    """billable = responses < 500; not_billed = responses >= 500; no_response = network error."""

    billable: int = 0
    not_billed: int = 0
    no_response: int = 0


Bucket = dict[str, Counter]


def empty_bucket() -> Bucket:
    """A zeroed bucket with every category."""
    return {c: Counter() for c in CATEGORIES}


def _clean_int(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return 0
    if raw != raw or raw < 0 or raw == float("inf"):
        return 0
    return int(raw)


def bucket_from_raw(raw: Any) -> Bucket:
    """Rebuild a bucket from stored data, ignoring anything malformed."""
    bucket = empty_bucket()
    if not isinstance(raw, dict):
        return bucket
    for category in CATEGORIES:
        value = raw.get(category)
        if not isinstance(value, dict):
            continue
        counter = bucket[category]
        for field_name in FIELDS:
            setattr(counter, field_name, _clean_int(value.get(field_name)))
    return bucket


def bucket_to_raw(bucket: Bucket) -> dict[str, dict[str, int]]:
    """Serialize a bucket."""
    return {
        c: {f: getattr(bucket[c], f) for f in FIELDS} for c in CATEGORIES
    }


def month_key(moment: datetime) -> str:
    """``YYYY-MM`` of the UTC calendar month containing ``moment``."""
    utc = dt_util.as_utc(moment)
    return f"{utc.year:04d}-{utc.month:02d}"


def month_start(key: str) -> datetime:
    """UTC start of the month ``YYYY-MM``."""
    year, month = key.split("-")
    return datetime(int(year), int(month), 1, tzinfo=UTC)


def day_key(moment: datetime) -> str:
    """``YYYY-MM-DD`` of the local (Home Assistant time zone) day containing ``moment``."""
    return dt_util.as_local(moment).date().isoformat()


def day_start(key: str) -> datetime:
    """Local midnight (timezone-aware) that starts the local day ``YYYY-MM-DD``."""
    return dt_util.start_of_local_day(date.fromisoformat(key))


def gross_usd(bucket: Bucket) -> float:
    """Estimated cost before the monthly discount (billable data, command, wake only)."""
    return (
        bucket[CATEGORY_DATA].billable / DATA_PER_USD
        + bucket[CATEGORY_COMMAND].billable / COMMANDS_PER_USD
        + bucket[CATEGORY_WAKE].billable / WAKES_PER_USD
    )


def after_discount_usd(gross: float) -> float:
    """Gross cost minus the monthly discount, never below zero."""
    return max(0.0, gross - MONTHLY_DISCOUNT_USD)


def other_as_data_usd(bucket: Bucket) -> float:
    """What the unpriced ``other`` responses would cost if billed as data."""
    return bucket[CATEGORY_OTHER].billable / DATA_PER_USD


class UsageTracker:
    """Counts responses, persists totals, and tells listeners when they change."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize (call ``async_load`` before use)."""
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.{STORAGE_SUFFIX}"
        )
        self._listeners: list[CALLBACK_TYPE] = []
        self._day = day_key(dt_util.utcnow())
        self._day_bucket: Bucket = empty_bucket()
        # Part of the month's discount-adjusted bill added during this local day.
        self._day_after_discount = 0.0
        self._months: dict[str, Bucket] = {}

    # Persistence ------------------------------------------------------------

    async def async_load(self) -> None:
        """Load saved totals (no API call)."""
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        day = stored.get("day")
        if isinstance(day, dict) and isinstance(day.get("date"), str):
            try:
                date.fromisoformat(day["date"])
            except ValueError:
                pass
            else:
                self._day = day["date"]
                self._day_bucket = bucket_from_raw(day.get("counts"))
                discounted = day.get("after_discount_usd")
                if isinstance(discounted, int | float) and not isinstance(discounted, bool):
                    self._day_after_discount = max(0.0, float(discounted))
        months = stored.get("months")
        if isinstance(months, dict):
            for key, raw in months.items():
                if isinstance(key, str) and _valid_month_key(key):
                    self._months[key] = bucket_from_raw(raw)
        self._roll(dt_util.utcnow())

    def _data_to_save(self) -> dict[str, Any]:
        keep = sorted(self._months)[-KEEP_MONTHS:]
        return {
            "day": {
                "date": self._day,
                "counts": bucket_to_raw(self._day_bucket),
                "after_discount_usd": round(self._day_after_discount, 6),
            },
            "months": {k: bucket_to_raw(self._months[k]) for k in keep},
        }

    async def async_flush(self) -> None:
        """Write the totals now (unload, failed setup)."""
        await self._store.async_save(self._data_to_save())

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY_SECONDS)

    # Counting ---------------------------------------------------------------

    def _roll(self, now: datetime) -> None:
        """Start a new local-day bucket when the local date changed."""
        today = day_key(now)
        if today != self._day:
            self._day = today
            self._day_bucket = empty_bucket()
            self._day_after_discount = 0.0

    @callback
    def record(self, category: str, status: int | None) -> None:
        """Count one response (``status``) or one failed request (``None``). Never raises."""
        try:
            self._record(category, status, dt_util.utcnow())
        except Exception:  # noqa: BLE001 - counting must never break an API call
            LOGGER.debug("Could not record API usage", exc_info=True)

    def _record(self, category: str, status: int | None, now: datetime) -> None:
        if category not in CATEGORIES:
            return
        self._roll(now)
        month = self._months.setdefault(month_key(now), empty_bucket())
        before = after_discount_usd(gross_usd(month))
        for bucket in (self._day_bucket, month):
            counter = bucket[category]
            if status is None:
                counter.no_response += 1
            elif status < 500:
                counter.billable += 1
            else:
                counter.not_billed += 1
        self._day_after_discount += after_discount_usd(gross_usd(month)) - before
        self._schedule_save()
        self._notify()

    # Views ------------------------------------------------------------------

    @callback
    def async_tick(self) -> None:
        """Roll the day over (local midnight / UTC midnight) and refresh listeners."""
        self._roll(dt_util.utcnow())
        self._schedule_save()
        self._notify()

    def today(self) -> Bucket:
        """Counts for the current local day."""
        self._roll(dt_util.utcnow())
        return self._day_bucket

    def today_start(self) -> datetime:
        """Start of the current local day (``last_reset`` for daily counters)."""
        self._roll(dt_util.utcnow())
        return day_start(self._day)

    def today_after_discount_usd(self) -> float:
        """Part of this month's discount-adjusted bill added today."""
        self._roll(dt_util.utcnow())
        return self._day_after_discount

    def month(self) -> Bucket:
        """Counts for the current UTC calendar month."""
        return self._months.get(month_key(dt_util.utcnow()), empty_bucket())

    def month_start(self) -> datetime:
        """Start of the current UTC month (``last_reset`` for monthly counters)."""
        return month_start(month_key(dt_util.utcnow()))

    # Listeners --------------------------------------------------------------

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` after every change; returns the unsubscribe function."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()


def _valid_month_key(key: str) -> bool:
    parts = key.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        return False
    if not (parts[0].isdigit() and parts[1].isdigit()):
        return False
    return 1 <= int(parts[1]) <= 12 and int(parts[0]) >= 1


class CountingOAuth2Implementation:
    """Wraps HA's OAuth2 implementation so every real token refresh is counted.

    Only ``async_refresh_token`` is intercepted (one HTTP call to the token
    endpoint); everything else is passed through unchanged. Counted as
    ``auth`` (not billed, info only). A refresh that fails with an HTTP status
    counts that status; one with no usable response counts as ``no_response``.
    """

    def __init__(self, inner: Any, recorder: Callable[[str, int | None], None]) -> None:
        """Wrap ``inner``."""
        self._inner = inner
        self._recorder = recorder

    def __getattr__(self, name: str) -> Any:
        """Delegate everything else to the real implementation."""
        return getattr(self._inner, name)

    async def async_refresh_token(self, token: dict) -> dict:
        """Refresh the token and count the call."""
        try:
            new_token = await self._inner.async_refresh_token(token)
        except ClientResponseError as err:
            self._recorder(CATEGORY_AUTH, err.status or None)
            raise
        except (ClientError, TimeoutError, OSError):
            self._recorder(CATEGORY_AUTH, None)
            raise
        # The refresh call succeeded (HTTP status < 400); the exact 2xx code is not exposed.
        self._recorder(CATEGORY_AUTH, 200)
        return new_token
