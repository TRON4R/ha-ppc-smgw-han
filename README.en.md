
# ha-ppc-smgw-han

<img src="custom_components/smgw_han/brand/icon.png" alt="SMGW Icon" width="128" align="left" style="margin-right: 16px;">

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration) [![Downloads via GitHub releases](https://img.shields.io/github/downloads/TRON4R/ha-ppc-smgw-han/total?label=downloads%20since%2008%2F2026&color=41BDF5&logo=github&logoColor=white)](https://github.com/TRON4R/ha-ppc-smgw-han/releases) [![Downloads of the latest release](https://img.shields.io/github/downloads/TRON4R/ha-ppc-smgw-han/latest/total?label=downloads%20latest%20version&color=41BDF5&logo=github&logoColor=white)](https://github.com/TRON4R/ha-ppc-smgw-han/releases/latest) [![GitHub stars](https://img.shields.io/github/stars/TRON4R/ha-ppc-smgw-han?style=social&label=stars&logo=data%3Aimage%2Fsvg%2Bxml%3Bbase64%2CPHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAxNiAxNiI%2BPHBhdGggZmlsbD0iI0VBQzU0RiIgc3Ryb2tlPSIjQjg4NjBCIiBzdHJva2Utd2lkdGg9Ii42IiBkPSJNOCAuMjVhLjc1Ljc1IDAgMCAxIC42NzMuNDE4bDEuODgyIDMuODE1IDQuMjEuNjEyYS43NS43NSAwIDAgMSAuNDE2IDEuMjc5bC0zLjA0NiAyLjk3LjcxOSA0LjE5MmEuNzUxLjc1MSAwIDAgMS0xLjA4OC43OTFMOCAxMi4zNDdsLTMuNzY2IDEuOThhLjc1Ljc1IDAgMCAxLTEuMDg4LS43OWwuNzItNC4xOTRMLjgxOCA2LjM3NGEuNzUuNzUgMCAwIDEgLjQxNi0xLjI4bDQuMjEtLjYxMUw3LjMyNy42NjhBLjc1Ljc1IDAgMCAxIDggLjI1WiIvPjwvc3ZnPg%3D%3D)](https://github.com/TRON4R/ha-ppc-smgw-han/stargazers) [![Buy me a coffee](https://img.shields.io/badge/Buy_me_a_coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/tronar)

<!--
The analytics counter stays disabled for now: Home Assistant Analytics filters
custom integrations against brands.home-assistant.io/domains.json, and since
HA 2026.3 the brands repository no longer accepts custom integrations. The
smgw_han domain therefore cannot appear there and the badge only rendered
"no result". See home-assistant/analytics.home-assistant.io#1094 — once that
is resolved, dropping the comment markers is enough.

[![Active installs according to Home Assistant Analytics](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fanalytics.home-assistant.io%2Fcustom_integrations.json&query=%24.smgw_han.total&label=active%20installs&color=41BDF5&logo=home-assistant&logoColor=white&cacheSeconds=21600)](https://analytics.home-assistant.io/custom_integrations)
-->

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TRON4R&repository=ha-ppc-smgw-han)

**Home Assistant custom integration for reading __certified daily meter values__ from PPC Smart Meter Gateways via the HAN interface.**

<a href="README.md">Deutsche Version</a>

<br clear="left">

## What it does

This integration automatically connects to your PPC SMGW once per day and retrieves the official, calibration-grade daily meter readings from the Zählerstand (meter readings) endpoint. It provides:

- **Daily consumption (total)** - total electricity consumed
- **Daily consumption per tariff zone** - with **freely configurable tariff zones** (since v3.0.0): from a single-rate tariff with just one price via simple two-zone tariffs like Octopus Go (default: 00:00–04:59 / 05:00–23:59) up to tariffs with several time windows per zone like Octopus Heat
- **Daily feed-in (total)** - total electricity fed back to grid
- **Energy Dashboard compatible** - all sensors can be used directly in the Home Assistant Energy Dashboard
- **Separate data export for arbitrary time ranges** - on demand and independent of the sensors: the data comes straight from the SMGW's own storage (15–24 months of history depending on the device, i.e. also from **before** the integration was installed) — conveniently from the Home Assistant UI, without cumbersome manual logins to the SMGW web interface. Output as CSV, Excel or the **signed CMS original**. See [Data export for user-defined time ranges](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/README.en.md#-data-export-for-user-defined-time-ranges)
- **Export of the SMGW log** - the messages from the SMGW's "Logs" menu (logins, data transmissions to market participants, restarts, faults) for any time range, even beyond the SMGW's 1000-entry limit. Output as readable CSV and Excel files and as the **signed CMS original**. See [Exporting the SMGW log](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/README.en.md#-exporting-the-smgw-log)

## How does this differ from other SMGW integrations?

Another SMGW integration polls current meter readings at fixed 10 minute intervals. Some users have reported being locked out of their SMGW as a result, because the frequency of requests was deemed as too high by the SMGW. So this integration takes a different approach:

- **Normally one fetch per day and evaluation** (5 HTTP requests: login, three queries, logout) at a configurable time. If it fails, the integration retries after 15, 30 and 60 minutes, then every 2 hours until the next regular fetch, so in the worst case up to 15 times a day. Rejected credentials are never retried. Even this worst case is a fraction of the 144 logins that polling every 10 minutes creates, so the risk of a lockout is much lower.
- **No flooded SMGW log** - every query is a login to the SMGW, and every login writes an entry into your log. Polling every 15 minutes already means 96 entries a day; after a little over ten days the log holds more than 1000 entries. Important messages such as faults or failed data transmissions get buried. On top of that, the log is a ring buffer: under the BSI rules entries are kept for at least 15 months, but once the buffer is full the SMGW overwrites the oldest entries sooner. And its own log export refuses ranges with more than 1000 entries (also a BSI rule). This integration, by contrast, normally logs in only once a night per evaluation, plus once per export.
- **Certified values** from the SMGW's Zählerstand endpoint (not live meter snapshots)
- **Accurate tariff split** using the second-precise meter readings at the configured tariff switch points
- **No timing issues** - values are based on the SMGW's official daily boundaries, not the local clock of the Home Assistant server
- **Multiple meters and SMGWs in parallel** - supports both several SMGWs and several meters on a single SMGW (Modul-2 setups, separate logins for import and feed-in). Details under [Multiple SMGWs / multiple logins](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/README.en.md#multiple-smgws--multiple-logins).
- **Export of certified CMS files** - the integration allows exporting legally sound CMS files in their certified original straight from the SMGW (e.g. to prove billing errors by the electricity supplier), plus generating CSV and Excel files for further processing of the consumption and feed-in data. Details under [Data export for user-defined time ranges](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/README.en.md#-data-export-for-user-defined-time-ranges).

## Requirements

- PPC Smart Meter Gateway with HAN interface enabled
- HAN credentials (username + password) from your electricity provider (MSB)
- Your Home Assistant server and the SMGW must be able to reach each other via IP.

> [!TIP]
> **A SIMPLE SOLUTION FOR THE SMGW IP ROUTING PROBLEM**   
> _(Making Home Assistant and the SMGW reachable in the same IP range)_: 
>
> The SMGW is permanently fixed at `192.168.100.100`, while Home Assistant typically runs on a local IP like `192.168.2.x` or similar.
> The [network setup guide](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/network-setup.en.md) explains how to easily assign your HA server
> a second IP address in the `192.168.100.x` range to establish the connection.

## Installation

### Marketplace (recommended)

The integration is listed in Home Assistant's store. Since Home Assistant 2026.11 that store is built in as the **Marketplace**; before, it was the separate HACS integration.

1. Open **Marketplace** from the Home Assistant sidebar
2. On the **"Browse"** tab, search for `PPC SMGW HAN`, open the **PPC SMGW HAN Daily Import** entry and click **"Install"**
3. Restart Home Assistant

Even quicker: the **"Open your Home Assistant instance…"** button at the top opens the entry directly in your Marketplace.

> With Home Assistant before 2026.11: open **HACS** from the sidebar, search for `PPC SMGW HAN`, open the entry and click <kbd>DOWNLOAD</kbd> in the bottom right. The button at the top works there too.

### Manual

1. Copy `custom_components/smgw_han/` to your Home Assistant `custom_components/` directory
2. Restart Home Assistant

### Trying pre-release versions

If a pre-release is available and you want to try it:

1. Open **Marketplace** and click the **PPC SMGW HAN Daily Import** entry
2. Three-dot menu in the top right → **"Install another version"**
3. Pick the desired version in the **"Version"** field; pre-releases are marked **"Pre-release"** there
4. Confirm the dialog in the bottom right
5. Restart Home Assistant

> With Home Assistant before 2026.11, in **HACS**: three-dot menu → **"Re-download"** → expand **"Need a different version?"** → pick the version from the **"Release"** dropdown (orange `pre-release` label) → **"Download"** → restart Home Assistant.

Your existing configuration remains untouched — all entities and the Energy Dashboard history are preserved.

## Configuration

1. Go to Settings → Devices & Services → Add Integration
2. Search for "PPC SMGW"
3. **Select your tariff** – five buttons appear:

   | Choice | Prefilled switch times |
   |---|---|
   | **Octopus Go / Intelligent Octopus Go** | `00:00 Go`, `05:00 Standard` |
   | **Octopus Heat** | `00:00 Standard`, `02:00 Niedrig`, `06:00 Standard`, `12:00 Niedrig`, `16:00 Standard`, `18:00 Hoch`, `21:00 Standard` |
   | **Single-rate tariff** | `00:00 Standard` |
   | **HT/NT with a different weekend** (example times) | Mon–Fri `00:00 NT`, `06:00 HT`, `22:00 NT`; Sat `00:00 NT`, `06:00 HT`, `13:00 NT`; Sun `00:00 NT` – the times are only an example, adapt them to your tariff |
   | **Enter my own times** | `00:00 Zeitfenster 1`, `05:00 Zeitfenster 2` |

   The choice only **prefills** the times in the next step – you see them there and can change them freely; nothing is stored without your confirmation. For Octopus Heat the seven switch points yield three sensors ("Standard", "Niedrig", "Hoch") because windows sharing a name are summed; the Standard window 21:00–02:00 crosses midnight and therefore appears as both the first and the last entry. With the single-rate tariff there is only this one zone: "Daily consumption Standard" then shows the same value as "Daily consumption total", and there are no tariff-switch sensors.

   > [!NOTE]
   > Octopus windows as of 2026-07. Tariff times can change and may differ per contract – please verify against your contract.

4. Enter:
   - **URL**: Your SMGW HAN interface URL (default: `https://192.168.100.100/cgi-bin/hanservice.cgi`)
   - **Username** and **Password**: Your HAN credentials
   - **Tariff zones (switch points)**: one entry per switch point in the format `HH:MM zone name`, starting at `00:00`; the last entry runs until midnight. Ready-made templates exist for **Octopus Go/Intelligent Octopus Go**, **Octopus Heat** and the **single-rate tariff** (see above) — you can still enter or adjust the times freely at any time. Entries sharing a zone name are summed into **one** sensor, which is what covers tariffs with several time windows per zone. If you prefer to **track every time window separately** — even when it carries the same name and price at your supplier — simply use distinct names (e.g. `Standard1`/`Standard2` or `Night-Low`/`Noon-Low`): each window then gets its own sensor. Switch times must sit on the SMGW's 15-minute measurement grid (minutes `00`, `15`, `30` or `45`) — other times are rejected with an error message right at input, nothing is rounded automatically
   - **Fetch time**: Time of the daily data fetch (default: 00:15)
   - **Device name** (optional, see next section)

> [!NOTE]
> **Upgrading from v2.x:** Existing entries are migrated to the tariff-zone model automatically on first start. That means your entities, names and the Energy Dashboard history are preserved. The migration is **one-way** (downgrading below 3.0.0 requires a backup or re-adding the entry).

## Different zones for Saturday, Sunday and public holidays

Some tariffs (e.g. HT/NT) switch differently at the weekend than on weekdays. For this the form has the checkbox **"Different times for Saturday, Sunday and public holidays"**. When ticked, an **extra step** opens after the form with **Saturday zones**, **Sunday zones** (same format as the tariff zones) and the holiday selection. The main "Tariff zones" field then applies to **Monday to Friday**. If a field is left empty, that day uses the Mon–Fri zones – existing setups do not change. A single entry (e.g. just `00:00 NT`) means "the whole day is this one zone".

The **holiday selection** has three kinds: **Off** (default – a holiday counts as the weekday it falls on), **Nationwide** (only the holidays common to every state: New Year, Good Friday, Easter Monday, Labour Day, Ascension, Whit Monday, German Unity Day, Christmas Day, Boxing Day) or a **federal state** (its holidays including state-specific ones such as Corpus Christi; for Bavaria this includes Assumption Day on 15 August, counted for all of Bavaria although by law it applies only in municipalities with a predominantly Catholic population; purely local holidays such as the Augsburg Peace Festival are not included). On those days the Sunday zones apply – also when the holiday falls on a Saturday –, so every choice except "Off" needs Sunday zones. Holidays come from the Python library `holidays`; the "Definition" sheet of the Excel export names the days affected in its range.

All days feed the same sensors – **by zone name**: a zone that does not occur on a given day (e.g. HT on a Sunday) shows 0 kWh there, in the sensor and in the Excel export, so use the same names in all lists. The meter-reading sensors at the switch points count the switches of the respective day: N does not stand for the same time on every day, and on days with fewer switches they have no value. The Excel export gets one "Bezug" column per switch time that occurs in any list and documents the differing zones on the "Definition" sheet.

> [!WARNING]
> Zone names that only occur on Saturday or Sunday get their own sensor, which new Monday-to-Friday names do not move. A further name that only occurs on Saturday or Sunday can still move these sensors among themselves and mix their statistics. If such a name is later also used from Monday to Friday, it continues on a new sensor without its previous history.

> [!NOTE]
> Saturday/Sunday zones and the holiday selection are **dated**: when you schedule a change (next section), they are set together with the Mon–Fri zones for the valid-from date; earlier days keep the rules they had. If you change them under "Configure" instead, then, like the Mon–Fri zones without a scheduled change, this also applies to later exports of older days. Whether your grid operator really bills holidays like Sundays is stated in its price sheet – the selection only controls how the integration splits the day.

## Scheduling a tariff-zone change in advance

Tariff times change on a date that is known well in advance: grid operators publish their module-3 windows for the next year in autumn, and switching supplier or tariff usually happens mid-year. Either way the new layout can be entered ahead of time: **Integration → Configure → "Schedule a tariff-zone change"**. Enter the date the new layout applies from and the new switch points. The date field is prefilled with the next 1 January (the most common case), but any future date works — for example the day your new tariff starts. The zone list is prefilled with the zones active today, so usually only a few times need correcting.

The switch happens automatically at 00:00 on that date. While the date is still in the future nothing changes: no new sensors, no refetch, no effect on values already recorded. A scheduled change can be reviewed, corrected or discarded again in the same dialog at any time.

**Why this is more than a timer:** the integration keeps *both* layouts and splits every day by the one that was valid on it. That matters because the nightly fetch on the effective date still reads the **day before** — a day that has to be split by the old windows. Changing the zones by hand on that day would give the previous day the new windows, and every later data export would retroactively re-split all older days by the new layout as well. A scheduled change keeps both correct, including in the export: a range spanning the date is split correctly day by day and documented with both layouts on the "Definition" sheet.

> **Keep the zone names if you can:** if the names stay the same (e.g. still `NT`/`ST`/`HT`) and only the times change, each sensor's history continues as one series. Renaming or reordering zones does **not** create a new sensor, though: Home Assistant identifies the sensors by their position in the list, not by name. The sensor at that position carries on under the new name, and its statistics then mix the old and the new zone.

## Multiple SMGWs / multiple logins

Since version 2.0, the integration can manage any number of SMGW instances in parallel. Just click "Add Integration" again and configure another login. Each entry gets its own set of entities and its own device in the device registry.

Typical use cases:

- **Two physical meters on the *same* SMGW** (e.g. a Modul-2 setup with an import meter and a separate PV-production meter on one SMGW): when adding a new entry, the integration auto-detects that the SMGW exposes multiple meters in its dropdown and inserts an extra step in which you pick which of those meters shall be assigned to the entry. To monitor the second meter as well, simply add another entry with the same credentials and pick the other meter there.
- **Two separate SMGWs** (e.g. two buildings or independent metering points): each SMGW is added as its own entry with its own credentials and, if applicable, its own IP address.
- **One SMGW, two logins**: some metering point operators issue separate HAN credentials for consumption (OBIS 1.8.0) and feed-in (OBIS 2.8.0). Both logins can be configured as two independent entries against the same SMGW. In this case use the optional **Device name** field and pick meaningful names like "SMGW Import" and "SMGW Export" so the two devices are clearly distinguishable in Home Assistant.
- **One meter, two sets of time windows**: the same meter can be added more than once if you want to evaluate it against *different* time windows — for instance once against your supplier's tariff windows and once against your grid operator's windows (section 14a EnWG, module 3). Keeping them in two devices is deliberate: each bill can be checked against exactly the windows it was billed by, and the two sets change independently — grid-fee windows usually at the turn of the year, supplier tariffs often mid-year. Each device therefore has its own settings, its own schedule and its own fetch time. Adding an already configured meter asks whether you really want a second evaluation and lets you name the device right there. Both entries read the same gateway and report the same total consumption; only the split across tariff zones differs, so each bill can be checked against its own set of windows. **Important:** add only *one* of the devices to the Energy dashboard, otherwise the same consumption is counted twice.

Leave **Device name** empty when you only run a single SMGW or your SMGWs target distinct physical meters — the default name "PPC SMGW" is sufficient, and Home Assistant automatically numbers devices with identical names.

### Behaviour on meter replacement

When your metering point operator swaps the physical meter in your basement, you can simply update the credentials via the options dialog of the existing entry — entities and statistics history remain untouched. Even without new credentials, saving once under **gear "Configure" → "Change settings"** is enough: the integration detects the new meter and adopts its number. If you also set up the same meter as an additional evaluation (see above), doing this in one of the entries is enough — all evaluations of the same meter with the same login move to the new meter together. Even if you instead delete the entry and add it back, the new entry will reuse the freed internal slot (e.g. `smgw_meter1` again), so long-term statistics in the Energy Dashboard continue seamlessly.

## Sensors

| Sensor | Description | Device Class | State Class |
|---|---|---|---|
| Daily consumption total | Yesterday's total consumption | `energy` | `total` |
| Daily consumption *{zone name}* | Consumption per configured tariff zone (one sensor per zone name; segments sharing a name are summed) | `energy` | `total` |
| Daily feed-in total | Yesterday's total feed-in | `energy` | `total` |
| Meter consumption previous day closing | Absolute reading at the end of the previous day (midnight) | `energy` | `total_increasing` |
| Meter consumption tariff switch *N* | Absolute reading at each inner switch point (one sensor per switch point) | `energy` | `total_increasing` |
| Meter feed-in previous day closing | Absolute export reading at the end of the previous day (midnight) | `energy` | `total_increasing` |
| Daily date | Date of the last fetched data | `date` | — |
| Meter number | Number of the meter being read (diagnostic); its history shows a meter swap | — | — |

The **device page** shows the gateway's serial number (the SMGW id, e.g. `EPPC**********`) and its firmware. The gateway shows its id on no page of its web interface, only in the signature of its exports. The integration therefore reads it with a short 15-minute export during the first nightly fetch after Home Assistant starts (in the same session, no extra login) and refreshes it with every export. Until then the field stays empty.

**Missing readings:** if the SMGW did not record a reading the sensors need, the integration interpolates it from the readings before and after, provided that no more than 7 readings in a row are missing. A notification names the calculated value, and the sensors concerned carry the attribute `interpolated_readings`. With larger gaps, only the sensors that need the missing reading stay "Unknown". More in the FAQ under [S10](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/faq.en.md#s10).


## 📤 Data export for user-defined time ranges

Meter readings can be fetched for an **arbitrary time range** straight from Home Assistant — no detour via the SMGW web interface. Output as **CSV**, **Excel** and/or the **signed CMS original**.

**Three ways, easiest to most flexible** (details below):

- 🛠️ **Easiest – via the integration:** on the SMGW device click the **gear "Configure"** → **"Export SMGW meter data for a custom time range"**. A guided form, no prior knowledge and no helpers are necessary.
- 📊 **One click, presets only – dashboard tile:** buttons for "Yesterday", "Last month" etc.
- ⚙️ **Full control – Developer Tools → Actions:** any parameters, the response (incl. download links) is shown right there.

Under the hood there are **two actions/services**:

- **`smgw_han.export_readings`** — custom range via `from_datetime` / `to_datetime`.
- **`smgw_han.export_period`** — a ready-made **period preset** (`Yesterday`, `Last 7 days`, `Last 30 days`, `Current month`, `Last month`); `from`/`to` incl. the correct day-closing reading are computed automatically.

Both return the same result: a response variable with `readings` + `daily_summary`, and (if file switches are set) `files` with download links. `readings` holds only what the SMGW recorded; interpolated readings are listed in `daily_summary` under `interpolated` of the day concerned. `parts` is the number of requests that returned data, `parts_without_data` the parts at the start for which the SMGW returned no data (see below).

**Long ranges** are fetched in parts of at most three months, with short pauses in between. One SMGW refused a whole-year export in one piece with an error, whereas requests of up to three months worked reliably. The range is cut every three months on the start's day of the month, so a year from 1 January gives exactly the four quarters. Little changes for you:

- **CSV and Excel** cover the whole range in one file each. The "Definition" sheet of the Excel file lists the parts.
- **The signed CMS originals** come one by one in a **ZIP file**, because signed files cannot be merged without breaking their signatures.
- **If the SMGW returns no data for the beginning of the range**, usually because it is younger than the range or has already deleted older values, the export starts at the first reading it returned and tells you so.
- **If a part in the middle of the range is missing** or a request fails, the export is cancelled and names the part. There is no merged file with an unnoticed gap.
- **A year takes a few minutes.** The dialog shows the progress as a ring. If the SMGW does not answer a request for two minutes, the export is cancelled with a message of its own.

---

### Way 1: Via the integration ("Configure") – easiest

Without Developer Tools, helpers or a dashboard: **Settings → Devices & Services → your SMGW → gear "Configure"** → menu entry **"Export SMGW meter data for a custom time range"**. Pick a period, confirm/edit the **pre-filled** From/To fields in the next step, and after the export the download links appear directly in the final step **and** as a notification 🔔. The initial setup is unaffected by this.

### Way 2: Via a dashboard tile (quick select)

A ready-made tile with buttons for the period presets is available at [`dashboard/datenexport.yaml`](dashboard/datenexport.yaml). It calls a small script that posts a **notification with clickable links** after the export.

**a) Create the script** (Settings → Automations & Scenes → Scripts → "Edit in YAML") — yields the entity id `script.smgw_export_mit_benachrichtigung`:

```yaml
alias: SMGW export with notification
fields:
  period:
    selector:
      select:
        options: [yesterday, last_7_days, last_30_days, current_month, last_month]
sequence:
  - action: smgw_han.export_period
    data:
      # device_id is omitted with a single SMGW (auto-detected).
      # Multiple SMGWs? Add device_id: <your-device-id> here.
      period: "{{ period | default('last_month') }}"
      download_cms: true
      write_csv: true
      write_xlsx: true
    response_variable: result
  - action: persistent_notification.create
    data:
      title: SMGW export
      message: >-
        {{ result.reading_count }} values, {{ result.daily_summary | count }} days.
        {% set f = result.files | default({}) %}
        {% if f.cms %}[CMS]({{ f.cms }}) · {% endif %}
        {% if f.csv %}[CSV]({{ f.csv }}) · {% endif %}
        {% if f.xlsx %}[Excel]({{ f.xlsx }}){% endif %}
```

**b) Add the tile:** Dashboard → Add card → Manual card → paste the YAML from [`dashboard/datenexport.yaml`](dashboard/datenexport.yaml). **With a single SMGW there's nothing else to do** — the device is auto-detected. Clicking e.g. "Last month" creates the export and shows the links as a notification.

> **Multiple SMGWs?** Add a `device_id: <your-device-id>` line under `data:` in the script (or each tile button). The **"Device ID"** diagnostic entity on each SMGW device shows its `device_id` (the entity state is the device id to copy).

### Way 3: Via Developer Tools → Actions (full control)

In **Developer Tools → Actions** both services can be called with any parameters; the response (incl. download links) is shown right there. Parameters:

| Field | Action | Description |
|---|---|---|
| `device_id` | both | The SMGW device to query (optional with a single SMGW) |
| `from_datetime` / `to_datetime` | `export_readings` | Start/end of the range (date + time) |
| `period` | `export_period` | Ready-made range (dropdown) |
| `download_cms` | both | Also save the signed **CMS original** (tamper-evident, like the "Exportieren" button in the web interface) |
| `write_csv` | both | Also save the raw readings as **CSV** (semicolon-separated, Excel-friendly) |
| `write_xlsx` | both | Also save an **Excel workbook** (raw data, daily end values, tariff zones; the "Definition" sheet names the meter, gateway and firmware and says under "Datenstand" (data status) whether readings are missing or were interpolated) |

> **Tip:** "Last month" (in `export_period`) automatically returns the **complete** previous month including the closing meter reading at midnight on the 1st — the value that's easy to miss by hand. With `export_readings`, remember to set `to` to **00:15 of the following day** to include the last day's closing reading.

**Example calls (to embed in a script or an automation):**

```yaml
# Custom range
action: smgw_han.export_readings
data:
  device_id: <your device id>   # omit with a single SMGW
  from_datetime: "2026-05-01 00:00:00"
  to_datetime: "2026-06-01 00:15:00"
  write_csv: true
  write_xlsx: true
  download_cms: true
response_variable: smgw_export
```

```yaml
# Ready-made preset (no date guessing)
action: smgw_han.export_period
data:
  period: last_month
  write_csv: true
  write_xlsx: true
  download_cms: true
response_variable: smgw_export
```

To make the links **clickable**, consume the response in a follow-up step — e.g. the notification script from Way 2.

> [!CAUTION]
> **Important notes**
>
> - **Be gentle with the SMGW:** Every call opens a real SMGW session. Do **not** call the service in loops — the SMGW allows only one active session and may briefly lock out on overload. The nightly fetch and a manual export block each other automatically (no conflict) but run sequentially.
> - **Download links work for one hour:** Files are written to `config/smgw_han_exports/<random>/`, outside the public `www/` folder. They can only be downloaded through the links in the final step and the notification: Home Assistant signs them, and they work **for one hour** — a Home Assistant restart ends them early. After that, simply run the export again. The integration deletes expired exports itself, once a day after the nightly fetch.

## 📜 Exporting the SMGW log

The SMGW keeps a log (the "Logs" menu in its web interface): every login, every transmission of meter values to a market participant, restarts, time synchronisation and faults. The web interface makes this tedious: the view pages through 100 entries at a time, and the export fails as soon as a range holds more than 1000 entries (you then get the message "Die Abfrage liefert [number] Datensätze zurück. Es sind nur 1000 erlaubt." – "the query returns [number] records; only 1000 are allowed"). All that is left is to narrow the range by hand until it fits.

The integration does that for you: **Settings → Devices & Services → your SMGW → gear "Configure"** → **"Export the SMGW log for a custom time range"**. Choose a period, choose the files, confirm the range. If the SMGW reports too many entries, the integration splits the range on its own and fetches all parts within the same session. At the end, all files are provided via at most 3 download links, both in the final step and in the notification:

- **CMS** – the SMGW's signed original. If the range had to be split, all parts are kept unchanged in **one ZIP file**, because signed files cannot be merged without breaking the signature.
- **CSV** – one row per entry: time (local and UTC), level, status, message ID, running number and, in the rightmost column, the message in plain text.
- **Excel** – the **"Logbuch"** (log) sheet like the CSV, with filters and highlighted warnings (yellow) and errors (red); the **"Übersicht"** (overview) sheet counts the entries per month and per message type, so a month full of logins stands out at once; the **"Info"** sheet documents the gateway, the firmware, the range, the partial requests and the completeness check.

**Completeness check:** every log entry carries a running number assigned by the SMGW. After merging, the integration checks that these numbers have no gaps and, for every range that was too large, that as many entries arrived as the SMGW reported for it. Irregularities are shown in the final step, in the notification and on the "Info" sheet.

**Notes**

- Every login writes an entry into the log itself ("Der Endbenutzer … hat sich auf dem SMGW eingeloggt" – "the end user … logged in to the SMGW") – including the integration's nightly fetch and the log export itself.
- The SMGW keeps only a limited number of log entries, set by the gateway administrator (i.e. the metering point operator); older entries are deleted automatically.
- Please keep the dialog open while the download runs; closing it cancels the download. Long ranges need several requests and can take a few minutes in extreme cases.
- The download links work the same way as for the data export: they are signed and work for one hour (see above).

## Dashboard card: Daily consumption history

**Prerequisite:** [ApexCharts Card](https://github.com/RomRider/apexcharts-card) (installable via the Marketplace or HACS)

![Daily consumption history SMGW](dashboard/verbrauchshistorie_taeglich.png)

The card displays the last 30 days as a stacked bar chart:
- **Go** (blue): Consumption during the discounted tariff slot (slot 1)
- **Standard** (pink): Consumption during the standard tariff slot (slot 2)
- Tooltip (mouse-over): Individual values per tariff segment per day
- Header: Consumption of the most recent recorded day per segment

Each bar sits on the day the energy was actually used. That is not a given: the daily values only reach Home Assistant after midnight, and Home Assistant books them on the day they arrive. The card therefore shifts every series back with `offset: '+23h'`. Why not `'+1d'`: ApexCharts counts a day as a fixed 24 hours. On the day the clocks go forward, which has only 23 hours, the bar would land on the day before. With `'+23h'` it sits on the right day every time; on all other days it sits one hour after midnight, which is not visible. Do the same in your own cards that use `statistics:`.

### How to add it

1. Download [`dashboard/verbrauchshistorie_taeglich.yaml`](dashboard/verbrauchshistorie_taeglich.yaml)
2. In Home Assistant: Dashboard → Add card → Manual card
3. Paste the YAML and adjust the entity IDs to match yours:
   - `sensor.octopus_smgw_tagesverbrauch_zeitfenster_2` → your entity ID for slot 2
   - `sensor.octopus_smgw_tagesverbrauch_zeitfenster_1` → your entity ID for slot 1

You can find your entity IDs under **Settings → Devices & Services → Entities**.

## Intended use case

This integration was initially developed for the **Octopus Energy (Intelligent) Go tariff** in Germany, which offers a reduced electricity rate between **00:00 and 04:59:59** (Go tariff) and a standard rate from **05:00 to 23:59:59** (standard tariff). It has since been extended, so it can now also model e.g. the **Octopus Heat tariff** — and of course tariffs from other electricity suppliers as well.

The **tariff zones** are **freely configurable** for other tariffs — any number of switch points per day, straight from the GUI.

If you are using a completely different tariff structure, please [open an issue](https://github.com/TRON4R/ha-ppc-smgw-han/issues) or ideally a [pull request](https://github.com/TRON4R/ha-ppc-smgw-han/pulls) to discuss how to make this work for your setup.

## FAQ

Answers to typical setup questions – network connection, error messages, missing feed-in values and more – are in the [FAQ](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/faq.en.md). Please check it before opening an issue.

## ☕ Support

This integration is free and open source. If it helps you and you'd like to say thanks, I'd appreciate a coffee:

<a href="https://buymeacoffee.com/tronar"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

A ⭐ for the repository helps too — it makes the integration easier for others to find.

## License

MIT License — see [LICENSE](LICENSE) for details.
