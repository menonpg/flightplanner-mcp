"""Communications plan: who to call, when, on what frequency, and what to say, for every step of a flight.

Frequencies come from the FAA NASR database (current 28-day cycle). En-route Center and approach
frequencies are *expected* ones (nearest low-altitude sector site / approach sector by bearing and
altitude) — ATC assigns the actual frequency at each handoff. Phraseology follows the AIM, chapter 4.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import nasr
from .timefmt import ET, et, et_z

WX_BRIEF_PHONE = "1-800-WX-BRIEF (1-800-992-7433)"


def _strip_k(ident: str) -> str:
    return ident[1:] if len(ident) == 4 and ident.startswith("K") else ident


def _first(rows: list[dict], *uses: str, vhf: bool = True) -> list[dict]:
    out, seen = [], set()
    for u in uses:
        for r in rows:
            if (r["FREQ_USE"] == u or r["FREQ_USE"].startswith(u + " ") or (" " + u) in r["FREQ_USE"]) \
                    and (not vhf or nasr.is_vhf_voice(r["FREQ"])) and r["FREQ"] not in seen:
                seen.add(r["FREQ"])
                out.append(r)
    return out


def _freqs(rows: list[dict]) -> str:
    return " / ".join(r["FREQ"] for r in rows) if rows else "—"


def _tower_open(hours: str, local: datetime) -> bool | None:
    m = re.search(r"(\d{4})-(\d{4})", hours or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    hm = local.hour * 100 + local.minute
    return a <= hm < b if a < b else (hm >= a or hm < b)


def airport_comms(ident: str, at: datetime | None = None) -> dict:
    """Every published frequency for an airport, grouped, plus AWOS/ASOS phone and tower status at a time."""
    rows = nasr.airport_frequencies(ident)
    if not rows:
        return {"airport": ident, "error": "Not found in FAA NASR frequency data"}
    own = [r for r in rows if r["FACILITY"] == r["SERVICED_FACILITY"] or r["FACILITY_TYPE"] == "ASOS_AWOS"]
    atc = [r for r in rows if r not in own]
    wx = [r for r in rows if r["FACILITY_TYPE"] == "ASOS_AWOS" or "ATIS" in r["FREQ_USE"]]
    aw = nasr.awos().get(_strip_k(ident.upper()), {})
    tower = _first(own, "LCL/P")
    hours = (tower[0]["TOWER_HRS"].strip() if tower else "")
    call = next((r["TOWER_OR_COMM_CALL"] for r in own if r["TOWER_OR_COMM_CALL"]), "") or rows[0]["SERVICED_CITY"]
    info = {
        "airport": ident.upper(),
        "name": rows[0]["SERVICED_FAC_NAME"].title(),
        "radio_name": call.title(),
        "weather": [{"what": r["FREQ_USE"], "freq": r["FREQ"]} for r in wx if nasr.is_vhf_voice(r["FREQ"])],
        "weather_phone": aw.get("PHONE_NO") or None,
        "ctaf": _freqs(_first(own, "CTAF")),
        "unicom": _freqs(_first(own, "UNICOM")),
        "clearance": _freqs(_first(rows, "CD/P", "CD/S", "CD PRE TAXI CLNC")),
        "ground": _freqs(_first(own, "GND/P")),
        "tower": _freqs(tower),
        "tower_hours_local": hours or None,
        "approach_departure": [{"freq": r["FREQ"], "use": r["FREQ_USE"], "sector": r["SECTORIZATION"],
                                "call": (r["PRIMARY_APPROACH_RADIO_CALL"] or r["FAC_NAME"]).title()}
                               for r in atc if nasr.is_vhf_voice(r["FREQ"]) and re.search(r"APCH|DEP", r["FREQ_USE"])
                               and "STAR" not in r["FREQ_USE"]],
        "remarks": sorted({r["REMARK"] for r in own if r["REMARK"]})[:4],
        "nasr_cycle": nasr.cycle_effective(),
    }
    if at is not None and hours:
        info["tower_open_at_time"] = _tower_open(hours, at.astimezone(ET))
    return info


def _approach_call(rows: list[dict]) -> str:
    for r in rows:
        if r["PRIMARY_APPROACH_RADIO_CALL"]:
            return r["PRIMARY_APPROACH_RADIO_CALL"].title()
    return rows[0]["FAC_NAME"].title() if rows else "Approach"


def _expected_controller(lat: float, lon: float, alt_ft: int) -> dict:
    best = None
    for f in nasr.approach_facilities():
        if f["lat"] is None:
            continue
        d = nasr.dist_nm(f["lat"], f["lon"], lat, lon)
        if d <= 30 and alt_ft <= 12000 and (best is None or d < best[0]):
            best = (d, f)
    if best:
        f = best[1]
        brg = nasr.bearing(f["lat"], f["lon"], lat, lon)
        secs = nasr.pick_sector(f["sectors"], brg, alt_ft)
        return {"kind": "approach", "key": f["id"], "name": f"{f['call']} Approach",
                "freqs": [s["freq"] for s in secs], "where": f"{best[0]:.0f} nm from {f['id']}"}
    artcc = nasr.artcc_at(lat, lon)
    sites = [s for s in nasr.rcag_low_sites() if artcc is None or s["artcc"] == artcc]
    if not sites:
        return {"kind": "center", "key": artcc or "?", "name": "Center", "freqs": [], "where": ""}
    s = min(sites, key=lambda s: nasr.dist_nm(s["lat"], s["lon"], lat, lon))
    name = nasr.artcc_names().get(s["artcc"], s["artcc"])
    return {"kind": "center", "key": f"{s['artcc']}:{s['site']}", "artcc": s["artcc"], "name": f"{name} Center",
            "freqs": s["freqs"], "where": f"{s['site']} sector site"}


def _interp(points: list[dict], dist: float) -> tuple[float, float]:
    cum = 0.0
    for a, b in zip(points, points[1:]):
        d = nasr.dist_nm(a["lat"], a["lon"], b["lat"], b["lon"])
        if cum + d >= dist or b is points[-1]:
            f = 0 if d == 0 else max(0.0, min(1.0, (dist - cum) / d))
            return a["lat"] + (b["lat"] - a["lat"]) * f, a["lon"] + (b["lon"] - a["lon"]) * f
        cum += d
    return points[-1]["lat"], points[-1]["lon"]


def comms_plan(route: dict, aircraft: dict, flight_level: int, departure: datetime, callsign: str = "",
               flight_rules: str = "IFR", alternate: str | None = None, ground_speed_kt: float | None = None) -> dict:
    wps = route["waypoints"]
    dep, dest = wps[0]["id"], wps[-1]["id"]
    alt = flight_level * 100
    total = route["total_nm"]
    radio = aircraft.get("radio_name") or aircraft["name"].split()[0]
    tail = (callsign or aircraft.get("registration") or "").upper().strip() or "N____"
    full = f"{radio} {tail}"
    short = full  # AIM: use the full call sign until ATC abbreviates it
    gs = ground_speed_kt or aircraft["cruise_tas_kt"]

    climb_min = max(0.0, alt - 1000) / aircraft["climb_fpm"]
    climb_nm = climb_min / 60 * aircraft["climb_tas_kt"]
    desc_min = alt / aircraft["descent_fpm"]
    desc_nm = desc_min / 60 * aircraft["descent_tas_kt"]
    tod_nm = max(climb_nm, total - desc_nm)

    def t_at(nm: float) -> datetime:
        if nm <= climb_nm:
            h = nm / aircraft["climb_tas_kt"]
        elif nm <= tod_nm:
            h = climb_min / 60 + (nm - climb_nm) / gs
        else:
            h = climb_min / 60 + (tod_nm - climb_nm) / gs + (nm - tod_nm) / aircraft["descent_tas_kt"]
        return departure + timedelta(hours=h)

    arrive = t_at(total)
    dcom, acom = airport_comms(dep, departure), airport_comms(dest, arrive)
    dep_rows, dest_rows = nasr.airport_frequencies(dep), nasr.airport_frequencies(dest)
    steps: list[dict] = []

    def step(when: datetime, phase: str, who: str, freq: str, say: str, notes: str = "", where: str = ""):
        steps.append({"_t": when, "time_et": et(when), "time_z": when.strftime("%H%MZ"), "phase": phase, "where": where,
                      "who": who, "freq": freq, "say": say, "notes": notes})

    ifr = flight_rules.upper() == "IFR"
    step(departure - timedelta(minutes=90), "Briefing & filing", "Flight Service (Leidos)", WX_BRIEF_PHONE,
         f"\"{tail}, {aircraft['name'].split(' (')[0]}, {'IFR' if ifr else 'VFR'}, request a standard briefing, "
         f"{dep} to {dest}, proposed departure {departure.strftime('%H%MZ')}, {alt:,} feet.\"",
         "Also file the flight plan (or file at 1800wxbrief.com). Ask about NOTAMs and TFRs on the route."
         if ifr else "File a VFR flight plan (search and rescue starts from it) and ask about NOTAMs, TFRs, AIRMET Sierra "
         "(mountain obscuration / IFR) along the route. Ask specifically for ceilings and visibility en route.")
    wx_dep = dcom.get("weather") or []
    step(departure - timedelta(minutes=25), "Departure weather", f"{dep} {wx_dep[0]['what'] if wx_dep else 'AWOS/ASOS'}",
         wx_dep[0]["freq"] if wx_dep else "—", "Listen: wind, altimeter, ceiling, temperature/dew point.",
         f"By phone: {dcom.get('weather_phone')}" if dcom.get("weather_phone") else "")

    cd = _first(dep_rows, "CD/P", "CD/S")
    tower_dep = dcom.get("tower") not in (None, "—")
    dep_tower_open = dcom.get("tower_open_at_time")
    if ifr:
        if cd and not (tower_dep and dep_tower_open):
            call = _approach_call(cd)
            step(departure - timedelta(minutes=15), "IFR clearance", f"{call} Clearance Delivery", _freqs(cd),
                 f"\"{call} Clearance, {full}, IFR to {dest}, at {dep}, ready to copy.\"",
                 "Read back C-R-A-F-T (Clearance limit, Route, Altitude, Frequency, Transponder) and the release/void time. "
                 f"If you can't reach them from the ground, call Flight Service on {WX_BRIEF_PHONE} for the clearance.")
        else:
            step(departure - timedelta(minutes=15), "IFR clearance", f"{dep} Clearance/Ground", dcom.get("clearance") or dcom.get("ground"),
                 f"\"{dep} Clearance, {full}, IFR to {dest}, ready to copy.\"", "Read back C-R-A-F-T.")
    if tower_dep and dep_tower_open:
        step(departure - timedelta(minutes=10), "Taxi", f"{dep} Ground", dcom["ground"],
             f"\"{dep} Ground, {full}, at the ramp, IFR to {dest}, request taxi.\"" if ifr else
             f"\"{dep} Ground, {full}, at ____ (FBO), VFR to {dest}, {alt:,}, with information ___, request taxi.\"",
             "" if ifr else "Ask Ground for flight following now if they offer it (some towered fields set it up before takeoff).")
        step(departure - timedelta(minutes=1), "Takeoff", f"{dep} Tower", dcom["tower"],
             f"\"{dep} Tower, {short}, holding short runway __, ready for departure.\"" if ifr else
             f"\"{dep} Tower, {short}, holding short runway __, ready for departure, VFR departure to the ____ (direction).\"")
    else:
        step(departure - timedelta(minutes=10), "Taxi", f"{dep} traffic (CTAF)", dcom.get("ctaf", "—"),
             f"\"{dcom.get('radio_name', dep)} traffic, {full} taxiing to runway __, {dcom.get('radio_name', dep)}.\"",
             "Self-announce; no reply expected.")
        step(departure - timedelta(minutes=1), "Takeoff", f"{dep} traffic (CTAF)", dcom.get("ctaf", "—"),
             f"\"{dcom.get('radio_name', dep)} traffic, {short} departing runway __, {'IFR, ' if ifr else ''}{dcom.get('radio_name', dep)}.\"",
             "Depart within your release window.")

    depc = [r for r in dep_rows if r["FACILITY"] != r["SERVICED_FACILITY"] and nasr.is_vhf_voice(r["FREQ"])
            and "DEP" in r["FREQ_USE"]]
    if depc:
        call = _approach_call(depc)
        step(departure + timedelta(minutes=1), "After takeoff", f"{call} Departure", _freqs(depc[:2]),
             f"\"{call} Departure, {full}, passing ___ for {alt:,}.\""
             if ifr else f"\"{call} Departure, {full}, ___ feet, climbing to {alt:,}, request flight following to {dest}.\"",
             "Contact as soon as practical after takeoff (or as your clearance says)." if ifr else
             "Flight following (radar advisories). If they're busy, first just say \"" + call + " Departure, " + full +
             ", VFR request\" and wait. Squawk the code they give you; you are still responsible for VFR cloud clearance.")
        if not ifr:
            o = min(nasr.fss_outlets(), key=lambda o: nasr.dist_nm(o["lat"], o["lon"], wps[0]["lat"], wps[0]["lon"]))
            name = nasr.fss_names().get(o["fss"], o["fss"])
            step(departure + timedelta(minutes=6), "Open VFR flight plan", f"{name} Radio (Flight Service)", o["freq"] if o["freq"] == "122.2" else f"{o['freq']} / 122.2",
                 f"\"{name} Radio, {full}, on {o['freq']}, please activate my VFR flight plan {dep} to {dest}, off at {departure.strftime('%H%MZ')}.\"",
                 f"Ask Departure for a brief frequency change, or open it by phone ({WX_BRIEF_PHONE}) before takeoff. Not active until you open it.")

    # en-route handoffs: walk the route
    last_key = depc[0]["FACILITY"] if depc else None
    nm, en_route = 0.0, []
    step_nm = 10.0
    while nm <= total:
        lat, lon = _interp(wps, nm)
        alt_here = alt if climb_nm <= nm <= tod_nm else (alt * min(1.0, nm / max(climb_nm, 1)) if nm < climb_nm else alt)
        c = _expected_controller(lat, lon, int(alt_here))
        key = c["key"] if c["kind"] == "approach" else c.get("artcc", c["key"])
        if nm > 15 and nm < total - 25 and key != last_key:
            en_route.append((nm, c))
        if nm > 15:
            last_key = key
        if c["kind"] == "center" and en_route and en_route[-1][1].get("artcc") == c.get("artcc"):
            others = en_route[-1][1].setdefault("also", [])
            for fq in c["freqs"]:
                if fq not in en_route[-1][1]["freqs"] and fq not in others:
                    others.append(fq)
        nm += step_nm
    for nm, c in en_route:
        when = t_at(nm)
        lat, lon = _interp(wps, nm)
        also = c.get("also") or []
        step(when, "En route handoff", c["name"], " / ".join(c["freqs"]) or "as assigned",
             f"\"{c['name']}, {short}, level {alt:,}.\"" if ifr else f"\"{c['name']}, {short}, {alt:,}.\"",
             ("" if ifr else "With flight following ATC hands you off — check in like this. If you were dropped (\"radar service terminated\"), "
              f"call them fresh: \"{c['name']}, {full}, VFR request\", then position, {alt:,}, destination. ") + ("Expected frequency — ATC assigns the actual one. "
              + (f"Other sector frequencies you may be given in this Center: {', '.join(also[:6])}." if also else "")).strip(),
             where=f"{nm:.0f} nm from {dep} ({lat:.2f}, {lon:.2f}) · {c['where']}")

    # Flight Service outlets for weather updates / PIREPs: one per ~250 nm
    fss = nasr.fss_names()
    for frac in (0.3, 0.65):
        nm = total * frac
        lat, lon = _interp(wps, nm)
        o = min(nasr.fss_outlets(), key=lambda o: nasr.dist_nm(o["lat"], o["lon"], lat, lon))
        d = nasr.dist_nm(o["lat"], o["lon"], lat, lon)
        name = fss.get(o["fss"], o["fss"])
        step(t_at(nm), "Weather update / PIREP", f"{name} Radio (Flight Service)", o["freq"],
             f"\"{name} Radio, {full}, on {o['freq']}, near {o['outlet']}, request updated weather for {dest}\" "
             f"— or to report conditions: \"... with a PIREP.\" (location, time, altitude, type, sky, temp, wind, turbulence, icing)",
             f"Optional. Ask Center first if you need to leave the frequency. Outlet is {d:.0f} nm from the route.",
             where=f"{nm:.0f} nm from {dep}")

    # arrival
    wx_dest = acom.get("weather") or []
    t_wx = t_at(max(0.0, total - 70))
    step(t_wx, "Arrival weather", f"{dest} {wx_dest[0]['what'] if wx_dest else 'AWOS/ASOS'}",
         wx_dest[0]["freq"] if wx_dest else "—", "Listen: wind, altimeter, ceiling; pick the runway and the approach.",
         ("Use the second radio so you stay on the ATC frequency." if ifr else
          "Use the second radio so you stay on the ATC frequency. VFR: you need the ceiling at least 1,000 ft above your pattern and 3 sm (Class D/E) — if it isn't, divert now.") + (f" By phone: {acom.get('weather_phone')}" if acom.get("weather_phone") else ""),
         where=f"about 70 nm out")
    apch = [r for r in dest_rows if r["FACILITY"] != r["SERVICED_FACILITY"] and nasr.is_vhf_voice(r["FREQ"]) and "APCH" in r["FREQ_USE"]]
    if apch:
        call = _approach_call(apch)
        prim = [r for r in apch if "/P" in r["FREQ_USE"]] or apch
        step(t_at(max(0.0, total - 45)), "Approach", f"{call} Approach", _freqs(prim[:2]),
             f"\"{call} Approach, {short}, level {alt:,}, with the {dest} weather, request the ______ approach runway __.\""
             if ifr else f"\"{call} Approach, {short}, {alt:,}, with information ___ for {dest}, landing {dest}.\"",
             "Expect descent and vectors or a direct-to the initial fix. Brief the approach and the missed approach before you call."
             if ifr else "Descent is at your discretion: stay clear of clouds and don't enter Class B airspace until you hear "
             "\"cleared into the Class Bravo\". Ask for a frequency change to the tower/CTAF when approach releases you.",
             where="about 45 nm out")
    tower_open = acom.get("tower_open_at_time")
    if acom.get("tower") not in (None, "—") and tower_open:
        step(arrive - timedelta(minutes=6), "Tower", f"{acom.get('radio_name', dest)} Tower", acom["tower"],
             f"\"{acom.get('radio_name', dest)} Tower, {short}, ______ (fix), on the ______ approach runway __.\"" if ifr else
             f"\"{acom.get('radio_name', dest)} Tower, {full}, ___ miles ____ (direction), {'___'} feet, with information ___, landing.\"",
             ("" if ifr else "Class D: establish two-way radio contact (they say your call sign) before entering — about 10 miles out. ") +
             f"Approach will hand you off. Tower hours {acom.get('tower_hours_local')} local — open at your ETA.")
        step(arrive + timedelta(minutes=2), "After landing", f"{acom.get('radio_name', dest)} Ground", acom.get("ground", "—"),
             f"\"{acom.get('radio_name', dest)} Ground, {short}, clear of runway __ at ____, taxi to ____ (FBO).\"",
             "IFR flight plan closes automatically at a towered airport." if ifr else
             f"Then CLOSE your VFR flight plan: {WX_BRIEF_PHONE} or the app. The tower does not close it for you; search starts 30 min after your ETA.")
    else:
        why = ("Tower is closed at your ETA" if tower_open is False else "Non-towered airport")
        step(arrive - timedelta(minutes=6), "CTAF", f"{acom.get('radio_name', dest)} traffic", acom.get("ctaf", "—"),
             f"\"{acom.get('radio_name', dest)} traffic, {short}, ___ miles ___, on the ______ approach runway __, {acom.get('radio_name', dest)}.\"" if ifr else
             f"\"{acom.get('radio_name', dest)} traffic, {short}, 10 miles ____ (direction), ___ feet, entering the 45 for left downwind runway __, {acom.get('radio_name', dest)}.\"",
             f"{why} (tower hours {acom.get('tower_hours_local') or 'n/a'}). Approach will approve a frequency change to advisory. "
             "Pilot-controlled lighting: click 7 times on CTAF. " + ("Cancel IFR with Approach in VMC, or by phone/Flight Service on the ground."
             if ifr else f"Report downwind, base, final and clear of the runway. Close your VFR flight plan after landing ({WX_BRIEF_PHONE})."))
    if alternate:
        alc = airport_comms(alternate, arrive + timedelta(minutes=20))
        step(arrive + timedelta(minutes=5) if ifr else t_at(max(0.0, total - 70)) + timedelta(minutes=1),
             "Missed approach → alternate" if ifr else "Divert decision", f"{alc.get('radio_name', alternate)} (alternate)",
             ", ".join(f"{w['what']} {w['freq']}" for w in alc.get("weather", [])[:2]) or "—",
             f"\"{call if apch else 'Approach'} Approach, {short}, missed approach, request clearance to {alternate}.\"" if ifr else
             f"\"{call if apch else 'Center'}{' Approach' if apch else ''}, {short}, unable VFR into {dest}, diverting to {alternate}.\"",
             f"{alternate}: tower {alc.get('tower')}, ground {alc.get('ground')}, clearance {alc.get('clearance')}.")
    steps.sort(key=lambda s: s["_t"])
    for s in steps:
        del s["_t"]
    return {
        "callsign": full, "departure": et_z(departure), "arrival_estimate": et_z(arrive),
        "nasr_cycle": nasr.cycle_effective(),
        "departure_airport": dcom, "destination_airport": acom,
        "steps": steps,
        "always": {
            "emergency": "121.5 MHz, squawk 7700",
            "lost_comms": ("Squawk 7600. Route: Assigned / Vectored / Expected / Filed. Altitude: highest of assigned, MEA, or expected. (14 CFR 91.185)"
                           if ifr else "Squawk 7600, stay VFR, and land as soon as practicable (14 CFR 91.185(b)). At a towered field, "
                           "watch for light-gun signals (steady green = cleared to land). Call the tower by phone after landing."),
            "flight_service": f"{WX_BRIEF_PHONE}; 122.2 at most outlets",
        },
        "caveats": ["En-route Center/approach frequencies are the expected ones from FAA data; always use what ATC assigns.",
                    "Fill in runway, approach and fix names from current charts (Chart Supplement, approach plates).",
                    f"Frequencies from FAA NASR cycle effective {nasr.cycle_effective()}."],
    }
