# Wiener Netze Smart Meter — Home Assistant Integration

A custom integration that brings your **Wiener Netze** smart meter data into Home
Assistant using the **official** Wiener Netze Smart Meter API.

It bundles an API client based on
[tschoerk's `wiener-netze-smart-meter-api`](https://github.com/tschoerk/Wiener-Netze-Smart-Meter-API),
which talks to the official endpoint instead of recreating the web login — so it does not break on
captchas, rate limiting, or website changes.

This is an unofficial project. It is not affiliated with or endorsed by Wiener Netze.

## Table of Contents

- [Getting your API credentials](#getting-your-api-credentials)
- [Installation](#installation)
- [Configuration](#configuration)
- [Importing older data](#importing-older-data)
- [What you get](#what-you-get)
- [Feed-in (experimental)](#feed-in-experimental)
- [Fetch schedule](#fetch-schedule)
- [Corrections and cross-check](#corrections-and-cross-check)
- [Cost tracking (dynamic tariff)](#cost-tracking-dynamic-tariff)
- [Services](#services)
- [Notes & limitations](#notes--limitations)
- [Credits & License](#credits--license)

## Getting your API credentials

You need three values from Wiener Stadtwerke / Wiener Netze: a **client ID**, a
**client secret**, and an **API key**. These steps mirror the
[upstream API project](https://github.com/tschoerk/Wiener-Netze-Smart-Meter-API#firststeps):

1. Create an account at the
   [Wiener Stadtwerke Developer Portal](https://api-portal.wienerstadtwerke.at/).
2. [Create an application](https://api-portal.wienerstadtwerke.at/portal/applications/create)
   for the **WN_SMART_METER_API**.
3. When the application is approved you will get an e-mail from the API Developer
   Portal. The **API key** is then found in the details of the newly created
   [application](https://api-portal.wienerstadtwerke.at/portal/applications).
4. Write an e-mail to the
   [Smart Meter Portal Support](mailto:support.sm-portal@wienit.at) to connect
   the application with your Smart Meter Portal user. The Developer Portal
   provides a template for this e-mail. It usually takes **1–2 weeks** to get a
   response.
5. Afterwards the **client ID** and **client secret** can be found in the
   [settings](https://smartmeter-business.wienernetze.at/einstellungen) of the
   Smart Meter Business portal.

## Installation

Home Assistant 2026.12 or newer is required.

The integration is installed as a custom repository from the
[Marketplace](https://www.home-assistant.io/integrations/marketplace/), which replaces
HACS in Home Assistant. Custom repositories need a GitHub account: the Marketplace asks
you to connect it when you add the first one.

1. Add the repository to the Marketplace with this button:

   [![Open this integration in the Marketplace of your Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=reox&repository=Wiener-Netze-Smart-Meter-Integration&category=integration)

   Or do it by hand: go to **Settings → Marketplace**, choose **Add from link** and enter
   `https://github.com/reox/Wiener-Netze-Smart-Meter-Integration`. If you are asked for
   the type, choose **Integration**.
2. If you had to connect GitHub first, click the button again afterwards.
3. Install **Wiener Netze Smart Meter**, then restart Home Assistant.

## Configuration

1. After the restart, start the setup with this button:

   [![Start setting up this integration in your Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=wiener_netze_smart_meter)

   Or do it by hand: go to **Settings → Devices & Services → Add Integration** and
   search for **Wiener Netze Smart Meter**.
2. Enter your **client ID**, **client secret**, and **API key**. No YAML
   editing is required. Home Assistant stores them unencrypted in its `.storage`
   folder, so protect access to your configuration folder and backups.
3. The credentials are tested. If they work, the next page shows how many meters
   were found and the first day with data.
4. Leave **Import older data** checked to import everything since the chosen day,
   by default the first day with data. Otherwise only the last 30 days are imported.

If your credentials are rejected later, a message appears under **Settings →
Repairs**. Home Assistant calls this "Authentication expired", but the credentials
have no known expiry date, and the problem may also be on the side of Wiener Netze.
Check first whether you can still sign in to their portals. If your credentials have
changed, click the message to enter the new ones. If not, reload the integration later
(**⋮ → Reload**); the message disappears once the login works again.

You can also change them at any time: open the integration's page and choose
**⋮ → Reconfigure**. Your statistics and settings are kept.

## Importing older data

The import runs in the background, and a dialog shows its progress. You can close
it: the import continues, and starts again if Home Assistant is restarted before
it is done. Open **Configure** to see the progress again.

Wiener Netze apparently only provides the data of the last three years, so an import
cannot start earlier.

To import older data later, open **Configure → Import older data**. This replaces
all hourly values since the chosen day, fills gaps and corrects the sums. Costs
are included if a price sensor is set.

**Delete existing statistics** starts from scratch instead. It deletes all energy,
feed-in, power and cost statistics of your meters once the new data has been
downloaded; nothing is deleted for a meter whose download fails. Anything older than the new
data is lost for good, and so are costs for which the price sensor no longer has
prices. Costs are kept if no price sensor is set.

If you used version 0.3.5 or older, import the older data once: the full import of
those versions skipped one day in every 90. You do not have to delete anything for
that.

## What you get

The dialogs and sensor names are available in English and German, depending on the
language of Home Assistant. The names below are the English ones.

- A **Latest daily energy** sensor per meter (`zaehlpunkt`) holding the most
  recent available daily consumption value (kWh). This is informational — see
  the `reading_date` attribute for the day it belongs to.
- A **Meter reading** sensor per meter with the counter of the meter (kWh). This
  is not a live value: it is the state at midnight given in the `reading_time`
  attribute. It is not offered on the Energy dashboard, which would count a
  whole day's consumption at the time of the fetch.
- A **Latest daily peak power** sensor per meter with the highest power (kW) of the
  latest day. See [Peak power](#peak-power).
- For meters that feed in (e.g. solar), **Latest daily feed-in**, **Meter reading
  feed-in** and **Latest daily peak feed-in** sensors. See
  [Feed-in](#feed-in-experimental).
- Three diagnostic sensors per meter, which stay available while fetching fails:
  - **Fetch status**: result of the last fetch, see [below](#fetch-status).
  - **Last fetch attempt**: when the integration last started a regular fetch,
    whether or not it succeeded.
  - **Last datapoint**: end of the newest measurement received, i.e. how far
    your data reaches.
- **Hourly energy long-term statistics** per meter for the **Energy dashboard**.
  Quarter-hour API data is summed into hourly buckets and imported with correct
  historical timestamps. On first run the last `BACKFILL_DAYS` (default 30, see
  `const.py`) of history is backfilled, or more if you
  [import older data](#importing-older-data).
- **Hourly power long-term statistics** per meter, see [Peak power](#peak-power).

Add the hourly statistic on the Energy dashboard under
**Settings → Dashboards → Energy → Add consumption**, picking
`wiener_netze_smart_meter:<meter>_hourly_energy`.

### Fetch status

| State | Meaning |
|---|---|
| Up to date (`up_to_date`) | All data of yesterday has arrived |
| Partial data (`partial_data`) | Some data of yesterday has arrived, but not all of it yet |
| Waiting for data (`waiting_for_data`) | The API works, but has no data of yesterday yet |
| Credentials rejected (`credentials_rejected`) | The login or the API key was refused |
| Rate limited (`rate_limited`) | Too many requests |
| API error (`api_error`) | The API reported an error or sent an unexpected answer |
| No connection (`no_connection`) | The API could not be reached or did not answer in time |

The state is that of the last fetch and changes with the next one. Each meter has
its own state: an error of one meter does not keep the others from being updated. The attributes
contain the time of the last successful fetch, and the message, HTTP status and
time of the last error, also after it is over. If an error occurs while the
integration loads, e.g. after a restart, there are no sensors; Home Assistant shows
the reason on the page of the integration instead.

### Peak power

The power is the average of a quarter-hour, calculated from its energy (kWh × 4). A
kettle that runs for three minutes therefore shows up with about a fifth of its power.

The sensor shows the highest quarter-hour of the latest day, and its `peak_time`
attribute when that quarter-hour started. For older days, use the statistic
`wiener_netze_smart_meter:<meter>_hourly_power` (`_hourly_feed_in_power` for feed-in).
It contains the average, lowest and highest quarter-hour of every hour. To see the
peak of each day or month, add it to a **Statistics graph** card, select **Max** and
the period **Day** or **Month**.

After an update from a version without it, the statistic starts with the last 14 days.
[Import older data](#importing-older-data) to fill in the time before that.

## Feed-in (experimental)

Energy fed into the grid gets its own sensors and the hourly statistic
`wiener_netze_smart_meter:<meter>_hourly_feed_in`. Add it on the Energy dashboard
as **Return to grid**. No costs are calculated for it.

Consumption and feed-in are told apart by the OBIS code of each register:

| | Consumption | Feed-in |
|---|---|---|
| Quarter-hour and daily values | `1-1:1.9.0` | `1-1:2.9.0` |
| Meter reading | `1-1:1.8.0` | `1-1:2.8.0` |

Registers with other codes, or units other than Wh and kWh, are ignored and reported once in the log.

This has not been tested with a real feed-in meter yet. If you have one, please
open an issue and say whether it works. Attach the file from **Settings → Devices
& Services → Wiener Netze Smart Meter → ⋮ → Download diagnostics**: it lists the
type and registers of your meters, but no meter numbers, addresses or readings.

If an earlier version imported your feed-in as consumption, remove the meter's
`_hourly_energy` statistic from the Energy dashboard. Then
[import older data](#importing-older-data) with **Delete existing statistics**.

## Fetch schedule

Open the integration's **Configure** dialog to set:

- **Fetch interval**: 1 to 24 hours, default 12. How often to try while data of
  yesterday is missing.
- **First fetch of the day** (optional): local time at which the daily schedule
  starts. New data usually appears 2-3 hours after midnight. Leave it empty to
  count the interval from the last fetch.

For example, a first fetch at 02:40 with an interval of 6 hours fetches at
02:40, 08:40, 14:40 and 20:40. The schedule restarts at the first fetch time
every day, so with an interval that does not divide 24 the last gap is shorter.

Once the data of yesterday is complete for all meters, the integration pauses until
the next day: until the first fetch time, or without one, until the first interval
that ends after midnight. If the data is complete at 08:40 in the example, the next
fetch is at 02:40 on the next day. Complete means that the daily value, the meter
reading and every quarter-hour of yesterday are there. They can arrive hours apart;
until then, the [fetch status](#fetch-status) is **Partial data**. If a meter never
gets there, e.g. because it is no longer in use, there is no pause.

The integration also fetches once whenever it is loaded, i.e. after a Home
Assistant restart and after saving the options. Each fetch makes several API
requests, so do not choose a shorter interval than you need.

## Corrections and cross-check

Wiener Netze estimates values it did not receive from the meter, and may replace
them later. Every fetch therefore compares the last 14 days (`RECHECK_DAYS` in
`const.py`) with the stored statistics, corrects changed hours and fills gaps.
Costs are only recalculated for corrected hours. For older corrections,
[import older data](#importing-older-data).

The hourly values of each day are also compared with the meter readings. If a day
is off by more than 0.1 kWh and older than three days, a warning is logged once.
Estimated meter readings are left out of this comparison.
The diagnostics download shows how many days did not match and how many values are
estimated.

## Cost tracking (dynamic tariff)

If you have a dynamic tariff with an hourly price sensor (e.g. the
[EPEX Spot](https://github.com/mampfes/ha_epex_spot) integration's *total price*
sensor), the integration can compute accurate per-hour cost:

1. Open the integration's **Configure** dialog and select your price sensor.
2. A new statistic `wiener_netze_smart_meter:<meter>_hourly_cost` (in €) is
   produced: for each hour, `cost = energy_kWh × that hour's price`.
3. On the Energy dashboard, set **"Use an entity tracking the total costs"** to
   that statistic.

This matches each hour's energy to that same hour's price, which is more
accurate than Home Assistant's single current-price model. The price per hour is
read from the price sensor's hourly statistics (for backfilled history),
overlaid with its live forecast attribute for recent hours.

To verify it is working, go to **Developer Tools → Statistics** and search for
`hourly_cost`. The `wiener_netze_smart_meter:<meter>_hourly_cost` entry should
appear (unit €, no issue). Add it to a **Statistics Graph** card to see the
per-hour cost, and sanity-check a single hour: `cost ≈ hourly kWh × price/kWh`
for that hour. If it is missing, make sure the price sensor is selected in the
integration's **Configure** dialog and that it has price history covering the
hours you imported.

## Services

### `wiener_netze_smart_meter.import_all_history`

Does the same as **Configure → Import older data**, for all meters and without
deleting anything first. `start_date` is optional and defaults to three years ago.
The call returns when the import is done.

## Notes & limitations

- To avoid getting blocked, only connection problems and server errors are
  retried, at most twice per request. When rate limited, the integration waits for
  the next scheduled fetch.
- If your credentials are rejected, a message under **Settings → Repairs** asks for
  new ones. While running, the integration still tries again at the next scheduled
  fetch, and the message disappears if they work again. If they are rejected while it
  loads, it stays stopped until you enter working ones or reload it.
- The integration's log messages name a meter like `AT001000...4`: only the grid
  operator and the last digit of its number (`zaehlpunkt`). If that is the same for
  several meters, `(2)` and so on is added. The `name_in_log` attribute of the
  **Fetch status** sensor tells which meter it is. The names of devices and entities
  contain the last six digits, and statistic IDs, unique IDs and debug logs of other
  components can contain the whole number, so check before posting them.
- The official API has no live values. The data of a day is usually published 2-3
  hours after the following midnight, but it can take longer.
- Home Assistant long-term statistics are bucketed **hourly**, so sub-hour
  (15-minute) resolution is not preserved. Only the lowest and highest
  quarter-hour of each hour are kept, in the [power statistic](#peak-power).
- If prices were missing for more than 30 days, regular fetches do not fill in the
  costs of the time before. [Import older data](#importing-older-data) for that.
- If the prices are given for quarter-hours, the hour is calculated with their
  average.
- Cost backfill only reaches as far back as your price integration retained its
  hourly price statistics.

## Credits & License

This project is a fork of a fork:

1. [tschoerk](https://github.com/tschoerk/Wiener-Netze-Smart-Meter-API) wrote the
   original API client and the credential instructions.
2. [KrOnAsK](https://github.com/KrOnAsK/Wiener-Netze-Smart-Meter-Integration) turned it
   into a Home Assistant integration.
3. [reox](https://github.com/reox/Wiener-Netze-Smart-Meter-Integration) develops and
   maintains this version.

It is distributed under the [MIT license](LICENSE.txt), except for the icon and logo,
which belong to Wiener Netze.
