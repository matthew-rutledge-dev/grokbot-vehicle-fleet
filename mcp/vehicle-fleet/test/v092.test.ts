/**
 * 0.9.2 (fault text updated in 0.9.3): read-only get_charger_live_status (Wall Connectors in plain words). Placeholders only; every
 * call goes to the in-process fake, so nothing reaches a network. The cached-vehicle-data read already
 * exists (section reads default to vehicle_data_cached), so there is no new MCP tool for it.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { describeWallConnector } from "../src/tools/energy.js";
import { BASE, VIN, baseEnv, body, connect, setup } from "./helpers.js";
import type { Call } from "./helpers.js";

const SITE = "1234567890";
const CHARGER = `GET ${BASE}/api/1/energy_sites/${SITE}/charger_live_status`;
const env = (extra: Record<string, string> = {}) => baseEnv({ TESLA_DEFAULT_VIN: VIN, TESLA_DEFAULT_ENERGY_SITE_ID: SITE, ...extra });
const onlyReads = (calls: Call[]) => calls.every((c) => c.method === "GET" || c.url.includes("/oauth2/"));
const noWake = (calls: Call[]) => !calls.some((c) => /wake_up|\/command\/|signed_command|\/vehicle_data/.test(c.url));
const err = (status: number, error: string, error_description = "") => ({ status, body: { error, error_description } });

test("describeWallConnector: plain words, fault rule, last six of the VIN only", () => {
  const charging = describeWallConnector({ din: "WC-EXAMPLE-0001", vin: VIN, wall_connector_state: 1, wall_connector_fault_state: 2, wall_connector_power: 7200 });
  assert.equal(charging.status, "charging");
  assert.equal(charging.charging, true);
  assert.equal(charging.plugged, true);
  assert.equal(charging.powerW, 7200);
  assert.equal(charging.fault, "no fault reported");
  assert.equal(charging.faulted, false);
  assert.equal(charging.vinLast6, VIN.slice(-6));
  assert.ok(!JSON.stringify(charging).includes(VIN), "no full VIN");

  assert.equal(describeWallConnector({ wall_connector_state: 2 }).status, "not plugged in");
  assert.equal(describeWallConnector({ wall_connector_state: 2 }).plugged, false);
  assert.equal(describeWallConnector({ wall_connector_state: 3 }).status, "plugged in, not charging");
  assert.equal(describeWallConnector({ wall_connector_state: 4 }).status, "plugged in, not charging");
  assert.equal(describeWallConnector({ wall_connector_state: 9 }).status, "unknown status (code 9)");
  assert.equal(describeWallConnector({ wall_connector_fault_state: 0 }).faulted, false);
  const faulted = describeWallConnector({ wall_connector_fault_state: 7 });
  assert.equal(faulted.faulted, true);
  assert.equal(faulted.fault, "unknown fault (code 7), check the Tesla app");
  // Wrong types and junk give an empty description, never a throw.
  for (const junk of [null, undefined, "x", 5, [], { wall_connector_state: "charging", wall_connector_power: "7200", vin: "  " }]) {
    const d = describeWallConnector(junk);
    assert.equal(d.status, undefined);
    assert.equal(d.powerW, undefined);
    assert.equal(d.vinLast6, undefined);
  }
});

test("get_charger_live_status: list form, plain words, boxes, no VIN, read-only, no wake", async () => {
  const { ctx, calls } = setup(env(), {
    [CHARGER]: () => ({
      status: 200,
      body: {
        response: {
          wall_connectors: [
            { din: "WC-EXAMPLE-0001", vin: VIN, wall_connector_state: 1, wall_connector_fault_state: 2, wall_connector_power: 7200, extra_field: "dropped" },
            { din: "WC-EXAMPLE-0002", wall_connector_state: 2, wall_connector_fault_state: 5, wall_connector_power: 0 },
          ],
          wall_boxes: [{ charger_state: "idle", charger_power_watts: 0, home_latitude: 1.5, other: "dropped" }],
        },
      },
    }),
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charger_live_status", arguments: {} }));
  assert.equal(b.ok, true);
  assert.equal(b.energy_site_id, SITE);
  const wcs = b.wallConnectors as Array<Record<string, unknown>>;
  assert.equal(wcs.length, 2);
  assert.equal(wcs[0].status, "charging");
  assert.equal(wcs[0].powerW, 7200);
  assert.equal(wcs[0].vinLast6, VIN.slice(-6));
  assert.equal(wcs[1].status, "not plugged in");
  assert.equal(wcs[1].faulted, true);
  assert.deepEqual(b.wallBoxes, [{ charger_state: "idle", charger_power_watts: 0 }]);
  const text = JSON.stringify(b);
  assert.ok(!text.includes(VIN), "no full VIN");
  assert.ok(!text.includes("extra_field") && !text.includes("home_latitude"));
  assert.ok(onlyReads(calls) && noWake(calls));
  // Cached for 60 s: a second call makes no second request.
  await c.callTool({ name: "get_charger_live_status", arguments: {} });
  assert.equal(calls.filter((x) => x.url.endsWith("/charger_live_status")).length, 1);
});

test("get_charger_live_status: din-keyed form, empty answer and odd shapes", async () => {
  const dict = setup(env(), { [CHARGER]: () => ({ status: 200, body: { response: { wall_connectors: { A: { din: "WC-EXAMPLE-0001", wall_connector_state: 4, wall_connector_power: 0 } } } } }) });
  const a = body(await (await connect(dict.ctx)).callTool({ name: "get_charger_live_status", arguments: {} }));
  assert.equal((a.wallConnectors as Array<Record<string, unknown>>)[0].status, "plugged in, not charging");

  for (const response of [{}, { wall_connectors: null }, { wall_connectors: "nope", wall_boxes: 7 }, null]) {
    const f = setup(env(), { [CHARGER]: () => ({ status: 200, body: { response } }) });
    const b = body(await (await connect(f.ctx)).callTool({ name: "get_charger_live_status", arguments: {} }));
    assert.equal(b.ok, true);
    assert.deepEqual(b.wallConnectors, []);
    assert.deepEqual(b.wallBoxes, []);
    assert.match(String(b.note), /no chargers/);
  }
});

test("get_charger_live_status: missing scope and offline site give clear errors; a bad site id never reaches the network", async () => {
  const noScope = setup(env(), { [CHARGER]: () => err(403, "forbidden", "missing required scope energy_device_data") });
  assert.equal(body(await (await connect(noScope.ctx)).callTool({ name: "get_charger_live_status", arguments: {} })).code, "missing_energy_scope");

  const offline = setup(env(), { [CHARGER]: () => err(408, "request timeout") });
  const o = body(await (await connect(offline.ctx)).callTool({ name: "get_charger_live_status", arguments: {} }));
  assert.equal(o.ok, false);

  const bad = setup(env(), {});
  for (const energy_site_id of ["../x", "12/34", 1234567890, "abc"]) {
    const b = body(await (await connect(bad.ctx)).callTool({ name: "get_charger_live_status", arguments: { energy_site_id } }));
    assert.equal(b.ok, false);
  }
  assert.equal(bad.calls.filter((x) => x.url.includes("/energy_sites/")).length, 0);
});
