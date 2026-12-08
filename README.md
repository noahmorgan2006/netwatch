# netwatch

**Find out when your network goes down, and why.**
netwatch v2.0 · made by BatchForge Coding Solutions

netwatch runs quietly on a computer or Raspberry Pi and checks the connection every few seconds. It keeps a log of every drop, works out what broke each time, and shows it all on a web page. Use it to back up "the Wi-Fi keeps cutting out" with real times and causes.

![The status page on one device](docs/screenshots/node-page.png)

## Screenshots

<sub>All screenshots use example data from three test devices.</sub>

<p align="center">
  <a href="docs/screenshots/hub-dashboard.png"><img src="docs/screenshots/hub-dashboard.png" width="49%" alt="Hub dashboard"></a>
  <a href="docs/screenshots/hub-compare.png"><img src="docs/screenshots/hub-compare.png" width="49%" alt="Compare report"></a>
</p>

- **Left: hub dashboard.** Every device at a glance: status, readings, outages and a two-day timeline.
- **Right: compare report.** Lines devices up side by side to show whether outages hit everyone (upstream) or just one device. Purple pins mark when people sent outage reports.

<p align="center">
  <a href="docs/screenshots/outage-form.png"><img src="docs/screenshots/outage-form.png" width="60%" alt="Outage report form"></a>
</p>

**Outage report form (optional).** A public page where anyone can report a problem. Each report is matched against what the devices saw.

## What it checks

Every ~5 seconds:

1. **Wi-Fi:** connected? Network name, access point, signal
2. **IP address:** did the network give this device an address (DHCP)?
3. **Router:** does the local gateway answer a ping?
4. **Internet:** can it reach 1.1.1.1 and 8.8.8.8?
5. **DNS:** do website names resolve?
6. **Web check:** does a normal test page load, or is something (like a sign-in page) getting in the way?
7. **Speed:** is the response slower than 300 ms?

Whichever check fails first tells you where the problem is (see [What the results mean](#what-the-results-mean)).

## Two ways to run it

| | **Standalone** (default) | **With a hub** |
|---|---|---|
| What | One device, with its own web page | Several devices send their data to one central server |
| Good for | "Is my connection dropping, and when?" | "Is it the Wi-Fi, one building, or the whole network?" |
| You need | Just netwatch | netwatch on each device + a hub running in Docker |

Every device always keeps its own log too, so if the hub can't be reached nothing gets lost. The device catches up once the connection is back.

---

## Quick start

You need **Python 3.8 or newer**. Nothing else to install: the Windows installer sets up Python for you if it's missing.

### 1. Fill in `netwatch.conf`

Open `netwatch.conf` in any text editor. Every setting is optional, and the defaults work fine for a standalone device.

| Setting | What it does | Default |
|---|---|---|
| `NODE_NAME` | Name for this device, e.g. `pi-wifi` or `office-pc` | computer name |
| `INTERVAL` | Seconds between checks | `5` |
| `WEB_PORT` | Port for this device's web page (`0` = off) | `8080` |
| `WEB_PASSWORD` | Blank = only this computer can open the page. Set one to open it from other devices (user name `admin`) | blank |
| `HUB_URL` / `HUB_TOKEN` | Only if you use a hub. Leave blank for standalone | blank |
| `WIFI_POWERSAVE_OFF` | Linux/Pi: turn off Wi-Fi power saving, which causes fake drops | `yes` |
| `SHOW_TERMINAL` | Pi with a desktop: open a live status window at login | `no` |
| `NTP_SERVER` | Linux/Pi: time server, if the network blocks the usual ones | blank |

### 2. Install it

First connect the device to the network you want to watch.

**Raspberry Pi / Linux**
```bash
cd netwatch
sudo bash install/linux.sh
```

**Windows:** double-click `install\windows.bat` and say yes to the admin prompt.

Both installers set netwatch to start on its own at boot and restart if it ever stops. To change a setting later, edit `netwatch.conf` and run the installer again.

**Just trying it out?** Skip the installer and run it directly:
```bash
python3 netwatch.py
```
Stop it with Ctrl+C.

### 3. Open the page

Go to **http://localhost:8080** on that device. If you set `WEB_PASSWORD`, use `http://<device-ip>:8080` from anywhere on the network.

The page shows:
- current status
- the last two days as a timeline
- outages in the last 24 hours
- recent events, like drops, access point changes and IP changes
- a full report with patterns
- a download of the raw data

> **Give it a few days.** Patterns such as "every evening" or "every 30 minutes" only show up after a while.

---

## Setting up a hub (optional)

The hub collects data from all your devices onto one dashboard. It can also compare devices to see whether they drop together. Run it on any machine with Docker that the devices can reach. A home server is fine: devices only send data out, so nothing on the monitored network has to accept connections.

1. Edit `hub/docker-compose.yml` and set `HUB_TOKEN` (a long random string), `DASH_PASSWORD` and `TZ`.
2. From the `hub` folder:
   ```bash
   docker compose up -d --build
   ```
3. Open `http://<server>:8088` and log in (user `admin`).
4. On each device, set these in `netwatch.conf`, then rerun its installer:
   ```
   HUB_URL=http://<server>:8088
   HUB_TOKEN=<the same token>
   ```

If the hub is reachable from the internet, put it behind HTTPS (a reverse proxy like Nginx Proxy Manager or Caddy).

Using Portainer instead? Use `hub/portainer-stack.yml`. The steps are in the top of that file.

**The hub dashboard**
- **Compare devices:** with 2+ devices, shows whether outages hit everyone at once (the problem is upstream) or just one (that device's Wi-Fi or connection).
- **Outage report form (optional, off by default):** a public page at `/outage` where anyone can report a problem. Each report is matched against what your devices saw at that time. Turn it on or off with the button on the dashboard, or have it start on with `OUTAGE_FORM: "1"`.
  - **Close submissions:** the page stays up but says reporting is closed.
  - **Turn off feature:** the page and its dashboard panel disappear completely. Saved reports are kept, and come back if you turn it on again.
  - Network names and place suggestions for the form are set on its admin page.
  - Every report shows up as a **purple pin** on the timelines (dashboard, device reports and the compare report), so you can see exactly what each device recorded at that moment. Hover a pin for the details.

### Tips for a useful comparison
- Use one device on **wired** Ethernet as a baseline. If it drops at the same time as the Wi-Fi devices, the Wi-Fi isn't the problem.
- Keep every device's clock in sync (automatic time). Outages are matched within 30 seconds.

---

## What the results mean

| Result | What happened | Usually points at |
|---|---|---|
| **OK** | Everything worked | - |
| **Slow** | Worked, but over 300 ms | Congestion |
| **Wi-Fi dropped** | Lost the Wi-Fi connection | Access point, or the device's Wi-Fi |
| **No IP / route** | Connected but no address | DHCP |
| **Gateway unreachable** | Can't reach the local router | Access point / switch / local network |
| **Upstream down** | Router fine, nothing beyond it | Main network, firewall, or internet provider |
| **No internet** | Nothing reachable (router ignores pings, so it can't tell which side) | Either of the above |
| **DNS failure** | Internet works, website names don't | DNS servers |
| **Intercepted** | The test page got a different answer | A sign-in / registration page or filter |

An **outage** is 2 or more failed checks in a row. A single failed check is a "blip" and isn't counted.

---

## Handy commands

| What | Command |
|---|---|
| Live view in the terminal | `python3 netwatch.py --watch` (installed on Linux: add `-d /opt/netwatch/netwatch.db`) |
| Service status (Linux) | `systemctl status netwatch` · log: `journalctl -u netwatch -f` |
| Report from a data file | `python3 analyze.py -d netwatch.db` → `report.html` |
| Compare data files by hand | `python3 compare.py a.db b.db` → `compare.html` |
| Safe copy of live data | `python3 netwatch.py --snapshot copy.db` |
| All options | `python3 netwatch.py --help` |
| Uninstall (Linux) | `sudo bash install/linux.sh uninstall` |
| Uninstall (Windows) | `install\windows.bat -Uninstall` |

Uninstalling keeps your data. Installed files live in `/opt/netwatch` (Linux) or `C:\ProgramData\netwatch` (Windows).

## Troubleshooting

- **Page won't open:** check the service is running, and that nothing else uses port 8080 (change `WEB_PORT`). From another device, you need `WEB_PASSWORD` set. Some networks, like school, hotel and guest Wi-Fi, block devices from reaching each other. Use the hub in that case.
- **No Wi-Fi details on Windows 11:** Settings → Privacy & security → Location → turn on "Let desktop apps access your location".
- **No Wi-Fi details on Linux:** install `iw` (`sudo apt install iw`).
- **Lots of "Intercepted":** the network may be sending web traffic to a sign-in page. Sign the device in through a browser.
- **Device shows "not reporting" on the hub:** it's off, or its connection is down. It keeps logging and fills the gap when it reconnects.
- **macOS:** works, but Apple doesn't allow reading Wi-Fi names/access points from scripts, so you only get the connection checks.

## Privacy and network use

netwatch only tests its **own** connection, with about the same kind of traffic your phone already sends to check it's online. That's roughly 35 MB a day. It never scans the network, never contacts other devices on it, and never looks at anyone else's traffic. The outage form stores no names, and IP addresses are kept only as a short scrambled code.

Only run it on devices you own, and if you're on someone else's network (school, work), check their rules first.

---

<!-- Star history chart - hidden for now. Remove these comment markers to show it again.
## Star history

[![Star history chart](https://api.star-history.com/svg?repos=noahmorgan2006/netwatch&type=Date)](https://star-history.com/#noahmorgan2006/netwatch&Date)
-->

## License

Apache License 2.0: free to use, change, share and sell. If you share netwatch or something built on it, include the [NOTICE](NOTICE) file crediting BatchForge Coding Solutions, and mark any files you changed. See [LICENSE](LICENSE).

netwatch v2.0 · © 2026 BatchForge Coding Solutions

<p align="center">
  <a href="https://batchforge.shutterscorp.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/badge-dark.png">
      <img src="docs/badge-light.png" alt="Made by BatchForge Coding Solutions" width="293">
    </picture>
  </a>
</p>
