/**
 * Charging reads: sites near the car, and the account's public / Supercharger charging history and
 * invoices. Read-only, no confirm, never wake the vehicle. Business-fleet `charging_sessions` is not
 * a tool here.
 *
 * - get_nearby_charging_sites is a location tool: hidden and refused when TESLA_FLEET_ENABLE_LOCATION
 *   is off, needs the car already online, and rounds site coordinates like get_location.
 * - get_charging_history / get_charging_invoice need the vehicle_charging_cmds scope. They are
 *   account-level cloud reads (no car contact). Site names are place names, so they are left out
 *   when location is turned off.
 */
import { createHash } from "node:crypto";
import { FleetApiError, LocalRefusal } from "../errors.js";
import type { ToolArgs, ToolContext } from "../context.js";
import type { BinaryBody } from "../http.js";
import { INVOICE_ID_REFUSAL, INVOICE_MAX_BYTES, isInvoiceId } from "../fleet.js";
import { maskVin, roundCoord } from "../redact.js";
import { pick } from "./extract.js";
import { rewrite } from "./rewrite.js";
import { VIN_PROP } from "./schema.js";
import type { ToolDef } from "./types.js";

export const CHARGING_SCOPE = "vehicle_charging_cmds";
const CHARGING_SCOPE_HINT = `Charging history needs the ${CHARGING_SCOPE} scope, which the auth helper only adds with --commands (it is a command scope: it also lets the token start and stop charging, but this server keeps command tools hidden while TESLA_FLEET_READ_ONLY is not explicitly off). Re-run node scripts/auth-helper.mjs url --commands, sign in once, then reload the MCP server.`;

const MAX_SITES = 25;
const MAX_SESSIONS = 50;
const MAX_FEES = 10;
/** Cap on the PDF returned inline (base64 is about a third larger). */
export const INVOICE_INLINE_MAX_BYTES = 600_000;
const TIME_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;

export const SESSION_FIELDS = [
  "sessionId", "chargeStartDateTime", "chargeStopDateTime", "unlatchDateTime", "countryCode", "billingType", "vehicleMakeType",
] as const;
export const FEE_FIELDS = [
  "sessionFeeId", "feeType", "currencyCode", "pricingType", "uom", "rateBase", "usageBase", "totalBase",
  "totalDue", "netDue", "isPaid", "status",
] as const;
export const INVOICE_REF_FIELDS = ["fileName", "contentId", "invoiceType"] as const;
export const SITE_FIELDS = ["name", "type", "distance_miles", "available_stalls", "total_stalls", "site_closed"] as const;

const num = (v: unknown): number | undefined => (typeof v === "number" && Number.isFinite(v) ? v : undefined);
const round2 = (n: number) => Math.round(n * 100) / 100;

/** A 403 for a missing scope becomes `code`; other 403s keep Tesla's own mapping. */
async function withScope<T>(fn: () => Promise<T>, code: string, message: string, hint: string): Promise<T> {
  try {
    return await fn();
  } catch (e) {
    if (e instanceof FleetApiError && e.info.status === 403 && e.info.code === "missing_scope") {
      throw new FleetApiError({ ...e.info, code, message, hint });
    }
    throw e;
  }
}

const list = (v: unknown, keys: string[]): unknown[] => {
  if (Array.isArray(v)) return v;
  if (v && typeof v === "object") {
    for (const k of keys) {
      const inner = (v as Record<string, unknown>)[k];
      if (Array.isArray(inner)) return inner;
    }
  }
  return [];
};

function positiveInt(v: unknown, name: string, min: number, max: number): number | undefined {
  if (v === undefined || v === null) return undefined;
  if (typeof v !== "number" || !Number.isInteger(v) || v < min || v > max) {
    throw new LocalRefusal("invalid_arguments", `${name} must be a whole number from ${min} to ${max}; nothing was sent.`);
  }
  return v;
}

function timeArg(v: unknown, name: string): string | undefined {
  if (v === undefined || v === null) return undefined;
  if (typeof v !== "string" || !TIME_RE.test(v.trim()) || Number.isNaN(Date.parse(v.trim()))) {
    throw new LocalRefusal("invalid_arguments", `${name} must be an ISO 8601 time with an offset, e.g. 2026-01-31T00:00:00-05:00 or ...Z; nothing was sent.`);
  }
  return v.trim();
}

function vinArg(v: unknown): string | undefined {
  if (v === undefined || v === null || (typeof v === "string" && !v.trim())) return undefined;
  if (typeof v !== "string" || !/^[A-HJ-NPR-Z0-9]{17}$/i.test(v.trim())) {
    throw new LocalRefusal("invalid_arguments", "vin must be a 17-character VIN; nothing was sent.");
  }
  return v.trim().toUpperCase();
}

/** Sort one page of sessions by charge start time (camelCase or snake_case). Rows without a readable start go last. */
function sortByStart(items: unknown[], order: string): unknown[] {
  const startOf = (raw: unknown): number | undefined => {
    if (!raw || typeof raw !== "object") return undefined;
    const r = raw as Record<string, unknown>;
    const v = r.chargeStartDateTime ?? r.charge_start_date_time;
    if (typeof v !== "string") return undefined;
    const t = Date.parse(v);
    return Number.isNaN(t) ? undefined : t;
  };
  const dir = order === "ASC" ? 1 : -1;
  return items
    .map((item, index) => ({ item, index, t: startOf(item) }))
    .sort((a, b) => {
      if (a.t === undefined || b.t === undefined) {
        if (a.t === b.t) return a.index - b.index;
        return a.t === undefined ? 1 : -1;
      }
      return a.t === b.t ? a.index - b.index : (a.t - b.t) * dir;
    })
    .map((x) => x.item);
}

/** Shape one charging_history record: allowlisted fields, fee rows, per-session totals. */
export function shapeSession(raw: unknown, locationOn: boolean): Record<string, unknown> {
  const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const fees = (Array.isArray(r.fees) ? r.fees : []).filter((f): f is Record<string, unknown> => !!f && typeof f === "object");
  const charging = fees.find((f) => f.feeType === "CHARGING");
  const byCurrency = new Map<string, { totalDue: number; netDue: number }>();
  for (const f of fees) {
    const cur = typeof f.currencyCode === "string" ? f.currencyCode : "?";
    const t = byCurrency.get(cur) ?? { totalDue: 0, netDue: 0 };
    t.totalDue += num(f.totalDue) ?? 0;
    t.netDue += num(f.netDue) ?? 0;
    byCurrency.set(cur, t);
  }
  const invoices = (Array.isArray(r.invoices) ? r.invoices : []).slice(0, MAX_FEES).map((i) => pick(i, INVOICE_REF_FIELDS));
  const kwhUsage = charging && typeof charging.uom === "string" && charging.uom.toLowerCase() === "kwh" ? num(charging.usageBase) : undefined;
  return {
    ...pick(r, SESSION_FIELDS),
    ...(locationOn && typeof r.siteLocationName === "string" ? { siteLocationName: r.siteLocationName.slice(0, 120) } : {}),
    vinLast4: typeof r.vin === "string" ? maskVin(r.vin).slice(-4) : undefined,
    energyKwh: kwhUsage,
    totals: [...byCurrency.entries()].map(([currency, t]) => ({ currency, totalDue: round2(t.totalDue), netDue: round2(t.netDue) })),
    fees: fees.slice(0, MAX_FEES).map((f) => pick(f, FEE_FIELDS)),
    invoices,
  };
}

export const CHARGING_TOOLS: ToolDef[] = [
  {
    kind: "location",
    tool: {
      name: "get_nearby_charging_sites",
      description: "Charging sites near the car (GET nearby_charging_sites: Superchargers and destination chargers with name, distance, free / total stalls). Location data: hidden when TESLA_FLEET_ENABLE_LOCATION is off, the car must already be online (never wakes it), needs the vehicle_location scope. Site coordinates are coarse (2 decimals, ~1 km) unless precision=precise. One billable data call, cached 60 s. count and radius are passed to Tesla only when you set them.",
      inputSchema: {
        type: "object",
        properties: {
          ...VIN_PROP,
          count: { type: "integer", minimum: 1, maximum: MAX_SITES, description: "Maximum sites to ask for (default: Tesla's default)." },
          radius: { type: "integer", minimum: 1, maximum: 500, description: "Search radius in miles (default: Tesla's default)." },
          precision: { type: "string", enum: ["coarse", "precise"], description: "Site coordinate rounding. Default coarse (or TESLA_FLEET_DEFAULT_LOCATION_PRECISION)." },
        },
      },
    },
    handler: async (args: ToolArgs, ctx: ToolContext) => {
      // Validate before any network call.
      if (args.precision !== undefined && args.precision !== "coarse" && args.precision !== "precise") {
        throw new LocalRefusal("invalid_arguments", "precision must be coarse or precise; nothing was read.");
      }
      const count = positiveInt(args.count, "count", 1, MAX_SITES);
      const radius = positiveInt(args.radius, "radius", 1, 500);
      const precision = (args.precision as "coarse" | "precise" | undefined) ?? ctx.config.locationPrecision;
      const vin = await ctx.fleet.resolveVin(args.vin);
      const v = await ctx.fleet.requireOnline(vin);
      if (v.granular_access?.hide_private) {
        return { ok: false, vinLast4: vin.slice(-4), code: "location_hidden", message: "This vehicle share hides location (hide_private)." };
      }
      const query: Record<string, string> = {};
      if (count !== undefined) query.count = String(count);
      if (radius !== undefined) query.radius = String(radius);
      let res: { data: unknown; ageSec: number };
      try {
        res = await withScope(() => ctx.fleet.nearbyChargingSites(vin, query), "missing_location_scope",
          "The token is missing the vehicle_location scope needed for nearby charging sites.",
          "Add the vehicle_location scope: re-run node scripts/auth-helper.mjs url (it is in the default scopes), sign in once, then reload the MCP server. To hide location instead, set TESLA_FLEET_ENABLE_LOCATION=0.");
      } catch (e) {
        rewrite(e, {
          404: { code: "nearby_sites_unavailable", message: "Tesla has no nearby charging site data for this car right now (404).", hint: "Try again later; nothing is stored." },
          412: { code: "nearby_sites_unsupported", message: "Tesla says this car does not support nearby charging sites (412).", hint: "Use the car's own navigation instead." },
        });
      }
      const d = (res.data && typeof res.data === "object" ? res.data : {}) as Record<string, unknown>;
      const shape = (items: unknown[]) => items.slice(0, MAX_SITES).map((s) => {
        const o = (s && typeof s === "object" ? s : {}) as Record<string, unknown>;
        const loc = (o.location && typeof o.location === "object" ? o.location : {}) as Record<string, unknown>;
        return {
          ...pick(o, SITE_FIELDS),
          latitude: roundCoord(loc.lat ?? loc.latitude, precision),
          longitude: roundCoord(loc.long ?? loc.lng ?? loc.longitude, precision),
        };
      });
      const superchargers = shape(list(d.superchargers, []));
      const destination = shape(list(d.destination_charging, []));
      return {
        ok: true,
        vinLast4: maskVin(vin).slice(-4),
        precision,
        servedFromMemorySec: res.ageSec,
        superchargers,
        destinationChargers: destination,
        count: superchargers.length + destination.length,
        note: "Site positions are location data and are not stored by this plugin.",
      };
    },
  },
  {
    kind: "read",
    tool: {
      name: "get_charging_history",
      description: `Public / Supercharger charging sessions on the account (GET dx/charging/history; not business charging_sessions): start and stop time, energy (kWh), fees and totals per currency, and invoice references for get_charging_invoice. Account-level cloud read: no car is contacted and nothing wakes. Needs the ${CHARGING_SCOPE} scope. Newest first by default, paged (page_size up to ${MAX_SESSIONS}). To filter by date, pass start_time and end_time together: Tesla ignores a single date bound, so one without the other is refused. Site names are left out when TESLA_FLEET_ENABLE_LOCATION is off. One billable data call, cached 5 min.`,
      inputSchema: {
        type: "object",
        properties: {
          vin: { type: "string", description: "Only this vehicle's sessions (17-character VIN). Default: every vehicle on the account." },
          start_time: { type: "string", description: "ISO 8601 with offset, e.g. 2026-01-01T00:00:00-05:00. Must be passed together with end_time." },
          end_time: { type: "string", description: "ISO 8601 with offset. Must be passed together with start_time." },
          page: { type: "integer", minimum: 1, maximum: 500, description: "Page number (default 1)." },
          page_size: { type: "integer", minimum: 1, maximum: MAX_SESSIONS, description: `Sessions per page (default 20, max ${MAX_SESSIONS}).` },
          sort_order: { type: "string", enum: ["ASC", "DESC"], description: "By charge start time (default DESC: newest first)." },
        },
      },
    },
    handler: async (args: ToolArgs, ctx: ToolContext) => {
      const vin = vinArg(args.vin);
      const start = timeArg(args.start_time, "start_time");
      const end = timeArg(args.end_time, "end_time");
      if ((start === undefined) !== (end === undefined)) {
        throw new LocalRefusal("invalid_arguments",
          `Only ${start === undefined ? "end_time" : "start_time"} was given: Tesla ignores a single date bound and would return unfiltered sessions, so start_time and end_time must be passed together; nothing was sent.`);
      }
      if (start && end && Date.parse(start) > Date.parse(end)) {
        throw new LocalRefusal("invalid_arguments", "start_time must not be after end_time; nothing was sent.");
      }
      const page = positiveInt(args.page, "page", 1, 500) ?? 1;
      const pageSize = positiveInt(args.page_size, "page_size", 1, MAX_SESSIONS) ?? 20;
      if (args.sort_order !== undefined && args.sort_order !== "ASC" && args.sort_order !== "DESC") {
        throw new LocalRefusal("invalid_arguments", "sort_order must be ASC or DESC; nothing was sent.");
      }
      // No sortBy/sortOrder: Tesla documents no allowed sortBy values, and the Home
      // Assistant read got HTTP 400 with them. The page is sorted here instead.
      const sortOrder = (args.sort_order as string | undefined) ?? "DESC";
      const query: Record<string, string> = { pageNo: String(page), pageSize: String(pageSize) };
      if (vin) query.vin = vin;
      if (start) query.startTime = start;
      if (end) query.endTime = end;
      let res: { data: unknown; ageSec: number };
      try {
        res = await withScope(() => ctx.fleet.chargingHistory(query), "missing_charging_scope",
          `Tesla refused the charging history request (403): the token is missing the ${CHARGING_SCOPE} scope.`, CHARGING_SCOPE_HINT);
      } catch (e) {
        rewrite(e, {
          404: { code: "no_charging_history", message: "Tesla has no charging history for this account or filter (404).", hint: "Check the dates and vin; only public / Supercharger sessions are listed." },
          412: { code: "charging_history_unsupported", message: "Tesla says charging history is not available for this account (412)." },
        });
      }
      const items = list(res.data, ["data", "records", "charging_history", "items"]);
      const sessions = sortByStart(items, sortOrder).slice(0, pageSize).map((s) => shapeSession(s, ctx.config.locationEnabled));
      return {
        ok: true,
        servedFromMemorySec: res.ageSec,
        page,
        pageSize,
        sortOrder,
        sessions: sessions.length,
        mayHaveMore: items.length >= pageSize,
        list: sessions,
      };
    },
  },
  {
    kind: "read",
    tool: {
      name: "get_charging_invoice",
      description: `One charging invoice (GET dx/charging/invoice/{id}; the id is invoices[].contentId from get_charging_history). Tesla returns a PDF. By default only the size and a SHA-256 are returned; include_pdf=true also returns the PDF as base64 when it is at most ${INVOICE_INLINE_MAX_BYTES / 1000} KB. An invoice is a personal billing document: do not share or store it unless the user asks. Needs the ${CHARGING_SCOPE} scope. One billable data call, never cached.`,
      inputSchema: {
        type: "object",
        properties: {
          id: { type: "string", description: "Invoice id (contentId) from get_charging_history." },
          include_pdf: { type: "boolean", description: "Also return the PDF as base64 (default false)." },
        },
        required: ["id"],
      },
    },
    handler: async (args: ToolArgs, ctx: ToolContext) => {
      const id = typeof args.id === "string" ? args.id.trim() : "";
      if (!isInvoiceId(id)) {
        throw new LocalRefusal("invalid_arguments", INVOICE_ID_REFUSAL);
      }
      if (args.include_pdf !== undefined && typeof args.include_pdf !== "boolean") {
        throw new LocalRefusal("invalid_arguments", "include_pdf must be true or false; nothing was sent.");
      }
      let body: BinaryBody;
      try {
        body = await withScope(() => ctx.fleet.chargingInvoice(id), "missing_charging_scope",
          `Tesla refused the invoice request (403): the token is missing the ${CHARGING_SCOPE} scope.`, CHARGING_SCOPE_HINT);
      } catch (e) {
        rewrite(e, {
          404: { code: "invoice_not_found", message: "Tesla has no invoice with that id (404).", hint: "Use invoices[].contentId from get_charging_history." },
          412: { code: "invoice_unsupported", message: "Tesla says invoices are not available for this account (412)." },
        });
      }
      const isPdf = body.contentType === "application/pdf";
      const base = { ok: true, invoiceId: id, contentType: body.contentType || undefined, sizeBytes: body.size };
      if (body.bytes === null) {
        return { ...base, note: `The invoice is larger than ${INVOICE_MAX_BYTES / 1_000_000} MB, so it was not downloaded.` };
      }
      const sha256 = createHash("sha256").update(body.bytes).digest("hex");
      const wantsPdf = args.include_pdf === true;
      if (wantsPdf && isPdf && body.size <= INVOICE_INLINE_MAX_BYTES) {
        return { ...base, sha256, pdfBase64: body.bytes.toString("base64"), note: "Personal billing document: share or store it only if the user asks." };
      }
      return {
        ...base,
        sha256,
        pdfBase64: undefined,
        note: wantsPdf
          ? (isPdf ? `Too large to return inline (over ${INVOICE_INLINE_MAX_BYTES / 1000} KB).` : "Tesla did not return a PDF, so nothing was returned inline.")
          : "Pass include_pdf=true to get the PDF as base64.",
      };
    },
  },
];
