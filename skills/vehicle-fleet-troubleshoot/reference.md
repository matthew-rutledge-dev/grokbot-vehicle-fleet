# Error reference

| HTTP / local | code | Billed | Meaning | Action |
|---|---|---|---|---|
| local | `not_configured` | no | `TESLA_CLIENT_ID` (alias `TESLA_FLEET_CLIENT_ID`) missing | set plugin variable; check the env loader ran under `pwsh` 7 |
| local | `no_refresh_token` | no | no seed and empty store | auth-helper or `TESLA_REFRESH_TOKEN` |
| local | `user_request_required` | no | confirm without a quoted human request | ask the user; never from routines |
| local | `vehicle_not_online` | no* | state is asleep/offline | no auto-wake; offer `wake_vehicle` |
| local | `vin_required` / `vin_ambiguous` | no | unlock/trunk need explicit vin; several cars | ask which car |
| local | `rate_limited_locally` | no | local bucket empty | wait `retryAfterSec` |
| local | `missing_energy_scope` | yes (the 403) | energy call refused; token lacks `energy_device_data` | re-run `auth-helper.mjs url --energy` and sign in once |
| local | `bad_history_args` / `bad_site_id` | no | invalid or too-long energy history range, or a non-numeric site id | fix the arguments |
| local | `site_ambiguous` / `no_energy_sites` | no | several sites, or none visible | pass `energy_site_id`; check the energy scope |
| local | `proxy_not_configured` | no | no `TESLA_COMMAND_PROXY_URL` (alias `TESLA_FLEET_PROXY_URL`) | configure proxy |
| 403 | `missing_charging_scope` | yes | token lacks `vehicle_charging_cmds` (get_charging_history, get_charging_invoice) | re-run `auth-helper.mjs url --commands` (a command scope; commands stay hidden while read-only) |
| 404 / 412 | `nearby_sites_unavailable` / `nearby_sites_unsupported` / `no_charging_history` / `charging_history_unsupported` / `invoice_not_found` / `invoice_unsupported` | yes | Tesla has no data, or the account / car does not support it | do not retry in a loop; check dates, vin and the invoice id |
| 400 / 408 | `no_gateway` / `site_offline` | yes | tariff_rate on a site without a Powerwall Gateway / energy site offline | nothing to fix on this side |
| 403 | `missing_location_scope` | yes | token lacks `vehicle_location` (get_location, get_nearby_charging_sites) | re-run `auth-helper.mjs url` (default scopes include it); or opt out with `TESLA_FLEET_ENABLE_LOCATION=0` |
| local | `proxy_unreachable` | no | proxy refused the connection or the host did not resolve; not sent | start or fix the proxy |
| local | `fleet_api_unreachable` / `fleet_api_tls_error` | no | energy command could not connect / TLS to the Fleet API failed; not sent | check network, system clock, `TESLA_FLEET_BASE_URL`, TLS-intercepting proxies |
| local | `proxy_tls_error` | no | proxy certificate not trusted / hostname mismatch; not sent | check `TESLA_COMMAND_PROXY_CA_CERT` (alias `TESLA_FLEET_PROXY_CA_FILE`) and the cert SAN |
| local | `invalid_arguments` | no | parameter out of range; checked before any network call | fix the value |
| 401 | `unauthorized` | yes | access token expired | refreshed once automatically |
| 401 | `login_required` | yes | refresh token expired/used/revoked/password reset | re-consent |
| 401 | `mobile_access_disabled` | yes | remote access off in the car | enable in car |
| 402 | `payment_required` | yes | billing | developer portal |
| 403 | `missing_scope` | yes | token lacks a scope (energy reads report `missing_energy_scope`, energy commands `missing_energy_cmds_scope`); the hint names the scope | re-consent: `auth-helper.mjs url --commands` (vehicle_cmds, vehicle_charging_cmds) or `--energy-commands` (energy_cmds) |
| 403 | `forbidden` | yes | refused for another reason (no access to this vehicle/site) | check account access |
| 403 | `command_protocol_required` | yes | unsigned command | use the proxy |
| 404 | `not_found` | yes | no cached data / unknown vehicle | `live=true` if online |
| 408 | `vehicle_unavailable` | yes | asleep/offline/poor signal | later; do not loop |
| 412 | `partner_not_registered` | yes | region registration missing | partner register |
| 421 | `wrong_region` | yes | wrong base URL | unset region to auto-detect |
| 422 | `virtual_key_missing` | yes | key not paired | pairing link |
| 429 | `rate_limited` | yes | Fleet API limit | wait `retryAfterSec` |
| 451 | `unavailable_legal` | yes | privacy/region restriction | check region |
| 5xx / 540 | `server_error` / `device_error` | no | Tesla or vehicle error | later |

\* the state check itself is one small read.

Server will not start: run `scripts/bootstrap-mcp.sh` (builds `dist/index.js`), check Node 22.19+, then reload MCP servers.

## Environment notes

- `TESLA_FLEET_CLIENT_ID`, `TESLA_FLEET_CLIENT_SECRET` and `TESLA_FLEET_PROXY_URL` are accepted as aliases for `TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET` and `TESLA_COMMAND_PROXY_URL`. The primary name wins when both are set. `describe_boundary` shows set/missing for each.
- A PowerShell env loader should run under PowerShell 7 (`pwsh`); under Windows PowerShell 5.1 some loaders hang, leaving the variables unset.
