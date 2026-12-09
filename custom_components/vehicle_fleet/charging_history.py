"""Charging history: Tesla's own public and Supercharger sessions for one car.

Read-only. Calls ``GET /api/1/dx/charging/history`` (an account-level cloud read:
no car is contacted and nothing wakes), at most once a day per car, plus once a
little after the car unplugs. A dashboard view, a state read or a card refresh never
calls it. The time of the last read is saved, so a restart does not read again.

Answers: 403 (missing ``vehicle_charging_cmds`` scope) turns the feature off until
the entry reloads; 412 (not supported) does the same; 429 backs off (``Retry-After``
clamped to 1 minute .. 24 hours, saved across restarts); 404 means no data and the
next read is a day away; another 4xx (a 400, say) pushes the next scheduled read
out to the daily schedule but an unplug still gets its own read; any other error
waits an hour.
"""

from __future__ import annotations

import re

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import FleetAuthError, FleetClient, FleetError, FleetRateLimited
from .const import (
    DOMAIN,
    EVENT_WALL_CONNECTOR_SESSION,
    HISTORY_CHECK_INTERVAL,
    HISTORY_ERROR_BACKOFF,
    HISTORY_MAX_SESSIONS,
    HISTORY_MIN_GAP,
    HISTORY_REFRESH_INTERVAL,
    HISTORY_UNPLUG_DELAY,
    LOGGER,
    RETRY_AFTER_MAX_S,
    RETRY_AFTER_MIN_S,
    STORAGE_VERSION,
)

STATUS_OK = "ok"
STATUS_NO_DATA = "no_data"
STATUS_MISSING_SCOPE = "missing_scope"
STATUS_UNSUPPORTED = "unsupported"
STATUS_RATE_LIMITED = "rate_limited"
STATUS_ERROR = "error"
# Statuses that turn the feature off until the entry reloads (reauth reloads it).
DISABLING_STATUSES = frozenset({STATUS_MISSING_SCOPE, STATUS_UNSUPPORTED})

DEFAULT_LOCATION_TYPE = "public"
# Fields Tesla may use for the kind of site; passed through when present.
_LOCATION_TYPE_KEYS = ("locationType", "siteType", "chargerType")
MAX_TEXT = 120


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _utc_iso(value: Any) -> str | None:
    """An API time (ISO 8601 with offset) as a UTC ISO string, or None."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value.strip())
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_utc(parsed).isoformat()


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_TEXT]
    return None


_LIST_KEYS = ("data", "records", "charging_history", "chargingHistory", "items", "sessions", "results")
_MAX_DEPTH = 5


def extract_history_records(body: Any) -> tuple[list[Any] | None, str]:
    """Find the list of sessions in a charging-history answer.

    Returns ``(records, shape)``. ``records`` is None when no list was found, and
    ``shape`` describes the answer's structure (key names and types only, never
    values) so a warning can say what arrived.

    The documented answer is ``{"response": {"data": [...]}}``. Also accepted: the
    list itself, a list under another common key, and extra wrapper levels.
    """
    node = body
    for _ in range(_MAX_DEPTH):
        if isinstance(node, list):
            return node, "list"
        if not isinstance(node, dict):
            return None, _shape(body)
        if "response" in node and isinstance(node["response"], dict | list):
            node = node["response"]
            continue
        for key in _LIST_KEYS:
            if isinstance(node.get(key), list):
                return node[key], f"dict[{key}]"
        # A wrapper with exactly one nested dict (for example {"response": {"result": {...}}}).
        nested = [v for v in node.values() if isinstance(v, dict)]
        if len(nested) == 1 and not any(isinstance(v, list) for v in node.values()):
            node = nested[0]
            continue
        # An object with no list under a known key (a list under an unknown key, a
        # null "response", a 200 error body). Not "no sessions": unrecognised.
        return None, _shape(body)
    return None, _shape(body)


def _shape(node: Any, depth: int = 0) -> str:
    """Key names and types of a JSON value, never the values (safe to log)."""
    if isinstance(node, dict):
        if depth >= 2:
            return "dict"
        keys = sorted(str(k) for k in node)[:12]
        return "dict{" + ",".join(f"{k}:{_shape(node[k], depth + 1)}" for k in keys) + "}"
    if isinstance(node, list):
        return f"list[{len(node)}]"
    if node is None:
        return "null"
    return type(node).__name__


# Case-insensitive: a lower-case VIN is still a VIN.
_VIN_RE = re.compile(r"(?<![A-Z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])", re.IGNORECASE)
# With a scheme, or scheme-less "host.tld/path" (a bare host with no path is kept).
_URL_RE = re.compile(
    r"(?:https?://|(?<![\w.@-])(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?/)[^\s\"']*",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"(bearer\s+)\S+", re.IGNORECASE)
# access_token=..., "refresh_token": "...", id_token: ... : the key names a token, so
# whatever follows is redacted.
_TOKEN_KV_RE = re.compile(
    r"((?:access|refresh|id|api)[_-]?token\"?\s*[=:]\s*\"?)[^\s\"',;&}]+",
    re.IGNORECASE,
)
# A bare "token=" or "token:" : only when the value looks like a token (long, or with
# digits or token punctuation), so "Invalid token: expired" stays readable.
_BARE_TOKEN_KV_RE = re.compile(
    r"(\btoken\"?\s*[=:]\s*\"?)([^\s\"',;&}]+)",
    re.IGNORECASE,
)
_TOKENISH_RE = re.compile(r"^(?=.{12,}$)[A-Za-z0-9._~+/=-]+$|\d")
# A JWT: three base64url parts, the first starting with eyJ.
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
# Long enough for "FleetError: HTTP 400: " plus a 200-character excerpt of Tesla's body.
MAX_REASON = 260


def _redact_bare_token(match: re.Match[str]) -> str:
    value = match.group(2)
    # "token=..." is an assignment, so always a secret; "token: expired" is prose.
    if "=" in match.group(1) or _TOKENISH_RE.search(value):
        return f"{match.group(1)}<redacted>"
    return match.group(0)


def sanitise_reason(text: Any) -> str:
    """A short reason safe to log or show: no URLs, VINs or bearer tokens."""
    out = str(text)
    out = _URL_RE.sub("<url>", out)
    out = _TOKEN_RE.sub(r"\1<redacted>", out)
    out = _TOKEN_KV_RE.sub(r"\1<redacted>", out)
    out = _BARE_TOKEN_KV_RE.sub(_redact_bare_token, out)
    out = _JWT_RE.sub("<redacted>", out)
    out = _VIN_RE.sub("<vin>", out)
    out = " ".join(out.split())
    return out[:MAX_REASON]


def describe_error(err: BaseException) -> str:
    """``<exception class>: <sanitised message>`` plus the HTTP status when known."""
    status = getattr(err, "status", None)
    text = f"{type(err).__name__}: {err}"
    if isinstance(status, int) and f"HTTP {status}" not in str(err):
        text += f" (HTTP {status})"
    return sanitise_reason(text)


def shape_session(raw: Any, *, location: bool) -> dict[str, Any] | None:
    """One history record as a small summary, or None when it has no start time.

    Energy is the CHARGING fee's kWh usage; cost is the sum of every fee in the
    currency of the CHARGING fee (else the first fee's currency). The site name is
    left out when the location option is off. Nothing else is kept: no VIN, no
    invoice ids, no coordinates.
    """
    if not isinstance(raw, dict):
        return None
    started = _utc_iso(_first(raw, "chargeStartDateTime", "charge_start_date_time"))
    if started is None:
        return None
    fees = [f for f in raw.get("fees") or [] if isinstance(f, dict)]
    charging = next(
        (f for f in fees if str(_first(f, "feeType", "fee_type")).upper() == "CHARGING"), None
    )
    energy = None
    for fee in ([charging] if charging else []) + fees:
        uom = fee.get("uom")
        if isinstance(uom, str) and uom.lower() == "kwh":
            energy = _num(_first(fee, "usageBase", "usage_base"))
            if energy is not None:
                break
    currency = None
    for fee in ([charging] if charging else []) + fees:
        code = _first(fee, "currencyCode", "currency_code")
        if isinstance(code, str) and code:
            currency = code
            break
    cost = None
    if currency is not None:
        cost = round(
            sum(
                _num(_first(f, "totalDue", "total_due")) or 0.0
                for f in fees
                if _first(f, "currencyCode", "currency_code") == currency
            ),
            2,
        )
    location_type = DEFAULT_LOCATION_TYPE
    for key in _LOCATION_TYPE_KEYS:
        found = _text(raw.get(key))
        if found:
            location_type = found.lower().replace(" ", "_")
            break
    session_id = _first(raw, "sessionId", "session_id")
    return {
        "session_id": session_id if isinstance(session_id, int | str) and not isinstance(session_id, bool) else None,
        "started": started,
        "ended": _utc_iso(_first(raw, "chargeStopDateTime", "charge_stop_date_time")),
        "energy_kwh": round(energy, 3) if energy is not None else None,
        "cost": cost,
        "currency": currency,
        "location": (
            _text(_first(raw, "siteLocationName", "site_location_name")) if location else None
        ),
        "location_type": location_type,
    }


def _first(source: dict[str, Any], *keys: str) -> Any:
    """The first key that is present and not None (camelCase, then snake_case)."""
    for key in keys:
        if source.get(key) is not None:
            return source[key]
    return None


def shape_sessions(records: list[Any], *, location: bool) -> list[dict[str, Any]]:
    """Valid sessions, newest first, at most HISTORY_MAX_SESSIONS."""
    sessions = [s for r in records if (s := shape_session(r, location=location))]
    sessions.sort(key=lambda s: s["started"], reverse=True)
    return sessions[:HISTORY_MAX_SESSIONS]


def clamp_wait(retry_after: int | None) -> timedelta:
    """How long to wait after a 429: Retry-After clamped to 1 minute .. 24 hours."""
    if not retry_after:
        return HISTORY_ERROR_BACKOFF
    return timedelta(seconds=min(max(retry_after, RETRY_AFTER_MIN_S), RETRY_AFTER_MAX_S))


class ChargingHistoryCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Reads one car's charging history on a daily schedule and after an unplug.

    The coordinator ticks hourly, but a tick only checks the saved times; the API
    is called only when a read is due (a day since the last one, or an unplug that
    has not been read yet).
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: FleetClient,
        vin: str,
        vehicle: DataUpdateCoordinator[dict[str, Any]],
        *,
        location: bool,
    ) -> None:
        """Initialize. ``vehicle`` is the car's own coordinator (never polled from here)."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} charging history",
            update_interval=HISTORY_CHECK_INTERVAL,
        )
        self.client = client
        self.vin = vin
        self.location = location
        self._vehicle = vehicle
        self.calls = 0
        # Every attempt since HA started, answered or not (calls counts answered ones).
        self.attempts = 0
        # After a 4xx that will not fix itself (400 and the like): no scheduled read
        # before this time (the daily schedule), but an unplug may still ask.
        self._client_error_until: datetime | None = None
        self.status: str | None = None
        self.last_fetch: datetime | None = None
        self._backoff_until: datetime | None = None
        self._unplug_due: datetime | None = None
        # When a read was last attempted (any outcome), for the 15-minute gap.
        self._last_attempt: datetime | None = None
        # Counts the unplugs scheduled; a read only clears an unplug it started after.
        self._unplug_seq = 0
        # Why the last failed read failed (sanitised), and when.
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        # Sessions in the last answered read that had no readable start time.
        self.sessions_skipped = 0
        self._sessions: list[dict[str, Any]] = []
        self._logged_off = False
        self._prev_charging_state: Any = None
        self._cancel_timer: CALLBACK_TYPE | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.history.{vin[-6:]}"
        )
        self.data = self._data()

    # State ----------------------------------------------------------------

    def _data(self) -> dict[str, Any]:
        return {
            "sessions": list(self._sessions),
            "status": self.status,
            "fetched_at": self.last_fetch.isoformat() if self.last_fetch else None,
        }

    @property
    def disabled(self) -> bool:
        """True after a 403 or 412: no more reads until the entry reloads."""
        return self.status in DISABLING_STATUSES

    @property
    def unplug_pending(self) -> bool:
        """True while an unplug is waiting to be read."""
        return self._unplug_due is not None

    async def async_restore(self) -> None:
        """Load the last read (time, back-off, sessions) with no API call."""
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return

        def when(key: str) -> datetime | None:
            raw = stored.get(key)
            return dt_util.parse_datetime(raw) if isinstance(raw, str) else None

        self.last_fetch = when("last_fetch")
        self._last_attempt = when("last_attempt")
        until = when("retry_after")
        if until is not None and until > dt_util.utcnow():
            # A restart must not skip a back-off that is still running.
            self._backoff_until = until
        client_until = when("client_error_until")
        if client_until is not None and client_until > dt_util.utcnow():
            self._client_error_until = client_until
        self._unplug_due = when("unplug_due")
        sessions = stored.get("sessions")
        if isinstance(sessions, list):
            self._sessions = [s for s in sessions if isinstance(s, dict)][:HISTORY_MAX_SESSIONS]
            if not self.location:
                self._sessions = [{**s, "location": None} for s in self._sessions]
        status = stored.get("status")
        if isinstance(status, str) and status not in DISABLING_STATUSES:
            self.status = status
        skipped = stored.get("sessions_skipped")
        if isinstance(skipped, int) and not isinstance(skipped, bool) and skipped >= 0:
            self.sessions_skipped = skipped
        reason = stored.get("last_error")
        if isinstance(reason, str):
            # Saved by an older version, or edited: sanitise again before showing it.
            self.last_error = sanitise_reason(reason)
            self.last_error_at = when("last_error_at")
        self.data = self._data()

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "last_fetch": self.last_fetch.isoformat() if self.last_fetch else None,
                "last_attempt": self._last_attempt.isoformat() if self._last_attempt else None,
                "retry_after": self._backoff_until.isoformat() if self._backoff_until else None,
                "client_error_until": (
                    self._client_error_until.isoformat() if self._client_error_until else None
                ),
                "unplug_due": self._unplug_due.isoformat() if self._unplug_due else None,
                "sessions": self._sessions,
                "status": self.status,
                "last_error": self.last_error,
                "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
                "sessions_skipped": self.sessions_skipped,
            }
        )

    # Reads ----------------------------------------------------------------

    def _due(self, now: datetime) -> bool:
        """True when a read is due. Pure: looks only at the saved times.

        Never within 15 minutes of the last attempt, answered or not (a 429 or an
        error with a short Retry-After must not cause a second billed attempt), and
        never inside a back-off.
        """
        if self.disabled:
            return False
        if self._backoff_until is not None and now < self._backoff_until:
            return False
        last_attempt = self._last_attempt
        if last_attempt is None:
            # Saved by 0.9.4, which did not record attempts: the last read counts.
            last_attempt = self.last_fetch
        if last_attempt is not None and now - last_attempt < HISTORY_MIN_GAP:
            return False
        # An unplug asks for its own read, also after a 4xx that pushed the daily read out.
        if self._unplug_due is not None and now >= self._unplug_due:
            return True
        if self._client_error_until is not None and now < self._client_error_until:
            return False
        if self.last_fetch is None:
            return True
        return now - self.last_fetch >= HISTORY_REFRESH_INTERVAL

    async def _async_update_data(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        if not self._due(now):
            return self._data()
        unplug_seq = self._unplug_seq
        # Recorded before the call, and saved right away, so a restart (or a crash)
        # during the call still knows an attempt was made.
        self._last_attempt = now
        self.attempts += 1
        await self._async_save()
        try:
            body = await self.client.charging_history(self.vin, HISTORY_MAX_SESSIONS)
        except FleetAuthError as err:
            self._record_failure(err, now, STATUS_ERROR)
            # Saved before the raise: the coordinator does not reach the save at the
            # end of this method when it raises, and the reason must survive a restart.
            await self._async_save()
            raise ConfigEntryAuthFailed("token rejected") from err
        except FleetRateLimited as err:
            self._backoff_until = now + clamp_wait(err.retry_after)
            self._record_failure(err, now, STATUS_RATE_LIMITED)
        except FleetError as err:
            self._handle_error(err, now, unplug_seq)
        except Exception as err:  # noqa: BLE001 — a bug here must not break the poll; report it
            self._backoff_until = now + HISTORY_ERROR_BACKOFF
            self._record_failure(err, now, STATUS_ERROR, prefix="unexpected ")
        else:
            records, shape = extract_history_records(body)
            if records is None:
                # An answer we cannot read: not "no data", so say so and try again later.
                self._backoff_until = now + HISTORY_ERROR_BACKOFF
                self.status = STATUS_ERROR
                self._set_error(f"unrecognised response shape: {shape}", now)
                LOGGER.warning(
                    "Charging history: Tesla answered with an unrecognised shape (%s); "
                    "retrying in an hour",
                    sanitise_reason(shape),
                )
            else:
                self.calls += 1
                shaped = shape_sessions(records, location=self.location)
                skipped = len(records) - sum(
                    1 for r in records if shape_session(r, location=self.location) is not None
                )
                if records and not shaped:
                    # Sessions came back but none had a start time we could read. Not "no
                    # data": keep the sessions we had, say so, and try again in an hour.
                    self._backoff_until = now + HISTORY_ERROR_BACKOFF
                    self.status = STATUS_ERROR
                    self.sessions_skipped = len(records)
                    self._set_error(
                        f"none of the {len(records)} sessions had a readable start time", now
                    )
                    LOGGER.warning(
                        "Charging history: %d sessions came back but none had a readable "
                        "start time (unexpected field names); retrying in an hour",
                        len(records),
                    )
                else:
                    self._sessions = shaped
                    self.sessions_skipped = skipped
                    self.status = STATUS_OK if shaped else STATUS_NO_DATA
                    self._client_error_until = None
                    self.last_error = None
                    self.last_error_at = None
                    if skipped:
                        # Some sessions had no readable start time and were left out.
                        self._set_error(
                            f"{skipped} of {len(records)} sessions had no readable start time "
                            "and were skipped",
                            now,
                        )
                        LOGGER.warning("Charging history: %s", self.last_error)
                    self._finish_read(now, unplug_seq)
        await self._async_save()
        return self._data()

    def _set_error(self, reason: str, now: datetime) -> None:
        self.last_error = sanitise_reason(reason)
        self.last_error_at = now

    def _record_failure(
        self, err: BaseException, now: datetime, status: str, prefix: str = ""
    ) -> None:
        """Remember and log (warning) why a read failed, without tokens, VINs or URLs."""
        self.status = status
        reason = prefix + describe_error(err)
        self._set_error(reason, now)
        LOGGER.warning("Charging history read failed (%s): %s", status, self.last_error)

    def _finish_read(self, now: datetime, unplug_seq: int) -> None:
        """A read that got an answer: next one is a day away.

        The pending unplug is cleared only if it was scheduled before this read
        started (same sequence number). An unplug that arrived while the read was
        in flight is kept, so it still gets its own read later.
        """
        self.last_fetch = now
        self._backoff_until = None
        self._client_error_until = None
        if self._unplug_seq == unplug_seq:
            self._unplug_due = None

    def _handle_error(self, err: FleetError, now: datetime, unplug_seq: int) -> None:
        if err.status == 404:
            # Tesla has no history: not an error, ask again tomorrow.
            self._sessions = []
            self.sessions_skipped = 0
            self.status = STATUS_NO_DATA
            self.last_error = None
            self.last_error_at = None
            self._finish_read(now, unplug_seq)
        elif err.status in (403, 412):
            self.status = STATUS_MISSING_SCOPE if err.status == 403 else STATUS_UNSUPPORTED
            self._set_error(describe_error(err), now)
            if not self._logged_off:
                self._logged_off = True
                if err.status == 403:
                    LOGGER.warning(
                        "Charging history was refused (HTTP 403: %s). The token may lack the "
                        "vehicle_charging_cmds scope; sign in again in the integration to add "
                        "it. Charging history is off until then.",
                        self.last_error,
                    )
                else:
                    LOGGER.warning(
                        "Tesla says charging history is not supported here (%s); not asking again",
                        self.last_error,
                    )
        elif (
            isinstance(err.status, int)
            and 400 <= err.status < 500
            and err.status not in (401, 429)
        ):
            # A 4xx that will not fix itself (a 400 bad request, say). Retrying every
            # hour would only spend billed calls: wait for the daily schedule instead.
            # An unplug still gets its own read (see _due).
            self._client_error_until = now + HISTORY_REFRESH_INTERVAL
            self._record_failure(err, now, STATUS_ERROR)
        else:
            self._backoff_until = now + HISTORY_ERROR_BACKOFF
            self._record_failure(err, now, STATUS_ERROR)

    # Unplug ---------------------------------------------------------------

    @callback
    def async_start(self) -> Callable[[], None]:
        """Watch for the car unplugging. Returns the function that stops watching."""
        self._prev_charging_state = (self._vehicle.data or {}).get("charge_state_charging_state")
        unsubs = [
            self._vehicle.async_add_listener(self._on_vehicle_update),
            self.hass.bus.async_listen(EVENT_WALL_CONNECTOR_SESSION, self._on_connector_event),
        ]

        @callback
        def _stop() -> None:
            for unsub in unsubs:
                unsub()
            if self._cancel_timer is not None:
                self._cancel_timer()
                self._cancel_timer = None

        return _stop

    @callback
    def _on_vehicle_update(self) -> None:
        state = (self._vehicle.data or {}).get("charge_state_charging_state")
        previous, self._prev_charging_state = self._prev_charging_state, state
        if state == "Disconnected" and previous not in (None, "Disconnected"):
            self._schedule_unplug()

    @callback
    def _on_connector_event(self, event: Event) -> None:
        data = event.data
        kind = data.get("event")
        if kind == "unplugged":
            vin = data.get("vin")
        elif kind == "vin_changed":
            vin = data.get("previous_vin")
        else:
            return
        if vin == self.vin:
            self._schedule_unplug()

    @callback
    def _schedule_unplug(self) -> None:
        """Ask for one read a little after the car unplugged (no extra reads on a flap)."""
        if self.disabled:
            return
        # Counted even when an unplug is already pending: a second unplug that
        # arrives while a read is in flight must not be lost when that read
        # finishes (it only clears an unplug it started after).
        self._unplug_seq += 1
        if self._unplug_due is not None:
            return
        self._unplug_due = dt_util.utcnow() + HISTORY_UNPLUG_DELAY
        self.hass.async_create_task(self._async_save())
        if self._cancel_timer is not None:
            self._cancel_timer()
        self._cancel_timer = async_call_later(
            self.hass, HISTORY_UNPLUG_DELAY, self._on_unplug_timer
        )

    async def _on_unplug_timer(self, _now: datetime) -> None:
        self._cancel_timer = None
        # The read only happens if _due agrees (gap and back-off rules); otherwise the
        # hourly check picks it up later.
        await self.async_refresh()
