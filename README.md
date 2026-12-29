# Ampère Parcel Tracker

<!-- ha-marketplace:exclude-start -->
[![Release](https://img.shields.io/github/v/release/ha-parcel-integrations/ha-ampere.svg)](https://github.com/ha-parcel-integrations/ha-ampere/releases)
[![Downloads](https://img.shields.io/github/downloads/ha-parcel-integrations/ha-ampere/total.svg)](https://github.com/ha-parcel-integrations/ha-ampere/releases)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg)](https://hacs.xyz)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

> 📦 Part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/), a family of package-tracking integrations for Home Assistant that all publish the same parcel format, statuses and events, so they plug into cross-carrier automations and the optional [Parcel Aggregator](https://github.com/ha-parcel-integrations/ha-parcel-aggregator). Browse the other carriers on the website.
>
> 💬 Questions or feedback? Join the discussion on the [Home Assistant community](https://community.home-assistant.io/t/packages-postnl-dhl-nl-dpd-and-gls-parcel-integration/112433/).

A custom Home Assistant integration that tracks parcels delivered by **Ampère**, bol.com's own last-mile delivery brand in the Netherlands. There is no Ampère account to log into — adding the integration creates a single hub with nothing to track yet; each parcel is then added from that hub's **Configure** menu, or with the `ampere.track_parcel` service, by pasting its own tracking link from bol.com's shipping-confirmation e-mail, once per parcel.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Options](#options)
- [Dynamic polling](#dynamic-polling)
- [Removal](#removal)
- [Sensors](#sensors)
- [Parcel status reference](#parcel-status-reference)
- [Events](#events)
- [Services](#services)
- [Examples](#examples)
- [Debugging](#debugging)
- [Troubleshooting](#troubleshooting)
- [Known limitations](#known-limitations)
- [Related integrations](#related-integrations)
- [Disclaimer](#disclaimer)
- [Contributing](#contributing)
- [License](#license)

## Features

- Follows one Ampère (bol.com) parcel end to end: announced → sorted → out for delivery → delivered
- Canonical status (`registered` / `in_transit` / `out_for_delivery` / `delivered` / …), the carrier's own status text, and the expected delivery window (a one-ended window ends at the end of that day in Dutch time; it is empty once the parcel is delivered)
- Summary sensors and a read-only **Deliveries** calendar entry, for parity with every other carrier in the family
- Events + device triggers for no-code automations (parcel registered, status changed, delivered, delivery time changed)
- Automatic reconnection if the tracking session expires — the integration reconnects in the background using the link the parcel was originally added with; you're only asked to confirm if that link itself stops working
- A note on what is in a parcel, set with `ampere.update_contents`; it titles the calendar event and shows on the next-delivery sensor
- Manual refresh button and a diagnostic last-update sensor

Track more than one bol.com order from the same hub: add each order's own tracking link under **Parcels** in the hub's **Configure** menu. Only one Ampère hub can exist at all — there's no "add the integration again."

## Requirements

- The tracking link from a bol.com shipping-confirmation e-mail for a parcel delivered by Ampère (starts with `link.bol.com/t/...`) — no Ampère account, username or password involved

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

1. Open the Marketplace and search for **Ampère**
2. Install it
3. Restart Home Assistant if it asks you to

Or click the button below to open it directly in the Marketplace:

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ha-parcel-integrations&repository=ha-ampere&category=integration)

### Manual

Copy `custom_components/ampere` into your `config/custom_components/` folder and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ampere)

Or set it up by hand:

1. Go to **Settings → Devices & Services → Add Integration → Ampère**. This creates the Ampère hub — there's nothing to fill in, since there's no account and adding a parcel needs its own step regardless.
2. Open the hub's **Configure** menu and choose **Parcels**.
3. Open the shipping-confirmation e-mail bol.com sent for the parcel, and add its tracking link (the one starting with `link.bol.com/t/...`) to the list. Submit — the integration follows the link once to set up tracking.
4. Repeat step 2 for any other parcel you want to track — they all live under the same hub. Only one Ampère hub can exist at all, so there's no "add the integration again."

### Setup parameters

| Field | Description |
|---|---|
| Tracking link | The full link from bol.com's shipping-confirmation e-mail. Followed once when a parcel is added (under **Parcels**, or with `ampere.track_parcel`); the link itself is kept and reused automatically if the session ever needs reconnecting, since it's also the only thing that opens the parcel in a browser (see the parcel's link/attribution). |

## Options

Open **Configure** on the integration entry:

| Section | Option | Default | Description |
|---|---|---|---|
| Delivered parcels | Filter by / amount | last 7 days | How long a delivered parcel stays visible on the delivered sensor. |
| Parcel history | Include status history | off | Adds a `history` attribute per parcel with every status change and when it happened. Off by default, same as every carrier in this family — it's a large attribute. |

## Dynamic polling

Polling isn't a setting here — the integration adjusts its own cadence to
what your tracked parcels are actually doing:

- **Quiet hours** — no polling between 00:00–06:00 local time, aside from one
  catch-up check at each end of that window (around midnight and around 6
  AM), so an overnight update is never missed.
- **Hot (every 15 minutes)** — while any tracked parcel is out for delivery
  today, starting an hour before its delivery window opens (or immediately if
  no window is known yet).
- **Normal (every 45 minutes)** — for anything else still on its way.
- **Fully paused** — once every tracked parcel has been delivered, or nothing
  is tracked at all, polling stops until you add a parcel back (adding one
  always triggers an immediate check, regardless of the pause).
- A small, fixed per-hub offset is added on top, so not every Ampère hub out
  there polls at exactly the same second.

## Removal

Standard HA removal applies: **Settings → Devices & Services → Ampère → ⋮ → Delete**. Nothing is stored on bol.com's or Ampère's side by removing the integration.

## Sensors

| Entity | Description |
|---|---|
| `sensor.<device>_incoming_parcels` | `1` while the parcel has not been delivered yet, full details under the `parcels` attribute |
| `sensor.<device>_parcel_<barcode>` | The tracked parcel; state is the canonical status, attributes carry the full normalised parcel |
| `sensor.<device>_next_delivery` | The expected delivery moment, while known |
| `sensor.<device>_delivered_parcels` | The parcel once delivered (see the retention option) |
| `calendar.<device>_deliveries` | Read-only calendar of expected deliveries, no extra API calls |
| `sensor.<device>_last_successful_update` | Diagnostic: when Ampère was last polled successfully |

`<device>` is the single Ampère hub device — every tracked parcel's sensors live on it, not one device per parcel. The parcel moves from its per-parcel sensor to the delivered sensor automatically once delivered.

A **`calendar.<device>_deliveries`** entity shows expected delivery dates for
active parcels — read-only, no extra API calls.

A **`button.<device>_refresh`** entity forces an immediate poll, without waiting
for the next scheduled interval.

## Parcel status reference

The `status` field is the carrier-agnostic enum shared by the whole integration family. Ampère's confirmed vocabulary maps onto four of these:

| Status | Meaning | Ampère's own text (banner / history log) |
|---|---|---|
| `registered` | Announced, not yet received by Ampère | *"Pakket is aangemeld maar nog niet ontvangen door Ampère"* |
| `in_transit` | Sorted, ready for delivery | *"Pakket is klaar voor bezorging"* / *"Pakket is gesorteerd"* |
| `out_for_delivery` | With the courier today | *"Bezorger is onderweg"* |
| `delivered` | Delivered | *"Pakket is bezorgd"* |
| `at_pickup_point` | Not used — Ampère is home delivery only | — |
| `returning` | Not observed yet | — |
| `problem` | Not observed yet | — |
| `unknown` | A status text we have not mapped yet | — |

Ampère's tracking page carries **two** wordings for the same event — a page-top banner and a history-log entry — which do not always agree (e.g. at the "sorted" stage). The integration reads the history log, and the carrier's own text is always available as `raw_status`.

## Events

The integration fires these on the event bus (also available as device triggers on the Ampère device):

| Event | When |
|---|---|
| `ampere_parcel_registered` | The parcel first appears, not yet delivered |
| `ampere_parcel_status_changed` | The canonical status changes (`old_status` / `new_status` in the payload), except the final hop to delivered |
| `ampere_parcel_delivered` | The parcel is delivered |
| `ampere_parcel_delivery_time_changed` | The expected delivery window changes |

Every payload is the full normalised parcel plus the device's `device_id`. Events are suppressed on the first refresh after start-up.

## Services

| Service | Fields | Description |
|---|---|---|
| `ampere.track_parcel` | `tracking_code`, `contents` (optional) | Start tracking a parcel, optionally noting what is in it |
| `ampere.untrack_parcel` | `tracking_code` | Stop tracking a parcel |
| `ampere.update_contents` | `tracking_code`, `contents` (optional) | Set, replace or clear (empty text) a note on what is in a parcel, tracked or not |

For `ampere.track_parcel`, put the full tracking link from bol.com's e-mail in `tracking_code`; Ampère cannot look a parcel up by its code alone. `ampere.untrack_parcel` takes either the tracking code or the link the parcel was added with. Using `ampere.track_parcel` with a newer link for a parcel you already track replaces the stored link.

The `contents` text is stored locally, never sent to Ampère, and fills the parcel's `contents` field; it titles the parcel's calendar event and shows on the next-delivery sensor.

## Examples

Ready-to-paste automations live in [`examples/`](examples/).

### Community Lovelace cards

Third-party cards that work with this integration's sensors:

- [jonisnet/ha-parcel-card](https://github.com/jonisnet/ha-parcel-card)
- [klaptafel/ha-package-tracker-card](https://github.com/klaptafel/ha-package-tracker-card)

## Debugging

```yaml
logger:
  logs:
    custom_components.ampere: debug
```

## Troubleshooting

- **Setup says the tracking link was rejected** — open the original bol.com e-mail and copy the link again; it may have been mistyped.
- **The integration asks to reconnect** — the ~60-day tracking session expired *and* the automatic reconnection attempt (using the link the parcel was originally added with) also failed, so this means the link itself has stopped working. Confirming the step retries the same link once more, but if it keeps failing, call `ampere.track_parcel` with a fresh link from a new e-mail, or remove the parcel and add it back with that link.
- **A status logs "Unrecognised Ampère status"** — please [open an issue](https://github.com/ha-parcel-integrations/ha-ampere/issues/new?template=unrecognised_status.yml) with the logged line so the mapping can be extended.

## Known limitations

Ampère exposes no weight, dimensions or pickup-point data — it's a home-delivery-only brand with no locker/point network. There is no delivery address either (only who signed for it, via the **receiver** attribute) — only the recipient's own postcode/city are shown on the tracking page, not usable as canonical `address`-shaped data.

If your Home Assistant log shows a warning asking for a diagnostics report — an unrecognised status, or an unexpected page/history shape — please [open an issue](https://github.com/ha-parcel-integrations/ha-ampere/issues/new) with the logged line.

## Related integrations

This integration is part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/) — a family of
parcel-carrier integrations that all publish the same canonical parcel format,
statuses and events.

- [**Parcel Aggregator**](https://github.com/ha-parcel-integrations/ha-parcel-aggregator) rolls every installed carrier
  up into one set of sensors.
- Browse [the organisation](https://ha-parcel-integrations.github.io/) for the current list of supported carriers.

## Disclaimer

This is an independent, community-built project. It is not affiliated with, endorsed by, sponsored by, or supported by Ampère, Home Assistant, or any other third party referenced in this project. Please don't contact Ampère for support with this integration.

All third-party trademarks, trade names, product names, logos, and other brand assets are the property of their respective owners. References to them are solely to identify the relevant carrier or service and do not imply affiliation, sponsorship, or endorsement. Nothing in this project grants or implies any licence or right to use third-party brand assets.

This integration may rely on public, unofficial, or undocumented carrier interfaces, accessed with your own account or API key where required. These may change or be withdrawn without notice and may be subject to Ampère's terms. Data is sent only to Ampère's own services or those of its group; this project operates no servers of its own. You are responsible for ensuring that your use complies with applicable law and those terms. Use is at your own risk; see the [licence](LICENSE) for warranty limitations.

This integration uses the same server-rendered tracking page a browser sees after opening bol.com's own emailed tracking link. Be gentle with the polling interval.

## Contributing

Pull requests and issues are welcome. Please open an issue before
submitting a large change.

## License

[MIT](LICENSE)
