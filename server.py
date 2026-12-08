#!/usr/bin/env python3
"""
netwatch web pages. Two ways to run:
netwatch v2.0 - BatchForge Coding Solutions

1. Hub (control server):  python server.py
   Collects data that netwatch nodes push to it, keeps one database per node,
   and serves a dashboard plus the analyze/compare reports. Nodes only make
   outbound HTTPS requests to the hub, so nothing on the monitored network has
   to accept a connection.

2. Node page: started automatically by netwatch.py (WEB_PORT setting).
   Shows that one node's own status, outage history and report.
   Read-only - nothing is uploaded or accepted.

Hub environment variables:
  HUB_TOKEN                  required; nodes send it as "Authorization: Bearer <token>"
  DASH_USER / DASH_PASSWORD  login for the dashboard and reports (strongly recommended)
  DATA_DIR                   default /data
  PORT                       default 8088
  OUTAGE_FORM                "1" = public "report an outage" feature starts on (default off).
                             It can be switched on/off from the dashboard afterwards.
  REPORTS_DEFAULT_OPEN       "1" (default) or "0": whether that form starts open
"""

import base64
import csv as csvmod
import gzip
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import analyze as an  # noqa: E402
from netwatch import open_db  # noqa: E402

DATA = os.environ.get("DATA_DIR", "/data")
REPORTS = os.path.join(DATA, "reports")
PORT = int(os.environ.get("PORT", "8088"))
TOKEN = os.environ.get("HUB_TOKEN", "")
DASH_USER = os.environ.get("DASH_USER", "").strip() or "admin"
DASH_PASS = os.environ.get("DASH_PASSWORD", "")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
MAX_BODY = 32 * 1024 * 1024
REPORT_TTL = 60          # seconds a generated report is reused
STALE = 180              # seconds without data before a device shows as not reporting
OUTAGE_FORM_DEFAULT = os.environ.get("OUTAGE_FORM", "0").strip().lower() in ("1", "yes", "true", "on")

# "hub" = control server (default). "node" = one netwatch node's own read-only page; set by start_node_page().
MODE = "hub"
NODE = {}                # node mode: {"label", "db", "hub"}
REFRESH = 30             # dashboard auto-refresh, seconds
FOOTER = ("<p class='muted' style='text-align:center;margin-top:28px;font-size:12px'>netwatch v2.0 · "
          "BatchForge Coding Solutions · <a href='/about'>About</a></p>")
REPO_URL = "https://github.com/noahmorgan2006/netwatch"

# "Made by" badge (auto light/dark), from batchforge's badge copier
BADGE = """<style>
  .bcs-badge-wrap { display:flex; justify-content:center; padding:18px 16px 24px; box-sizing:border-box; width:100%; }
  .bcs-badge { display:inline-flex; align-items:center; gap:12px; border-radius:10px; padding:10px 16px; flex-wrap:nowrap; max-width:100%; box-sizing:border-box; background:#fff; box-shadow:0 2px 12px rgba(0,0,0,0.08); }
  @media (prefers-color-scheme: dark) {
    .bcs-badge { background:#16213a; border:1px solid #2a3a55; box-shadow:none; }
  }
</style>
<div class="bcs-badge-wrap">
  <a href="https://batchforge.shutterscorp.com" target="_blank" style="text-decoration:none;max-width:100%">
    <div class="bcs-badge">
      <img src="https://shutterscorp.com/assets/bcs-notext.png" alt="BatchForge Coding Solutions" style="height:32px;width:auto;object-fit:contain;flex-shrink:0">
      <div style="line-height:1.5;text-align:left;min-width:0">
        <div style="font-size:10px;font-weight:600;letter-spacing:0.1em;text-transform:uppercase;color:#3a9fd6;font-family:'Outfit',sans-serif;white-space:nowrap">Made by</div>
        <div style="font-size:13px;font-weight:700;color:#f97316;font-family:'Outfit',sans-serif;white-space:nowrap">BatchForge Coding Solutions</div>
      </div>
    </div>
  </a>
</div>"""

_lock = threading.RLock()        # guards all sqlite access in this process
_report_lock = threading.Lock()
_dbs = {}


# --------------------------------------------------------------------------- storage

def db_path(label):
    return NODE["db"] if MODE == "node" else os.path.join(DATA, f"{label}.db")


def db_for(label):
    with _lock:
        if label not in _dbs:
            if MODE == "node":   # the logger owns this database; we only read it
                con = sqlite3.connect(NODE["db"], timeout=10, check_same_thread=False)
            else:
                con = open_db(db_path(label), check_same_thread=False)
                con.execute("CREATE UNIQUE INDEX IF NOT EXISTS samples_ts_uniq ON samples(ts)")
                con.execute("CREATE UNIQUE INDEX IF NOT EXISTS events_uniq ON events(ts, kind, detail)")
                con.commit()
            con.row_factory = sqlite3.Row
            _dbs[label] = con
        return _dbs[label]


def devices():
    if MODE == "node":
        return [NODE["label"]]
    return sorted(f[:-3] for f in os.listdir(DATA)
                  if f.endswith(".db") and LABEL_RE.match(f[:-3]))


def scalar(v):
    return v if v is None or isinstance(v, (int, float, str)) else str(v)


def ingest(data, remote):
    label = str(data.get("device", ""))
    if not LABEL_RE.match(label):
        raise ValueError("bad device label (letters, digits, - _ . only, max 40)")
    now = time.time()
    samples = [s for s in data.get("samples") or [] if isinstance(s, dict) and isinstance(s.get("ts"), (int, float))]
    events = [e for e in data.get("events") or [] if isinstance(e, dict) and isinstance(e.get("ts"), (int, float))]
    sent_at = data.get("sent_at")
    offset = (sent_at - now) if isinstance(sent_at, (int, float)) else None
    with _lock:
        con = db_for(label)
        cols = [r[1] for r in con.execute("PRAGMA table_info(samples)")]
        if samples:
            con.executemany(f"INSERT OR IGNORE INTO samples ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [[scalar(s.get(c)) for c in cols] for s in samples])
        if events:
            con.executemany("INSERT OR IGNORE INTO events VALUES (?,?,?)",
                            [(e["ts"], scalar(e.get("kind")), scalar(e.get("detail"))) for e in events])
        meta = {k: str(v)[:200] for k, v in (data.get("meta") or {}).items() if k in ("host", "os", "label")}
        meta.update({"hub_last_seen": str(now), "hub_remote": remote or ""})
        if offset is not None:
            meta["hub_clock_offset"] = f"{offset:.2f}"
        con.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", list(meta.items()))
        con.commit()
        hub_samples = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    return {"ok": True, "stored": len(samples), "events": len(events), "hub_samples": hub_samples,
            "clock_offset": None if offset is None else round(offset, 2)}


# --------------------------------------------------------------------------- reports

def active_devices(days=7):
    """Devices with a sample in the last `days` days (so a retired device can't blank the comparison)."""
    cut, out = time.time() - days * 86400, []
    with _lock:
        for d in devices():
            r = db_for(d).execute("SELECT MAX(ts) FROM samples").fetchone()[0]
            if r and r > cut:
                out.append(d)
    return out


def report(kind, label=None, chosen=None):
    os.makedirs(REPORTS, exist_ok=True)
    chosen = chosen or []
    name = ("compare-" + "_".join(chosen) if chosen else "compare") if kind == "compare" else f"device-{label}"
    out = os.path.join(REPORTS, f"{name}.html")
    csv = os.path.join(REPORTS, f"{name}.csv")
    fresh = lambda: os.path.exists(out) and time.time() - os.path.getmtime(out) < REPORT_TTL  # noqa: E731
    if fresh():
        return out
    with _report_lock:
        if fresh():
            return out
        if kind == "compare":
            dbs = [os.path.join(DATA, f"{d}.db") for d in (chosen or active_devices())]
            if len(dbs) < 2:
                raise RuntimeError("Need at least two devices with data from the last 7 days to compare "
                                   "(or pick devices: /report/compare?devices=a,b).")
            cmd = [python_exe(), os.path.join(HERE, "compare.py"), *dbs, "-o", out, "--csv", csv]
        else:
            cmd = [python_exe(), os.path.join(HERE, "analyze.py"), "-d", db_path(label), "-o", out, "--csv", csv]
        if form_on():  # mark user outage reports on the report's timelines
            rep_file = os.path.join(REPORTS, "user_reports.json")
            with open(rep_file, "w", encoding="utf-8") as f:
                json.dump(report_dicts(), f)
            cmd += ["--reports", rep_file]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=HERE,
                           creationflags=0x08000000 if os.name == "nt" else 0)  # no console window on Windows
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout)[-3000:])
    return out


def python_exe():
    """On Windows netwatch runs under pythonw.exe; use python.exe next to it for the report scripts."""
    exe = sys.executable
    if os.name == "nt" and os.path.basename(exe).lower() == "pythonw.exe":
        alt = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(alt):
            return alt
    return exe


def snapshot_bytes(label):
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        dst = sqlite3.connect(tmp)
        with _lock:
            db_for(label).backup(dst)
        dst.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        os.remove(tmp)


# --------------------------------------------------------------------------- dashboard

def ago(sec):
    if sec is None:
        return "never"
    return "just now" if sec < 15 else f"{an.fmt_dur(sec)} ago"


def device_card(label, now):
    with _lock:
        con = db_for(label)
        meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
        last = con.execute("SELECT * FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        recent = [dict(r) for r in con.execute("SELECT * FROM samples WHERE ts > ? ORDER BY ts", (now - 2 * 86400,))]
        events = [dict(r) for r in con.execute("SELECT * FROM events WHERE ts > ? ORDER BY ts", (now - 2 * 86400,))]
    e = an.esc
    if last is None:
        return f"<div class='card dev'><h2>{e(label)}</h2><p class='muted'>Connected, no samples yet.</p></div>"
    last = dict(last)
    age = now - last["ts"]
    seen = float(meta["hub_last_seen"]) if meta.get("hub_last_seen") else None
    offset = float(meta["hub_clock_offset"]) if meta.get("hub_clock_offset") else None

    if age > STALE:
        badge = ("stale", "NOT LOGGING" if MODE == "node" else "NOT REPORTING")
        note = (f"No data for {an.fmt_dur(age)}. Either the device is off, or its connection is down right now - "
                "it keeps logging locally and the gap fills in when it reconnects.")
    else:
        st = last["state"]
        badge = ("ok" if st == "OK" else "slow" if st == "SLOW" else "bad", an.STATE_INFO.get(st, (st,))[0].upper())
        note = ""

    medium = "Wi-Fi" if last.get("wifi") else ("Wired" if last.get("gateway") else "-")
    stats = [("Network", f"{medium}{' · ' + last['ssid'] if last.get('ssid') else ''}"),
             ("Gateway", an.ms(last.get("gw_ms"))),
             ("Internet", an.ms(min([x for x in (last.get("ext1_ms"), last.get("ext2_ms")) if x is not None],
                                    default=None))),
             ("DNS", an.ms(last.get("dns_ms")))]
    if last.get("signal") is not None:
        stats.append(("Signal", f"{last['signal']:.0f}{last.get('signal_unit') or ''}"))
    if last.get("bssid"):
        stats.append(("Access point", f"{last['bssid']}{' · ' + last['band'] if last.get('band') else ''}"))

    out24, down24 = 0, 0.0
    strips = ""
    if len(recent) >= 2:
        an.annotate(recent)
        outs, _ = an.find_outages(recent, events, 2)
        out24 = sum(1 for o in outs if o["start"] > now - 86400)
        down24 = sum(o["dur"] for o in outs if o["start"] > now - 86400)
        segs = an.timeline_segments(recent)
        days = sorted(segs)[-2:]
        marks = an.report_marks(report_dicts(since=now - 3 * 86400)) if form_on() else {}
        strips = "".join(f"<div class='tl-row'><span>{d:%a %b %d}</span>{an.strip(segs[d], marks.get(d))}</div>"
                         for d in days) + an.axis_row()
        if any(marks.get(d) for d in days):
            strips += f"<div class='legend' style='margin:8px 0 0'>{an.REPORT_KEY}</div>"

    clock = "-" if offset is None else f"{offset:+.1f}s"
    clock_warn = offset is not None and abs(offset) > 5
    grid = "".join(f"<div><span>{e(k)}</span><b>{e(v)}</b></div>" for k, v in stats)
    if MODE == "node":
        if age > STALE:
            note = (f"No new samples for {an.fmt_dur(age)}. The netwatch logger on this machine has stopped "
                    "(or the machine was asleep).")
        sub = f"{e(meta.get('host', ''))} · last sample {ago(age)} · hub: {e(node_hub_status(con_meta=meta))}"
    else:
        sub = (f"{e(meta.get('host', ''))} · last sample {ago(age)} · last upload {ago(now - seen if seen else None)}"
               f" · clock {'<b class=warn>' if clock_warn else ''}{clock}{'</b>' if clock_warn else ''}")
    return (f"<div class='card dev'><div class='head'><h2>{e(label)}</h2>"
            f"<span class='badge {badge[0]}'>{e(badge[1])}</span></div>"
            f"<p class='muted'>{sub}</p>"
            + (f"<p class='note'>{e(note)}</p>" if note else "")
            + (f"<p class='note'>This device's clock is off by {abs(offset):.0f}s - outages won't line up with the "
               "others. Turn on automatic time sync on it.</p>" if clock_warn and MODE == "hub" else "")
            + f"<div class='stats'>{grid}<div><span>Outages, last 24h</span><b>{out24} · {an.fmt_dur(down24)}</b></div></div>"
            f"<div class='scroll'><div style='min-width:560px'>{strips}</div></div>"
            f"<p class='links'><a href='/report/{e(label)}'>Full report</a> · <a href='/download/{e(label)}.db'>Download data</a></p>"
            "</div>")


DASH_CSS = """
.top{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}
.btn{display:inline-block;padding:8px 14px;border-radius:8px;background:var(--acc);color:#fff;text-decoration:none;font-weight:600}
.devs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,480px),1fr));gap:18px}
.dev .head{display:flex;justify-content:space-between;align-items:center;gap:10px}.dev h2{margin:0}
.badge{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:700;letter-spacing:.03em;color:#fff}
.badge.ok{background:var(--ok)}.badge.slow{background:var(--slow)}.badge.bad{background:var(--bad)}.badge.stale{background:#6b6b70}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:12px 0}
.stats span{display:block;font-size:12px;color:var(--mute)}.stats b{font-size:14px;word-break:break-all}
.note{background:var(--bg);border-left:3px solid var(--slow);padding:8px 10px;border-radius:0 6px 6px 0;font-size:13px}
.links a,a{color:var(--acc)}.warn{color:var(--bad)}
"""


def node_hub_status(con_meta):
    if not NODE.get("hub"):
        return "not used (standalone)"
    if "hub_cursor_samples" not in con_meta:
        return "nothing sent yet"
    with _lock:
        top = db_for(NODE["label"]).execute("SELECT MAX(rowid) FROM samples").fetchone()[0] or 0
    pend = top - int(con_meta["hub_cursor_samples"])
    return "up to date" if pend <= 15 else f"{pend} samples waiting to upload"


def node_events(limit=15):
    with _lock:
        rows = db_for(NODE["label"]).execute("SELECT ts, kind, detail FROM events ORDER BY rowid DESC LIMIT ?",
                                             (limit,)).fetchall()
    e = an.esc
    body = "".join(f"<tr><td>{an.lt(r['ts']):%b %d %H:%M:%S}</td><td>{e(r['kind'])}</td><td>{e(r['detail'])}</td></tr>"
                   for r in rows) or "<tr><td class='muted'>none yet</td><td></td><td></td></tr>"
    return (f"<div class='card'><h2>Recent events</h2><div class='scroll'><table>"
            f"<tr><th>When</th><th>Event</th><th>Detail</th></tr>{body}</table></div></div>")


def page(title, body):
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta http-equiv='refresh' content='{REFRESH}'><title>{an.esc(title)}</title><style>{an.CSS}{DASH_CSS}</style>"
            f"</head><body><main>{body}{FOOTER}</main></body></html>")


def about_page():
    back = "<p><a href='/'>← Back</a></p>"
    where = ("This is the <b>hub</b>: it collects data from every netwatch node that sends to it."
             if MODE == "hub" else "This is a <b>node</b>: it checks and logs its own connection.")
    body = f"""{back}<h1>About netwatch</h1><div class='sub'>version 2.0</div>
<div class='card'>{BADGE}
<p>netwatch keeps an eye on a network connection and records every drop, so you can see when it goes down
and what broke: the Wi-Fi, the IP address (DHCP), the local router, the internet link beyond it, or DNS.</p>
<p>{where}</p>
<p>It only tests its own connection, about the same kind of traffic a phone sends to check it's online.
It never scans the network or looks at anyone else's traffic.</p>
<p class='muted'>Source code, setup guide and updates: <a href='{REPO_URL}' target='_blank'>{REPO_URL}</a><br>
Licensed under the Apache License 2.0 · © 2026 BatchForge Coding Solutions</p></div>"""
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>About netwatch</title><style>{an.CSS}{DASH_CSS}</style></head><body><main>{body}</main></body></html>")


def node_dashboard():
    now = time.time()
    label = NODE["label"]
    head = (f"<div class='top'><div><h1>netwatch · {an.esc(label)}</h1><div class='sub'>this node · "
            f"updated {datetime.now():%b %d %H:%M:%S} · refreshes every {REFRESH}s</div></div></div>")
    return page(f"netwatch - {label}", head + f"<div class='devs'>{device_card(label, now)}</div>" + node_events())


def dashboard():
    if MODE == "node":
        return node_dashboard()
    now = time.time()
    devs = devices()
    cards = "".join(device_card(d, now) for d in devs) or (
        "<div class='card'><h2>No nodes yet</h2><p class='muted'>Set HUB_URL and HUB_TOKEN in a node's netwatch.conf "
        "and restart it. It shows up here after its first upload (within about a minute).</p></div>")
    act = active_devices()
    cmp_btn = (f"<div><a class='btn' href='/report/compare'>Compare devices</a><div class='sub' style='margin:6px 0 0'>"
               f"{an.esc(', '.join(act))}</div></div>" if len(act) >= 2 else "")
    return page("netwatch hub",
                f"<div class='top'><div><h1>netwatch hub</h1><div class='sub'>{len(devs)} node(s) · "
                f"updated {datetime.now():%b %d %H:%M:%S} · refreshes every {REFRESH}s</div></div>{cmp_btn}</div>"
                f"{reports_card() if form_on() else feature_off_card()}<div class='devs'>{cards}</div>")



# --------------------------------------------------------------------------- user outage reports

SETTINGS_FILE = os.path.join(DATA, "_settings.json")
UR_DB = os.path.join(DATA, "_user_reports.sqlite")   # not *.db, so it's never mistaken for a device
CSRF = secrets.token_hex(16)
SALT = os.environ.get("HUB_TOKEN", "") or secrets.token_hex(16)
_rate = {}
# Network choices on the form: the names you list (admin page, or OUTAGE_NETWORKS=a,b on first run) + these two.
BASE_NETS = [("wired", "Wired (Ethernet)"), ("unsure", "Not sure")]
LEGACY_NETS = {"ethernet": "Wired (Ethernet)"}
DEVICES = ["Phone", "Laptop", "Desktop computer", "Tablet", "Game console", "Smart TV / streaming stick", "Other"]
USES = ["Websites / browsing", "Video streaming", "Online gaming", "Video calls (Zoom, Teams...)",
        "School or work sites", "Email / messaging", "Everything", "Other"]
SYMPTOMS = ["Completely disconnected from Wi-Fi", "Connected, but no internet", "Very slow",
            "Kept dropping on and off", "Couldn't log in / register"]


def settings():
    default = {"form_enabled": OUTAGE_FORM_DEFAULT,
               "reports_open": os.environ.get("REPORTS_DEFAULT_OPEN", "1") != "0", "buildings": [],
               "networks": [n.strip()[:40] for n in os.environ.get("OUTAGE_NETWORKS", "").split(",") if n.strip()]}
    try:
        with open(SETTINGS_FILE) as f:
            default.update(json.load(f))
    except (OSError, ValueError):
        pass
    return default


def net_options(st=None):
    st = st or settings()
    return [(n, n) for n in st.get("networks", [])] + BASE_NETS


def net_name(k):
    return dict(net_options()).get(k) or LEGACY_NETS.get(k, k)


def form_on():
    """Is the outage report feature switched on? (hub only)"""
    return MODE == "hub" and bool(settings().get("form_enabled"))


def save_settings(st):
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, SETTINGS_FILE)


_ur = None


def ur_db():
    global _ur
    with _lock:
        if _ur is None:
            con = sqlite3.connect(UR_DB, timeout=10, check_same_thread=False)
            con.row_factory = sqlite3.Row
            con.execute("""CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY, submitted REAL, happened REAL, ongoing INTEGER,
                building TEXT, room TEXT, network TEXT, device TEXT, used_for TEXT, symptom TEXT,
                details TEXT, ip_hash TEXT)""")
            con.commit()
            _ur = con
        return _ur


def rate_ok(ip, limit=60, window=3600):
    # generous: a whole school or office can share a few public IPs. The honeypot + the on/off switch handle spam.
    now = time.time()
    hits = [t for t in _rate.get(ip, []) if now - t < window]
    if len(hits) >= limit:
        _rate[ip] = hits
        return False
    _rate[ip] = hits + [now]
    return True


def monitors_at(t, window=600):
    """What each monitoring device saw around time t: (label, verdict, detail)."""
    out = []
    with _lock:
        for d in devices():
            rows = db_for(d).execute("SELECT state, COUNT(*) FROM samples WHERE ts BETWEEN ? AND ? GROUP BY state",
                                     (t - window, t + window)).fetchall()
            if not rows:
                out.append((d, "nodata", "no data"))
                continue
            bad = [(r[0], r[1]) for r in rows if r[0] not in an.GOOD]
            if bad:
                top = max(bad, key=lambda x: x[1])[0]
                out.append((d, "down", an.STATE_INFO.get(top, (top,))[0]))
            else:
                slow = any(r[0] == "SLOW" for r in rows)
                out.append((d, "slow" if slow else "ok", "slow" if slow else "fine"))
    return out


PUB_CSS = """
:root{--bg:#f4f5f7;--card:#fff;--ink:#16181d;--mute:#626875;--line:#dfe2e7;--acc:#1d4ed8;--accink:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--card:#1b1e23;--ink:#eceef2;--mute:#9aa1ad;--line:#2c3038;--acc:#6d93ff;--accink:#0b0d10}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:640px;margin:0 auto;padding:28px 16px 60px}h1{font-size:26px;margin:0 0 6px}.lead{color:var(--mute);margin:0 0 22px}
form{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px}
fieldset{border:0;padding:0;margin:0 0 20px}legend,label.q{display:block;font-weight:650;margin-bottom:8px}
.row{display:grid;grid-template-columns:2fr 1fr;gap:12px}
input[type=text],input[type=datetime-local],select,textarea{width:100%;font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:11px 12px}
textarea{min-height:90px;resize:vertical}
.choices{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px}
.choices label{display:flex;gap:8px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:10px 12px;cursor:pointer;background:var(--bg)}
.choices input{accent-color:var(--acc)}.choices label:has(input:checked){border-color:var(--acc);outline:1px solid var(--acc)}
.hint{color:var(--mute);font-size:13px;margin-top:6px}button{font:inherit;font-weight:700;background:var(--acc);color:var(--accink);border:0;border-radius:10px;padding:13px 18px;width:100%;cursor:pointer}
.hp{position:absolute;left:-9999px}.err{background:#fde8e8;color:#8a1c1c;border-radius:10px;padding:10px 12px;margin-bottom:16px}
@media (prefers-color-scheme:dark){.err{background:#3a1717;color:#ffb4b4}}
#when-earlier{display:none;margin-top:10px}#when-earlier.on{display:block}
"""


def pub_page(title, body):
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{PUB_CSS}</style></head><body><main>{body}{FOOTER}</main></body></html>")


def radios(name, options, checked=None):
    return "<div class='choices'>" + "".join(
        f"<label><input type='radio' name='{name}' value='{html.escape(v)}' required"
        f"{' checked' if v == checked else ''}> {html.escape(lab)}</label>" for v, lab in options) + "</div>"


def outage_form(err="", vals=None):
    st = settings()
    if not st["reports_open"]:
        return pub_page("Outage reports", "<h1>Outage reports are closed</h1><p class='lead'>Reporting isn't open right "
                                          "now. Please check back later.</p>")
    v = vals or {}
    e = lambda k: html.escape(v.get(k, ""))  # noqa: E731
    blist = "".join(f"<option value='{html.escape(b)}'>" for b in st["buildings"])
    sel = lambda name, opts: (f"<select name='{name}' required><option value=''>Choose...</option>" +  # noqa: E731
                              "".join(f"<option{' selected' if v.get(name) == o else ''}>{html.escape(o)}</option>"
                                      for o in opts) + "</select>")
    body = f"""
<h1>Report a network outage</h1>
<p class='lead'>Had Wi-Fi or internet trouble? Tell us where and what happened. It takes a minute and
it's anonymous - please don't include your name. You can report it after the fact, too.</p>
{f"<div class='err'>{html.escape(err)}</div>" if err else ""}
<form method='post' action='/outage'>
  <input class='hp' type='text' name='website' tabindex='-1' autocomplete='off' aria-hidden='true'>
  <fieldset><legend>Where were you?</legend>
    <div class='row'>
      <div><input type='text' name='building' list='blds' placeholder='Building / place' maxlength='60' required value='{e("building")}'>
      <datalist id='blds'>{blist}</datalist></div>
      <div><input type='text' name='room' placeholder='Room / area' maxlength='20' required value='{e("room")}'></div>
    </div>
  </fieldset>
  <fieldset><legend>What were you connected to?</legend>{radios("network", net_options(st), v.get("network"))}</fieldset>
  <fieldset><legend>What happened?</legend>{radios("symptom", [(x, x) for x in SYMPTOMS], v.get("symptom"))}</fieldset>
  <fieldset><label class='q'>What device were you on?</label>{sel("device", DEVICES)}</fieldset>
  <fieldset><label class='q'>What were you trying to use?</label>{sel("using", USES)}</fieldset>
  <fieldset><legend>When?</legend>
    {radios("when", [("now", "Happening now"), ("earlier", "Earlier")], v.get("when", "now"))}
    <div id='when-earlier'><input type='datetime-local' name='happened' value='{e("happened")}'>
    <div class='hint'>Roughly when it started. Within the last 7 days.</div></div>
  </fieldset>
  <fieldset><label class='q' for='details'>Anything else? <span style='font-weight:400;color:var(--mute)'>(optional)</span></label>
    <textarea id='details' name='details' maxlength='1000' placeholder='e.g. lasted about 10 minutes, whole floor lost it'>{e("details")}</textarea></fieldset>
  <button type='submit'>Send report</button>
</form>
<script>
(function(){{var box=document.getElementById('when-earlier');
function upd(){{var c=document.querySelector('input[name=when]:checked');box.classList.toggle('on',!!c&&c.value==='earlier');}}
document.querySelectorAll('input[name=when]').forEach(function(r){{r.addEventListener('change',upd);}});upd();}})();
</script>"""
    return pub_page("Report a network outage", body)


def submit_outage(form, ip):
    g = lambda k, n=200: (form.get(k, [""])[0] or "").strip()[:n]  # noqa: E731
    vals = {k: g(k, 1000) for k in ("building", "room", "network", "symptom", "device", "using", "when", "happened", "details")}
    if not settings()["reports_open"]:
        return None, "Reporting is closed right now."
    if g("website"):
        return "ok", None  # honeypot filled: pretend success, store nothing
    if not vals["building"] or not vals["room"]:
        return vals, "Please enter where you were (place and room/area)."
    if vals["network"] not in {k for k, _ in net_options()}:
        return vals, "Please choose what you were connected to."
    if vals["symptom"] not in SYMPTOMS or vals["device"] not in DEVICES or vals["using"] not in USES:
        return vals, "Please answer each question."
    now = time.time()
    happened, ongoing = now, 1
    if vals["when"] == "earlier":
        try:
            happened = time.mktime(time.strptime(vals["happened"], "%Y-%m-%dT%H:%M"))
        except ValueError:
            return vals, "Please pick roughly when it happened."
        if not now - 7 * 86400 <= happened <= now + 300:
            return vals, "That time needs to be within the last 7 days."
        ongoing = 0
    if not rate_ok(ip):
        return None, "Too many reports from this connection - please try again in a while."
    with _lock:
        con = ur_db()
        con.execute("INSERT INTO reports (submitted, happened, ongoing, building, room, network, device, used_for, symptom,"
                    " details, ip_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (now, happened, ongoing, vals["building"][:60], vals["room"][:20], vals["network"], vals["device"],
                     vals["using"], vals["symptom"], vals["details"][:1000],
                     hashlib.sha256((SALT + ip).encode()).hexdigest()[:12]))
        con.commit()
    return "ok", None


def report_dicts(since=0):
    """User reports in the shape the timeline pins use (see analyze.load_reports)."""
    return [{"happened": r["happened"], "ongoing": r["ongoing"], "network": net_name(r["network"]),
             "where": ", ".join(x for x in (r["building"], r["room"]) if x), "symptom": r["symptom"]}
            for r in all_reports() if r["happened"] >= since]


def all_reports():
    with _lock:
        return [dict(r) for r in ur_db().execute("SELECT * FROM reports ORDER BY happened DESC")]


BTN = "style='border:0;cursor:pointer;font:inherit;font-weight:600'"
BTN_PLAIN = ("style='cursor:pointer;font:inherit;font-size:13px;background:none;border:1px solid var(--line);"
             "color:var(--mute);border-radius:8px;padding:6px 10px'")


def feature_form(label, plain=False):
    return (f"<form method='post' action='/admin/feature' style='margin:0'><input type='hidden' name='csrf' value='{CSRF}'>"
            f"<button class='{'' if plain else 'btn'}' {BTN_PLAIN if plain else BTN}>{label}</button></form>")


def feature_off_card():
    return ("<div class='card'><div class='top'><div><h2 style='margin:0'>User outage reports "
            "<span class='badge stale'>OFF</span></h2><p class='muted' style='margin:6px 0 0'>Turn this on to get a public "
            "page at /outage where people can report problems. Each report gets matched against what your nodes saw.</p>"
            f"</div>{feature_form('Turn on')}</div></div>")


def reports_card():
    st = settings()
    reps = all_reports()
    week = sum(1 for r in reps if r["happened"] > time.time() - 7 * 86400)
    state = "<span class='badge ok'>OPEN</span>" if st["reports_open"] else "<span class='badge stale'>CLOSED</span>"
    btn = "Close submissions" if st["reports_open"] else "Open submissions"
    return (f"<div class='card'><div class='top'><h2 style='margin:0'>User outage reports {state}</h2>"
            f"<div style='display:flex;gap:8px;align-items:center'>"
            f"<form method='post' action='/admin/toggle' style='margin:0'><input type='hidden' name='csrf' value='{CSRF}'>"
            f"<button class='btn' {BTN}>{btn}</button></form>{feature_form('Turn off feature', plain=True)}</div></div>"
            f"<p class='muted'>{len(reps)} total · {week} in the last 7 days · public form at <a href='/outage'>/outage</a> "
            f"(no password){'' if st['reports_open'] else ' - currently showing a closed notice'}</p>"
            "<p class='links'><a href='/admin/reports'>View reports</a> · <a href='/admin/reports.csv'>Download CSV</a></p>"
            "<p class='muted' style='font-size:12px'>Close submissions = the page stays up but shows a closed notice. "
            "Turn off feature = the page and this panel go away (saved reports are kept).</p></div>")


def reports_page():
    st, reps = settings(), all_reports()
    e = an.esc
    matched = 0
    rows = []
    for r in reps:
        mons = monitors_at(r["happened"])
        down = [m for m in mons if m[1] == "down"]
        if down:
            matched += 1
        mon_html = "<br>".join(f"<span class='m-{v}'>{e(lab)}: {e(det)}</span>" for lab, v, det in mons) or "-"
        net = net_name(r["network"])
        rows.append(
            f"<tr><td>{an.lt(r['happened']):%a %b %d %H:%M}{' <b>(live)</b>' if r['ongoing'] else ''}</td>"
            f"<td>{e(r['building'])}<br><span class='muted'>{e(r['room'])}</span></td><td>{e(net)}</td>"
            f"<td>{e(r['symptom'])}</td><td>{e(r['device'])}<br><span class='muted'>{e(r['used_for'])}</span></td>"
            f"<td style='white-space:normal;min-width:180px'>{e(r['details'])}</td><td>{mon_html}</td>"
            f"<td><form method='post' action='/admin/reports/delete' onsubmit=\"return confirm('Delete this report?')\">"
            f"<input type='hidden' name='csrf' value='{CSRF}'><input type='hidden' name='id' value='{r['id']}'>"
            f"<button class='del'>Delete</button></form></td></tr>")

    def tally(key, fmt=lambda x: x):
        c = defaultdict_count(reps, key)
        return "".join(f"<tr><td>{e(fmt(k))}</td><td class='num'>{n}</td></tr>" for k, n in c) or \
            "<tr><td class='muted'>none yet</td><td></td></tr>"

    summary = (f"<div class='kpis'><div class='kpi'><b>{len(reps)}</b><span>reports</span></div>"
               f"<div class='kpi'><b>{matched}</b><span>matched an outage your monitors saw (±10 min)</span></div></div>"
               "<div class='devs' style='grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr))'>"
               f"<div class='card'><h2>By place</h2><table>{tally('building')}</table></div>"
               f"<div class='card'><h2>By network</h2><table>{tally('network', net_name)}</table></div>"
               f"<div class='card'><h2>By problem</h2><table>{tally('symptom')}</table></div></div>")
    table = ("<div class='card'><h2>All reports</h2><p class='muted'>“What the monitors saw” checks every netwatch device "
             "10 minutes either side of the reported time. A report that lines up with a monitor outage is strong "
             "evidence; one that doesn't may be local to that person's room or device.</p><div class='scroll'><table>"
             "<tr><th>When</th><th>Where</th><th>Network</th><th>Problem</th><th>Device / using</th><th>Details</th>"
             f"<th>What the monitors saw</th><th></th></tr>{''.join(rows)}</table></div></div>")
    ta = ("style='width:100%;font:inherit;padding:8px;border-radius:8px;"
          "border:1px solid var(--line);background:var(--bg);color:var(--ink)'")
    bld = ("<div class='card'><h2>Form settings</h2>"
           f"<form method='post' action='/admin/settings'><input type='hidden' name='csrf' value='{CSRF}'>"
           "<h3>Network names</h3><p class='muted'>One per line, e.g. your Wi-Fi names. They're the choices for "
           "“What were you connected to?” (plus “Wired” and “Not sure”, which are always there).</p>"
           f"<textarea name='networks' rows='4' {ta}>{e(chr(10).join(st.get('networks', [])))}</textarea>"
           "<h3>Place suggestions</h3><p class='muted'>One per line, e.g. building names. They show up as "
           "suggestions in the form's place box (people can still type anything).</p>"
           f"<textarea name='buildings' rows='6' {ta}>{e(chr(10).join(st['buildings']))}</textarea>"
           "<p><button class='btn' style='border:0;cursor:pointer;font:inherit;font-weight:600'>Save</button></p></form></div>")
    css = (".m-down{color:var(--bad);font-weight:600}.m-ok{color:var(--ok)}.m-slow{color:var(--slow)}.m-nodata{color:var(--mute)}"
           "td{vertical-align:top}.del{font:inherit;font-size:12px;background:none;border:1px solid var(--line);color:var(--mute);"
           "border-radius:6px;padding:3px 8px;cursor:pointer}")
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Outage Reports</title><style>{an.CSS}{DASH_CSS}{css}</style></head><body><main>"
            f"<p><a href='/'>← Dashboard</a></p><h1>User outage reports</h1><div class='sub'>Submissions are "
            f"{'open' if st['reports_open'] else 'closed'} · form at /outage</div>"
            f"{reports_card()}{summary}{table}{bld}{FOOTER}</main></body></html>")


def defaultdict_count(reps, key):
    c = {}
    for r in reps:
        k = (r.get(key) or "").strip()
        k = k.title() if key == "building" else k
        c[k] = c.get(k, 0) + 1
    return sorted(c.items(), key=lambda kv: -kv[1])


def reports_csv():
    buf = io.StringIO()
    w = csvmod.writer(buf)
    w.writerow(["happened", "submitted", "ongoing", "building", "room", "network", "device", "using", "symptom",
                "details", "monitors_at_that_time"])
    for r in all_reports():
        mons = "; ".join(f"{l}: {d}" for l, _, d in monitors_at(r["happened"]))
        w.writerow([f"{an.lt(r['happened']):%Y-%m-%d %H:%M}", f"{an.lt(r['submitted']):%Y-%m-%d %H:%M}", r["ongoing"],
                    r["building"], r["room"], r["network"], r["device"], r["used_for"], r["symptom"], r["details"], mons])
    return buf.getvalue()


# --------------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "netwatch"

    def log_message(self, fmt, *args):
        if MODE == "node" or sys.stderr is None:   # node page: keep the logger's output clean
            return
        if "/healthz" not in (args[0] if args else ""):
            sys.stderr.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {self.client()} {fmt % args}\n")

    def client(self):
        return (self.headers.get("CF-Connecting-IP") or
                (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0])

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send(code, json.dumps(obj), "application/json")

    def dash_ok(self):
        if not DASH_PASS:
            return True
        want = "Basic " + base64.b64encode(f"{DASH_USER}:{DASH_PASS}".encode()).decode()
        if hmac.compare_digest(self.headers.get("Authorization", "").encode(), want.encode()):
            return True
        self.send(401, "Login required", extra={"WWW-Authenticate": f'Basic realm="netwatch {MODE}"'})
        return False

    def read_form(self, limit=20000):
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= limit:
            raise ValueError("form too large")
        return parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)

    def redirect(self, where):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        if MODE == "node":
            return self.send(405, "This page is read-only.", "text/plain")
        if (path == "/outage" or path.startswith("/admin/")) and path != "/admin/feature" and not form_on():
            return self.send(404, "Not found", "text/plain")
        if path == "/outage":
            try:
                form = self.read_form()
            except ValueError:
                return self.send(413, "Too large", "text/plain")
            vals, err = submit_outage(form, self.client())
            if err:
                return self.send(400, outage_form(err, vals if isinstance(vals, dict) else None))
            return self.send(200, pub_page("Thanks", "<h1>Thanks - report received</h1><p class='lead'>That helps us "
                                                     "find where and when the network is failing.</p>"
                                                     "<p><a href='/outage'>Report another</a></p>"))
        if path.startswith("/admin/"):
            if not self.dash_ok():
                return
            form = self.read_form()
            if not hmac.compare_digest((form.get("csrf", [""])[0]).encode(), CSRF.encode()):
                return self.send(403, "Expired page - go back, refresh, and try again.", "text/plain")
            st = settings()
            if path == "/admin/feature":
                st["form_enabled"] = not st.get("form_enabled")
                save_settings(st)
                return self.redirect("/")
            if path == "/admin/toggle":
                st["reports_open"] = not st["reports_open"]
                save_settings(st)
                return self.redirect(urlparse(self.headers.get("Referer") or "/").path or "/")
            if path == "/admin/settings":
                st["buildings"] = [b.strip()[:60] for b in form.get("buildings", [""])[0].splitlines() if b.strip()][:200]
                st["networks"] = [n.strip()[:40] for n in form.get("networks", [""])[0].splitlines() if n.strip()][:20]
                save_settings(st)
                return self.redirect("/admin/reports")
            if path == "/admin/reports/delete":
                with _lock:
                    ur_db().execute("DELETE FROM reports WHERE id = ?", (int(form.get("id", ["0"])[0] or 0),))
                    ur_db().commit()
                return self.redirect("/admin/reports")
            return self.send(404, "Not found", "text/plain")
        if path != "/api/ingest":
            return self.send_json(404, {"ok": False, "error": "not found"})
        if not TOKEN:
            return self.send_json(500, {"ok": False, "error": "HUB_TOKEN is not set on the hub"})
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
            return self.send_json(401, {"ok": False, "error": "bad token"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BODY:
                return self.send_json(413, {"ok": False, "error": "body too large or empty"})
            raw = self.rfile.read(n)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(MAX_BODY * 4)
            self.send_json(200, ingest(json.loads(raw), self.client()))
        except (ValueError, OSError, EOFError) as ex:
            self.send_json(400, {"ok": False, "error": str(ex)[:300]})
        except Exception as ex:  # keep the hub up no matter what a device sends
            self.send_json(500, {"ok": False, "error": f"{ex.__class__.__name__}: {str(ex)[:300]}"})

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if path == "/about":
            return self.send(200, about_page())
        if path == "/outage":
            if form_on():
                return self.send(200, outage_form())
            return self.send(404, "Not found", "text/plain")
        if not self.dash_ok():
            return
        try:
            if path == "/":
                return self.send(200, dashboard())
            if path.startswith("/admin/") and not form_on():
                return self.send(404, "Not found", "text/plain")
            if path == "/admin/reports":
                return self.send(200, reports_page())
            if path == "/admin/reports.csv":
                return self.send(200, reports_csv(), "text/csv; charset=utf-8",
                                 {"Content-Disposition": 'attachment; filename="outage-reports.csv"'})
            if path == "/report/compare" and MODE == "hub":
                q = urlparse(self.path).query
                want = re.search(r"(?:^|&)devices=([^&]*)", q)
                chosen = [d for d in unquote(want.group(1)).split(",") if d in devices()] if want else []
                with open(report("compare", chosen=sorted(set(chosen))), "rb") as f:
                    return self.send(200, f.read())
            m = re.fullmatch(r"/report/([A-Za-z0-9_.-]{1,40})", path)
            if m and m.group(1) in devices():
                with open(report("device", m.group(1)), "rb") as f:
                    return self.send(200, f.read())
            m = re.fullmatch(r"/download/([A-Za-z0-9_.-]{1,40})\.db", path)
            if m and m.group(1) in devices():
                return self.send(200, snapshot_bytes(m.group(1)), "application/octet-stream",
                                 {"Content-Disposition": f'attachment; filename="{m.group(1)}.db"'})
            self.send(404, "Not found", "text/plain")
        except Exception as ex:
            self.send(500, f"<pre>{html.escape(str(ex))}</pre>")


def start_node_page(db, label, port, user="admin", password="", hub=False, bind=None):
    """
    Serve one node's own page from inside netwatch.py (background thread).
    No password: only this computer can open it (127.0.0.1). With a password: anyone on the network who logs in.
    Returns the URL, or raises OSError (e.g. port already in use).
    """
    global MODE, REPORTS, DASH_USER, DASH_PASS, REFRESH
    MODE, REFRESH = "node", 10
    NODE.update(db=os.path.abspath(db), label=label, hub=bool(hub))
    REPORTS = os.path.join(os.path.dirname(NODE["db"]), "reports")
    DASH_USER, DASH_PASS = user or "admin", password or ""
    bind = bind or ("0.0.0.0" if DASH_PASS else "127.0.0.1")
    srv = ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="netwatch-web").start()
    return f"http://{'localhost' if bind == '127.0.0.1' else bind}:{port}"


def main():
    os.makedirs(DATA, exist_ok=True)
    if not TOKEN:
        print("WARNING: HUB_TOKEN is not set - uploads will be refused.", flush=True)
    if not DASH_PASS:
        print("WARNING: DASH_PASSWORD is not set - the dashboard is open to anyone who can reach it.", flush=True)
    print(f"netwatch hub on :{PORT}, data in {DATA}, outage reports {'on' if form_on() else 'off'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
