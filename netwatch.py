#!/usr/bin/env python3
"""
netwatch.py - lightweight connectivity logger for finding patterns in network drops.
netwatch v2.0 - BatchForge Coding Solutions

Every few seconds (default ~5, randomly jittered) it records:
  * your own machine's network state: Wi-Fi SSID / BSSID (which access point) /
    band / signal, IP address, default gateway + its hardware address, and the
    DNS servers you were given                    -> read locally, no packets sent
  * 1 ping to your default gateway                 (is the local network up?)
  * 1 TCP handshake to 1.1.1.1:443 and 8.8.8.8:443 (is the internet reachable?)
  * 1 DNS lookup through your normal resolver      (is DNS working?)
  * 1 tiny HTTP request to a connectivity-check URL (is something intercepting?)

That is a handful of small packets every few seconds - the same kind of check
your phone and laptop already do on their own. It never scans, never probes
other hosts on the network, and never looks at anyone else's traffic.

Everything is logged to a local SQLite file first. Optionally it also:
  * serves a status page for this node  (WEB_PORT, default 8080 -> http://localhost:8080)
  * pushes its data to a netwatch hub   (HUB_URL + HUB_TOKEN)

Settings come from netwatch.conf next to this script (or --config FILE); command-line flags win.

Usage:
    python netwatch.py                              # writes netwatch.db, page on http://localhost:8080
    python netwatch.py --name pi-wifi               # name this node (shown on pages and the hub)
    python netwatch.py -i 10 --jitter 0             # exactly every 10 s
    python netwatch.py --web 0                      # no web page
    python netwatch.py --watch                      # live terminal view of a running netwatch
    python netwatch.py --snapshot copy.db           # safe copy of the live database
Stop with Ctrl+C. Reports: the web page, or  python analyze.py
"""

import argparse
import gzip
import http.client
import json
import os
import platform
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

__version__ = "2.0"

OS = platform.system()  # 'Windows', 'Linux', 'Darwin'
NO_WINDOW = 0x08000000 if OS == "Windows" else 0
IP_RE = r"(\d{1,3}(?:\.\d{1,3}){3})"
MAC_RE = r"([0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5})"

EXT_TARGETS = [("1.1.1.1", 443), ("8.8.8.8", 443)]
DNS_NAMES = ["www.google.com", "www.wikipedia.org", "www.cloudflare.com",
             "www.amazon.com", "www.microsoft.com", "www.apple.com"]
HTTP_CHECKS = [
    ("connectivitycheck.gstatic.com", "/generate_204", 204, None),
    ("www.msftconnecttest.com", "/connecttest.txt", 200, b"Microsoft Connect Test"),
]
INFRA_REFRESH = 60  # seconds between DNS-server / gateway-MAC lookups

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL NOT NULL, interval REAL, state TEXT,
    iface TEXT, wifi INTEGER, ssid TEXT, bssid TEXT,
    signal REAL, signal_unit TEXT, channel TEXT,
    local_ip TEXT, gateway TEXT,
    gw_ms REAL, ext1_ms REAL, ext2_ms REAL, dns_ms REAL, http TEXT, http_ms REAL
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS events (ts REAL NOT NULL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
# columns added after v1 - added to older databases automatically
NEW_COLUMNS = {"band": "TEXT", "gw_mac": "TEXT", "dns_servers": "TEXT"}


# --------------------------------------------------------------------------- helpers

def run(cmd, timeout=5):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, r.stdout
    except Exception:
        return -1, ""


def fmt_secs(sec):
    sec = int(abs(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    return f"{sec // 3600}h {(sec % 3600) // 60:02d}m"


def norm_mac(m):
    return m.replace("-", ":").lower() if m else None


def band_from(channel=None, freq_mhz=None):
    if freq_mhz:
        return "2.4 GHz" if freq_mhz < 3000 else "5 GHz" if freq_mhz < 5925 else "6 GHz"
    try:
        ch = int(str(channel).split()[0])
    except (ValueError, IndexError, TypeError):
        return None
    return "2.4 GHz" if ch <= 14 else "5 GHz"


# --------------------------------------------------------------------------- local state (no packets)

def route_info():
    """(gateway_ip, interface) for the preferred default IPv4 route."""
    if OS == "Windows":
        _, out = run(["route", "print", "-4", "0.0.0.0"])
        best = None
        pat = r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+" + IP_RE + r"\s+" + IP_RE + r"\s+(\d+)"
        for m in re.finditer(pat, out, re.M):
            metric = int(m.group(3))
            if best is None or metric < best[2]:
                best = (m.group(1), m.group(2), metric)
        return (best[0], best[1]) if best else (None, None)
    if OS == "Linux":
        _, out = run(["ip", "-4", "route", "show", "default"])
        best = None
        for line in out.splitlines():
            m = re.search(r"via " + IP_RE + r".*?dev (\S+)", line)
            if m:
                mm = re.search(r"metric (\d+)", line)
                metric = int(mm.group(1)) if mm else 0
                if best is None or metric < best[2]:
                    best = (m.group(1), m.group(2), metric)
        return (best[0], best[1]) if best else (None, None)
    _, out = run(["route", "-n", "get", "default"])
    gw = re.search(r"gateway:\s*" + IP_RE, out)
    ifc = re.search(r"interface:\s*(\S+)", out)
    return (gw.group(1) if gw else None, ifc.group(1) if ifc else None)


def local_ip():
    """Our outbound IPv4 address. A UDP connect() sends no packets."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def gateway_mac(gw):
    """Hardware address of the gateway, from the local ARP/neighbor table."""
    if not gw:
        return None
    if OS == "Windows":
        _, out = run(["arp", "-a", gw])
    elif OS == "Linux":
        _, out = run(["ip", "neigh", "show", gw])
    else:
        _, out = run(["arp", "-n", gw])
    m = re.search(MAC_RE, out)
    return norm_mac(m.group(1)) if m else None


def dns_servers(lip):
    """Comma-separated IPv4 DNS servers this machine was handed."""
    ips = []
    if OS == "Windows":
        _, out = run(["ipconfig", "/all"], timeout=8)
        for block in re.split(r"\r?\n(?=\S)", out):
            if lip and lip not in block:
                continue
            m = re.search(r"DNS Servers[ .]*:\s*(.+(?:\r?\n\s{20,}\S.*)*)", block)
            if m:
                ips = re.findall(IP_RE, m.group(1))
                break
    elif OS == "Linux":
        try:
            with open("/etc/resolv.conf") as f:
                ips = re.findall(r"^\s*nameserver\s+" + IP_RE, f.read(), re.M)
        except OSError:
            pass
        if not ips or all(ip.startswith("127.") for ip in ips):
            _, out = run(["resolvectl", "dns"])
            ips = [ip for ip in re.findall(IP_RE, out) if not ip.startswith("127.")]
    else:
        _, out = run(["scutil", "--dns"])
        ips = re.findall(r"nameserver\[\d+\]\s*:\s*" + IP_RE, out)
    seen = []
    for ip in ips:
        if ip not in seen:
            seen.append(ip)
    return ",".join(seen[:3]) or None


def wifi_info(iface):
    """
    {} if not on Wi-Fi / unknown. Otherwise:
    {'wifi': True, 'connected': bool, 'ssid', 'bssid', 'signal', 'signal_unit', 'channel', 'band'}
    """
    if OS == "Windows":
        rc, out = run(["netsh", "wlan", "show", "interfaces"])
        if rc != 0 or "SSID" not in out and "State" not in out:
            return {}

        def f(key):
            m = re.search(r"^\s*" + key + r"\s*:\s*(.+?)\s*$", out, re.M)
            return m.group(1) if m else None

        state = (f("State") or "").lower()
        rssi, sig = f("Rssi"), f("Signal")
        if rssi and re.fullmatch(r"-?\d+", rssi):
            signal, unit = float(rssi), "dBm"
        elif sig and sig.rstrip("%").strip().isdigit():
            signal, unit = float(sig.rstrip("%")), "%"
        else:
            signal, unit = None, None
        ch = f("Channel")
        band = f("Band")
        band = band.replace(" ", " ") if band else band_from(ch)
        return {"wifi": True, "connected": state == "connected",
                "ssid": f("SSID"), "bssid": norm_mac(f("AP BSSID") or f("BSSID")),
                "signal": signal, "signal_unit": unit, "channel": ch, "band": band}

    if OS == "Linux":
        if iface and shutil.which("iw"):
            rc, out = run(["iw", "dev", iface, "link"])
            if rc != 0:
                return {}  # not a wireless interface -> wired
            if "Not connected" in out:
                return {"wifi": True, "connected": False}
            m = re.search(r"Connected to ([0-9a-f:]{17})", out, re.I)
            if m:
                ssid = re.search(r"SSID:\s*(.+)", out)
                sig = re.search(r"signal:\s*(-?\d+)", out)
                freq = re.search(r"freq:\s*([\d.]+)", out)
                fmhz = float(freq.group(1)) if freq else None
                return {"wifi": True, "connected": True,
                        "ssid": ssid.group(1).strip() if ssid else None,
                        "bssid": m.group(1).lower(),
                        "signal": float(sig.group(1)) if sig else None,
                        "signal_unit": "dBm" if sig else None,
                        "channel": f"{fmhz:.0f}MHz" if fmhz else None,
                        "band": band_from(freq_mhz=fmhz)}
            return {}
        if shutil.which("nmcli"):
            _, out = run(["nmcli", "-t", "-f", "ACTIVE,SSID,BSSID,SIGNAL,CHAN",
                          "dev", "wifi", "list", "--rescan", "no"])
            for line in out.splitlines():
                p = [x.replace("\\:", ":") for x in re.split(r"(?<!\\):", line)]
                if len(p) >= 5 and p[0] == "yes":
                    return {"wifi": True, "connected": True, "ssid": p[1],
                            "bssid": p[2].lower(),
                            "signal": float(p[3]) if p[3].isdigit() else None,
                            "signal_unit": "%", "channel": p[4], "band": band_from(p[4])}
        return {}

    return {}  # macOS: Apple hides SSID/BSSID from CLI tools now; connectivity still logged


# --------------------------------------------------------------------------- probes

def ping(host, timeout_ms=1000):
    if not host:
        return None
    if OS == "Windows":
        cmd = ["ping", "-n", "1", "-w", str(timeout_ms), host]
    elif OS == "Darwin":
        cmd = ["ping", "-c", "1", "-W", str(timeout_ms), host]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, round(timeout_ms / 1000))), host]
    rc, out = run(cmd, timeout=timeout_ms / 1000 + 2)
    # Windows returns 0 even for "Destination host unreachable", so require a TTL.
    ok = ("TTL=" in out.upper()) if OS == "Windows" else rc == 0
    if not ok:
        return None
    m = re.search(r"[=<]\s*([\d.]+)\s*ms", out)
    return float(m.group(1)) if m else 0.0


def tcp_connect(host, port, timeout=2.5):
    t = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return (time.monotonic() - t) * 1000
    except OSError:
        return None


_dns_pool = ThreadPoolExecutor(max_workers=4)


def dns_lookup(timeout=3.0):
    """Resolve a common name through the system resolver (the DNS servers this network gave us)."""
    name = random.choice(DNS_NAMES)
    t = time.monotonic()
    fut = _dns_pool.submit(socket.getaddrinfo, name, 443, socket.AF_INET, socket.SOCK_STREAM)
    try:
        fut.result(timeout=timeout)
        return (time.monotonic() - t) * 1000
    except Exception:
        return None


def http_check(timeout=3.0):
    """('ok' | 'portal' | 'fail', ms). 'portal' = got an answer, but the wrong one."""
    intercepted = False
    for host, path, want_status, want_body in HTTP_CHECKS:
        t = time.monotonic()
        try:
            c = http.client.HTTPConnection(host, 80, timeout=timeout)
            c.request("GET", path, headers={"User-Agent": f"netwatch/{__version__}",
                                            "Cache-Control": "no-cache"})
            r = c.getresponse()
            body = r.read(512)
            c.close()
            if r.status == want_status and (want_body is None or body.startswith(want_body)):
                return "ok", (time.monotonic() - t) * 1000
            intercepted = True
        except Exception:
            pass
    return ("portal" if intercepted else "fail"), None


# --------------------------------------------------------------------------- classification

def classify(s, wifi, gw_ever_answered, slow_ms):
    if not s["gateway"] or not s["local_ip"]:
        if wifi.get("wifi") and not wifi.get("connected"):
            return "WIFI_DISCONNECTED"
        return "NO_ROUTE"
    ext_ok = [x for x in (s["ext1_ms"], s["ext2_ms"]) if x is not None]
    internet = bool(ext_ok) or s["http"] == "ok"
    if s["http"] == "portal":
        return "CAPTIVE_PORTAL"
    if not internet:
        if s["gw_ms"] is not None:
            return "UPSTREAM_DOWN"
        # Many gateways (especially on big networks) ignore pings. Only blame the local side if
        # this gateway has answered us before.
        return "LOCAL_DOWN" if gw_ever_answered else "NO_INTERNET"
    if s["dns_ms"] is None:
        return "DNS_FAIL"
    if ext_ok and min(ext_ok) > slow_ms:
        return "SLOW"
    return "OK"


# --------------------------------------------------------------------------- monitor

def open_db(path, **kw):
    db = sqlite3.connect(path, timeout=10, **kw)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(samples)")}
    for col, typ in NEW_COLUMNS.items():
        if col not in have:
            db.execute(f"ALTER TABLE samples ADD COLUMN {col} {typ}")
    db.commit()
    return db


class Monitor:
    def __init__(self, args):
        self.args = args
        self.db = open_db(args.db)
        meta = {"host": socket.gethostname(), "os": f"{OS} {platform.release()}"}
        if args.label:
            meta["label"] = args.label
        for k, v in meta.items():
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, v))
        self.db.commit()
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.prev = None
        self.prev_mono = None
        self.last = {}  # last non-empty value of bssid/ssid/ip/gateway/...
        self.gw_ever_answered = False
        self.uploader = None
        self.infra = {"gw_mac": None, "dns_servers": None}
        self.infra_at, self.infra_key = 0.0, None
        self.n = 0

    def take_sample(self):
        ts, mono = time.time(), time.monotonic()
        gw, iface = route_info()
        futs = {
            "wifi": self.pool.submit(wifi_info, iface),
            "gw_ms": self.pool.submit(ping, gw),
            "ext1_ms": self.pool.submit(tcp_connect, *EXT_TARGETS[0]),
            "ext2_ms": self.pool.submit(tcp_connect, *EXT_TARGETS[1]),
            "dns_ms": self.pool.submit(dns_lookup),
        }
        if not self.args.no_http:
            futs["http"] = self.pool.submit(http_check)
        r = {}
        for k, f in futs.items():
            try:
                r[k] = f.result(timeout=15)
            except Exception:
                r[k] = None
        wifi = r.pop("wifi") or {}
        http_res, http_ms = r.pop("http", ("skipped", None)) or ("fail", None)
        on_wifi = bool(wifi.get("connected"))
        lip = local_ip()

        # infrastructure identity: refresh every minute, or right away if the route changed
        key = (gw, lip)
        if gw and lip and (key != self.infra_key or time.monotonic() - self.infra_at > INFRA_REFRESH
                           or not self.infra["gw_mac"]):
            self.infra = {"gw_mac": gateway_mac(gw) or self.infra["gw_mac"] if key == self.infra_key
                          else gateway_mac(gw),
                          "dns_servers": dns_servers(lip)}
            self.infra_at, self.infra_key = time.monotonic(), key
        connected = bool(gw and lip)

        s = {
            "ts": ts, "interval": self.args.interval, "iface": iface,
            "wifi": 1 if on_wifi else 0,
            "ssid": wifi.get("ssid") if on_wifi else None,
            "bssid": wifi.get("bssid") if on_wifi else None,
            "signal": wifi.get("signal") if on_wifi else None,
            "signal_unit": wifi.get("signal_unit") if on_wifi else None,
            "channel": wifi.get("channel") if on_wifi else None,
            "band": wifi.get("band") if on_wifi else None,
            "local_ip": lip, "gateway": gw,
            "gw_mac": self.infra["gw_mac"] if connected else None,
            "dns_servers": self.infra["dns_servers"] if connected else None,
            "gw_ms": r["gw_ms"], "ext1_ms": r["ext1_ms"], "ext2_ms": r["ext2_ms"],
            "dns_ms": r["dns_ms"], "http": http_res, "http_ms": http_ms,
        }
        if s["gw_ms"] is not None:
            self.gw_ever_answered = True
        s["state"] = classify(s, wifi, self.gw_ever_answered, self.args.slow_ms)
        s["_mono"] = mono
        return s

    def record(self, s):
        mono = s.pop("_mono")
        cols = list(s.keys())
        self.db.execute(f"INSERT INTO samples ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [s[c] for c in cols])
        events, p = [], self.prev
        if p is None:
            events.append(("start", f"monitoring started on {socket.gethostname()}"
                                    f"{' (' + self.args.label + ')' if self.args.label else ''}, state {s['state']}"))
        else:
            wall, real = s["ts"] - p["ts"], mono - self.prev_mono
            if abs(wall - real) > 30:
                events.append(("clock_jump", f"system clock moved {'+' if wall > real else '-'}"
                                             f"{fmt_secs(wall - real)} (time sync?)"))
            elif wall > 3 * self.args.interval + 10:
                events.append(("monitor_gap", f"no samples for {fmt_secs(wall)} (sleep/shutdown?)"))
            if s["state"] != p["state"]:
                events.append(("state", f"{p['state']} -> {s['state']}"))
                if self.uploader and s["state"] in ("OK", "SLOW"):
                    self.uploader.kick.set()  # back online: send the backlog right away
        for key, kind in (("bssid", "roam"), ("ssid", "ssid_change"), ("band", "band_change"),
                          ("local_ip", "ip_change"), ("gateway", "gateway_change"),
                          ("gw_mac", "gateway_mac_change"), ("dns_servers", "dns_change")):
            if s[key]:
                old = self.last.get(key)
                if old and old != s[key]:
                    events.append((kind, f"{old} -> {s[key]}"))
                self.last[key] = s[key]
        for kind, detail in events:
            self.db.execute("INSERT INTO events VALUES (?,?,?)", (s["ts"], kind, detail))
        self.db.commit()
        self.n += 1
        if self.n % 60 == 0:  # keep the main db file current so copies are fresh
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        self.prev, self.prev_mono = s, mono
        return events


class HubUploader(threading.Thread):
    """
    Pushes new rows to a netwatch hub over HTTPS, about once a minute. It only
    ever makes outbound requests. If the connection is down it keeps retrying;
    everything is still in the local database, so the backlog catches up.
    """
    BATCH = 2000

    def __init__(self, db_path, url, token, label, every):
        super().__init__(daemon=True)
        self.db_path, self.token, self.label, self.every = db_path, token, label, every
        self.url = url.rstrip("/") + "/api/ingest"
        self.ok = None
        self.kick = threading.Event()

    def _say(self, ok, msg):
        if ok != self.ok:
            print(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] HUB{' ' * 15}{msg}", flush=True)
            self.ok = ok

    def run(self):
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        wait = 3
        while True:
            self.kick.wait(wait)          # wakes early the moment the connection comes back
            self.kick.clear()
            try:
                more = self.push(con)
                self._say(True, f"uploading to {self.url}")
                wait = 0.5 if more else self.every
            except Exception as e:
                self._say(False, f"upload failed ({e.__class__.__name__}: {str(e)[:120]}) - retrying, nothing is lost")
                wait = min(max(wait * 2, self.every), 300)

    def push(self, con):
        meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
        cs, ce = int(meta.get("hub_cursor_samples", 0)), int(meta.get("hub_cursor_events", 0))
        srows = con.execute("SELECT rowid AS _rid, * FROM samples WHERE rowid > ? ORDER BY rowid LIMIT ?",
                            (cs, self.BATCH)).fetchall()
        erows = con.execute("SELECT rowid AS _rid, * FROM events WHERE rowid > ? ORDER BY rowid LIMIT ?",
                            (ce, self.BATCH)).fetchall()

        def clean(r):
            d = dict(r)
            d.pop("_rid", None)
            return d

        payload = {"device": self.label, "sent_at": time.time(),
                   "meta": {k: v for k, v in meta.items() if not k.startswith("hub_")},
                   "samples": [clean(r) for r in srows], "events": [clean(r) for r in erows]}
        req = urllib.request.Request(
            self.url, data=gzip.compress(json.dumps(payload).encode()), method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "Content-Encoding": "gzip", "User-Agent": f"netwatch/{__version__}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read() or b"{}")
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "hub refused the upload"))
        # Hub lost or wiped its copy (e.g. container recreated without its volume)? It reports how many
        # samples it holds for us; if that's well short of what we've sent, start over. The hub ignores
        # duplicates, so resending everything is safe.
        sent = srows[-1]["_rid"] if srows else cs
        hub_n = res.get("hub_samples")
        if isinstance(hub_n, int) and sent > 20 and hub_n < sent * 0.95 - 10:
            con.execute("DELETE FROM meta WHERE key IN ('hub_cursor_samples', 'hub_cursor_events')")
            con.commit()
            print(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] HUB{' ' * 15}hub only has {hub_n} of {sent} samples - "
                  "re-sending everything", flush=True)
            return True
        for key, rows in (("hub_cursor_samples", srows), ("hub_cursor_events", erows)):
            if rows:
                con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(rows[-1]["_rid"])))
        con.commit()
        return len(srows) == self.BATCH or len(erows) == self.BATCH


def status_line(s):
    def ms(v):
        return f"{v:5.0f}ms" if v is not None else "    -- "
    ext = min([x for x in (s["ext1_ms"], s["ext2_ms"]) if x is not None], default=None)
    if s["signal"] is not None:
        sig = f"{s['signal']:.0f}{s['signal_unit'] or ''}"
    else:
        sig = "wired" if s["gateway"] and not s["wifi"] else "-"
    return (f"{datetime.fromtimestamp(s['ts']):%H:%M:%S} {s['state']:<17} "
            f"gw{ms(s['gw_ms'])} net{ms(ext)} dns{ms(s['dns_ms'])} "
            f"http:{s['http']:<7} {sig:>6} {s['band'] or ''} {s['bssid'] or ''}")


def snapshot(src, dst):
    """Consistent copy of a database that netwatch may still be writing to."""
    if not os.path.exists(src):
        sys.exit(f"{src} not found")
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()
    print(f"Copied {src} -> {dst}")


def watch(db_path, refresh=2.0):
    """
    Live terminal view of a running netwatch. Only reads the database - the background
    service keeps logging whether this is open or not.
    """
    R, B, D = "\033[0m", "\033[1m", "\033[2m"
    COL = {"OK": "\033[30;42m", "SLOW": "\033[30;43m"}
    BAD = "\033[97;41m"
    NAMES = {"OK": "OK", "SLOW": "SLOW", "WIFI_DISCONNECTED": "WI-FI DROPPED", "NO_ROUTE": "NO IP / ROUTE",
             "LOCAL_DOWN": "GATEWAY UNREACHABLE", "UPSTREAM_DOWN": "UPSTREAM DOWN", "NO_INTERNET": "NO INTERNET",
             "DNS_FAIL": "DNS FAILURE", "CAPTIVE_PORTAL": "INTERCEPTED / PORTAL"}

    def ms(v):
        return f"{v:.0f} ms" if v is not None else "--"

    while not os.path.exists(db_path):
        print(f"\rWaiting for {db_path} (is the netwatch service running?)", end="", flush=True)
        time.sleep(3)
    con = sqlite3.connect(db_path, timeout=5)
    con.row_factory = sqlite3.Row
    day_stats, day_at = (0, 0.0), 0.0
    try:
        while True:
            try:
                last = con.execute("SELECT * FROM samples ORDER BY rowid DESC LIMIT 1").fetchone()
                meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
                events = con.execute("SELECT ts, kind, detail FROM events ORDER BY rowid DESC LIMIT 14").fetchall()
                max_rid = con.execute("SELECT MAX(rowid) FROM samples").fetchone()[0] or 0
                if time.time() - day_at > 30:  # outages in the last 24 h (2+ bad samples in a row)
                    rows = con.execute("SELECT state FROM samples WHERE ts > ? ORDER BY ts",
                                       (time.time() - 86400,)).fetchall()
                    n_out, run, bad_n = 0, 0, 0
                    for (st,) in rows:
                        if st in ("OK", "SLOW"):
                            n_out += run >= 2
                            run = 0
                        else:
                            run += 1
                            bad_n += 1
                    n_out += run >= 2
                    day_stats = (n_out, 100 * (1 - bad_n / len(rows)) if rows else 100.0)
                    day_at = time.time()
            except sqlite3.Error as e:
                print(f"\rdatabase busy ({e}), retrying...", end="", flush=True)
                time.sleep(refresh)
                continue

            width = max(60, shutil.get_terminal_size((100, 30)).columns)
            out = ["\033[H\033[2J"]
            label = meta.get("label", "netwatch")
            out.append(f"{B}netwatch - {label}{R}   {D}{datetime.now():%a %b %d  %H:%M:%S}{R}")
            out.append("")
            if last is None:
                out.append("No samples yet - the service is just starting.")
            else:
                age = time.time() - last["ts"]
                st = last["state"]
                if age > 30:
                    out.append(f"{BAD}  NOT LOGGING  {R}  last sample {fmt_secs(age)} ago - "
                               "check: systemctl status netwatch")
                else:
                    out.append(f"{COL.get(st, BAD)}  {NAMES.get(st, st)}  {R}")
                out.append("")
                ext = min([x for x in (last["ext1_ms"], last["ext2_ms"]) if x is not None], default=None)
                net = last["ssid"] or ("wired" if last["gateway"] and not last["wifi"] else "-")
                sig = f"{last['signal']:.0f} {last['signal_unit'] or ''}" if last["signal"] is not None else "-"
                keys = last.keys()
                band = last["band"] if "band" in keys and last["band"] else ""
                out.append(f"  Network   {net}  {band}")
                out.append(f"  AP        {last['bssid'] or '-'}    signal {sig}")
                out.append(f"  Gateway   {ms(last['gw_ms']):>8}    Internet {ms(ext):>8}    DNS {ms(last['dns_ms']):>8}")
                out.append(f"  IP        {last['local_ip'] or '-'}  via {last['gateway'] or '-'}")
            out.append("")
            n_out, up = day_stats
            out.append(f"  Last 24h  {n_out} outage(s), {up:.2f}% up")
            if "hub_cursor_samples" in meta:
                pend = max_rid - int(meta["hub_cursor_samples"])
                hub = (f"\033[32mup to date{R}" if pend <= 15 else f"\033[33m{pend} samples waiting to upload{R}"
                       " (sends automatically when the connection is back)")
            else:
                hub = f"{D}no uploads yet{R}"
            out.append(f"  Hub       {hub}")
            out.append("")
            out.append(f"{B}Recent events{R}")
            for ts, kind, detail in events:
                line = f"  {datetime.fromtimestamp(ts):%m-%d %H:%M:%S}  {kind.upper():<16} {detail}"
                out.append(line[:width - 1])
            out.append("")
            out.append(f"{D}Live view only - closing this window does NOT stop logging. Ctrl+C to close.{R}")
            sys.stdout.write("\n".join(out) + "\n")
            sys.stdout.flush()
            time.sleep(refresh)
    except KeyboardInterrupt:
        print()


HERE = os.path.dirname(os.path.abspath(__file__))
PLACEHOLDERS = ("paste", "change-me", "example.com")


def load_config(argv):
    """
    KEY=VALUE settings (see netwatch.conf), loaded as defaults - real environment variables
    and command-line flags win. Reads --config FILE, or else netwatch.conf next to this script.
    """
    path = None
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
        elif a.startswith("--config="):
            path = a[9:]
    if path is None:
        auto = os.path.join(HERE, "netwatch.conf")
        if not os.path.exists(auto):
            return None
        path = auto
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and not k.strip().startswith("#"):
                    os.environ.setdefault(k.strip(), v.strip().strip('"'))
        return path
    except OSError as e:
        print(f"netwatch: can't read config {path}: {e}", flush=True)
        return None


def env(*keys, default=None):
    """First non-empty environment value among keys (new names first, then the old NETWATCH_* ones)."""
    for k in keys:
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return default


def env_num(key, default, kind=float):
    try:
        return kind(env(key, default=default))
    except ValueError:
        print(f"netwatch: {key} must be a number - using {default}", flush=True)
        return default


def main():
    conf = load_config(sys.argv[1:])
    ap = argparse.ArgumentParser(description="netwatch - log connectivity health and find patterns in outages.")
    ap.add_argument("--version", action="version", version=f"netwatch {__version__} - BatchForge Coding Solutions")
    ap.add_argument("--config", help="settings file (default: netwatch.conf next to this script)")
    ap.add_argument("-i", "--interval", type=float, default=env_num("INTERVAL", 5.0),
                    help="average seconds between samples (default 5, or INTERVAL)")
    ap.add_argument("--jitter", type=float, default=0.2,
                    help="randomize each interval by +/- this fraction (default 0.2) so traffic isn't clockwork")
    ap.add_argument("-d", "--db", default=env("DATA_FILE", default=os.path.join(HERE, "netwatch.db")),
                    help="SQLite file to write (default netwatch.db next to this script, or DATA_FILE)")
    ap.add_argument("--name", "--label", dest="label", default=env("NODE_NAME"),
                    help="name for this node, e.g. pi-wifi or desktop-wired (default: computer name, or NODE_NAME)")
    ap.add_argument("--slow-ms", type=float, default=300, help="internet latency counted as SLOW (default 300)")
    ap.add_argument("--no-http", action="store_true", help="skip the HTTP connectivity check")
    ap.add_argument("-q", "--quiet", action="store_true", help="print only events, no live status line")
    ap.add_argument("--snapshot", metavar="OUT", help="copy the database (-d) to OUT safely and exit")
    ap.add_argument("--watch", action="store_true",
                    help="show a live view of a netwatch that's already logging to -d (doesn't log itself)")
    ap.add_argument("--hub", default=env("HUB_URL", "NETWATCH_HUB"),
                    help="netwatch hub URL to push data to (or HUB_URL); leave unset for standalone")
    ap.add_argument("--hub-token", default=env("HUB_TOKEN", "NETWATCH_HUB_TOKEN"), help="hub token (or HUB_TOKEN)")
    ap.add_argument("--hub-every", type=float, default=60, help="seconds between uploads (default 60)")
    ap.add_argument("--web", type=int, default=env_num("WEB_PORT", 8080, int), metavar="PORT",
                    help="port for this node's status page (default 8080, or WEB_PORT); 0 = no page")
    ap.add_argument("--web-password", default=env("WEB_PASSWORD", default=""),
                    help="password for the page (or WEB_PASSWORD). Without one, only this computer can open it")
    ap.add_argument("--web-user", default=env("WEB_USER", default="admin"), help="user name for the page (default admin)")
    args = ap.parse_args()
    if args.snapshot:
        snapshot(args.db, args.snapshot)
        return
    if args.watch:
        watch(args.db)
        return
    if args.interval < 2:
        sys.exit("Interval must be at least 2 seconds.")
    args.jitter = min(max(args.jitter, 0.0), 0.5)

    # node name: letters, digits, - _ . only (it's also the file name on the hub)
    args.label = re.sub(r"[^A-Za-z0-9_.-]", "-", args.label or socket.gethostname())[:40] or "netwatch"
    if args.hub and any(p in f"{args.hub} {args.hub_token}".lower() for p in PLACEHOLDERS):
        print("netwatch: HUB_URL / HUB_TOKEN still have the example values - running standalone. "
              "Fill them in (or leave both blank) in netwatch.conf.", flush=True)
        args.hub = None
    if args.hub and not args.hub_token:
        sys.exit("netwatch: HUB_URL is set but HUB_TOKEN is empty - add the token from the hub, "
                 "or clear HUB_URL to run standalone.")

    mon = Monitor(args)
    if conf:
        print(f"netwatch: settings from {conf}", flush=True)
    print(f"netwatch: node '{args.label}', sampling every ~{args.interval:g}s -> {os.path.abspath(args.db)}"
          "  (Ctrl+C to stop)", flush=True)
    if args.hub:
        mon.uploader = HubUploader(args.db, args.hub, args.hub_token, args.label, max(5.0, args.hub_every))
        mon.uploader.start()
        print(f"netwatch: sending data to hub {args.hub}", flush=True)
    else:
        print("netwatch: standalone (no hub)", flush=True)
    if args.web:
        try:
            import server  # same folder; only needed for the page
            url = server.start_node_page(args.db, args.label, args.web, args.web_user, args.web_password,
                                         hub=bool(args.hub))
            who = "anyone on the network who has the password" if args.web_password else "this computer only"
            print(f"netwatch: status page at {url}  ({who})", flush=True)
        except ImportError:
            print("netwatch: server.py is missing from this folder - no status page (logging still works)", flush=True)
        except OSError as e:
            print(f"netwatch: couldn't open the status page on port {args.web} ({e}) - logging anyway. "
                  "Pick another WEB_PORT, or 0 to turn it off.", flush=True)
    next_t = time.monotonic()
    try:
        while True:
            s = mon.take_sample()
            events = mon.record(s)
            stamp = datetime.fromtimestamp(s["ts"]).strftime("%Y-%m-%d %H:%M:%S")
            for kind, detail in events:
                pad = "\r" + " " * 118 + "\r" if not args.quiet else ""
                print(f"{pad}[{stamp}] {kind.upper():<18} {detail}", flush=True)
            if not args.quiet:
                sys.stdout.write("\r" + status_line(s)[:118].ljust(118))
                sys.stdout.flush()
            next_t += args.interval * (1 + random.uniform(-args.jitter, args.jitter))
            delay = next_t - time.monotonic()
            if delay < 0:  # overran, or the machine just woke from sleep
                next_t, delay = time.monotonic(), 0
            time.sleep(delay)
    except KeyboardInterrupt:
        mon.db.commit()
        mon.db.close()
        print(f"\nStopped. Analyze with:  python analyze.py -d {args.db}")
        os._exit(0)  # don't wait on any DNS lookup that's still hanging


if __name__ == "__main__":
    main()
