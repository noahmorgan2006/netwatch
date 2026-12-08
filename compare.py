#!/usr/bin/env python3
"""
netwatch v2.0 - BatchForge Coding Solutions

compare.py - line up two (or more) netwatch logs to see whether outages hit
every device at once (shared infrastructure) or only one of them
(that device's path: the Wi-Fi, one access point, a wall jack...).

    python compare.py pi-wifi.db pi-guest.db desktop.db
    python compare.py pi-wifi.db desktop.db -o compare.html --tolerance 30

Keep this file next to analyze.py - it reuses its parsing and charts.
"""

import argparse
import bisect
import csv
import html
import os
import statistics
import sys
from collections import Counter, defaultdict

import analyze as an

STATE_LABEL = {k: v[0] for k, v in an.STATE_INFO.items()}


# --------------------------------------------------------------------------- intervals

def merge(intervals, slack=1.0):
    out = []
    for st, en in sorted(intervals):
        if out and st <= out[-1][1] + slack:
            out[-1][1] = max(out[-1][1], en)
        else:
            out.append([st, en])
    return out


def intersect(a, b):
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        st, en = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if st < en:
            out.append([st, en])
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def covers(iv, t):
    k = bisect.bisect_right([x[0] for x in iv], t) - 1
    return k >= 0 and iv[k][0] <= t <= iv[k][1]


def overlaps(iv, st, en):
    """Return the intervals in iv that overlap [st, en]."""
    k = max(0, bisect.bisect_right([x[0] for x in iv], st) - 1)
    hits = []
    while k < len(iv) and iv[k][0] <= en:
        if iv[k][1] >= st:
            hits.append(iv[k])
        k += 1
    return hits


def total(iv):
    return sum(en - st for st, en in iv)


# --------------------------------------------------------------------------- devices

class Device:
    def __init__(self, path, min_samples):
        if not os.path.exists(path):
            sys.exit(f"{path} not found")
        self.path = path
        self.samples, self.events, self.meta = an.load(path)
        if len(self.samples) < 2:
            sys.exit(f"{path}: not enough data yet")
        an.annotate(self.samples)
        self.outages, self.blips = an.find_outages(self.samples, self.events, min_samples)
        self.label = self.meta.get("label") or os.path.splitext(os.path.basename(path))[0]
        mon = sum(s["dur"] for s in self.samples)
        wifi = sum(s["dur"] for s in self.samples if s.get("wifi"))
        self.medium = "Wi-Fi" if wifi > mon / 2 else "wired"
        ssids = Counter(s["ssid"] for s in self.samples if s.get("ssid"))
        self.ssid = ssids.most_common(1)[0][0] if ssids else None
        self.coverage = merge([(s["ts"], s["ts"] + s["dur"]) for s in self.samples])
        self.bad = merge([(s["ts"], s["ts"] + s["dur"]) for s in self.samples if s["bad"]])
        # sample lookup for "what state was this device in at time t"
        self._ts = [s["ts"] for s in self.samples]

    def states_between(self, st, en):
        i = max(0, bisect.bisect_left(self._ts, st) - 1)
        c = Counter()
        while i < len(self.samples) and self.samples[i]["ts"] <= en:
            s = self.samples[i]
            if s["bad"] and s["ts"] + s["dur"] >= st:
                c[s["state"]] += 1
            i += 1
        return c

    @property
    def name(self):
        return f"{self.label} ({self.medium}{', ' + self.ssid if self.ssid else ''})"


# --------------------------------------------------------------------------- incidents

def build_incidents(devs, common, tol):
    """Merge outages from all devices that overlap in time (within tol seconds)."""
    items = []
    for d in devs:
        for o in d.outages:
            if covers(common, o["start"]):
                items.append((o["start"], o["end"], d, o))
    items.sort(key=lambda x: x[0])
    groups = []
    for st, en, d, o in items:
        if groups and st <= groups[-1]["end"] + tol:
            g = groups[-1]
            g["end"] = max(g["end"], en)
            g["outages"].append((d, o))
        else:
            groups.append({"start": st, "end": en, "outages": [(d, o)]})
    for g in groups:
        g["affected"], g["fine"], g["unknown"], g["states"] = [], [], [], {}
        for d in devs:
            if overlaps(d.bad, g["start"] - tol, g["end"] + tol):
                g["affected"].append(d)
                g["states"][d.label] = d.states_between(g["start"] - tol, g["end"] + tol)
            elif covers(d.coverage, g["start"]):
                g["fine"].append(d)
            else:
                g["unknown"].append(d)
        wifi_devs = [d for d in devs if d.medium == "Wi-Fi"]
        if not g["fine"] and not g["unknown"]:
            g["kind"] = "shared"
        elif len(g["affected"]) == 1 and not g["unknown"]:
            g["kind"] = "only:" + g["affected"][0].label
        elif (len(wifi_devs) >= 2 and not g["unknown"] and set(g["affected"]) == set(wifi_devs)
              and all(d.medium == "wired" for d in g["fine"])):
            g["kind"] = "wifi-all"
        else:
            g["kind"] = "partial"
    return groups


def clock_offset(groups, devs):
    """Median start-time difference between devices on shared incidents (clock-skew check)."""
    if len(devs) < 2:
        return None
    a, b = devs[0], devs[1]
    diffs = []
    for g in groups:
        sa = [o["start"] for d, o in g["outages"] if d is a]
        sb = [o["start"] for d, o in g["outages"] if d is b]
        if sa and sb:
            diffs.append(min(sb) - min(sa))
    return (statistics.median(diffs), len(diffs)) if len(diffs) >= 3 else None


def chance_overlap(d, other, common, tol):
    """Rough chance that an outage on d overlaps one on `other` purely by coincidence."""
    span = total(common)
    if not span or not d.outages:
        return 0
    bad = intersect(other.bad, common)
    avg = statistics.mean(o["dur"] for o in d.outages)
    return min(1.0, (total(bad) + len(bad) * (avg + 2 * tol)) / span)


# --------------------------------------------------------------------------- findings

def interpret_shared(groups):
    combos = Counter()
    for g in groups:
        if g["kind"] != "shared":
            continue
        tops = {c.most_common(1)[0][0] for c in g["states"].values() if c}
        combos[frozenset(tops)] += 1
    if not combos:
        return None
    top, n = combos.most_common(1)[0]
    if top <= {"DNS_FAIL"}:
        return (f"In {n} of the shared outages every device could reach the internet by IP but DNS failed - "
                "the network's DNS servers are the common factor.")
    if top <= {"UPSTREAM_DOWN", "NO_INTERNET"}:
        return (f"In {n} of the shared outages each device could still reach its own gateway but nothing "
                "beyond it - the break is further upstream: the core network, firewall or internet uplink.")
    if top & {"LOCAL_DOWN", "NO_ROUTE"}:
        return (f"In {n} of the shared outages the devices lost their gateway or address - something both "
                "connect through (building switch/router, DHCP) is the common factor.")
    if "CAPTIVE_PORTAL" in top:
        return f"In {n} of the shared outages traffic was being intercepted - a portal or proxy both pass through."
    return None


def findings(devs, groups, common, tol):
    F = []
    span = total(common)
    if span < 3600:
        rng = "; ".join(f"{an.esc(d.label)}: {an.lt(d.samples[0]['ts']):%b %d %H:%M} to {an.lt(d.samples[-1]['ts']):%b %d %H:%M}"
                        for d in devs)
        F.append(("note", f"<b>These devices were barely logging at the same time</b> ({an.fmt_dur(span)} of overlap), "
                          f"so there's almost nothing to compare. Data ranges - {rng}."))
    elif span < 6 * 3600:
        F.append(("note", f"The devices have only been logging at the same time for {an.fmt_dur(span)}. "
                          "Let both run for several days before trusting the verdict."))
    if not groups:
        F.append(("good", "No outages on any device during the time they were both logging."))
        return F

    n = len(groups)
    shared = [g for g in groups if g["kind"] == "shared"]
    only = Counter(g["kind"][5:] for g in groups if g["kind"].startswith("only:"))
    by_label = {d.label: d for d in devs}
    wifi = [d for d in devs if d.medium == "Wi-Fi"]
    wired = [d for d in devs if d.medium == "wired"]

    sh = len(shared) / n
    wifi_all = sum(1 for g in groups if g["kind"] == "wifi-all")
    if len(shared) >= 3 and sh >= 0.15:
        F.append(("key", f"<b>{'Mostly shared' if sh >= 0.6 else 'Shared'}: {len(shared)} of {n} outages hit every device at the same time.</b> "
                         "Wired and Wi-Fi dropping together means it isn't the wireless - it's something they "
                         "all go through: the building/core network, firewall, internet link, or DNS."))
    if sh < 0.6:
        if wifi_all >= 3 and wifi_all / n >= 0.2:
            F.append(("key", f"<b>All Wi-Fi, not wired: {wifi_all} of {n} outages hit every Wi-Fi device "
                             f"({', '.join(an.esc(d.label) for d in wifi)}) while wired stayed up.</b> Separate "
                             "devices on separate networks dropping together rules out one Pi's radio and one "
                             "network's settings - it points at the shared wireless infrastructure: the access "
                             "points or the wireless controller."))
        for label, cnt in only.most_common():
            d = by_label[label]
            if cnt < 3 or cnt / n < 0.2:
                continue
            other_wifi = [x for x in wifi if x is not d]
            if d.medium == "Wi-Fi" and other_wifi:
                F.append(("key", f"<b>Only on {an.esc(d.ssid or d.label)}: {cnt} of {n} outages hit {an.esc(d.label)} "
                                 f"while {', '.join(an.esc(x.ssid or x.label) for x in other_wifi)} and wired stayed up.</b> "
                                 "Points at something specific to that network: its registration/portal system, its "
                                 "address pool (DHCP/VLAN), or its configuration - or that Pi itself. Swapping which Pi "
                                 "is on which network for a few days rules the hardware in or out."))
            elif d.medium == "Wi-Fi" and wired:
                F.append(("key", f"<b>Wi-Fi only: {cnt} of {n} outages hit {an.esc(d.label)} while the wired "
                                 "connection stayed up.</b> That points at the wireless side - access points, the "
                                 "wireless controller, or registration/auth - not the internet connection itself. "
                                 "(One caveat: a Pi's built-in Wi-Fi isn't the strongest radio, so it helps to note "
                                 "whether your phone/laptop dropped at the same times.)"))
            elif d.medium == "wired" and wifi:
                F.append(("key", f"<b>Wired only: {cnt} of {n} outages hit {an.esc(d.label)} while Wi-Fi stayed "
                                 "up.</b> Points at the wired path: wall jack, building switch port, cable, or the "
                                 "desktop's network adapter."))
            else:
                F.append(("key", f"<b>{cnt} of {n} outages affected only {an.esc(d.label)}.</b>"))
        if not any(c == "key" for c, _ in F):
            parts = [f"{len(shared)} on every device"] if shared else []
            if wifi_all:
                parts.append(f"{wifi_all} on all Wi-Fi only")
            parts += [f"{c} only on {an.esc(l)}" for l, c in only.most_common()]
            F.append(("key", "<b>Mixed:</b> " + ", ".join(parts) +
                             ". There's probably more than one problem - look at each kind separately below."))

    hint = interpret_shared(groups)
    if hint:
        F.append(("info", hint))

    # coincidence check: is "shared" more than chance?
    if len(devs) >= 2:
        a, b = devs[0], devs[1]
        a_out = [g for g in groups if a in g["affected"] and any(d is a for d, _ in g["outages"])]
        if len(a_out) >= 3:
            obs = sum(1 for g in a_out if b in g["affected"]) / len(a_out)
            exp = chance_overlap(a, b, common, tol)
            F.append(("info", f"{obs:.0%} of {an.esc(a.label)}'s outages overlapped one on {an.esc(b.label)}; "
                              f"pure coincidence would give about {exp:.0%}."
                              + (" So the overlap is real, not chance." if obs >= max(2 * exp, exp + 0.2) else "")))

    off = clock_offset(groups, devs)
    if off and abs(off[0]) > 15:
        F.append(("note", f"On shared outages, {an.esc(devs[1].label)} consistently logs about "
                          f"{abs(off[0]):.0f}s {'later' if off[0] > 0 else 'earlier'} than {an.esc(devs[0].label)}. "
                          "Their clocks are probably out of sync - check `timedatectl` on the Pi."))

    # infrastructure concentration, pooled across devices
    pooled_s = [s for d in devs for s in d.samples if covers(common, s["ts"])]
    pooled_o = [o for d in devs for o in d.outages if covers(common, o["start"])]
    F.extend(an.infra_findings(an.infra_breakdown(pooled_s, pooled_o)))
    return F


# --------------------------------------------------------------------------- render

EXTRA_CSS = """
.daygrp{margin-bottom:10px}.daygrp>div:first-child{font-size:12px;color:var(--mute);margin:0 0 2px}
.devlab{width:120px!important;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
.tag.shared{background:rgba(220,38,38,.12);border-color:rgba(220,38,38,.4)}
.tag.only{background:rgba(37,99,235,.12);border-color:rgba(37,99,235,.4)}
"""


def render(devs, groups, common, F, args):
    span = total(common)
    P = [f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>Network Comparison</title><style>{an.CSS}{EXTRA_CSS}</style></head><body><main>",
         "<h1>Network outage comparison</h1>",
         f"<div class='sub'>{' · '.join(an.esc(d.name) for d in devs)} · {an.fmt_dur(span)} logged by all devices at once · "
         f"outages within {args.tolerance:g}s of each other count as the same event</div>"]

    shared = sum(1 for g in groups if g["kind"] == "shared")
    P.append("<div class='kpis'>")
    P.append(f"<div class='kpi'><b>{len(groups)}</b><span>outage events (overlapping time)</span></div>")
    P.append(f"<div class='kpi'><b>{shared}</b><span>hit every device</span></div>")
    if sum(d.medium == "Wi-Fi" for d in devs) >= 2:
        c = sum(1 for g in groups if g["kind"] == "wifi-all")
        P.append(f"<div class='kpi'><b>{c}</b><span>all Wi-Fi, wired fine</span></div>")
    for d in devs:
        c = sum(1 for g in groups if g["kind"] == "only:" + d.label)
        P.append(f"<div class='kpi'><b>{c}</b><span>only {an.esc(d.label)}</span></div>")
    P.append("</div>")

    P.append("<div class='card'><h2>Verdict</h2><ul class='find'>" +
             "".join(f"<li class='{c}'>{t}</li>" for c, t in F) + "</ul></div>")

    rows = []
    for d in devs:
        mon = sum(s["dur"] for s in d.samples)
        bad = sum(s["dur"] for s in d.samples if s["bad"])
        rows.append(f"<tr><td>{an.esc(d.label)}</td><td>{d.medium}</td><td>{an.esc(d.ssid or '-')}</td>"
                    f"<td class='num'>{an.fmt_dur(mon)}</td><td class='num'>{len(d.outages)}</td>"
                    f"<td class='num'>{an.fmt_dur(sum(o['dur'] for o in d.outages))}</td>"
                    f"<td class='num'>{(1 - bad / mon if mon else 1):.2%}</td></tr>")
    P.append("<div class='card'><h2>Devices</h2><div class='scroll'><table><tr><th>Device</th><th>Connection</th>"
             "<th>SSID</th><th class='num'>Monitored</th><th class='num'>Outages</th><th class='num'>Downtime</th>"
             f"<th class='num'>Uptime</th></tr>{''.join(rows)}</table></div></div>")

    segs = {d.label: an.timeline_segments(d.samples) for d in devs}
    days = sorted(set().union(*[set(s) for s in segs.values()]))[-31:]
    marks = an.report_marks(an.load_reports(getattr(args, "reports", None)))
    tl = []
    for day in days:
        tl.append(f"<div class='daygrp'><div>{day:%a %b %d}</div>")
        for d in devs:
            tl.append(f"<div class='tl-row'><span class='devlab'>{an.esc(d.label)}</span>{an.strip(segs[d.label].get(day, []))}</div>")
        if marks:  # a lane under the devices, so reports line up with what each device saw
            tl.append(f"<div class='tl-row'><span class='devlab' style='color:var(--rep)'>user reports</span>"
                      f"<div class='tlw'><div class='tl rep-lane'></div>{an.pins(marks.get(day))}</div></div>")
        tl.append("</div>")
    tl.append(an.axis_row().replace("<span></span>", "<span class='devlab'></span>"))
    P.append("<div class='card'><h2>Side-by-side timeline</h2><div class='legend'>"
             "<span><i style='background:var(--ok);opacity:.55'></i>OK</span>"
             "<span><i style='background:var(--slow)'></i>Slow</span>"
             "<span><i style='background:var(--bad)'></i>Down</span>"
             "<span><i style='background:var(--off)'></i>Not monitoring</span>"
             f"{an.REPORT_KEY if marks else ''}</div>"
             "<p class='muted'>Red bars lining up across devices = shared outage. Red on one row only = that device's path."
             f"{' Purple pins = when people reported a problem; check which devices were red at the same spot.' if marks else ''}</p>"
             f"<div class='scroll'><div style='min-width:680px'>{''.join(tl)}</div></div></div>")

    pooled_s = [s for d in devs for s in d.samples if covers(common, s["ts"])]
    pooled_o = [o for d in devs for o in d.outages if covers(common, o["start"])]
    bd = an.infra_breakdown(pooled_s, pooled_o)
    units = Counter(s["signal_unit"] for s in pooled_s if s.get("signal") is not None)
    if bd:
        P.append(an.infra_card(bd, units.most_common(1)[0][0] if units else None,
                               note="All devices pooled, overlapping time only. Outages are attributed to what each "
                                    "device was connected to right before."))

    if groups:
        rows = []
        for g in reversed(groups[-200:]):
            if g["kind"] == "shared":
                tag = "<span class='tag shared'>all devices</span>"
            elif g["kind"].startswith("only:"):
                tag = f"<span class='tag only'>only {an.esc(g['kind'][5:])}</span>"
            elif g["kind"] == "wifi-all":
                tag = "<span class='tag only'>all Wi-Fi</span>"
            else:
                tag = "<span class='tag'>partial</span>"
            aff = "; ".join(f"{an.esc(d.label)}: " + ", ".join(STATE_LABEL.get(k, k) for k, _ in
                                                              g["states"][d.label].most_common(2))
                            for d in g["affected"])
            fine = ", ".join(an.esc(d.label) for d in g["fine"]) or "-"
            rows.append(f"<tr><td>{an.lt(g['start']):%a %b %d %H:%M:%S}</td>"
                        f"<td class='num'>{an.fmt_dur(g['end'] - g['start'])}</td><td>{tag}</td>"
                        f"<td>{aff}</td><td>{fine}</td></tr>")
        P.append("<div class='card'><h2>Outage events (newest first)</h2><div class='scroll'><table>"
                 "<tr><th>Start</th><th class='num'>Length</th><th>Scope</th><th>What each affected device saw</th>"
                 f"<th>Stayed up</th></tr>{''.join(rows)}</table></div></div>")

    P.append(an.FOOTER + "</main></body></html>")
    return "".join(P)


def write_csv(path, groups):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["start", "end", "duration_s", "scope", "affected", "stayed_up", "unknown", "states"])
        for g in groups:
            w.writerow([f"{an.lt(g['start']):%Y-%m-%d %H:%M:%S}", f"{an.lt(g['end']):%Y-%m-%d %H:%M:%S}",
                        round(g["end"] - g["start"]), g["kind"],
                        ";".join(d.label for d in g["affected"]), ";".join(d.label for d in g["fine"]),
                        ";".join(d.label for d in g["unknown"]),
                        " | ".join(f"{k}: " + ",".join(f"{s}x{n}" for s, n in c.most_common())
                                   for k, c in g["states"].items())])


def main():
    ap = argparse.ArgumentParser(description="Compare netwatch logs from several devices.")
    ap.add_argument("dbs", nargs="+", help="two or more netwatch databases, e.g. pi.db desktop.db")
    ap.add_argument("-o", "--out", default="compare.html")
    ap.add_argument("--csv", default="compare.csv")
    ap.add_argument("--tolerance", type=float, default=30,
                    help="seconds of slack when deciding two outages are the same event (default 30)")
    ap.add_argument("--min-samples", type=int, default=2)
    ap.add_argument("--reports", help="JSON file of user outage reports to mark on the timeline (the hub passes this)")
    args = ap.parse_args()
    if len(args.dbs) < 2:
        sys.exit("Give at least two databases, e.g.  python compare.py pi.db desktop.db")

    devs = [Device(p, args.min_samples) for p in args.dbs]
    labels = Counter(d.label for d in devs)
    for d in devs:  # make labels unique
        if labels[d.label] > 1:
            d.label = f"{d.label}-{os.path.splitext(os.path.basename(d.path))[0]}"
    devs.sort(key=lambda d: d.medium != "Wi-Fi")  # Wi-Fi device first

    common = devs[0].coverage
    for d in devs[1:]:
        common = intersect(common, d.coverage)
    groups = build_incidents(devs, common, args.tolerance)
    F = findings(devs, groups, common, args.tolerance)

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(render(devs, groups, common, F, args))
    write_csv(args.csv, groups)

    print(f"{len(devs)} devices, {an.fmt_dur(total(common))} of overlapping data, {len(groups)} outage events")
    for _, t in F:
        print(" -", html.unescape(t.replace("<b>", "").replace("</b>", "")))
    print(f"Wrote {args.out} and {args.csv}")


if __name__ == "__main__":
    main()
