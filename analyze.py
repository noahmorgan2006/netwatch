#!/usr/bin/env python3
"""
analyze.py - turn a netwatch database into report.html + outages.csv
netwatch v2.0 - BatchForge Coding Solutions

    python analyze.py                          # reads netwatch.db
    python analyze.py -d office.db -o office.html
    python analyze.py --min-samples 3          # ignore drops shorter than 3 samples

No third-party packages needed.
"""

import argparse
import csv
import html
import json
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

FOOTER = ("<p class='muted' style='text-align:center;margin-top:28px;font-size:12px'>"
          "netwatch v2.0 · BatchForge Coding Solutions</p>")
GOOD = {"OK", "SLOW"}
STATE_INFO = {
    "WIFI_DISCONNECTED": ("Wi-Fi dropped",
        "Your machine lost its Wi-Fi association entirely. Points at the access point, the "
        "wireless controller, or authentication (802.1X / RADIUS) - or your own adapter/driver."),
    "NO_ROUTE": ("No IP / route",
        "The link was up but there was no IP address or default route. Usually DHCP trouble."),
    "LOCAL_DOWN": ("Gateway unreachable",
        "Couldn't reach the default gateway (first router). Problem is between you and it: "
        "access point, switch, or wireless controller."),
    "UPSTREAM_DOWN": ("Upstream down",
        "The gateway answered but nothing beyond it did. The local network was up; the path out "
        "(core, firewall, ISP uplink) was not."),
    "NO_INTERNET": ("No internet",
        "Nothing outside was reachable. Your gateway ignores pings, so this can't be split into "
        "local vs upstream."),
    "DNS_FAIL": ("DNS failure",
        "The internet was reachable by IP address but name lookups failed. Points at the DNS "
        "servers the network hands out (via DHCP)."),
    "CAPTIVE_PORTAL": ("Intercepted / portal",
        "Plain HTTP got an unexpected answer - a login / re-auth portal or filtering proxy "
        "grabbed it. If this is constant, rerun netwatch with --no-http."),
    "SLOW": ("Slow", "Connected, but internet latency was over the slow threshold."),
    "OK": ("OK", "Everything worked."),
}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# --------------------------------------------------------------------------- helpers

def fmt_dur(sec):
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    h, rem = divmod(sec, 3600)
    return f"{h}h {rem // 60:02d}m"


def lt(ts):
    return datetime.fromtimestamp(ts)


def esc(x):
    return "" if x is None else html.escape(str(x))


def pct(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p
    f = int(k)
    c = min(f + 1, len(v) - 1)
    return v[f] + (v[c] - v[f]) * (k - f)


def hour_label(h):
    h %= 24
    return f"{12 if h % 12 == 0 else h % 12} {'AM' if h < 12 else 'PM'}"


def ms(v):
    return "-" if v is None else f"{v:.0f} ms"


# --------------------------------------------------------------------------- load + annotate

def load(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    samples = [dict(r) for r in con.execute("SELECT * FROM samples ORDER BY ts")]
    events = [dict(r) for r in con.execute("SELECT * FROM events ORDER BY ts")]
    meta = {r[0]: r[1] for r in con.execute("SELECT key, value FROM meta")}
    con.close()
    return samples, events, meta


def annotate(samples):
    """Each sample covers the time until the next one, unless there's a gap (sleep/off)."""
    for i, s in enumerate(samples):
        iv = s.get("interval") or 5.0
        nxt = samples[i + 1]["ts"] if i + 1 < len(samples) else None
        if nxt is not None and 0 <= nxt - s["ts"] <= 3 * iv + 10:
            s["dur"], s["gap_after"] = nxt - s["ts"], False
        else:
            s["dur"], s["gap_after"] = iv, True
        s["bad"] = s["state"] not in GOOD
        ext = [x for x in (s["ext1_ms"], s["ext2_ms"]) if x is not None]
        s["ext"] = min(ext) if ext else None


def find_outages(samples, events, min_samples):
    roams = [e["ts"] for e in events if e["kind"] == "roam"]
    ipchg = [e["ts"] for e in events if e["kind"] == "ip_change"]
    outages, blips, i, n = [], 0, 0, len(samples)
    while i < n:
        if not samples[i]["bad"]:
            i += 1
            continue
        j = i
        while j + 1 < n and samples[j + 1]["bad"] and not samples[j]["gap_after"]:
            j += 1
        run = samples[i:j + 1]
        if len(run) < min_samples:
            blips += 1
        else:
            start = run[0]["ts"]
            dur = sum(s["dur"] for s in run)
            states = Counter(s["state"] for s in run)
            # context: good samples in the 2 minutes before, with no gap in between
            before = []
            k = i - 1
            while k >= 0 and start - samples[k]["ts"] <= 120 and not samples[k]["gap_after"]:
                if not samples[k]["bad"]:
                    before.append(samples[k])
                k -= 1
            last = before[0] if before else None
            sigs = [s["signal"] for s in before if s["signal"] is not None]
            after = samples[j + 1] if j + 1 < n and not samples[j]["gap_after"] else None
            outages.append({
                "start": start, "end": start + dur, "dur": dur,
                "state": states.most_common(1)[0][0], "states": dict(states),
                "ssid": last["ssid"] if last else None,
                "bssid": last["bssid"] if last else None,
                "signal": statistics.mean(sigs) if sigs else None,
                "signal_unit": last["signal_unit"] if last else None,
                "roam_before": any(0 <= start - t <= 60 for t in roams),
                "changed_ap": bool(last and after and last["bssid"] and after["bssid"]
                                   and last["bssid"] != after["bssid"]),
                "ip_changed": any(start - 5 <= t <= start + dur + 60 for t in ipchg),
                "cut_off": run[-1]["gap_after"],
                "ctx": last,
            })
        i = j + 1
    return outages, blips


# --------------------------------------------------------------------------- analysis

def analyze(samples, events, outages, blips):
    A = {}
    A["mon_total"] = sum(s["dur"] for s in samples)
    A["bad_total"] = sum(s["dur"] for s in samples if s["bad"])
    A["slow_total"] = sum(s["dur"] for s in samples if s["state"] == "SLOW")
    A["down_total"] = sum(o["dur"] for o in outages)
    A["blips"] = blips
    A["state_time"] = Counter()
    for o in outages:
        for st, cnt in o["states"].items():
            A["state_time"][st] += o["dur"] * cnt / sum(o["states"].values())
    A["state_count"] = Counter(o["state"] for o in outages)
    durs = [o["dur"] for o in outages]
    A["dur_median"] = statistics.median(durs) if durs else None
    A["dur_p90"] = pct(durs, 0.9)
    A["dur_max"] = max(durs) if durs else None

    # weekday x hour heatmap
    mon_cell, bad_cell, starts_cell = defaultdict(float), defaultdict(float), Counter()
    for s in samples:
        d = lt(s["ts"])
        k = (d.weekday(), d.hour)
        mon_cell[k] += s["dur"]
        if s["bad"]:
            bad_cell[k] += s["dur"]
    for o in outages:
        d = lt(o["start"])
        starts_cell[(d.weekday(), d.hour)] += 1
    A["mon_cell"], A["bad_cell"], A["starts_cell"] = mon_cell, bad_cell, starts_cell

    mon_hour, bad_hour = defaultdict(float), defaultdict(float)
    for (wd, h), v in mon_cell.items():
        mon_hour[h] += v
    for (wd, h), v in bad_cell.items():
        bad_hour[h] += v
    A["mon_hour"], A["bad_hour"] = mon_hour, bad_hour

    A["minute_buckets"] = Counter(lt(o["start"]).minute // 5 for o in outages)

    # per access point
    ap = defaultdict(lambda: {"mon": 0.0, "bad": 0.0, "sig": [], "ssid": None, "outages": 0})
    for s in samples:
        if s["bssid"]:
            a = ap[s["bssid"]]
            a["mon"] += s["dur"]
            a["ssid"] = s["ssid"]
            if s["signal"] is not None:
                a["sig"].append(s["signal"])
    for o in outages:
        if o["bssid"]:
            ap[o["bssid"]]["outages"] += 1
            ap[o["bssid"]]["bad"] += o["dur"]
    A["ap"] = ap
    A["infra"] = infra_breakdown(samples, outages)

    # daily latency / loss
    day = defaultdict(lambda: {"ext": [], "dns": [], "mon": 0.0, "bad": 0.0, "outages": 0})
    for s in samples:
        d = day[lt(s["ts"]).date()]
        d["mon"] += s["dur"]
        if s["bad"]:
            d["bad"] += s["dur"]
        if s["ext"] is not None:
            d["ext"].append(s["ext"])
        if s["dns_ms"] is not None:
            d["dns"].append(s["dns_ms"])
    for o in outages:
        day[lt(o["start"]).date()]["outages"] += 1
    A["day"] = day

    units = Counter(s["signal_unit"] for s in samples if s["signal"] is not None)
    A["sig_unit"] = units.most_common(1)[0][0] if units else None
    A["gw_ever"] = any(s["gw_ms"] is not None for s in samples)
    A["portal_share"] = (sum(s["dur"] for s in samples if s["state"] == "CAPTIVE_PORTAL")
                         / A["mon_total"]) if A["mon_total"] else 0
    return A



# --------------------------------------------------------------------------- infrastructure

INFRA_DIMS = [
    ("medium", "Connection type"), ("ssid", "Wi-Fi network (SSID)"), ("band", "Wi-Fi band"),
    ("bssid", "Access point (BSSID)"), ("gateway", "Gateway / subnet"),
    ("gw_mac", "Gateway hardware (MAC)"), ("dns_servers", "DNS servers"),
]


def infra_value(s, dim):
    if not s:
        return None
    if dim == "medium":
        return "Wi-Fi" if s.get("wifi") else ("Wired" if s.get("gateway") else None)
    return s.get(dim)


def infra_breakdown(samples, outages):
    """[(dim, title, rows)], rows = dicts per value: mon, outages, down, rate, sig."""
    result = []
    for dim, title in INFRA_DIMS:
        acc = defaultdict(lambda: {"mon": 0.0, "outages": 0, "down": 0.0, "sig": []})
        for s in samples:
            v = infra_value(s, dim)
            if v:
                acc[v]["mon"] += s["dur"]
                if s.get("signal") is not None:
                    acc[v]["sig"].append(s["signal"])
        for o in outages:
            v = infra_value(o.get("ctx"), dim)
            if v:
                acc[v]["outages"] += 1
                acc[v]["down"] += o["dur"]
        if not acc:
            continue
        rows = []
        for v, a in sorted(acc.items(), key=lambda kv: -kv[1]["mon"]):
            rows.append({"value": v, "mon": a["mon"], "outages": a["outages"], "down": a["down"],
                         "rate": a["outages"] / (a["mon"] / 3600) if a["mon"] else 0,
                         "sig": statistics.mean(a["sig"]) if a["sig"] else None})
        result.append((dim, title, rows))
    return result


def infra_findings(breakdown, min_mon=1800):
    """Is trouble concentrated on one AP / band / gateway / DNS server / connection type?"""
    F, compared = [], False
    for dim, title, rows in breakdown:
        rows = [r for r in rows if r["mon"] >= min_mon]
        if len(rows) < 2:
            continue
        compared = True
        for r in sorted(rows, key=lambda r: -r["rate"]):
            rest = [x for x in rows if x is not r]
            rest_out = sum(x["outages"] for x in rest)
            rest_mon = sum(x["mon"] for x in rest)
            rest_rate = rest_out / (rest_mon / 3600) if rest_mon else 0
            if rest_out == 0 and r["outages"] >= 3:
                F.append(("key", f"<b>Every outage happened on {esc(title.lower())} {esc(r['value'])}</b> - "
                                 f"none on the others ({fmt_dur(rest_mon)} of time on them combined)."))
                break
            if r["outages"] >= 2 and rest_rate > 0 and r["rate"] >= 3 * rest_rate:
                F.append(("key", f"<b>{esc(title)} {esc(r['value'])}</b> had {r['rate']:.2f} outages/hour vs "
                                 f"{rest_rate:.2f} on the others - trouble is concentrated there."))
                break
    if compared and not F:
        F.append(("info", "No single access point, band, gateway or DNS server stands out - outages are spread "
                          "across the infrastructure you were on."))
    return F


def findings(samples, outages, A):
    F = []
    n = len(outages)
    if A["mon_total"] < 6 * 3600:
        F.append(("note", f"Only {fmt_dur(A['mon_total'])} of data so far. Patterns get trustworthy "
                          "after several days that include both busy evenings and quiet mornings."))
    if n == 0:
        F.append(("good", "No outages recorded in the monitored time."))
        return F

    # dominant failure type
    top_state, top_time = A["state_time"].most_common(1)[0]
    share = top_time / A["down_total"] if A["down_total"] else 0
    label, expl = STATE_INFO.get(top_state, (top_state, ""))
    F.append(("key", f"<b>{share:.0%} of downtime was “{label}”.</b> {expl}"))
    if not A["gw_ever"]:
        F.append(("note", "Your gateway never answered a ping, so local vs. upstream failures can't "
                          "be separated - they show up as “No internet”. This is common on large or managed Wi-Fi networks."))
    if A["portal_share"] > 0.5:
        F.append(("note", "Most samples look “intercepted” - this network likely proxies or filters plain HTTP. "
                          "Rerun netwatch with --no-http for cleaner results."))

    # time-of-day concentration (best 4-hour window)
    if n >= 3 and A["bad_total"] > 0:
        best = None
        for h in range(24):
            hrs = [(h + k) % 24 for k in range(4)]
            bs = sum(A["bad_hour"][x] for x in hrs) / A["bad_total"]
            ms_ = sum(A["mon_hour"][x] for x in hrs) / A["mon_total"]
            if ms_ > 0 and (best is None or bs / ms_ > best[0]):
                best = (bs / ms_, h, bs, ms_)
        ratio, h, bs, ms_ = best
        if ratio >= 1.8 and bs >= 0.35:
            F.append(("key", f"<b>{bs:.0%} of downtime fell between {hour_label(h)} and "
                             f"{hour_label(h + 4)}</b>, which is only {ms_:.0%} of the time monitored. "
                             "A time-of-day pattern like this usually means congestion/load "
                             "(e.g. an evening peak when everyone is online) or a scheduled job."))
        else:
            F.append(("info", "Outages are spread fairly evenly across the day - no strong "
                              "time-of-day pattern so far."))

    # minute-of-hour clustering (scheduled jobs, lease timers)
    if n >= 4:
        b, c = A["minute_buckets"].most_common(1)[0]
        if c >= 3 and c >= 3 * n / 12:
            F.append(("key", f"<b>{c} of {n} outages started between :{b * 5:02d} and :{b * 5 + 4:02d} "
                             "past the hour.</b> Clustering on the clock suggests something scheduled "
                             "(config pushes, backups, controller tasks)."))

    # periodicity
    starts = sorted(o["start"] for o in outages)
    gaps = [(b - a) / 60 for a, b in zip(starts, starts[1:]) if 2 <= (b - a) / 60 <= 24 * 60]
    if len(gaps) >= 4:
        best = None
        for p in sorted(set(round(g) for g in gaps)):
            tol = max(1.0, p * 0.04)
            cnt = sum(1 for g in gaps if abs(g - p) <= tol)
            if best is None or cnt > best[1]:
                best = (p, cnt)
        p, cnt = best
        if cnt >= 3 and cnt / len(gaps) >= 0.3:
            F.append(("key", f"<b>Outages tend to recur about every {fmt_dur(p * 60)}</b> "
                             f"({cnt} of {len(gaps)} gaps). A fixed rhythm points at a timer - DHCP "
                             "lease renewal, re-authentication, or a key rotation."))

    # DHCP / IP churn
    ipc = sum(1 for o in outages if o["ip_changed"])
    if ipc >= 2 and ipc / n >= 0.3:
        F.append(("key", f"Your IP address changed during or right after {ipc} of {n} outages - "
                         "worth mentioning to whoever runs the network as a DHCP clue."))

    F.extend(infra_findings(A["infra"]))
    roamish = sum(1 for o in outages if o["roam_before"] or o["changed_ap"])
    if n >= 3 and roamish / n >= 0.4:
        F.append(("key", f"{roamish} of {n} outages involved switching access points (just before, or "
                         "reconnecting to a different one). Points at roaming / AP handoff problems."))

    # signal strength
    unit = A["sig_unit"]
    if unit:
        allsig = [s["signal"] for s in samples if s["signal"] is not None and not s["bad"]
                  and s["signal_unit"] == unit]
        pre = [o["signal"] for o in outages if o["signal"] is not None and o["signal_unit"] == unit]
        if len(pre) >= 3 and allsig:
            a, b = statistics.mean(allsig), statistics.mean(pre)
            big, small = (6, 3) if unit == "dBm" else (15, 5)
            if a - b >= big:
                F.append(("key", f"Signal right before outages averaged {b:.0f}{unit} vs {a:.0f}{unit} "
                                 "normally - weak coverage is likely part of the story."))
            elif abs(a - b) < small:
                F.append(("info", f"Signal before outages ({b:.0f}{unit}) was the same as normal "
                                  f"({a:.0f}{unit}), so this isn't just weak coverage at your spot."))
    return F


# --------------------------------------------------------------------------- rendering

def timeline_segments(samples):
    """{date: [(left%, width%, cat)]} for drawing day strips."""
    runs, cur = [], None
    for s in samples:
        cat = "bad" if s["bad"] else ("slow" if s["state"] == "SLOW" else "ok")
        st, en = s["ts"], s["ts"] + s["dur"]
        if cur and cur[2] == cat and abs(cur[1] - st) < 1:
            cur[1] = en
        else:
            if cur:
                runs.append(cur)
            cur = [st, en, cat]
        if s["gap_after"]:
            runs.append(cur)
            cur = None
    if cur:
        runs.append(cur)
    by_day = defaultdict(list)
    for st, en, cat in runs:
        while en - st > 0.01:
            d0 = lt(st).replace(hour=0, minute=0, second=0, microsecond=0)
            end = min(en, (d0 + timedelta(days=1)).timestamp())
            by_day[d0.date()].append(((st - d0.timestamp()) / 864, (end - st) / 864, cat))
            st = end
    return by_day


def strip(segs, marks=None):
    order = {"ok": 0, "slow": 1, "bad": 2}
    out = []
    for left, width, cat in sorted(segs, key=lambda x: order[x[2]]):
        if cat != "ok":
            width = max(width, 0.25)
        out.append(f'<i class="{cat}" style="left:{left:.3f}%;width:{width:.3f}%"></i>')
    bar = f'<div class="tl">{"".join(out)}</div>'
    return f'<div class="tlw">{bar}{pins(marks)}</div>' if marks else bar


# --- user outage reports (from the hub's public form), drawn as pins on the timelines

def load_reports(path):
    """JSON list of {happened, ongoing, where, network, symptom}. Missing/bad file = no reports."""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return [r for r in json.load(f) if isinstance(r.get("happened"), (int, float))]
    except (OSError, ValueError, AttributeError):
        return []


def report_title(r):
    when = f"{lt(r['happened']):%a %b %d %H:%M}"
    when += " (reported live)" if r.get("ongoing") else " (approx. time, reported later)"
    return " · ".join(str(x) for x in ("User report " + when, r.get("where"), r.get("network"), r.get("symptom")) if x)


def report_marks(reports):
    """{date: [(left%, hover text)]}"""
    out = defaultdict(list)
    for r in reports:
        d0 = lt(r["happened"]).replace(hour=0, minute=0, second=0, microsecond=0)
        out[d0.date()].append(((r["happened"] - d0.timestamp()) / 864, report_title(r)))
    return out


def pins(marks):
    return "".join(f'<i class="pin" style="left:{left:.3f}%" title="{esc(t)}"></i>' for left, t in marks or [])


REPORT_KEY = "<span><i class='pinkey'></i>User outage report (hover for details)</span>"


def axis_row():
    ticks = "".join(f'<b style="left:{h / 24 * 100:.2f}%">{hour_label(h)}</b>' for h in range(0, 24, 3))
    return f'<div class="tl-row"><span></span><div class="tl-axis">{ticks}</div></div>'


def timeline(samples, max_days=31, marks=None):
    by_day = timeline_segments(samples)
    marks = marks or {}
    rows = [f'<div class="tl-row"><span>{d:%a %b %d}</span>{strip(by_day[d], marks.get(d))}</div>'
            for d in sorted(by_day)[-max_days:]]
    return "".join(rows) + axis_row()


def heatmap(A):
    rates = [A["bad_cell"][k] / v for k, v in A["mon_cell"].items() if v >= 600]
    top = max(rates) if rates and max(rates) > 0 else 1
    out = ['<table class="heat"><tr><th></th>' +
           "".join(f"<th>{h}</th>" for h in range(24)) + "</tr>"]
    for wd in range(7):
        cells = []
        for h in range(24):
            mon = A["mon_cell"].get((wd, h), 0)
            bad = A["bad_cell"].get((wd, h), 0)
            nst = A["starts_cell"].get((wd, h), 0)
            tip = f"{DAYS[wd]} {hour_label(h)}: {fmt_dur(bad)} down of {fmt_dur(mon)} monitored, {nst} outage(s)"
            if mon < 600:
                cells.append(f'<td class="nodata" title="{esc(tip)}"></td>')
            else:
                r = bad / mon
                alpha = 0 if r == 0 else 0.15 + 0.85 * min(1, r / top)
                txt = f"{r * 100:.0f}" if r >= 0.005 else ""
                cells.append(f'<td style="background:rgba(220,38,38,{alpha:.2f})" title="{esc(tip)}">{txt}</td>')
        out.append(f"<tr><th>{DAYS[wd]}</th>{''.join(cells)}</tr>")
    out.append("</table>")
    return "".join(out)


def it_summary(samples, outages, A, meta):
    first, last = lt(samples[0]["ts"]), lt(samples[-1]["ts"])
    lines = [
        f"Monitoring period: {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} "
        f"({fmt_dur(A['mon_total'])} actually monitored)",
        f"Device: {meta.get('host', '?')} ({meta.get('os', '?')})",
        f"Outages: {len(outages)}, total {fmt_dur(A['down_total'])}; "
        f"median {fmt_dur(A['dur_median'] or 0)}, longest {fmt_dur(A['dur_max'] or 0)}",
    ]
    ssids = Counter(s["ssid"] for s in samples if s["ssid"])
    if ssids:
        lines.append(f"Network (SSID): {ssids.most_common(1)[0][0]}")
    if A["state_time"]:
        parts = [f"{STATE_INFO.get(k, (k,))[0]} {v / A['down_total']:.0%}"
                 for k, v in A["state_time"].most_common(4)]
        lines.append("Failure types by downtime: " + ", ".join(parts))
    worst = sorted(((k, v) for k, v in A["ap"].items() if v["outages"]),
                   key=lambda kv: -kv[1]["outages"])[:3]
    if worst:
        lines.append("Access points (BSSID) with most outages: " +
                     ", ".join(f"{b} ({v['outages']})" for b, v in worst))
    lines.append("Recent outages (start, duration, type):")
    for o in outages[-10:]:
        lines.append(f"  {lt(o['start']):%Y-%m-%d %H:%M:%S}  {fmt_dur(o['dur']):>8}  "
                     f"{STATE_INFO.get(o['state'], (o['state'],))[0]}"
                     + (f"  AP {o['bssid']}" if o["bssid"] else ""))
    return "\n".join(lines)


def infra_card(breakdown, unit, note="Outages are attributed to whatever you were connected to right before each one."):
    parts = ["<div class='card'><h2>Which infrastructure the outages happened on</h2>"
             f"<p class='muted'>{esc(note)} If one row has a much higher rate than its neighbours, the problem "
             "is probably tied to that piece of infrastructure.</p>"]
    for dim, title, rows in breakdown:
        trs = []
        for r in rows[:15]:
            sig = f"{r['sig']:.0f}{unit or ''}" if r["sig"] is not None else "-"
            trs.append(f"<tr><td>{esc(r['value'])}</td><td class='num'>{fmt_dur(r['mon'])}</td>"
                       f"<td class='num'>{r['outages']}</td><td class='num'>{r['rate']:.2f}</td>"
                       f"<td class='num'>{fmt_dur(r['down'])}</td><td class='num'>{sig}</td></tr>")
        parts.append(f"<h3>{esc(title)}</h3><div class='scroll'><table><tr><th>Value</th><th class='num'>Time on it</th>"
                     "<th class='num'>Outages</th><th class='num'>Per hour</th><th class='num'>Downtime</th>"
                     f"<th class='num'>Avg signal</th></tr>{''.join(trs)}</table></div>")
    parts.append("</div>")
    return "".join(parts)


CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1c1c1e;--mute:#6b6b70;--line:#e3e3e0;--ok:#22a06b;--slow:#e2a400;--bad:#dc2626;--off:#ececea;--acc:#2563eb;--rep:#7c3aed}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1d1d20;--ink:#ececee;--mute:#9a9aa2;--line:#2e2e33;--off:#26262a;--acc:#7aa2ff;--rep:#b197fc}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:28px 16px 60px}h1{font-size:26px;margin:0 0 4px}h2{font-size:17px;margin:0 0 12px}
.sub{color:var(--mute);margin-bottom:22px}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}.kpi b{display:block;font-size:24px}.kpi span{color:var(--mute);font-size:13px}
ul.find{margin:0;padding:0;list-style:none}ul.find li{padding:10px 12px;border-left:3px solid var(--line);margin-bottom:8px;background:var(--bg);border-radius:0 8px 8px 0}
ul.find li.key{border-color:var(--bad)}ul.find li.good{border-color:var(--ok)}ul.find li.info{border-color:var(--acc)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{color:var(--mute);font-weight:600}td.num,th.num{text-align:right}
table.heat{width:auto}table.heat td{width:28px;height:24px;padding:0;text-align:center;font-size:10px;border:1px solid var(--card);background:var(--bg)}
table.heat td.nodata{background:repeating-linear-gradient(45deg,var(--off),var(--off) 3px,transparent 3px,transparent 6px)}table.heat th{font-size:11px;padding:2px 4px;text-align:center}
.tl-row{display:flex;align-items:center;gap:10px;margin-bottom:4px}.tl-row>span{width:90px;flex:none;font-size:12px;color:var(--mute)}
.tl{position:relative;flex:1;height:16px;background:var(--off);border-radius:4px;overflow:hidden}.tl i{position:absolute;top:0;bottom:0}
.tl i.ok{background:var(--ok);opacity:.55}.tl i.slow{background:var(--slow)}.tl i.bad{background:var(--bad)}
.tl-axis{position:relative;flex:1;height:16px}.tl-axis b{position:absolute;font-size:10px;font-weight:400;color:var(--mute);transform:translateX(-50%)}
.tlw{position:relative;flex:1;margin-top:13px}.tlw .tl{width:100%}
.tl i.pin,.tlw i.pin{position:absolute;top:-5px;bottom:-5px;width:3px;margin-left:-1.5px;background:var(--rep);border-radius:2px;cursor:help;z-index:2}
.tlw i.pin::before{content:"";position:absolute;top:-6px;left:-3.5px;width:10px;height:10px;border-radius:50%;background:var(--rep);box-shadow:0 0 0 2px var(--card)}
.tl.rep-lane{background:transparent;border:1px dashed var(--line);overflow:visible}
.legend i.pinkey{width:10px;height:10px;border-radius:50%;background:var(--rep)}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--mute);margin-bottom:10px}.legend i{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:-2px;margin-right:4px}
pre{white-space:pre-wrap;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:12px;font-size:12.5px}
.types td:first-child{font-weight:600}h3{font-size:14px;margin:16px 0 6px}.muted{color:var(--mute);font-size:13px}
"""


def render(samples, events, meta, outages, A, F, args):
    marks = report_marks(load_reports(getattr(args, "reports", None)))
    first, last = lt(samples[0]["ts"]), lt(samples[-1]["ts"])
    up = 1 - A["bad_total"] / A["mon_total"] if A["mon_total"] else 1
    P = [f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>Network Outage Report</title><style>{CSS}</style></head><body><main>",
         "<h1>Network outage report</h1>",
         f"<div class='sub'>{first:%b %d, %Y %H:%M} → {last:%b %d, %Y %H:%M} · {esc(meta.get('host', ''))} · "
         f"outage = {args.min_samples}+ consecutive failed samples</div>",
         "<div class='kpis'>",
         f"<div class='kpi'><b>{up:.2%}</b><span>uptime while monitored</span></div>",
         f"<div class='kpi'><b>{len(outages)}</b><span>outages ({A['blips']} shorter blips)</span></div>",
         f"<div class='kpi'><b>{fmt_dur(A['down_total'])}</b><span>total downtime</span></div>",
         f"<div class='kpi'><b>{fmt_dur(A['dur_median'] or 0)}</b><span>median outage · max {fmt_dur(A['dur_max'] or 0)}</span></div>",
         f"<div class='kpi'><b>{fmt_dur(A['mon_total'])}</b><span>time actually monitored</span></div>",
         "</div>"]

    P.append("<div class='card'><h2>What stands out</h2><ul class='find'>" +
             "".join(f"<li class='{c}'>{t}</li>" for c, t in F) + "</ul></div>")

    P.append("<div class='card'><h2>Daily timeline</h2><div class='legend'>"
             "<span><i style='background:var(--ok);opacity:.55'></i>OK</span>"
             "<span><i style='background:var(--slow)'></i>Slow</span>"
             "<span><i style='background:var(--bad)'></i>Down</span>"
             "<span><i style='background:var(--off)'></i>Not monitoring</span>"
             f"{REPORT_KEY if marks else ''}</div>"
             f"<div class='scroll'><div style='min-width:640px'>{timeline(samples, marks=marks)}</div></div></div>")

    P.append("<div class='card'><h2>When it goes down (% of monitored time down)</h2>"
             "<p class='muted'>Normalized by how long you were actually monitoring each slot, so a laptop that's "
             "only on at night doesn't fake a pattern. Hatched = under 10 min of data. Hover for details.</p>"
             f"<div class='scroll'>{heatmap(A)}</div></div>")

    if A["state_time"]:
        rows = "".join(
            f"<tr><td>{esc(STATE_INFO.get(k, (k, ''))[0])}</td><td class='num'>{A['state_count'].get(k, 0)}</td>"
            f"<td class='num'>{fmt_dur(v)}</td><td style='white-space:normal'>{esc(STATE_INFO.get(k, ('', ''))[1])}</td></tr>"
            for k, v in A["state_time"].most_common())
        P.append("<div class='card'><h2>Failure types</h2><div class='scroll'><table class='types'>"
                 "<tr><th>Type</th><th class='num'>Outages</th><th class='num'>Downtime</th><th>What it points at</th></tr>"
                 f"{rows}</table></div></div>")

    if A["infra"]:
        P.append(infra_card(A["infra"], A["sig_unit"]))

    rows = []
    for d in sorted(A["day"])[-31:]:
        v = A["day"][d]
        rows.append(f"<tr><td>{d:%a %b %d}</td><td class='num'>{fmt_dur(v['mon'])}</td><td class='num'>{v['outages']}</td>"
                    f"<td class='num'>{(v['bad'] / v['mon'] if v['mon'] else 0):.2%}</td>"
                    f"<td class='num'>{ms(pct(v['ext'], .5))}</td><td class='num'>{ms(pct(v['ext'], .95))}</td>"
                    f"<td class='num'>{ms(pct(v['dns'], .5))}</td></tr>")
    P.append("<div class='card'><h2>Per day</h2><div class='scroll'><table><tr><th>Day</th><th class='num'>Monitored</th>"
             "<th class='num'>Outages</th><th class='num'>Down</th><th class='num'>Internet median</th>"
             "<th class='num'>Internet p95</th><th class='num'>DNS median</th></tr>"
             f"{''.join(rows)}</table></div></div>")

    if outages:
        rows = []
        for o in reversed(outages[-200:]):
            flags = ", ".join(x for x, on in (("roamed just before", o["roam_before"]),
                                              ("came back on different AP", o["changed_ap"]),
                                              ("IP changed", o["ip_changed"]),
                                              ("monitor stopped mid-outage", o["cut_off"])) if on)
            sig = f"{o['signal']:.0f}{o['signal_unit'] or ''}" if o["signal"] is not None else "-"
            rows.append(f"<tr><td>{lt(o['start']):%a %b %d %H:%M:%S}</td><td class='num'>{fmt_dur(o['dur'])}</td>"
                        f"<td>{esc(STATE_INFO.get(o['state'], (o['state'],))[0])}</td><td>{esc(o['bssid'] or '-')}</td>"
                        f"<td class='num'>{sig}</td><td>{esc(flags)}</td></tr>")
        P.append(f"<div class='card'><h2>Outage log (newest first{', last 200' if len(outages) > 200 else ''})</h2>"
                 "<div class='scroll'><table><tr><th>Start</th><th class='num'>Length</th><th>Type</th><th>AP before</th>"
                 f"<th class='num'>Signal before</th><th>Notes</th></tr>{''.join(rows)}</table></div></div>")

    P.append("<div class='card'><h2>Summary to send to the network admins</h2>"
             "<p class='muted'>Copy this into a ticket. Specific times + AP BSSIDs are what lets them match it against their own logs.</p>"
             f"<pre>{esc(it_summary(samples, outages, A, meta))}</pre></div>")
    P.append(FOOTER + "</main></body></html>")
    return "".join(P)


def write_csv(path, outages):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["start", "end", "duration_s", "type", "state_breakdown", "ssid", "bssid",
                    "signal_before", "signal_unit", "roamed_before", "changed_ap", "ip_changed", "cut_off"])
        for o in outages:
            w.writerow([f"{lt(o['start']):%Y-%m-%d %H:%M:%S}", f"{lt(o['end']):%Y-%m-%d %H:%M:%S}",
                        round(o["dur"]), o["state"], ";".join(f"{k}:{v}" for k, v in o["states"].items()),
                        o["ssid"] or "", o["bssid"] or "",
                        "" if o["signal"] is None else round(o["signal"]), o["signal_unit"] or "",
                        int(o["roam_before"]), int(o["changed_ap"]), int(o["ip_changed"]), int(o["cut_off"])])


def main():
    ap = argparse.ArgumentParser(description="Build an outage pattern report from netwatch data.")
    ap.add_argument("-d", "--db", default="netwatch.db")
    ap.add_argument("-o", "--out", default="report.html")
    ap.add_argument("--csv", default="outages.csv")
    ap.add_argument("--min-samples", type=int, default=2,
                    help="consecutive failed samples that count as an outage (default 2)")
    ap.add_argument("--reports", help="JSON file of user outage reports to mark on the timeline (the hub passes this)")
    args = ap.parse_args()

    samples, events, meta = load(args.db)
    if len(samples) < 2:
        sys.exit("Not enough data yet - let netwatch.py run for a while first.")
    annotate(samples)
    outages, blips = find_outages(samples, events, args.min_samples)
    A = analyze(samples, events, outages, blips)
    F = findings(samples, outages, A)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(render(samples, events, meta, outages, A, F, args))
    write_csv(args.csv, outages)

    print(f"{len(samples)} samples, {fmt_dur(A['mon_total'])} monitored, "
          f"{len(outages)} outages ({fmt_dur(A['down_total'])} down), {blips} blips")
    for _, text in F:
        print(" -", html.unescape(text.replace("<b>", "").replace("</b>", "")))
    print(f"Wrote {args.out} and {args.csv}")


if __name__ == "__main__":
    main()
