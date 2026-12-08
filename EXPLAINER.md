# netwatch: developer guide

netwatch v2.0 · BatchForge Coding Solutions

This file explains what every file does and how the pieces fit, for anyone changing netwatch or adapting it. `README.md` is the user guide (install and run); this file is the engineer's guide (how it works and what to change).

## What it is

A network-reliability monitor. Each **node** (a Pi, PC or any Python 3.8+ machine) logs its own connection health every few seconds into a local SQLite database, and serves its own status page. Optionally, nodes also push their data over HTTPS to a central **hub**. The hub keeps one database per node, serves a combined dashboard, and generates reports that work out *where* outages come from by comparing nodes against each other.

A typical multi-node setup:

| Node | Connection | Role |
|---|---|---|
| Pi #1 | Wi-Fi, main network | what most users are on |
| Pi #2 | Wi-Fi, second network (e.g. the WPA2-Enterprise one) | same place, different network |
| PC | wired Ethernet | baseline: rules the wireless in or out |

**Design constraints, which explain a lot of the choices below:**

- **Passive and low-impact.** Nodes only test their *own* connectivity: about 5 small requests every ~5 s, roughly 35 MB/day. No scanning, no contacting other hosts on the local network, no capturing anyone else's traffic.
- **Outbound-only.** Nodes often can't accept inbound connections on the monitored network (client isolation), so they push to the hub; the hub never connects to them.
- **Loss-tolerant.** Outages are exactly when uploads fail. Nodes always log locally first and back-fill the hub later.
- **No dependencies.** Python 3.8+ standard library only. Nothing to pip install, anywhere.

## Architecture

```
  node (Pi / PC)                                       hub (Docker, optional)
 ┌───────────────────────────────┐   HTTPS POST      ┌──────────────────────────────┐
 │ netwatch.py                   │  /api/ingest      │ server.py (hub mode)         │
 │  every ~5s: probe -> classify │  (gzip JSON,      │  stores rows per node        │
 │  -> write row to local .db    │   Bearer token,   │  data/<name>.db              │
 │                               │   ~1/min, retried)│                              │
 │  HubUploader thread ──────────┼──────────────────►│  dashboard  /                │
 │   cursor = last rowid sent    │                   │  reports    /report/...      │
 │                               │                   │  outage form /outage (opt.)  │
 │  server.py (node mode thread) │                   │  admin pages /admin/...      │
 │   status page :8080           │                   └──────────────────────────────┘
 │  --watch: live terminal view  │
 └───────────────────────────────┘
```

The same four scripts run on the nodes *and* in the hub. `server.py` imports `analyze.py` for its dashboard charts, and runs `analyze.py` / `compare.py` as subprocesses to build reports.

## File by file

### `netwatch.py`: the logger (core)

Runs continuously on each node. One loop iteration = one **sample**:

1. **Reads local state, sending no packets:** default route and interface; local IP; Wi-Fi SSID, BSSID (which access point), signal, channel and band; gateway MAC (from the ARP table); DNS servers. These are platform-specific parsers, with a function per OS: `route_info`, `wifi_info`, `gateway_mac`, `dns_servers`.
   - Windows: `route print`, `netsh wlan show interfaces`, `arp`, `ipconfig /all`
   - Linux: `ip route`, `iw` / `nmcli`, `ip neigh`, `/etc/resolv.conf`
   - macOS: connectivity only, no Wi-Fi details
2. **Runs probes in parallel** with a thread pool:
   - ping the gateway
   - TCP connect to `1.1.1.1:443` and `8.8.8.8:443`
   - one DNS lookup through the system resolver
   - HTTP GET to Google's and Microsoft's connectivity-check URLs (detects captive portals and interception)
3. **Classifies** the sample into one state (`classify()`):

| State | Meaning |
|---|---|
| `OK` / `SLOW` | working (`SLOW` = internet latency > `--slow-ms`, default 300) |
| `WIFI_DISCONNECTED` | no Wi-Fi association |
| `NO_ROUTE` | no IP or default route (DHCP) |
| `LOCAL_DOWN` | gateway stopped answering (only if it answered before; many gateways never answer pings) |
| `UPSTREAM_DOWN` | gateway answers, internet doesn't |
| `NO_INTERNET` | nothing answers and the gateway never answers pings, so local vs upstream can't be split |
| `DNS_FAIL` | internet reachable by IP, name lookups fail |
| `CAPTIVE_PORTAL` | HTTP check got the wrong response |

4. **Records it** in SQLite, plus **events** for transitions: state changes, roaming between APs, SSID/band/IP/gateway/DNS changes, monitor gaps (sleep), and clock jumps (it compares wall time to monotonic time).

Other parts of the file:

- **Timing:** interval with ±20% random jitter (`--jitter`) so traffic isn't clockwork.
- **`HubUploader`** (background thread): reads rows after a saved cursor (`meta.hub_cursor_samples` / `hub_cursor_events` = last rowid sent), POSTs batches of up to 2000 as gzip JSON, and advances the cursor only on success.
  - Retries with backoff (capped at 5 minutes), and is woken immediately when the main loop sees the connection recover.
  - If the hub reports holding far fewer samples than were sent (hub data lost), it resets the cursor and re-sends everything. The hub dedupes, so that's safe.
- **Schema migration:** `open_db()` creates tables and `ALTER`s in newer columns (`band`, `gw_mac`, `dns_servers`) on old databases.
- **`--watch`:** a read-only live terminal dashboard of a database that another process is writing (used on the Pis' screens). It shows current state, latency, AP, 24 h outage count, upload backlog and recent events.
- **`--snapshot OUT`:** a consistent copy of a live database via the SQLite backup API.
- **Settings:** `netwatch.conf` next to the script (or `--config FILE`) is loaded into the environment as defaults; see the `netwatch.conf` section.
- **Node page:** if `WEB_PORT` isn't 0, starts `server.start_node_page()` in a thread. If that fails (port in use, `server.py` missing), it logs a warning and keeps logging.
- **Key flags:**
  - `-i` interval, `-d` database, `--name` node name
  - `--web` port, `--web-password`
  - `--hub`, `--hub-token`, `--hub-every` (upload period)
  - `--no-http`, `-q` (quiet)

### `analyze.py`: single-device report

`python analyze.py -d device.db` writes `report.html` and `outages.csv`. Pipeline:

- **`load` → `annotate`:** gives each sample a duration (time until the next sample) and marks gaps longer than 3 intervals + 10 s as "not monitoring", so a sleeping laptop isn't counted as down.
- **`find_outages`:** runs of consecutive bad samples (`--min-samples`, default 2; shorter runs count as "blips"). Each outage carries context from the last good sample before it (SSID, BSSID, signal, gateway...) plus flags: roamed just before, came back on a different AP, IP changed, monitor stopped mid-outage.
- **`analyze`:** totals, a weekday × hour heatmap normalized by monitored time, minute-of-hour buckets, per-AP stats, per-day latency percentiles.
- **`infra_breakdown` / `infra_findings`:** outage rate per value of each infrastructure dimension (connection type, SSID, band, BSSID, gateway, gateway MAC, DNS servers). Flags any value with ≥3× the rate of the rest.
- **`findings`:** the plain-English conclusions:
  - dominant failure type
  - best 4-hour window (time-of-day pattern)
  - clustering at a minute past the hour (scheduled jobs)
  - a fixed recurrence period (timers)
  - DHCP churn, roaming, signal strength
- **Rendering:** self-contained HTML with no JS libraries: KPIs, findings, a per-day timeline strip, the heatmap, tables, and a copy-paste summary for IT.

Several functions are reused elsewhere: `timeline_segments`, `strip`, `axis_row`, `infra_card`, `CSS`, `STATE_INFO`, `fmt_dur`, `esc`.

### `compare.py`: multi-device comparison

`python compare.py a.db b.db c.db` writes `compare.html` and `compare.csv`. Imports `analyze` as a library.

- Builds each device's monitored coverage and "bad" intervals, then intersects coverage so only time when **all** devices were logging counts.
- Merges outages from all devices that overlap within `--tolerance` seconds (default 30) into **incidents**, and labels each:

| Label | Meaning |
|---|---|
| `shared` | every device was down |
| `wifi-all` | every Wi-Fi device was down, wired was fine |
| `only:<label>` | one device was down |
| `partial` | anything else |

- **Findings:**
  - the verdict per category, phrased for wired vs Wi-Fi vs a specific network
  - for shared outages, what kind of failure all devices saw (DNS → DNS servers; gateway-OK-but-no-internet → upstream)
  - a coincidence check: the observed overlap rate vs what random overlap would produce
  - clock-skew detection: a consistent start-time offset between devices
  - the pooled infrastructure breakdown
- **Rendering:** side-by-side timelines and an incident table.

### `server.py`: the web pages (hub and node page)

One file, `http.server` based, with two modes:

- **Hub mode** (`python server.py`, the default): the control server. Per-node storage is `DATA_DIR/<name>.db`, same schema as the nodes. Unique indexes on `samples(ts)` and `events(ts, kind, detail)` make ingest idempotent, so re-sending is always safe.
- **Node mode** (`start_node_page()`, called from `netwatch.py`): a read-only page for that one node's own database, served from a background thread. Only `/`, `/report/<name>`, `/download/<name>.db` and `/healthz` exist; every POST returns 405. With no password it binds to `127.0.0.1`, and with `WEB_PASSWORD` it binds to `0.0.0.0` behind basic auth.

**Hub endpoints:**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/ingest` | `Bearer HUB_TOKEN` | gzip JSON `{device, sent_at, meta, samples[], events[]}` → `{ok, stored, hub_samples, clock_offset}` |
| GET | `/healthz` | none | liveness |
| GET | `/about` | none | about page with the BatchForge badge (node page too) |
| GET/POST | `/outage` | none | public outage-report form (only while the feature is on) |
| GET | `/` | basic auth | dashboard: one card per node, plus the reports card when the form is on |
| GET | `/report/compare[?devices=a,b]` | basic auth | runs `compare.py` on nodes active in the last 7 days (or the chosen ones) |
| GET | `/report/<name>` | basic auth | runs `analyze.py` for one node |
| GET | `/download/<name>.db` | basic auth | consistent DB snapshot |
| GET | `/admin/reports`, `/admin/reports.csv` | basic auth | submitted outage reports, each cross-checked against every node ±10 min |
| POST | `/admin/feature` | basic auth + CSRF token | switch the whole outage report feature on/off (`form_enabled` in settings; `OUTAGE_FORM` is only the starting value) |
| POST | `/admin/toggle`, `/admin/settings`, `/admin/reports/delete` | basic auth + CSRF token | open/close the form, edit network names and place suggestions, delete a report |

**Details:**

- **User report pins:** while the outage feature is on, the hub writes the reports to `reports/user_reports.json` and passes it to `analyze.py` / `compare.py` with `--reports`. They draw each one as a purple pin (`analyze.pins()`); the compare report gets a separate "user reports" lane under each day. Dashboard cards draw them directly.
- **Reports** are generated by subprocess (using `python.exe`, not `pythonw.exe`, on Windows) and cached for 60 s in `reports/`.
- **Clock offset** = the node's `sent_at` minus hub time. It's shown on the dashboard, with a warning past 5 s.
- **Outage form:**
  - Fields: place, room/area, network, symptom, device, what they were using, now or earlier (within 7 days), and free-text details.
  - The network choices come from settings: `OUTAGE_NETWORKS` on first run, then editable on the admin page. "Wired" and "Not sure" are always included.
  - Anonymous: IPs are stored only as a salted 12-character hash.
  - Anti-abuse: a honeypot field, a limit of 60 per IP per hour, and the open/close switch.
- **Storage:** reports in `DATA_DIR/_user_reports.sqlite`, settings in `DATA_DIR/_settings.json`.
- **Environment:**
  - `HUB_TOKEN`, `DASH_USER` (default `admin`), `DASH_PASSWORD`
  - `DATA_DIR` (default `/data`), `PORT` (default 8088), `TZ`
  - `OUTAGE_FORM`, `OUTAGE_NETWORKS`, `REPORTS_DEFAULT_OPEN`

### `hub/docker-compose.yml` + `hub/Dockerfile`, or `hub/portainer-stack.yml`

The compose file builds an image with the four scripts baked in (`docker compose up -d --build` from `hub/`). The Portainer stack uses the stock `python:3.12-slim` image with the scripts bind-mounted from `/opt/netwatch-hub/app`, so no build is needed. `HUB_TOKEN` and `DASH_PASSWORD` are required there.

### `install/linux.sh`: Raspberry Pi / Linux installer

`sudo bash install/linux.sh` (or `uninstall`). Reads `netwatch.conf` with a safe `KEY=VALUE` parser that never executes the file. Steps:

1. Copies the scripts and `netwatch.conf` (mode 600) to `/opt/netwatch` and installs `iw` if missing.
2. Reports what the machine is connected to.
3. On Wi-Fi with `WIFI_POWERSAVE_OFF=yes`, turns off power saving, both now and in `ExecStartPre`.
4. Optionally sets an NTP server, then checks that the clock is synced.
5. Checks internet, captive portal and hub reachability.
6. Installs `netwatch.service` (`Restart=always`) running as the sudo user.
7. Optionally adds a desktop autostart for `--watch` (`SHOW_TERMINAL`).

It doesn't join networks. The user connects the machine first.

### `install/windows.bat` + `install/windows.ps1`: Windows installer

- **The `.bat`** self-elevates to admin, and uses `goto` so paths with parentheses work.
- **The `.ps1`:**
  - Finds or installs an all-users Python 3.8+.
  - Copies the scripts and `netwatch.conf` to `C:\ProgramData\netwatch`, with the config ACL-locked to SYSTEM and Administrators.
  - Registers a SYSTEM scheduled task (runs at boot, plus a 5-minute watchdog).
  - Adds a firewall rule for the page only when `WEB_PASSWORD` is set.
  - Opens the page when it's done.
  - Migrates the old installer's `desktop.db` and `hub.conf`.

### `netwatch.conf`: the one settings file

`netwatch.py` reads it automatically (`--config` overrides the path). Real environment variables and command-line flags win. Keys:

- `NODE_NAME`, `INTERVAL`
- `WEB_PORT`, `WEB_PASSWORD` (`WEB_USER` is optional)
- `HUB_URL`, `HUB_TOKEN` (the old `NETWATCH_HUB` / `NETWATCH_HUB_TOKEN` still work)
- `DATA_FILE`
- Linux installer only: `WIFI_POWERSAVE_OFF`, `SHOW_TERMINAL`, `NTP_SERVER`

### `README.md`

The end-user setup guide: quick start, hub deployment, the outage form, Pi and Windows setup, comparing by hand, what traffic it sends, the failure-type table.

## Data model (SQLite, identical on nodes and hub)

```sql
samples(ts REAL, interval REAL, state TEXT,
        iface TEXT, wifi INTEGER, ssid TEXT, bssid TEXT,
        signal REAL, signal_unit TEXT, channel TEXT, band TEXT,
        local_ip TEXT, gateway TEXT, gw_mac TEXT, dns_servers TEXT,
        gw_ms REAL, ext1_ms REAL, ext2_ms REAL, dns_ms REAL,   -- NULL = failed
        http TEXT, http_ms REAL)                              -- http: ok | portal | fail | skipped
events(ts REAL, kind TEXT, detail TEXT)   -- start, state, roam, ssid_change, band_change, ip_change,
                                          -- gateway_change, gateway_mac_change, dns_change,
                                          -- monitor_gap, clock_jump
meta(key TEXT PRIMARY KEY, value TEXT)    -- host, os, label, hub_cursor_* (node),
                                          -- hub_last_seen, hub_remote, hub_clock_offset (hub)
```

`ts` is Unix epoch seconds. Databases run in WAL mode, so readers (`--watch`, `analyze.py`) work while the logger writes.

## Adapting it: what to change for a new environment

| Where | What |
|---|---|
| `netwatch.conf` | node name, page port/password, hub URL/token, interval |
| hub compose / stack | `TZ`, port 8088, host paths `/opt/netwatch-hub/...`, `OUTAGE_FORM`, `OUTAGE_NETWORKS` |
| `server.py` | outage form option lists `DEVICES`, `USES`, `SYMPTOMS`; network names and place suggestions are set on the admin page |
| `analyze.py`, `compare.py` | `STATE_INFO` explanation text and findings wording |
| `netwatch.py` | check targets `EXT_TARGETS`, `DNS_NAMES`, `HTTP_CHECKS`; thresholds (`--slow-ms`, outage = 2+ bad samples) |

## Natural extension points

- **New check:** add a measurement in `Monitor.take_sample()`, add a column to the schema and `NEW_COLUMNS` (auto-migrated), and if it affects up/down, a branch in `classify()`.
- **New failure state:** add it to `classify()`, to `STATE_INFO` in `analyze.py` (label + explanation), and to `NAMES` in `watch()`.
- **New infrastructure dimension** (e.g. VLAN, switch port): record it per sample and add it to `INFRA_DIMS` in `analyze.py`. Breakdowns, findings and the hub's tables pick it up automatically.
- **New device role:** `compare.py` classifies devices as `Wi-Fi` or `wired` by majority of samples. Add roles there if the new use case isn't wired vs wireless.
- **Alerting:** the hub has no notifications yet. A background thread in `server.py` watching `hub_last_seen` and latest states is the obvious place, or the reverse: hook it to an external system like Uptime Kuma or a Discord webhook.
- **Different hub transport:** the node-to-hub contract is just `POST /api/ingest` with the JSON shape above. Anything that accepts it and dedupes on `ts` can replace the hub.

## Known limitations

- **Platform coverage:** macOS logs connectivity but no Wi-Fi details, because Apple restricts CLI access to SSID/BSSID.
- **Windows Wi-Fi details** need Location permission for desktop apps on Windows 11. It's moot for wired nodes.
- **Comparisons need synced clocks** (±30 s tolerance). The hub reports each node's offset but doesn't correct it.
- **Hub auth** is HTTP basic auth plus one shared device token; there are no per-device tokens or user accounts. It should sit behind HTTPS (a reverse proxy).
- **Hub scale:** it's single-process. Reports are regenerated by subprocess (60 s cache), so very large or long-running datasets will make report pages slow.
- **Node page** is plain HTTP with basic auth. Fine on a home or local network; don't expose it to the internet (use the hub behind HTTPS for that).
- **Installers:** `install/linux.sh` and `install/windows.ps1` are checked for syntax and logic but need a first run on real machines. The logger, node page and hub were tested end to end.
- **Not included:** collected data (`*.db`) and generated reports.
