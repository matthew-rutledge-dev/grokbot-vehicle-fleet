"""Constants for the Vehicle Fleet integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "vehicle_fleet"
LOGGER = logging.getLogger(__package__)

# OAuth endpoints (developer.tesla.com, Third-Party Tokens). Same hosts the Node
# MCP server and its auth helper use.
AUTHORIZE_URL: Final = "https://auth.tesla.com/oauth2/v3/authorize"
TOKEN_URL: Final = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"

# Read scopes plus command scopes. Commands still stay off until the user turns
# them on in the options flow; the scopes only make that possible without a new
# sign-in.
# energy_device_data is needed for energy-site live_status (Wall Connector VIN,
# state and power). Existing installs may need to sign in again once.
SCOPES: Final = [
    "openid",
    "offline_access",
    "vehicle_device_data",
    "vehicle_location",
    "vehicle_cmds",
    "vehicle_charging_cmds",
    "energy_device_data",
]

# Documented regional Fleet API base URLs (mirrors mcp/vehicle-fleet/src/config.ts).
REGION_BASE_URLS: Final[dict[str, str]] = {
    "na": "https://fleet-api.prd.na.vn.cloud.tesla.com",
    "eu": "https://fleet-api.prd.eu.vn.cloud.tesla.com",
    "cn": "https://fleet-api.prd.cn.vn.cloud.tesla.cn",
}
# Regions offered in the setup flow. China is not offered: it signs in on its own
# hosts (auth.tesla.cn), while sign-in here always uses the global hosts above, and
# the region is picked only after sign-in. A saved China base URL still loads.
REGION_CHOICES: Final = ("na", "eu")
REGION_AUTO: Final = "auto"
# Regions probed for /api/1/users/region when the region is "auto" (same as Node).
AUTO_DETECT_REGIONS: Final = ("na", "eu")
# A region endpoint answer must look like a Fleet API host before it is used.
BASE_URL_PATTERN: Final = r"^https://fleet-api\.prd\.[a-z]+\.vn\.cloud\.tesla\.(com|cn)$"

CONF_REGION: Final = "region"
CONF_BASE_URL: Final = "base_url"

# Options
CONF_COMMANDS_ENABLED: Final = "commands_enabled"
CONF_PROXY_URL: Final = "proxy_url"
CONF_PROXY_CA_CERT: Final = "proxy_ca_cert"
CONF_LOCATION: Final = "location"
CONF_SCAN_INTERVAL_MIN: Final = "scan_interval_minutes"
CONF_CACHED_DATA: Final = "cached_data"
CONF_CHARGER_LIVE_STATUS: Final = "charger_live_status"
CONF_CHARGING_HISTORY: Final = "charging_history"

DEFAULT_SCAN_INTERVAL_MIN: Final = 15
MIN_SCAN_INTERVAL_MIN: Final = 5
MAX_SCAN_INTERVAL_MIN: Final = 1440

# While cabin climate (preconditioning) is on and the car is online, poll this
# often so the cabin temperature stays current, for example for a "ready"
# notice. Never longer than the configured interval, and never used while the
# car is asleep or offline.
CLIMATE_ACTIVE_INTERVAL: Final = timedelta(minutes=2)

HTTP_TIMEOUT: Final = timedelta(seconds=30)

# vehicle_data_cached (Tesla's last-known copy; never wakes the car). One billed
# "data" request, made at most once per sleep: on the first poll after the car
# goes away, and again only after the car has been seen online (live) once more.
# A car that flaps awake and away is held to one read per CACHED_MIN_GAP.
CACHED_MIN_GAP: Final = timedelta(hours=1)
# charger_live_status (Wall Connectors): one extra billed "data" request per
# energy site per poll while a connector is in use or in a fault state. While
# every connector is idle it is read at most this often.
CHARGER_IDLE_INTERVAL: Final = timedelta(hours=1)
# A 429 with Retry-After is honoured up to this long (seconds), saved across restarts.
CHARGER_MAX_BACKOFF_S: Final = 24 * 3600

# A Retry-After given as an HTTP-date is clamped to this range (seconds). The same
# limits apply to every back-off that honours Retry-After.
RETRY_AFTER_MIN_S: Final = 60
RETRY_AFTER_MAX_S: Final = 24 * 3600
# A Retry-After in seconds with more digits than this is treated as the maximum.
RETRY_AFTER_MAX_DIGITS: Final = 9

# Charging history (dx/charging/history): one read per day per car, plus one read
# a little after the car unplugs. Never per query, never per dashboard view.
HISTORY_REFRESH_INTERVAL: Final = timedelta(hours=24)
# Delay after an unplug, so Tesla has closed the session before it is read.
HISTORY_UNPLUG_DELAY: Final = timedelta(minutes=10)
# Never two history reads closer than this, however often the cable flaps.
HISTORY_MIN_GAP: Final = timedelta(minutes=15)
# How often the (free) check runs that decides whether a read is due.
HISTORY_CHECK_INTERVAL: Final = timedelta(hours=1)
# Back-off after a network or server error, or a 429 without Retry-After.
HISTORY_ERROR_BACKOFF: Final = timedelta(hours=1)
# Sessions kept and shown (newest first); keeps the stored file and the card small.
HISTORY_MAX_SESSIONS: Final = 20

STATE_ONLINE: Final = "online"
STATE_ASLEEP: Final = "asleep"
STATE_OFFLINE: Final = "offline"
VEHICLE_STATES: Final = [STATE_ONLINE, STATE_ASLEEP, STATE_OFFLINE]

# vehicle_data endpoints read when the car is online.
ENDPOINTS: Final = [
    "charge_state",
    "climate_state",
    "drive_state",
    "vehicle_state",
    "vehicle_config",
]
LOCATION_ENDPOINT: Final = "location_data"

STORAGE_VERSION: Final = 1

# Wall Connector live_status (energy sites). Event and state names are stable.
EVENT_WALL_CONNECTOR_SESSION: Final = "vehicle_fleet_wall_connector_session"

# Enum values observed in public live_status captures (raw code kept as an attribute):
# 2 = unplugged (no vin); 4 = plugged in, not charging (vin present, power 0);
# 1 = charging (vin present, power > 0); 3 = plugged in, not charging (third-party
# schema; same word as 4). Other codes stay unknown.
WALL_CONNECTOR_STATES: Final[dict[int, str]] = {
    1: "charging",
    2: "unplugged",
    3: "plugged_not_charging",
    4: "plugged_not_charging",
}
# The distinct enum words, in a stable order (the options of the state sensor).
WALL_CONNECTOR_STATE_OPTIONS: Final[list[str]] = list(dict.fromkeys(WALL_CONNECTOR_STATES.values()))

# Plain-words status line for each state word.
WALL_CONNECTOR_STATE_TEXT: Final[dict[str, str]] = {
    "charging": "Charging",
    "unplugged": "Not plugged in",
    "plugged_not_charging": "Plugged in, not charging",
}

# Fault codes. Tesla publishes no list. Public captures show 2 on healthy
# connectors, both plugged in and not, and a third-party schema documents 0 as
# "no fault". Both count as "no fault reported"; any other code is shown as a
# fault with its raw number, and nothing is guessed about what it means.
NO_FAULT_CODES: Final = frozenset({0, 2})
