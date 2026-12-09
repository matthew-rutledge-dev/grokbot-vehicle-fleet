/**
 * Parental Controls commands (Tesla Fleet API, "Vehicle Commands"). Listed only when read-only is off AND
 * TESLA_FLEET_ENABLE_PARENTAL is on (opt-in, default off, like Valet); hidden and refused otherwise (fails closed).
 *
 * Signed through your own tesla-http-proxy (TESLA_COMMAND_PROXY_URL), like the other vehicle
 * commands; the docs do not list these as unsigned, so there is no REST fallback. The stock proxy
 * up to v0.4.1 does not know them (they are only on vehicle-command main), so on such a proxy a
 * confirmed call returns code proxy_too_old and nothing is executed.
 *
 * Request bodies follow the proxy's handlers (pkg/proxy/command.go on vehicle-command main):
 * - parental_controls_activate / parental_controls_deactivate: { pin } (4 digits)
 * - parental_controls_enable_setting: { setting, enable }; setting is a ParentalControlsSetting_E name
 * - parental_controls_set_speed_limit: { limit_mph } (miles per hour)
 * - parental_controls_clear_pin_admin: no body (fleet managers or owners only)
 *
 * The 4-digit PIN comes only from TESLA_FLEET_PARENTAL_PIN, read at send time. It is never a tool
 * argument, never stored in Config, never logged, and never shown in a preview, dry-run or result
 * (previews show a placeholder; the server also scrubs it from every command result and error).
 */
import { readEnv } from "../env.js";
import { ENV } from "../config.js";
import { LocalRefusal } from "../errors.js";
import type { ToolArgs, ToolContext } from "../context.js";
import { bad, bool, num, runVehicle, type Built } from "./commands.js";
import { CONFIRM_PROPS, VIN_PROP } from "./schema.js";
import type { ToolDef } from "./types.js";
import { isPinArgName } from "./valet.js";

const PIN_SHOWN = "[from TESLA_FLEET_PARENTAL_PIN, never shown]";
const PIN_RE = /^\d{4}$/;

/** Read and check the PIN at send time. Errors never include the value. */
export function parentalPin(ctx: ToolContext): string {
  const pin = readEnv(ENV.PARENTAL_PIN, ctx.env);
  if (pin === undefined) {
    throw new LocalRefusal("parental_pin_not_configured", "TESLA_FLEET_PARENTAL_PIN is not set; nothing was sent.",
      "Put the 4-digit Parental Controls PIN in TESLA_FLEET_PARENTAL_PIN (secret store / env), never in chat or a tool argument.");
  }
  if (!PIN_RE.test(pin)) {
    throw new LocalRefusal("parental_pin_invalid", "TESLA_FLEET_PARENTAL_PIN must be exactly 4 digits; nothing was sent.");
  }
  return pin;
}

function refusePinArg(args: ToolArgs): void {
  for (const k of Object.keys(args)) {
    const norm = k.toLowerCase().replace(/[^a-z]/g, "");
    // Also any parental/PIN-flavoured spelling (parental_pin, parentalPasscode, ...), not only the valet names.
    if (isPinArgName(k) || /pin|pass|secret/.test(norm)) {
      bad("a PIN, password, code or secret argument is not accepted (the PIN comes only from TESLA_FLEET_PARENTAL_PIN)");
    }
  }
}

/** Tool-facing setting names -> the ParentalControlsSetting_E names the proxy expects. */
export const PARENTAL_SETTINGS: Record<string, string> = {
  speed_limit: "SpeedLimit",
  acceleration: "Acceleration",
  safety_features: "SafetyFeatures",
  curfew: "Curfew",
  browser_blocked: "BrowserBlocked",
  theater_blocked: "TheaterBlocked",
  arcade_blocked: "ArcadeBlocked",
};

/** Sanity bound only (the docs give no range); the car enforces its own limits. */
export const MAX_PARENTAL_SPEED_MPH = 150;

const READ_BACK = "get_security_status";
const PROXY_NOTE = "Needs a tesla-http-proxy release newer than v0.4.1 (Parental Controls are only in Tesla's unreleased vehicle-command code so far); on v0.4.1 or older a confirmed call is refused by the proxy with proxy_too_old and nothing is executed.";

function pinNote(ctx: ToolContext): string {
  return `PIN: ${ctx.config.parentalPinConfigured ? "configured" : "NOT configured (TESLA_FLEET_PARENTAL_PIN); a confirmed call will be refused"}.`;
}

function parentalCommand(o: {
  name: string;
  description: string;
  properties?: Record<string, unknown>;
  required?: string[];
  build: (args: ToolArgs) => Record<string, unknown>;
  /** Placeholder body for previews (never the PIN). */
  withPin?: boolean;
}): ToolDef {
  return {
    kind: "command",
    optIn: "parental",
    tool: {
      name: o.name,
      description: `${o.description} Signed via your tesla-http-proxy (scope vehicle_cmds); ${PROXY_NOTE} Needs an explicit vin. Without confirm=true returns a dry-run. Requires the vehicle to be online already (never auto-wakes).`,
      inputSchema: {
        type: "object",
        properties: { ...VIN_PROP, ...(o.properties ?? {}), ...CONFIRM_PROPS },
        ...(o.required ? { required: o.required } : {}),
      },
    },
    handler: async (args, ctx) => {
      refusePinArg(args);
      const body = o.build(args); // validate before anything else
      const preview: Built = o.withPin
        ? { steps: [{ endpoint: o.name, body }], preview: { body: { ...body, pin: PIN_SHOWN } } }
        : { steps: [{ endpoint: o.name, body }] };
      return runVehicle(args, ctx, {
        name: o.name, scope: "vehicle_cmds", readBack: READ_BACK, requireExplicitVin: true,
        notes: o.withPin ? [pinNote(ctx), PROXY_NOTE] : [PROXY_NOTE],
        // Before the VIN lookup, online check and fleet_status, so a missing or bad PIN costs nothing.
        precheck: o.withPin ? (c) => { parentalPin(c); } : undefined,
        previewPlan: () => preview,
        plan: async () => (o.withPin
          ? { steps: [{ endpoint: o.name, body: { ...body, pin: parentalPin(ctx) } }], preview: preview.preview }
          : preview),
      });
    },
  };
}

const ACTIVATE = parentalCommand({
  name: "parental_controls_activate",
  withPin: true,
  description: "Activate Parental Controls with the 4-digit PIN from TESLA_FLEET_PARENTAL_PIN (never pass, say or show the PIN). Unlike Speed Limit Mode it can cap speed without forcing Chill acceleration. Configure settings and the speed limit first: parental_controls_enable_setting and parental_controls_set_speed_limit fail once Parental Controls is active. If a PIN was set earlier, the same PIN must be used.",
  build: () => ({}),
});

const DEACTIVATE = parentalCommand({
  name: "parental_controls_deactivate",
  withPin: true,
  description: "Deactivate Parental Controls. Needs the current 4-digit PIN, which comes only from TESLA_FLEET_PARENTAL_PIN (never pass, say or show it).",
  build: () => ({}),
});

const ENABLE_SETTING = parentalCommand({
  name: "parental_controls_enable_setting",
  description: "Turn one Parental Controls setting on or off while Parental Controls is NOT active (it fails with parental_controls_active otherwise: configure first, then activate). Settings: speed_limit, acceleration, safety_features, curfew, browser_blocked, theater_blocked, arcade_blocked. Enable speed_limit before parental_controls_set_speed_limit.",
  properties: {
    setting: { type: "string", enum: Object.keys(PARENTAL_SETTINGS) },
    enable: { type: "boolean", description: "true to turn the setting on, false to turn it off." },
  },
  required: ["setting", "enable"],
  build: (args) => {
    const setting = typeof args.setting === "string" && Object.hasOwn(PARENTAL_SETTINGS, args.setting) ? args.setting : undefined;
    if (!setting) bad(`setting must be one of: ${Object.keys(PARENTAL_SETTINGS).join(", ")}`);
    return { setting: PARENTAL_SETTINGS[setting], enable: bool(args.enable, "enable") };
  },
});

const SET_SPEED_LIMIT = parentalCommand({
  name: "parental_controls_set_speed_limit",
  description: "Set the Parental Controls speed limit in miles per hour (limit_mph). Enable the speed_limit setting with parental_controls_enable_setting first, and do this while Parental Controls is NOT active; then activate.",
  properties: { limit_mph: { type: "number", exclusiveMinimum: 0, maximum: MAX_PARENTAL_SPEED_MPH, description: "Speed limit in miles per hour (not km/h)." } },
  required: ["limit_mph"],
  build: (args) => {
    const mph = num(args.limit_mph, "limit_mph");
    if (mph <= 0 || mph > MAX_PARENTAL_SPEED_MPH) bad(`limit_mph must be above 0 and at most ${MAX_PARENTAL_SPEED_MPH} (miles per hour)`);
    return { limit_mph: mph };
  },
});

const CLEAR_PIN_ADMIN = parentalCommand({
  name: "parental_controls_clear_pin_admin",
  description: "Clear the stored Parental Controls PIN (admin: fleet managers or owners only). Sends no PIN. Do this before choosing a new PIN; the next activate then uses TESLA_FLEET_PARENTAL_PIN.",
  build: () => ({}),
});

export const PARENTAL_TOOLS: ToolDef[] = [ACTIVATE, DEACTIVATE, ENABLE_SETTING, SET_SPEED_LIMIT, CLEAR_PIN_ADMIN];
