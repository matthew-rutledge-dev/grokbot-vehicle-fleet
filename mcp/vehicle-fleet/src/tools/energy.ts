/**
 * Energy-site read tools (Powerwall / solar; Wall Connector data via site live_status).
 * Read-only: no energy commands. Needs the energy_device_data scope.
 */
import { FleetApiError, LocalRefusal } from "../errors.js";
import type { ToolArgs, ToolContext } from "../context.js";
import { pick } from "./extract.js";
import { rewrite } from "./rewrite.js";
import type { ToolDef } from "./types.js";

export const ENERGY_SCOPE = "energy_device_data";

export const SITE_PROP = {
  energy_site_id: {
    type: "string",
    description: "Energy site id (digits, e.g. 1234567890). Optional: falls back to TESLA_DEFAULT_ENERGY_SITE_ID or the only energy site on the account (see list_energy_sites).",
  },
} as const;

export const PRODUCT_FIELDS = [
  "site_name", "resource_type", "percentage_charged", "energy_left", "total_pack_energy", "battery_power",
  "storm_mode_enabled", "backup_capable",
] as const;

export const LIVE_STATUS_FIELDS = [
  "solar_power", "battery_power", "load_power", "grid_power", "generator_power", "grid_services_power",
  "percentage_charged", "energy_left", "total_pack_energy", "backup_capable", "grid_status", "island_status",
  "grid_services_active", "storm_mode_active",
] as const;

export const WALL_CONNECTOR_FIELDS = [
  "din", "vin", "wall_connector_state", "wall_connector_fault_state", "wall_connector_power", "ocpp_status",
  "powershare_session_state",
] as const;

/** Plain words for wall_connector_state. 1 and 2 are observed; 3 and 4 are both "plugged in, not charging". */
export const WALL_CONNECTOR_STATE_WORDS: Record<number, string> = {
  1: "charging", 2: "not plugged in", 3: "plugged in, not charging", 4: "plugged in, not charging",
};
/** Fault codes Tesla does not publish: 0 is documented as no fault and 2 is seen on healthy connectors. */
export const WALL_CONNECTOR_NO_FAULT_CODES: readonly number[] = [0, 2];

/** One Wall Connector in plain words. Only the last six VIN characters leave this function. */
export function describeWallConnector(w: unknown): Record<string, unknown> {
  const o = (w && typeof w === "object" ? w : {}) as Record<string, unknown>;
  const state = typeof o.wall_connector_state === "number" ? o.wall_connector_state : undefined;
  const fault = typeof o.wall_connector_fault_state === "number" ? o.wall_connector_fault_state : undefined;
  const power = typeof o.wall_connector_power === "number" && Number.isFinite(o.wall_connector_power) ? o.wall_connector_power : undefined;
  const word = state === undefined ? undefined : WALL_CONNECTOR_STATE_WORDS[state] ?? `unknown status (code ${state})`;
  const faultText = fault === undefined ? undefined : WALL_CONNECTOR_NO_FAULT_CODES.includes(fault) ? "no fault reported" : `fault code ${fault} (Tesla does not publish fault codes)`;
  const vin = typeof o.vin === "string" && o.vin.trim() ? o.vin.trim() : undefined;
  return {
    din: typeof o.din === "string" ? o.din : undefined,
    vinLast6: vin ? vin.slice(-6) : undefined,
    status: word,
    plugged: state === undefined ? undefined : state !== 2,
    charging: state === undefined ? undefined : state === 1,
    powerW: power,
    fault: faultText,
    faulted: fault === undefined ? undefined : !WALL_CONNECTOR_NO_FAULT_CODES.includes(fault),
    wall_connector_state: state,
    wall_connector_fault_state: fault,
  };
}

export const SITE_INFO_FIELDS = [
  "site_name", "backup_reserve_percent", "default_real_mode", "installation_date", "installation_time_zone",
  "version", "battery_count", "nameplate_power", "nameplate_energy", "max_site_meter_power_ac",
  "min_site_meter_power_ac", "vpp_backup_reserve_percent", "off_grid_vehicle_charging_reserve_percent",
] as const;

export const SITE_COMPONENT_FIELDS = [
  "battery", "solar", "grid", "backup", "load_meter", "storm_mode_capable", "off_grid_vehicle_charging_reserve_supported",
  "customer_preferred_export_rule", "disallow_charge_from_grid_with_solar_installed", "battery_type", "solar_type",
] as const;

export const USER_SETTINGS_FIELDS = ["storm_mode_enabled", "off_grid_vehicle_charging_enabled", "sync_grid_alert_enabled"] as const;

/** Round battery percentages (the API returns long floats) to one decimal. */
export function roundPct<T extends Record<string, unknown>>(o: T): T {
  if (typeof o.percentage_charged === "number") (o as Record<string, unknown>).percentage_charged = Math.round(o.percentage_charged * 10) / 10;
  return o;
}

export const POWER_SIGNS = "battery_power > 0 = battery discharging, < 0 = charging; grid_power > 0 = importing from grid, < 0 = exporting; solar_power and load_power are >= 0.";

const SCOPE_HINT = `Energy tools need the ${ENERGY_SCOPE} scope. Re-run the auth helper with energy enabled (node scripts/auth-helper.mjs url --energy) and sign in once more.`;

/** Turn a 403 into a clear missing-scope refusal; rethrow everything else. */
async function withScopeHint<T>(fn: () => Promise<T>): Promise<T> {
  try {
    return await fn();
  } catch (e) {
    if (e instanceof FleetApiError && e.info.status === 403 && e.info.code === "missing_scope") {
      throw new LocalRefusal("missing_energy_scope", "Tesla refused the energy request (403): the token probably lacks the energy scope.", SCOPE_HINT);
    }
    throw e;
  }
}

// ---- calendar_history query validation (bounded, no unbounded history pulls) ----

export const HISTORY_KINDS = ["energy", "backup"] as const;
export const HISTORY_PERIODS = ["day", "week", "month", "year"] as const;
/** Max days between start_date and end_date per period. */
export const MAX_SPAN_DAYS: Record<(typeof HISTORY_PERIODS)[number], number> = { day: 31, week: 92, month: 366, year: 366 };
const DAY_MS = 86_400_000;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function validTimeZone(tz: string): boolean {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: tz });
    return true;
  } catch {
    return false;
  }
}

/** "+HH:MM"/"-HH:MM" offset of tz at local midday on date (DST-correct for that day). */
export function tzOffset(date: string, tz: string): string {
  const probe = new Date(`${date}T12:00:00Z`);
  const name = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "longOffset" })
    .formatToParts(probe).find((p) => p.type === "timeZoneName")?.value ?? "GMT";
  const m = /GMT([+-]\d{2}):?(\d{2})?/.exec(name);
  return m ? `${m[1]}:${m[2] ?? "00"}` : "+00:00";
}

function todayIn(tz: string, now: Date): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
}

export type HistoryQuery = { kind: string; period: string; start_date: string; end_date: string; time_zone: string };

/** Validate and build a bounded calendar_history query. Throws LocalRefusal (nothing sent) on bad input. */
export function buildHistoryQuery(args: ToolArgs, now: Date = new Date()): HistoryQuery {
  const kind = typeof args.kind === "string" ? args.kind : "energy";
  if (!(HISTORY_KINDS as readonly string[]).includes(kind)) throw new LocalRefusal("bad_history_args", "kind must be energy or backup.");
  const period = typeof args.period === "string" ? args.period : "day";
  if (!(HISTORY_PERIODS as readonly string[]).includes(period)) throw new LocalRefusal("bad_history_args", "period must be day, week, month or year.");
  const tz = typeof args.time_zone === "string" && args.time_zone.trim() ? args.time_zone.trim() : "UTC";
  if (!validTimeZone(tz)) throw new LocalRefusal("bad_history_args", "time_zone must be an IANA zone such as America/New_York.");
  const end = typeof args.end_date === "string" && args.end_date.trim() ? args.end_date.trim() : todayIn(tz, now);
  const start = typeof args.start_date === "string" && args.start_date.trim() ? args.start_date.trim() : end;
  for (const d of [start, end]) {
    if (!DATE_RE.test(d) || Number.isNaN(Date.parse(`${d}T00:00:00Z`))) {
      throw new LocalRefusal("bad_history_args", "start_date and end_date must be YYYY-MM-DD.");
    }
  }
  const span = (Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / DAY_MS;
  if (span < 0) throw new LocalRefusal("bad_history_args", "start_date must not be after end_date.");
  const max = MAX_SPAN_DAYS[period as keyof typeof MAX_SPAN_DAYS];
  if (span > max) throw new LocalRefusal("bad_history_args", `Range too long for period=${period}: at most ${max} days; nothing was sent.`);
  if (Date.parse(`${end}T00:00:00Z`) - Date.parse(`${todayIn(tz, now)}T00:00:00Z`) > DAY_MS) {
    throw new LocalRefusal("bad_history_args", "end_date is in the future.");
  }
  return {
    kind,
    period,
    start_date: `${start}T00:00:00${tzOffset(start, tz)}`,
    end_date: `${end}T23:59:59${tzOffset(end, tz)}`,
    time_zone: tz,
  };
}

const TARIFF_MAX_CHARS = 12_000;
const SERIES_CAP = 400;
const SESSIONS_CAP = 100;

const LOCATION_WORDS = new Set([
  "lat", "lon", "lng", "latitude", "longitude", "location", "gps", "geo", "geolocation",
  "coord", "coords", "coordinate", "coordinates", "address",
  "latlng", "latlon", "lnglat", "lonlat",
]);
/**
 * Long location stems matched as substrings of a word, so run-together lowercase keys
 * (homelatitude, sitelocation, gpscoordinates) are caught. Short stems (lat, lon, lng, geo)
 * are never substring-matched: they occur inside ordinary words (platform, salon, flatness).
 */
const LOCATION_STEMS = ["latitude", "longitude", "location", "coordinate"];
/** Ordinary words that contain a stem; removed before the substring check. */
const STEM_LOOKALIKES = /allocat/g;
/**
 * True when any word of the key is a location word. Words split on separators and camelCase
 * boundaries: home_latitude, homeLatitude, HomeLat, GPS-Coords, coords all match. Trailing
 * digits are stripped (lat1, longitude2), and each word is also checked for a long location
 * stem (latlng, homelatitude, sitelocation), while translation, platform and allocation stay.
 */
export function isLocationKey(key: string): boolean {
  const words = key
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter(Boolean);
  return words.some((w) => {
    const bare = w.replace(/[0-9]+$/, "");
    if (LOCATION_WORDS.has(w) || LOCATION_WORDS.has(bare)) return true;
    const scrubbed = bare.replace(STEM_LOOKALIKES, "");
    return LOCATION_STEMS.some((stem) => scrubbed.includes(stem));
  });
}
/** Drop location-looking keys from an undocumented record, at every depth (objects and arrays). */
export function dropLocation(e: Record<string, unknown>): Record<string, unknown> {
  return dropLocationDeep(e, 0) as Record<string, unknown>;
}
function dropLocationDeep(v: unknown, depth: number): unknown {
  if (depth > 8) return undefined;
  if (Array.isArray(v)) return v.map((x) => dropLocationDeep(x, depth + 1));
  if (v && typeof v === "object") {
    return Object.fromEntries(Object.entries(v as Record<string, unknown>)
      .filter(([k]) => !isLocationKey(k))
      .map(([k, x]) => [k, dropLocationDeep(x, depth + 1)]));
  }
  return v;
}
const EVENTS_CAP = 100;

/** Sum every numeric field across the time series (Wh). */
export function sumSeries(series: Array<Record<string, unknown>>): Record<string, number> {
  const totals: Record<string, number> = {};
  for (const e of series) {
    for (const [k, v] of Object.entries(e)) if (typeof v === "number" && Number.isFinite(v)) totals[k] = (totals[k] ?? 0) + v;
  }
  for (const k of Object.keys(totals)) totals[k] = Math.round(totals[k] * 100) / 100;
  return totals;
}

function siteHandler(fn: (siteId: string, args: ToolArgs, ctx: ToolContext) => Promise<Record<string, unknown>>) {
  return (args: ToolArgs, ctx: ToolContext) => withScopeHint(async () => fn(await ctx.fleet.resolveSiteId(args.energy_site_id), args, ctx));
}

export const ENERGY_TOOLS: ToolDef[] = [
  {
    kind: "read",
    tool: {
      name: "list_energy_sites",
      description: `Energy products on the account (Powerwall / solar): energy_site_id, name, type, battery % (GET /api/1/products; vehicles filtered out). Needs ${ENERGY_SCOPE}. Read-only.`,
      inputSchema: { type: "object", properties: {} },
    },
    handler: (_a, ctx) => withScopeHint(async () => {
      const sites = await ctx.fleet.listEnergySites(true);
      return {
        ok: true,
        sites: sites.map((s) => ({ energy_site_id: String(s.energy_site_id), ...roundPct(pick(s, PRODUCT_FIELDS)), components: pick(s.components, ["battery", "solar", "grid"]) })),
        note: sites.length ? undefined : `No energy sites returned. If you have one, the token probably lacks ${ENERGY_SCOPE}. ${SCOPE_HINT}`,
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_energy_live_status",
      description: `Live site power flows (W): solar, battery, home load, grid, generator; battery %, grid/island status, storm watch, plus Wall Connector state and power from the site's wall_connectors list. One billable data call (cached 60 s). Needs ${ENERGY_SCOPE}. Read-only; do not poll.`,
      inputSchema: { type: "object", properties: { ...SITE_PROP } },
    },
    handler: siteHandler(async (siteId, _a, ctx) => {
      const { data, ageSec } = await ctx.fleet.energyLiveStatus(siteId);
      const wcs = Array.isArray(data.wall_connectors) ? (data.wall_connectors as unknown[]) : [];
      return {
        ok: true,
        energy_site_id: siteId,
        servedFromMemorySec: ageSec,
        timestamp: typeof data.timestamp === "string" ? data.timestamp : undefined,
        unit: "W (power), Wh (energy)",
        signs: POWER_SIGNS,
        ...roundPct(pick(data, LIVE_STATUS_FIELDS)),
        wall_connectors: wcs.map((w) => pick(w, WALL_CONNECTOR_FIELDS)),
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_energy_site_info",
      description: `Site configuration: backup reserve %, off-grid vehicle charging reserve % (when the site reports it), operation mode, storm watch enabled, export rule, grid charging, battery count, nameplate power/energy, firmware, installation time zone. One billable data call (cached 10 min). Needs ${ENERGY_SCOPE}. Read-only; settings are changed only by the confirm-gated energy commands.`,
      inputSchema: { type: "object", properties: { ...SITE_PROP } },
    },
    handler: siteHandler(async (siteId, _a, ctx) => {
      const { data, ageSec } = await ctx.fleet.energySiteInfo(siteId);
      const comps = (data.components ?? {}) as Record<string, unknown>;
      return {
        ok: true,
        energy_site_id: siteId,
        servedFromMemorySec: ageSec,
        ...pick(data, SITE_INFO_FIELDS),
        user_settings: pick(data.user_settings, USER_SETTINGS_FIELDS),
        components: pick(comps, SITE_COMPONENT_FIELDS),
        wallConnectorCount: Array.isArray(comps.wall_connectors) ? (comps.wall_connectors as unknown[]).length : undefined,
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_energy_history",
      description: `Energy totals (kind=energy: solar, home, grid import/export, battery charge/discharge, Wh) or backup events (kind=backup) for a bounded date range. period day (max 31 days), week (92), month/year (366). Dates YYYY-MM-DD in time_zone (default UTC; pass the site's zone, e.g. America/New_York). Default range: today. Returns totals; include_series=true adds the time series (capped). One billable data call (cached 5 min). Needs ${ENERGY_SCOPE}.`,
      inputSchema: {
        type: "object",
        properties: {
          ...SITE_PROP,
          kind: { type: "string", enum: [...HISTORY_KINDS], description: "Default energy." },
          period: { type: "string", enum: [...HISTORY_PERIODS], description: "Default day." },
          start_date: { type: "string", description: "YYYY-MM-DD (default: end_date)." },
          end_date: { type: "string", description: "YYYY-MM-DD (default: today in time_zone)." },
          time_zone: { type: "string", description: "IANA zone, default UTC." },
          include_series: { type: "boolean", description: "Also return the time series (energy) or event list (backup), capped." },
        },
      },
    },
    handler: (args, ctx) => withScopeHint(async () => {
      const q = buildHistoryQuery(args); // validate before any network call
      const siteId = await ctx.fleet.resolveSiteId(args.energy_site_id);
      const { data, ageSec } = await ctx.fleet.energyHistory(siteId, q);
      const base = { ok: true, energy_site_id: siteId, servedFromMemorySec: ageSec, query: q };
      if (q.kind === "backup") {
        const events = Array.isArray(data.events) ? (data.events as Array<Record<string, unknown>>) : [];
        return {
          ...base,
          total_events: typeof data.total_events === "number" ? data.total_events : events.length,
          totalDurationSec: Math.round(events.reduce((a, e) => a + (typeof e.duration === "number" ? e.duration : 0), 0) / 1000),
          events: args.include_series === true ? events.slice(0, EVENTS_CAP).map((e) => pick(e, ["timestamp", "duration"])) : undefined,
        };
      }
      const series = Array.isArray(data.time_series) ? (data.time_series as Array<Record<string, unknown>>) : [];
      return {
        ...base,
        unit: "Wh",
        entries: series.length,
        first: series[0]?.timestamp,
        last: series[series.length - 1]?.timestamp,
        totals: sumSeries(series),
        series: args.include_series === true ? series.slice(0, SERIES_CAP) : undefined,
        seriesTruncated: args.include_series === true && series.length > SERIES_CAP ? true : undefined,
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_wall_connector_charge_history",
      description: `Wall Connector charging sessions for a bounded date range (at most 31 days; dates YYYY-MM-DD in time_zone, default UTC; default range: today): count, total energy added (Wh) and, with include_sessions=true, the sessions (capped at ${SESSIONS_CAP}). Tesla does not document the session fields, so known numeric energy fields are summed and other fields are passed through (location-like keys dropped at every depth). One billable data call (cached 5 min). Needs ${ENERGY_SCOPE}.`,
      inputSchema: {
        type: "object",
        properties: {
          ...SITE_PROP,
          start_date: { type: "string", description: "YYYY-MM-DD (default: end_date)." },
          end_date: { type: "string", description: "YYYY-MM-DD (default: today in time_zone)." },
          time_zone: { type: "string", description: "IANA zone, e.g. America/New_York (default UTC)." },
          include_sessions: { type: "boolean", description: "Also return the session list (capped)." },
        },
      },
    },
    handler: (args, ctx) => withScopeHint(async () => {
      const h = buildHistoryQuery({ ...args, kind: "energy", period: "day" }); // same bounded-date checks (31 days)
      const q = { kind: "charge", start_date: h.start_date, end_date: h.end_date, time_zone: h.time_zone };
      const siteId = await ctx.fleet.resolveSiteId(args.energy_site_id);
      const { data, ageSec } = await ctx.fleet.chargeHistory(siteId, q);
      const raw = Array.isArray(data.charge_history) ? (data.charge_history as unknown[]) : [];
      const sessions = raw.filter((e): e is Record<string, unknown> => !!e && typeof e === "object").map(dropLocation);
      const energy = sessions.reduce((a, e) => a + (typeof e.energy_added_wh === "number" ? e.energy_added_wh : 0), 0);
      return {
        ok: true, energy_site_id: siteId, servedFromMemorySec: ageSec, query: q,
        sessions: sessions.length,
        totalEnergyAddedWh: sessions.some((e) => typeof e.energy_added_wh === "number") ? Math.round(energy) : undefined,
        sessionFields: [...new Set(sessions.flatMap((e) => Object.keys(e)))].slice(0, 30),
        list: args.include_sessions === true ? sessions.slice(0, SESSIONS_CAP) : undefined,
        listTruncated: args.include_sessions === true && sessions.length > SESSIONS_CAP ? true : undefined,
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_backup_time_remaining",
      description: `How long the home could run on the Powerwall if the grid went down (GET backup_time_remaining; the estimate uses remaining energy and recent home load). A value of 42 hours means there is no load: the Tesla app shows that as more than 24 hours. Answers 408 when the site is offline. Energy-site read: no car is contacted. One billable data call (cached 60 s). Needs ${ENERGY_SCOPE}.`,
      inputSchema: { type: "object", properties: { ...SITE_PROP } },
    },
    handler: siteHandler(async (siteId, _args, ctx) => {
      let res: { data: Record<string, unknown>; ageSec: number };
      try {
        res = await ctx.fleet.energyBackupTimeRemaining(siteId);
      } catch (e) {
        rewrite(e, {
          408: { code: "site_offline", message: "Tesla says the energy site is offline (408), so there is no backup estimate.", hint: "Try again later; nothing was changed." },
        });
      }
      const raw: unknown = res.data;
      const d = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
      const numeric = Object.entries(d).filter(([, v]) => typeof v === "number" && Number.isFinite(v)) as Array<[string, number]>;
      const hours = typeof raw === "number" ? raw
        : typeof d.time_remaining_hours === "number" ? d.time_remaining_hours
        : numeric[0]?.[1];
      return {
        ok: true,
        energy_site_id: siteId,
        servedFromMemorySec: res.ageSec,
        hoursRemaining: hours === undefined ? undefined : Math.round(hours * 10) / 10,
        noLoad: hours === undefined ? undefined : hours === 42,
        summary: hours === undefined ? "Tesla returned no estimate." : hours === 42 ? "No home load right now: more than 24 hours (Tesla reports 42)." : `About ${Math.round(hours * 10) / 10} hours on battery at the recent load.`,
        fields: Object.fromEntries(numeric.slice(0, 10)),
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_charger_live_status",
      description: `Wall Connectors (and Wall Boxes) on the site in plain words: plugged in or not, charging, power in watts, fault, and the last six characters of the connected car's VIN (GET charger_live_status). Tesla documents only that wall_connector_power is in watts and that Wall Boxes appear under wall_boxes with charger_state and charger_power_watts, so fields are read defensively and anything unexpected is left out. Fault codes are not published by Tesla: 0 and 2 mean no fault, any other code is reported with its number. Energy-site read: no car is contacted. One billable data call (cached 60 s). Needs ${ENERGY_SCOPE}. Read-only; do not poll.`,
      inputSchema: { type: "object", properties: { ...SITE_PROP } },
    },
    handler: siteHandler(async (siteId, _args, ctx) => {
      const { data, ageSec } = await ctx.fleet.energyChargerLiveStatus(siteId);
      const raw = data.wall_connectors;
      const list = Array.isArray(raw) ? raw : raw && typeof raw === "object" ? Object.values(raw as Record<string, unknown>) : [];
      const boxes = Array.isArray(data.wall_boxes) ? (data.wall_boxes as unknown[]) : [];
      return {
        ok: true,
        energy_site_id: siteId,
        servedFromMemorySec: ageSec,
        unit: "W (power)",
        wallConnectors: list.slice(0, 20).map(describeWallConnector),
        wallBoxes: boxes.slice(0, 20).map((b) => pick(dropLocation((b && typeof b === "object" ? b : {}) as Record<string, unknown>), ["charger_state", "charger_power_watts"])),
        note: list.length === 0 && boxes.length === 0 ? "Tesla returned no chargers for this site. get_energy_live_status lists the Wall Connectors it knows about." : undefined,
      };
    }),
  },
  {
    kind: "read",
    tool: {
      name: "get_tariff_rate",
      description: `The utility rate plan the site is set up with (GET tariff_rate: utility, plan name, currency, time-of-use periods, buy and sell prices). Read-only: this never changes time_of_use_settings. Tesla Electric sites answer an empty 200 (reported as configured=false); a site without a Powerwall Gateway answers 400. Large plans are cut at ${TARIFF_MAX_CHARS} characters. Energy-site read: no car is contacted. One billable data call (cached 1 h). Needs ${ENERGY_SCOPE}.`,
      inputSchema: { type: "object", properties: { ...SITE_PROP } },
    },
    handler: siteHandler(async (siteId, _args, ctx) => {
      let res: { data: Record<string, unknown>; ageSec: number };
      try {
        res = await ctx.fleet.energyTariffRate(siteId);
      } catch (e) {
        rewrite(e, {
          400: { code: "no_gateway", message: "Tesla rejected the tariff request (400): usually a site without a Powerwall Gateway.", hint: "Nothing was changed. Use get_energy_site_info to see what this site has." },
          408: { code: "site_offline", message: "Tesla says the energy site is offline (408).", hint: "Try again later; nothing was changed." },
        });
      }
      const d = res.data && typeof res.data === "object" && !Array.isArray(res.data) ? res.data : {};
      if (Object.keys(d).length === 0) {
        return { ok: true, energy_site_id: siteId, servedFromMemorySec: res.ageSec, configured: false, note: "Tesla returned an empty plan (normal for Tesla Electric sites)." };
      }
      const clean = dropLocation(d);
      const text = JSON.stringify(clean);
      const truncated = text.length > TARIFF_MAX_CHARS;
      return {
        ok: true,
        energy_site_id: siteId,
        servedFromMemorySec: res.ageSec,
        configured: true,
        keys: Object.keys(clean).slice(0, 30),
        tariff: truncated ? undefined : clean,
        preview: truncated ? text.slice(0, TARIFF_MAX_CHARS) : undefined,
        truncated: truncated || undefined,
      };
    }),
  },
];
