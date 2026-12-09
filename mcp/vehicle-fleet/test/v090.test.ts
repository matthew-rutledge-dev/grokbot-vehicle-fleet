/**
 * 0.9.0: read-only nearby charging sites (location tool), public charging history and invoices,
 * and the Powerwall backup_time_remaining / tariff_rate reads. Placeholders only; every call goes to
 * the in-process fake, so nothing reaches a network.
 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import { INVOICE_MAX_BYTES } from "../src/fleet.js";
import { INVOICE_INLINE_MAX_BYTES, shapeSession } from "../src/tools/charging.js";
import { BASE, VIN, baseEnv, body, connect, isError, setup } from "./helpers.js";
import type { Call } from "./helpers.js";

const SITE = "1234567890";
const NEARBY = `GET ${BASE}/api/1/vehicles/${VIN}/nearby_charging_sites`;
const HISTORY = `GET ${BASE}/api/1/dx/charging/history`;
const invoice = (id: string) => `GET ${BASE}/api/1/dx/charging/invoice/${id}`;
const BACKUP = `GET ${BASE}/api/1/energy_sites/${SITE}/backup_time_remaining`;
const TARIFF = `GET ${BASE}/api/1/energy_sites/${SITE}/tariff_rate`;
const env = (extra: Record<string, string> = {}) => baseEnv({ TESLA_DEFAULT_VIN: VIN, TESLA_DEFAULT_ENERGY_SITE_ID: SITE, ...extra });
const noWakeOrCommand = (calls: Call[]) => !calls.some((c) => /wake_up|\/command\/|signed_command/.test(c.url) || c.method !== "GET" && !c.url.includes("/oauth2/") && !c.url.endsWith("/fleet_status"));
const err = (status: number, error: string, error_description = "") => ({ status, body: { error, error_description } });

const SITES = {
  response: {
    superchargers: [
      { name: "Example Supercharger A", type: "supercharger", distance_miles: 3.21, available_stalls: 8, total_stalls: 12, site_closed: false, location: { lat: 37.123456, long: -122.654321 } },
    ],
    destination_charging: [
      { name: "Example Hotel", type: "destination", distance_miles: 5.5, location: { lat: 37.223456, long: -122.754321 } },
    ],
  },
};

// ---------- get_nearby_charging_sites ----------

test("get_nearby_charging_sites: online read, coarse coordinates, query only when set, never wakes", async () => {
  let seen = "";
  const { ctx, calls } = setup(env(), { [NEARBY]: (call) => { seen = call.url; return { status: 200, body: SITES }; } });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: { count: 5, radius: 25 } }));
  assert.equal(b.ok, true);
  assert.equal(b.precision, "coarse");
  assert.equal(b.count, 2);
  const sc = (b.superchargers as Array<Record<string, unknown>>)[0];
  assert.equal(sc.name, "Example Supercharger A");
  assert.equal(sc.available_stalls, 8);
  assert.equal(sc.latitude, 37.12);
  assert.equal(sc.longitude, -122.65);
  assert.equal(((b.destinationChargers as Array<Record<string, unknown>>)[0]).latitude, 37.22);
  assert.ok(!JSON.stringify(b).includes("37.123456"));
  assert.ok(!JSON.stringify(b).includes(VIN), "no full VIN");
  const u = new URL(seen);
  assert.equal(u.searchParams.get("count"), "5");
  assert.equal(u.searchParams.get("radius"), "25");
  assert.ok(noWakeOrCommand(calls));
  // Without count / radius nothing extra is sent.
  const { ctx: ctx2 } = setup(env(), { [NEARBY]: (call) => { seen = call.url; return { status: 200, body: SITES }; } });
  await connect(ctx2).then((c2) => c2.callTool({ name: "get_nearby_charging_sites", arguments: {} }));
  assert.equal(new URL(seen).search, "");
});

test("get_nearby_charging_sites: precise only on request", async () => {
  const { ctx } = setup(env(), { [NEARBY]: () => ({ status: 200, body: SITES }) });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: { precision: "precise" } }));
  assert.equal((b.superchargers as Array<Record<string, unknown>>)[0].latitude, 37.12346);
});

test("get_nearby_charging_sites: follows the location setting (hidden and refused when off, nothing sent)", async () => {
  for (const v of ["0", "off", "bogus"]) {
    const { ctx, calls } = setup(env({ TESLA_FLEET_ENABLE_LOCATION: v }));
    const c = await connect(ctx);
    assert.ok(!(await c.listTools()).tools.some((t) => t.name === "get_nearby_charging_sites"), v);
    const res = await c.callTool({ name: "get_nearby_charging_sites", arguments: {} });
    assert.equal(isError(res), true);
    assert.equal(body(res).locationEnabled, false);
    assert.equal(calls.length, 0);
  }
});

test("get_nearby_charging_sites: asleep car is refused locally and never woken", async () => {
  const { ctx, calls } = setup(env(), {
    [`GET ${BASE}/api/1/vehicles/${VIN}`]: () => ({ status: 200, body: { response: { vin: VIN, state: "asleep" } } }),
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: {} }));
  assert.equal(b.code, "vehicle_not_online");
  assert.ok(!calls.some((x) => x.url.includes("nearby_charging_sites")));
  assert.ok(noWakeOrCommand(calls));
});

test("get_nearby_charging_sites: hide_private share returns no sites", async () => {
  const { ctx, calls } = setup(env(), {
    [`GET ${BASE}/api/1/vehicles/${VIN}`]: () => ({ status: 200, body: { response: { vin: VIN, state: "online", granular_access: { hide_private: true } } } }),
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: {} }));
  assert.equal(b.code, "location_hidden");
  assert.ok(!calls.some((x) => x.url.includes("nearby_charging_sites")));
});

test("get_nearby_charging_sites: bad arguments are refused before any call", async () => {
  const { ctx, calls } = setup(env());
  const c = await connect(ctx);
  for (const args of [{ count: 0 }, { count: 26 }, { count: 1.5 }, { radius: 0 }, { radius: "5" }, { precision: "exact" }]) {
    const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: args }));
    assert.equal(b.code ?? (b.error ? "invalid_arguments" : undefined), "invalid_arguments", JSON.stringify(args));
  }
  assert.equal(calls.length, 0);
});

test("get_nearby_charging_sites: 403 scope, 404, 412 and 408 map to clear codes", async () => {
  const cases: Array<[ReturnType<typeof err>, string]> = [
    [err(403, "forbidden", "Missing required scope vehicle_location"), "missing_location_scope"],
    [err(404, "not_found"), "nearby_sites_unavailable"],
    [err(412, "precondition_failed"), "nearby_sites_unsupported"],
    [err(408, "vehicle unavailable"), "vehicle_unavailable"],
  ];
  for (const [reply, code] of cases) {
    const { ctx, calls } = setup(env(), { [NEARBY]: () => reply });
    const c = await connect(ctx);
    const b = body(await c.callTool({ name: "get_nearby_charging_sites", arguments: {} }));
    assert.equal(b.ok, false);
    assert.equal(b.code, code);
    assert.notEqual(b.sent, false, "the request was sent (and billed), so it is not a local refusal");
    assert.ok(noWakeOrCommand(calls));
  }
});

// ---------- get_charging_history ----------

const SESSION = {
  sessionId: 1234567,
  vin: VIN,
  siteLocationName: "Example City - Example Way",
  chargeStartDateTime: "2026-11-01T10:00:00-05:00",
  chargeStopDateTime: "2026-11-01T10:30:00-05:00",
  unlatchDateTime: "2026-11-01T10:40:00-05:00",
  countryCode: "US",
  billingType: "PAYMENT",
  vehicleMakeType: "TSLA",
  latitude: 1.23456,
  fees: [
    { sessionFeeId: 1, feeType: "CHARGING", currencyCode: "USD", pricingType: "PAYMENT", rateBase: 0.46, usageBase: 40, uom: "kwh", totalDue: 18.4, netDue: 18.4, isPaid: true, status: "PAID" },
    { sessionFeeId: 2, feeType: "PARKING", currencyCode: "USD", pricingType: "NO_CHARGE", usageBase: 0, uom: "min", totalDue: 0, netDue: 0, isPaid: true, status: "PAID" },
  ],
  invoices: [{ fileName: "invoice-example.pdf", contentId: "example-content-id-1", invoiceType: "IMMEDIATE", internalUrl: "https://internal.example.test/x" }],
};

test("get_charging_history: query, shaped sessions, totals, masked VIN, invoice refs", async () => {
  let seen = "";
  const { ctx, calls } = setup(env(), { [HISTORY]: (call) => { seen = call.url; return { status: 200, body: { response: { data: [SESSION] } } }; } });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charging_history", arguments: { vin: VIN, start_time: "2026-11-01T00:00:00-05:00", end_time: "2026-11-30T23:59:59Z", page: 2, page_size: 10, sort_order: "ASC" } }));
  assert.equal(b.ok, true);
  assert.equal(b.sessions, 1);
  const s = (b.list as Array<Record<string, unknown>>)[0];
  assert.equal(s.sessionId, 1234567);
  assert.equal(s.siteLocationName, "Example City - Example Way");
  assert.equal(s.energyKwh, 40);
  assert.deepEqual(s.totals, [{ currency: "USD", totalDue: 18.4, netDue: 18.4 }]);
  assert.deepEqual(s.invoices, [{ fileName: "invoice-example.pdf", contentId: "example-content-id-1", invoiceType: "IMMEDIATE" }]);
  assert.equal(s.vinLast4, VIN.slice(-4));
  const j = JSON.stringify(b);
  assert.ok(!j.includes(VIN), "no full VIN");
  assert.ok(!j.includes("1.23456"), "unlisted fields are dropped");
  assert.ok(!j.includes("internal.example.test"));
  const u = new URL(seen);
  assert.equal(u.searchParams.get("pageNo"), "2");
  assert.equal(u.searchParams.get("pageSize"), "10");
  // sortBy/sortOrder are not sent (0.9.9); sort_order only orders the page here.
  assert.equal(u.searchParams.get("sortOrder"), null);
  assert.equal(u.searchParams.get("sortBy"), null);
  assert.deepEqual([...u.searchParams.keys()].sort(), ["endTime", "pageNo", "pageSize", "startTime", "vin"]);
  assert.equal(u.searchParams.get("vin"), VIN);
  assert.equal(u.searchParams.get("startTime"), "2026-11-01T00:00:00-05:00");
  assert.equal(u.searchParams.get("endTime"), "2026-11-30T23:59:59Z");
  assert.ok(noWakeOrCommand(calls));
  // No car was contacted: no vehicle state read at all for an account-level read.
  assert.ok(!calls.some((x) => /\/vehicles\//.test(x.url)));
});

test("get_charging_history: defaults and site names follow the location setting", async () => {
  let seen = "";
  const { ctx } = setup(env({ TESLA_FLEET_ENABLE_LOCATION: "0" }), { [HISTORY]: (call) => { seen = call.url; return { status: 200, body: { response: { data: [SESSION] } } }; } });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charging_history", arguments: {} }));
  const s = (b.list as Array<Record<string, unknown>>)[0];
  assert.equal(s.siteLocationName, undefined, "place names hidden when location is off");
  assert.ok(!JSON.stringify(b).includes("Example City"));
  const u = new URL(seen);
  assert.equal(u.searchParams.get("pageNo"), "1");
  assert.equal(u.searchParams.get("pageSize"), "20");
  assert.equal(u.searchParams.get("sortOrder"), null);
  assert.equal(u.searchParams.get("sortBy"), null);
  assert.equal(u.searchParams.get("vin"), null);
});

test("get_charging_history: bad arguments are refused before any call", async () => {
  const { ctx, calls } = setup(env());
  const c = await connect(ctx);
  const bad: Array<Record<string, unknown>> = [
    { start_time: "yesterday" }, { end_time: "2026-11-01" }, { start_time: "2026-12-01T00:00:00Z", end_time: "2026-11-01T00:00:00Z" },
    { page: 0 }, { page_size: 51 }, { page_size: 2.5 }, { sort_order: "up" }, { vin: "../etc" }, { vin: 12 },
  ];
  for (const args of bad) {
    const b = body(await c.callTool({ name: "get_charging_history", arguments: args }));
    assert.equal(b.code, "invalid_arguments", JSON.stringify(args));
    assert.equal(b.sent, false);
  }
  assert.equal(calls.length, 0);
});

test("get_charging_history: 403 scope, 404 and 412 map to clear codes; garbage rows do not crash", async () => {
  const cases: Array<[ReturnType<typeof err>, string]> = [
    [err(403, "forbidden", "missing required scope vehicle_charging_cmds"), "missing_charging_scope"],
    [err(404, "not_found"), "no_charging_history"],
    [err(412, "precondition_failed"), "charging_history_unsupported"],
  ];
  for (const [reply, code] of cases) {
    const { ctx } = setup(env(), { [HISTORY]: () => reply });
    const c = await connect(ctx);
    const b = body(await c.callTool({ name: "get_charging_history", arguments: {} }));
    assert.equal(b.code, code);
    if (code === "missing_charging_scope") assert.match(String(b.hint), /vehicle_charging_cmds/);
  }
  const { ctx } = setup(env(), { [HISTORY]: () => ({ status: 200, body: { response: { data: [null, 5, "x", {}] } } }) });
  const b = body(await (await connect(ctx)).callTool({ name: "get_charging_history", arguments: {} }));
  assert.equal(b.ok, true);
  assert.equal(b.sessions, 4);
  // An empty 200 is an empty list, not an error.
  const { ctx: c2 } = setup(env(), { [HISTORY]: () => ({ status: 200, body: { response: {} } }) });
  assert.equal(body(await (await connect(c2)).callTool({ name: "get_charging_history", arguments: {} })).sessions, 0);
});

test("shapeSession: mixed currencies and a missing fee list", () => {
  const s = shapeSession({ sessionId: 1, fees: [{ feeType: "CHARGING", currencyCode: "USD", totalDue: 1.006, netDue: 1 }, { feeType: "IDLE", currencyCode: "EUR", totalDue: 2, netDue: 2 }] }, true);
  assert.deepEqual(s.totals, [{ currency: "USD", totalDue: 1.01, netDue: 1 }, { currency: "EUR", totalDue: 2, netDue: 2 }]);
  assert.deepEqual(shapeSession({ sessionId: 1 }, true).totals, []);
});

// ---------- get_charging_invoice ----------

const PDF = Buffer.from("%PDF-1.4\nexample invoice bytes\n%%EOF\n");

test("get_charging_invoice: size and sha256 by default, base64 only on request", async () => {
  let accept = "";
  const { ctx, calls } = setup(env(), {
    [invoice("example-content-id-1")]: (call) => { accept = call.headers.Accept; return { status: 200, bytes: new Uint8Array(PDF), headers: { "content-type": "application/pdf" } }; },
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "example-content-id-1" } }));
  assert.equal(b.ok, true);
  assert.equal(b.sizeBytes, PDF.length);
  assert.equal(b.contentType, "application/pdf");
  assert.equal(b.sha256, createHash("sha256").update(PDF).digest("hex"));
  assert.equal(b.pdfBase64, undefined);
  assert.match(accept, /application\/pdf/);
  const p = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "example-content-id-1", include_pdf: true } }));
  assert.equal(Buffer.from(String(p.pdfBase64), "base64").toString(), PDF.toString());
  assert.equal(calls.filter((x) => x.url.includes("/dx/charging/invoice/")).length, 2, "an invoice is never cached");
  assert.ok(noWakeOrCommand(calls));
});

test("get_charging_invoice: large PDFs are not returned inline or downloaded past the limit", async () => {
  const big = new Uint8Array(INVOICE_INLINE_MAX_BYTES + 10).fill(65);
  const { ctx } = setup(env(), {
    [invoice("big-1")]: () => ({ status: 200, bytes: big, headers: { "content-type": "application/pdf" } }),
    [invoice("huge-1")]: () => ({ status: 200, bytes: new Uint8Array(4), headers: { "content-type": "application/pdf", "content-length": String(INVOICE_MAX_BYTES + 1) } }),
  });
  const c = await connect(ctx);
  const a = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "big-1", include_pdf: true } }));
  assert.equal(a.pdfBase64, undefined);
  assert.equal(a.sizeBytes, big.length);
  assert.match(String(a.note), /Too large/);
  const h = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "huge-1", include_pdf: true } }));
  assert.equal(h.pdfBase64, undefined);
  assert.equal(h.sha256, undefined);
  assert.match(String(h.note), /not downloaded/);
});

test("get_charging_invoice: non-PDF answer is not passed through", async () => {
  const { ctx } = setup(env(), { [invoice("odd-1")]: () => ({ status: 200, bytes: new Uint8Array(Buffer.from("<html>no</html>")), headers: { "content-type": "text/html" } }) });
  const b = body(await (await connect(ctx)).callTool({ name: "get_charging_invoice", arguments: { id: "odd-1", include_pdf: true } }));
  assert.equal(b.pdfBase64, undefined);
  assert.match(String(b.note), /did not return a PDF/);
});

test("get_charging_invoice: bad id or flag is refused before any call; 403, 404, 412 map to clear codes", async () => {
  const { ctx, calls } = setup(env());
  const c = await connect(ctx);
  for (const args of [{}, { id: "" }, { id: "." }, { id: ".." }, { id: "---" }, { id: "..." }, { id: "../vehicles" }, { id: "a/b" }, { id: "a?b=1" }, { id: "x".repeat(129) }, { id: 5 }, { id: "ok-1", include_pdf: "yes" }]) {
    const b = body(await c.callTool({ name: "get_charging_invoice", arguments: args }));
    assert.equal(b.code, "invalid_arguments", JSON.stringify(args));
  }
  assert.equal(calls.length, 0);
  const cases: Array<[ReturnType<typeof err>, string]> = [
    [err(403, "forbidden", "missing required scope vehicle_charging_cmds"), "missing_charging_scope"],
    [err(404, "not_found"), "invoice_not_found"],
    [err(412, "precondition_failed"), "invoice_unsupported"],
  ];
  for (const [reply, code] of cases) {
    const { ctx: cx } = setup(env(), { [invoice("e-1")]: () => reply });
    const b = body(await (await connect(cx)).callTool({ name: "get_charging_invoice", arguments: { id: "e-1" } }));
    assert.equal(b.code, code);
  }
});

// ---------- Powerwall: backup_time_remaining and tariff_rate ----------

test("get_backup_time_remaining: hours, the 42 = no load rule, 408 offline, missing scope", async () => {
  let reply: { status: number; body: unknown } = { status: 200, body: { response: { time_remaining_hours: 12.34 } } };
  const { ctx, calls } = setup(env(), { [BACKUP]: () => reply });
  const c = await connect(ctx);
  const a = body(await c.callTool({ name: "get_backup_time_remaining", arguments: {} }));
  assert.equal(a.hoursRemaining, 12.3);
  assert.equal(a.noLoad, false);
  assert.equal(a.energy_site_id, SITE);
  // The tool caches for 60 s, so use a fresh context for each reply.
  for (const [r, check] of [
    [{ status: 200, body: { response: { time_remaining_hours: 42 } } }, (b: Record<string, unknown>) => { assert.equal(b.noLoad, true); assert.match(String(b.summary), /more than 24 hours/); }],
    [{ status: 200, body: { response: 7.25 } }, (b: Record<string, unknown>) => assert.equal(b.hoursRemaining, 7.3)],
    [{ status: 200, body: { response: {} } }, (b: Record<string, unknown>) => { assert.equal(b.hoursRemaining, undefined); assert.match(String(b.summary), /no estimate/); }],
    [err(408, "request timeout"), (b: Record<string, unknown>) => assert.equal(b.code, "site_offline")],
    [err(403, "forbidden", "missing required scope energy_device_data"), (b: Record<string, unknown>) => assert.equal(b.code, "missing_energy_scope")],
  ] as Array<[{ status: number; body: unknown }, (b: Record<string, unknown>) => void]>) {
    reply = r;
    const f = setup(env(), { [BACKUP]: () => reply });
    check(body(await (await connect(f.ctx)).callTool({ name: "get_backup_time_remaining", arguments: {} })));
    assert.ok(noWakeOrCommand(f.calls));
  }
  assert.ok(calls.every((x) => x.method !== "POST" || x.url.includes("/oauth2/")));
});

test("get_tariff_rate: plan passthrough without location keys, empty 200, 400 no gateway, big plans cut", async () => {
  const plan = { utility: "Example Utility", name: "Example Plan", currency: "USD", zip_location: "00000", energy_charges: { ALL: { rates: { ON_PEAK: 0.4, OFF_PEAK: 0.1 } } }, seasons: { Summer: { fromMonth: 6, toMonth: 9 } } };
  const f = setup(env(), { [TARIFF]: () => ({ status: 200, body: { response: plan } }) });
  const a = body(await (await connect(f.ctx)).callTool({ name: "get_tariff_rate", arguments: {} }));
  assert.equal(a.configured, true);
  const t = a.tariff as Record<string, unknown>;
  assert.equal(t.utility, "Example Utility");
  assert.equal(t.zip_location, undefined, "location-like keys dropped");
  assert.deepEqual((t.energy_charges as { ALL: { rates: unknown } }).ALL.rates, { ON_PEAK: 0.4, OFF_PEAK: 0.1 });

  const e = setup(env(), { [TARIFF]: () => ({ status: 200, body: "" }) });
  const eb = body(await (await connect(e.ctx)).callTool({ name: "get_tariff_rate", arguments: {} }));
  assert.equal(eb.configured, false);
  assert.equal(eb.ok, true);

  const g = setup(env(), { [TARIFF]: () => err(400, "bad_request", "no gateway") });
  assert.equal(body(await (await connect(g.ctx)).callTool({ name: "get_tariff_rate", arguments: {} })).code, "no_gateway");

  const big = setup(env(), { [TARIFF]: () => ({ status: 200, body: { response: { utility: "Example Utility", rows: Array.from({ length: 2000 }, (_, i) => ({ i, rate: 0.123456 })) } } }) });
  const bb = body(await (await connect(big.ctx)).callTool({ name: "get_tariff_rate", arguments: {} }));
  assert.equal(bb.truncated, true);
  assert.equal(bb.tariff, undefined);
  assert.ok(String(bb.preview).length <= 12_000);
  for (const x of [f, e, g, big]) assert.ok(noWakeOrCommand(x.calls));
});

test("none of the new tools can send a command or take confirm", async () => {
  const { ctx } = setup(env());
  const c = await connect(ctx);
  const tools = (await c.listTools()).tools.filter((t) => ["get_nearby_charging_sites", "get_charging_history", "get_charging_invoice", "get_backup_time_remaining", "get_tariff_rate"].includes(t.name));
  assert.equal(tools.length, 5);
  for (const t of tools) assert.ok(!("confirm" in (t.inputSchema.properties ?? {})), t.name);
});

test("get_charging_history: the returned page is sorted by charge start here (DESC default, ASC on request)", async () => {
  const older = { ...SESSION, sessionId: 1, chargeStartDateTime: "2026-11-01T10:00:00-05:00" };
  const newer = { ...SESSION, sessionId: 2, chargeStartDateTime: "2026-11-05T10:00:00-05:00" };
  const middle = { ...SESSION, sessionId: 3, chargeStartDateTime: "2026-11-03T10:00:00-05:00" };
  const { ctx } = setup(env(), { [HISTORY]: () => ({ status: 200, body: { response: { data: [older, newer, middle] } } }) });
  const c = await connect(ctx);
  const ids = (b: Record<string, unknown>) => (b.list as Array<Record<string, unknown>>).map((s) => s.sessionId);
  const desc = body(await c.callTool({ name: "get_charging_history", arguments: {} }));
  assert.deepEqual(ids(desc), [2, 3, 1]);
  assert.equal(desc.sortOrder, "DESC");
  const asc = body(await c.callTool({ name: "get_charging_history", arguments: { sort_order: "ASC" } }));
  assert.deepEqual(ids(asc), [1, 3, 2]);
  assert.equal(asc.sortOrder, "ASC");
});
