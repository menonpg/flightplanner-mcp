"""Fuel / rest stops along a route, from the FAA NASR airport database (current 28-day cycle).

Finds public-use airports near the route with a paved runway long enough for the airplane, notes 100LL, attended
hours (is someone there when you arrive?), tower/CTAF, runway lights, landing fee, and the forecast at that point
when you'd get there. NASR has no restroom data: an attended airport with fuel almost always has an FBO or terminal
with a restroom and a lounge, but confirm (call ahead / AirNav / ForeFlight) before counting on it.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import nasr

PAVED = ("ASPH", "CONC", "PEM", "ASPH-CONC", "CONC-TRTD", "ASPH-TRTD")
_TZ = {**{s: "America/New_York" for s in "CT DE DC FL GA ME MD MA MI NH NJ NY NC OH PA RI SC VT VA WV".split()},
       **{s: "America/Chicago" for s in "AL AR IL IA LA MN MS MO OK WI KS NE ND SD TX".split()},
       "IN": "America/Indiana/Indianapolis", "KY": "America/New_York", "TN": "America/Chicago",
       **{s: "America/Denver" for s in "CO MT NM UT WY ID".split()}, "AZ": "America/Phoenix",
       **{s: "America/Los_Angeles" for s in "CA NV OR WA".split()}, "AK": "America/Anchorage", "HI": "Pacific/Honolulu"}
_DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def _tz(state: str, lon: float) -> ZoneInfo:
    if state in _TZ:
        return ZoneInfo(_TZ[state])
    return ZoneInfo("America/New_York" if lon > -85 else "America/Chicago")


def _in_range(token: str, names: list[str], value: int) -> bool | None:
    t = token.replace(" ", "").upper()
    t = t.replace("THURS", "THU").replace("THUR", "THU").replace("M-F", "MON-FRI").replace("TUES", "TUE")
    if t in ("ALL", "DAILY", "MON-SUN", "SUN-SAT", "7"):
        return True
    m = re.fullmatch(r"([A-Z]{3})-([A-Z]{3})", t)
    if m and m.group(1) in names and m.group(2) in names:
        a, b = names.index(m.group(1)), names.index(m.group(2))
        return a <= value <= b if a <= b else (value >= a or value <= b)
    if t in names:
        return names.index(t) == value
    return None


def attended_at(apt: dict, when: datetime) -> str:
    """'attended', 'closed', 'on call', 'unattended' or 'check' (schedule text we can't interpret)."""
    sched = apt.get("attendance") or []
    if not sched:
        return "unattended"
    local = when.astimezone(_tz(apt["state"], apt["lon"]))
    hhmm = local.hour * 100 + local.minute
    unknown = False
    for s in sched:
        mo, dy, hr = s["month"].upper(), s["day"].upper(), s["hours"].upper()
        if mo.startswith("UNAT") or dy.startswith("UNAT") or hr.startswith("UNAT"):
            continue
        if "ON CALL" in (mo, dy, hr) or "IREG" in (mo, dy, hr):
            unknown = unknown or "on call"
            continue
        if _in_range(mo or "ALL", _MONTHS, local.month - 1) is False or _in_range(dy or "ALL", _DAYS, local.weekday()) is False:
            continue
        if _in_range(mo or "ALL", _MONTHS, local.month - 1) is None or _in_range(dy or "ALL", _DAYS, local.weekday()) is None:
            unknown = unknown or "check"
            continue
        if hr in ("ALL", "", "24"):
            return "attended"
        if hr in ("DALGT", "DAWN-DUSK", "SR-SS", "DAYLIGHT"):
            if 700 <= hhmm <= 1630:
                return "attended"
            continue
        m = re.fullmatch(r"(\d{4})-(\d{4}|DUSK|SS)", hr.replace(" ", ""))
        if m:
            end = 1630 if m.group(2) in ("DUSK", "SS") else int(m.group(2))
            if int(m.group(1)) <= hhmm <= end:
                return "attended"
            continue
        unknown = unknown or "check"
    return unknown if isinstance(unknown, str) else "closed"


def _xy(lat: float, lon: float, lat0: float) -> tuple[float, float]:
    return lon * 60 * math.cos(math.radians(lat0)), lat * 60


def along_cross(route: dict, lat: float, lon: float) -> tuple[float, float]:
    """(nm along the route, nm off the route) for a point, projected onto the nearest leg."""
    best, cum = (0.0, 1e9), 0.0
    for a, b in zip(route["waypoints"], route["waypoints"][1:]):
        lat0 = (a["lat"] + b["lat"]) / 2
        ax, ay = _xy(a["lat"], a["lon"], lat0)
        bx, by = _xy(b["lat"], b["lon"], lat0)
        px, py = _xy(lat, lon, lat0)
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy or 1e-9
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
        cx, cy = ax + t * dx, ay + t * dy
        off = math.hypot(px - cx, py - cy)
        if off < best[1]:
            best = (cum + t * math.sqrt(L2), off)
        cum += math.sqrt(L2)
    return best


def candidates(route: dict, max_off_nm: float = 12, min_rwy_ft: int = 3000) -> list[dict]:
    ends = {route["waypoints"][0]["id"].removeprefix("K"), route["waypoints"][-1]["id"].removeprefix("K")}
    total = route["total_nm"]
    lats = [w["lat"] for w in route["waypoints"]]
    lons = [w["lon"] for w in route["waypoints"]]
    pad = max_off_nm / 60 + 0.3
    out = []
    for a in nasr.airports().values():
        if a["use"] != "PU" or a["id"] in ends:
            continue
        if not (min(lats) - pad <= a["lat"] <= max(lats) + pad and min(lons) - pad * 1.5 <= a["lon"] <= max(lons) + pad * 1.5):
            continue
        paved = [r for r in a["runways"] if r["surface"] in PAVED and r["len_ft"] >= min_rwy_ft]
        if not paved:
            continue
        along, off = along_cross(route, a["lat"], a["lon"])
        if off > max_off_nm or along < 20 or along > total - 20:
            continue
        rwy = max(paved, key=lambda r: r["len_ft"])
        fuel = a["fuel"] or ""
        out.append({**{k: a[k] for k in ("id", "icao", "name", "city", "state", "lat", "lon", "elev_ft", "tower", "landing_fee",
                                          "part139", "services", "attendance")},
                    "along_nm": round(along), "off_route_nm": round(off, 1),
                    "has_100ll": "100LL" in fuel, "fuel": fuel, "runway": rwy,
                    "lighted": rwy["lights"] in ("HIGH", "MED", "LOW"), "airline_airport": a["part139"].startswith("I "),
                    "towered": a["tower"].startswith("ATCT")})
    return sorted(out, key=lambda c: c["along_nm"])


def _score(c: dict) -> float:
    s = 3.0 * c["has_100ll"] + 2.0 * (c.get("attended_at_eta") == "attended") + 0.5 * (c.get("attended_at_eta") == "check")
    s += 1.0 * (c["runway"]["len_ft"] >= 4000) + 0.5 * c["lighted"] - c["off_route_nm"] / 5
    s -= 1.5 * c["airline_airport"] + 0.5 * c["landing_fee"]
    s -= {"imc": 4, "marginal": 1.5}.get(c.get("vfr_at_eta"), 0)
    return round(s, 2)


def annotate(cands: list[dict], prof_points: list[dict], flight_rules: str = "VFR") -> list[dict]:
    """ETA at each stop (from the route profile timing), attended at ETA, and the forecast at the nearest profile point."""
    pts = [(p["dist_nm"], datetime.strptime(p["time_utc"], "%Y-%m-%d %H:%MZ").replace(tzinfo=timezone.utc), p) for p in prof_points]
    out = []
    for c in cands:
        d = c["along_nm"]
        lo = max((x for x in pts if x[0] <= d), key=lambda x: x[0], default=pts[0])
        hi = min((x for x in pts if x[0] >= d), key=lambda x: x[0], default=pts[-1])
        f = 0 if hi[0] == lo[0] else (d - lo[0]) / (hi[0] - lo[0])
        eta = lo[1] + (hi[1] - lo[1]) * f
        near = min(pts, key=lambda x: abs(x[0] - d))[2]
        c = dict(c, eta=eta, attended_at_eta=attended_at(c, eta), vfr_at_eta=near["vfr"]["status"],
                 wx_at_eta=near["surface"]["weather"], sfc_wind_at_eta=near["surface"]["wind"])
        c["score"] = _score(c)
        out.append(c)
    return out


def suggest(cands: list[dict], total_nm: float, gs_kt: float) -> dict:
    """Best fuel stop near mid-route, and the best rest stop around each hour of flight."""
    usable = [c for c in cands if c["has_100ll"]]
    mid = [c for c in usable if 0.35 * total_nm <= c["along_nm"] <= 0.65 * total_nm]
    fuel = sorted(mid, key=lambda c: -c["score"])[:3]
    rest, hour = [], 1
    while hour * gs_kt < total_nm - 40:
        mark = hour * gs_kt
        near = [c for c in cands if abs(c["along_nm"] - mark) <= 35]
        if near:
            rest.append({"hour": hour, "around_nm": round(mark), "best": sorted(near, key=lambda c: -c["score"])[:4]})
        hour += 1
    # widen the rest-stop search to 4 candidates so the report can skip ones already shown as fuel stops
    return {"fuel_stop": fuel, "rest_stops": rest}


def describe(c: dict) -> dict:
    """Compact, JSON-friendly description for tools/reports."""
    from .comms import airport_comms
    from .timefmt import et
    try:
        cm = airport_comms(c["id"], c.get("eta"))
    except Exception:
        cm = {}
    r = c["runway"]
    def _att(a):
        day, hrs = (a["day"] or "ALL").upper(), (a["hours"] or "ALL").upper()
        if hrs == "ALL":
            hrs = "24 h"
        return hrs if day == "ALL" else f"{day} {hrs}"
    att = "; ".join(_att(a) for a in c["attendance"][:3]) or "unattended"
    return {"airport": c["icao"], "name": c["name"], "city": f'{c["city"]}, {c["state"]}', "along_nm": c["along_nm"],
            "off_route_nm": c["off_route_nm"], "eta_et": et(c["eta"]) if c.get("eta") else None,
            "fuel": c["fuel"] or "none", "has_100ll": c["has_100ll"],
            "runway": f'{r["id"]} {r["len_ft"]:,}×{r["width_ft"]} ft {r["surface"]}' + (f', {r["lights"].lower()}-intensity lights' if c["lighted"] else ", no lights"),
            "elev_ft": None if c["elev_ft"] is None else int(c["elev_ft"]),
            "tower": f'Tower {cm.get("tower")}' + (f' (hrs {cm.get("tower_hours_local")} local)' if cm.get("tower_hours_local") else "")
                     if c["towered"] else f'CTAF {cm.get("ctaf") or "—"}',
            "weather_freq": ", ".join(f'{w["what"]} {w["freq"]}' for w in (cm.get("weather") or [])[:1]) or "—",
            "attended_hours_local": att, "attended_at_eta": c.get("attended_at_eta"),
            "restroom_likely": c["has_100ll"] and c.get("attended_at_eta") == "attended",
            "landing_fee": c["landing_fee"], "airline_airport": c["airline_airport"],
            "car_rental": "RNTL" in (c["services"] or ""),
            "vfr_at_eta": c.get("vfr_at_eta"), "weather_at_eta": c.get("wx_at_eta"), "surface_wind_at_eta": c.get("sfc_wind_at_eta"),
            "score": c.get("score")}
