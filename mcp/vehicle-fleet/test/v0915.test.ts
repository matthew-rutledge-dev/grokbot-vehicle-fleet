/**
 * 0.9.15: HTTP 412 from a vehicle command endpoint (proxy or signed_command) reads as an unpaired
 * virtual key, read-endpoint 412 keeps its cached-data meaning, and get_charging_history refuses a
 * single date bound. Placeholders only; every call goes to the in-process fake.
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { FakeVehicle } from "./fake-vehicle.js";
import { BASE, PROXY, VIN, baseEnv, body, connect, isError, setup, tmpDir } from "./helpers.js";

const ON = { TESLA_FLEET_READ_ONLY: "false", TESLA_DEFAULT_VIN: VIN, TESLA_FLEET_KEY_DOMAIN: "keys.example.com" };
const intent = { confirm: true, user_request: "please lock my car" };
const LOCK = `POST ${PROXY}/api/1/vehicles/${VIN}/command/door_lock`;
const HISTORY = `GET ${BASE}/api/1/dx/charging/history`;

test("proxy command 412 with an empty body: unpaired virtual key, with the pairing hint", async () => {
  const { ctx, calls } = setup(baseEnv(ON), { [LOCK]: () => ({ status: 412, body: {} }) });
  const res = await (await connect(ctx)).callTool({ name: "door_lock", arguments: intent });
  assert.equal(isError(res), true);
  const b = body(res);
  assert.equal(b.status, 412);
  assert.equal(b.code, "virtual_key_missing");
  assert.match(String(b.error), /virtual key/);
  assert.doesNotMatch(JSON.stringify(b), /cached data/);
  assert.match(String(b.hint), /tesla\.com\/_ak\/keys\.example\.com/);
  assert.equal(calls.filter((x) => x.url.endsWith("/command/door_lock")).length, 1, "not retried");
});

test("proxy command 412 with key / registration text: unpaired virtual key", async () => {
  for (const error of [
    "vehicle rejected request: your public key has not been paired with the vehicle",
    "public key not registered with the vehicle",
  ]) {
    const { ctx } = setup(baseEnv(ON), { [LOCK]: () => ({ status: 412, body: { error } }) });
    const b = body(await (await connect(ctx)).callTool({ name: "door_lock", arguments: intent }));
    assert.equal(b.code, "virtual_key_missing", error);
    assert.match(String(b.hint), /_ak\//);
  }
});

test("command 412 'Unregistered account' keeps partner_not_registered", async () => {
  const { ctx } = setup(baseEnv(ON), { [LOCK]: () => ({ status: 412, body: { error: "Unregistered account" } }) });
  const b = body(await (await connect(ctx)).callTool({ name: "door_lock", arguments: intent }));
  assert.equal(b.code, "partner_not_registered");
});

test("read endpoint 412 is unchanged: vehicle_data_cached still says cached data not supported", async () => {
  const { ctx } = setup(baseEnv({ TESLA_DEFAULT_VIN: VIN }), {
    [`GET ${BASE}/api/1/vehicles/${VIN}/vehicle_data_cached`]: () => ({ status: 412, body: { error: "precondition_failed" } }),
  });
  const b = body(await (await connect(ctx)).callTool({ name: "get_battery_charge", arguments: {} }));
  assert.equal(b.ok, false);
  assert.equal(b.code, "precondition_failed");
  assert.match(String(b.message), /does not support cached data/);
});

test("signed_command 412: unpaired virtual key, with the pairing hint", async () => {
  const dir = tmpDir();
  const kp = path.join(dir, "command-key.pem");
  fs.writeFileSync(kp, crypto.generateKeyPairSync("ec", { namedCurve: "prime256v1" }).privateKey.export({ format: "pem", type: "sec1" }) as string, { mode: 0o600 });
  const v = new FakeVehicle({ vin: VIN });
  for (const reply of [{ status: 412, body: {} }, { status: 412, body: { error: "vehicle rejected request: your public key has not been paired with the vehicle" } }]) {
    const { ctx } = setup(baseEnv({
      ...ON, TESLA_FLEET_COMMAND_KEY_FILE: kp, TESLA_FLEET_VIDEO_HOST_ALLOWLIST: "video.example.com",
      TESLA_FLEET_AUDIT_LOG: path.join(tmpDir(), "audit", "audit.jsonl"),
    }), {
      [`GET ${BASE}/api/1/vehicles/${VIN}`]: () => ({ status: 200, body: { response: { vin: VIN, state: "online" } } }),
      [`POST ${BASE}/api/1/vehicles/fleet_status`]: () => ({ status: 200, body: { response: { key_paired_vins: [VIN], unpaired_vins: [] } } }),
      [`POST ${BASE}/api/1/vehicles/${VIN}/signed_command`]: async (call, n) =>
        n === 1 ? { status: 200, body: { response: await v.handle(VIN, JSON.parse(call.body!).routable_message) } } : reply,
    });
    const b = body(await (await connect(ctx)).callTool({ name: "play_video_on_screen", arguments: { url: "https://video.example.com/clips/intro.mp4", confirm: true, user_request: "play the intro clip" } }));
    assert.equal(b.code, "virtual_key_missing", JSON.stringify(b));
    assert.match(String(b.hint), /_ak\/keys\.example\.com/);
  }
});

test("get_charging_history: one date bound alone is refused before any call; both are accepted", async () => {
  let seen = "";
  const { ctx, calls } = setup(baseEnv({ TESLA_DEFAULT_VIN: VIN }), {
    [HISTORY]: (call) => { seen = call.url; return { status: 200, body: { response: { data: [] } } }; },
  });
  const c = await connect(ctx);
  for (const [args, given] of [
    [{ start_time: "2026-11-01T00:00:00Z" }, "start_time"],
    [{ end_time: "2026-11-30T23:59:59Z" }, "end_time"],
  ] as const) {
    const res = await c.callTool({ name: "get_charging_history", arguments: args });
    assert.equal(isError(res), true);
    const b = body(res);
    assert.equal(b.code, "invalid_arguments");
    assert.equal(b.sent, false);
    assert.match(String(b.error), new RegExp(`Only ${given} was given`));
    assert.match(String(b.error), /start_time and end_time must be passed together/);
  }
  assert.equal(calls.length, 0, "nothing sent for a single bound");

  const ok = body(await c.callTool({ name: "get_charging_history", arguments: { start_time: "2026-11-01T00:00:00Z", end_time: "2026-11-30T23:59:59Z", page_size: 50 } }));
  assert.equal(ok.ok, true);
  const u = new URL(seen);
  assert.equal(u.searchParams.get("startTime"), "2026-11-01T00:00:00Z");
  assert.equal(u.searchParams.get("endTime"), "2026-11-30T23:59:59Z");
  assert.equal(u.searchParams.get("pageSize"), "50");

  const tools = (await c.listTools()).tools;
  const d = tools.find((x) => x.name === "get_charging_history")!;
  assert.match(d.description ?? "", /start_time and end_time together/);
});

test("get_charging_history: page_size over 50 is refused before any call", async () => {
  const { ctx, calls } = setup(baseEnv({ TESLA_DEFAULT_VIN: VIN }), { [HISTORY]: () => ({ status: 200, body: { response: { data: [] } } }) });
  const b = body(await (await connect(ctx)).callTool({ name: "get_charging_history", arguments: { page_size: 51 } }));
  assert.equal(b.code, "invalid_arguments");
  assert.equal(b.sent, false);
  assert.match(String(b.error), /page_size must be a whole number from 1 to 50/);
  assert.equal(calls.length, 0);
});
