"""Route weather profile: what the airplane will fly through, point by point, at the time it gets there.

Uses NOAA GFS vertical profiles (via Open-Meteo, up to ~10 days ahead) sampled along the route and
timed to the aircraft's position: clouds by altitude, freezing level, icing-risk layers, precipitation,
wind/temperature at cruise, terrain height. Model-based guidance; for departures within ~18 h, combine
with the aviationweather.gov products (G-AIRMETs, GFA, TAFs, PIREPs).
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

from . import awc
from .timefmt import et


class QuotaError(RuntimeError):
    """Open-Meteo daily quota exhausted."""


OPEN_METEO = "https://api.open-meteo.com/v1/gfs"
LEVELS = [975, 925, 850, 800, 750, 700, 650, 600, 500]  # kept small: Open-Meteo rate-limits by variable count
SURFACE_VARS = ["freezing_level_height", "precipitation", "weather_code", "cloud_cover_low", "cloud_cover_mid",
                "cloud_cover_high", "visibility", "cape", "temperature_2m", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m"]
LEVEL_VARS = ["temperature", "relative_humidity", "cloud_cover", "geopotential_height", "wind_speed", "wind_direction"]

WX_CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
            51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
            61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
            71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers", 81: "rain showers",
            82: "heavy rain showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms",
            96: "thunderstorms with hail", 99: "thunderstorms with hail"}

FT = 3.28084


_cache: dict[str, tuple[float, list]] = {}


async def fetch_gfs(lats: list[float], lons: list[float], start: datetime, end: datetime) -> list[dict]:
    import time as _time
    hourly = SURFACE_VARS + [f"{v}_{l}hPa" for l in LEVELS for v in LEVEL_VARS]
    params = {"latitude": ",".join(f"{x:.3f}" for x in lats), "longitude": ",".join(f"{x:.3f}" for x in lons),
              "hourly": ",".join(hourly), "wind_speed_unit": "kn", "timezone": "GMT",
              "start_hour": start.strftime("%Y-%m-%dT%H:00"), "end_hour": end.strftime("%Y-%m-%dT%H:00")}
    key = repr(sorted(params.items()))
    hit = _cache.get(key)
    if hit and _time.time() - hit[0] < 1800:  # GFS updates every 6 h; 30 min cache is safe
        return hit[1]
    last = None
    for attempt in range(5):
        try:
            r = await awc.client().get(OPEN_METEO, params=params)
            if r.status_code == 429:  # per-minute rate limit: wait it out
                if "daily" in r.text.lower():  # daily quota exhausted: retrying won't help until tomorrow
                    raise QuotaError("Open-Meteo daily request limit reached (free GFS source); try again after midnight UTC. "
                                       "Existing reports are unchanged.")
                last = RuntimeError("rate limited (429)")
                await asyncio.sleep(20 + 10 * attempt)
                continue
            r.raise_for_status()
            data = r.json()
            data = data if isinstance(data, list) else [data]
            _cache[key] = (_time.time(), data)
            return data
        except QuotaError:
            raise
        except Exception as e:  # transient DNS/network errors happen; retry with backoff
            last = e
            await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GFS model data unavailable after retries ({type(last).__name__}: {last})")


def _sample(points: list[dict], spacing_nm: float) -> list[dict]:
    out, cum = [], 0.0
    for a, b in zip(points, points[1:]):
        d = awc.gc_distance_nm(a["lat"], a["lon"], b["lat"], b["lon"])
        n = max(1, math.ceil(d / spacing_nm))
        for k in range(n):
            f = k / n
            out.append({"lat": a["lat"] + (b["lat"] - a["lat"]) * f, "lon": a["lon"] + (b["lon"] - a["lon"]) * f,
                        "dist_nm": cum + d * f, "label": a["id"] if k == 0 else None})
        cum += d
    out.append({"lat": points[-1]["lat"], "lon": points[-1]["lon"], "dist_nm": cum, "label": points[-1]["id"]})
    return out


def _interp_level(col: list[dict], alt_ft: float, key: str):
    """Linear interpolation in height between model levels (col sorted by height)."""
    below = [c for c in col if c["h_ft"] <= alt_ft and c.get(key) is not None]
    above = [c for c in col if c["h_ft"] > alt_ft and c.get(key) is not None]
    if not below or not above:
        pool = below or above
        return pool[-1 if below else 0][key] if pool else None
    a, b = below[-1], above[0]
    f = (alt_ft - a["h_ft"]) / (b["h_ft"] - a["h_ft"])
    return a[key] + (b[key] - a[key]) * f


def _wind_at(col: list[dict], alt_ft: float) -> tuple[float | None, float | None]:
    us, vs = [], []
    for c in col:
        if c.get("wspd") is None or c.get("wdir") is None:
            continue
        r = math.radians(c["wdir"])
        c["u"], c["v"] = -c["wspd"] * math.sin(r), -c["wspd"] * math.cos(r)
    u, v = _interp_level(col, alt_ft, "u"), _interp_level(col, alt_ft, "v")
    if u is None or v is None:
        return None, None
    return (math.degrees(math.atan2(-u, -v)) + 360) % 360, math.hypot(u, v)


def _layers(col: list[dict], test) -> list[list[int]]:
    """Contiguous altitude bands (ft MSL) where test(level) is true."""
    bands, cur = [], None
    for i, c in enumerate(col):
        if test(c):
            lo = c["h_ft"] if i == 0 else (col[i - 1]["h_ft"] + c["h_ft"]) / 2
            hi = c["h_ft"] if i == len(col) - 1 else (c["h_ft"] + col[i + 1]["h_ft"]) / 2
            if cur and lo <= cur[1] + 1:
                cur[1] = hi
            else:
                cur = [lo, hi]
                bands.append(cur)
        else:
            cur = None
    return [[int(round(a, -2)), int(round(b, -2))] for a, b in bands]


def _icing(c: dict) -> str | None:
    """Icing-risk proxy: supercooled cloud = temperature 0 to -20 C AND (near-)saturated or model cloud present."""
    t, rh, cc = c.get("t"), c.get("rh"), c.get("cc") or 0
    if t is None or rh is None or not (-20 <= t <= 0.5):
        return None
    if rh >= 95 and cc >= 50 and -12 <= t <= -1:
        return "moderate"
    if rh >= 90 and cc >= 30:
        return "light"
    if rh >= 85 and cc >= 50:
        return "trace"
    return None


def _cover(pct: float | None) -> str:
    pct = pct or 0
    return "OVC" if pct >= 88 else "BKN" if pct >= 50 else "SCT" if pct >= 25 else "FEW"


def vfr_assessment(col: list[dict], layers: list[list[int]], alt_ft: int, terrain_ft: float, vis_m: float | None,
                   wx: str) -> dict:
    """Can this point be flown VFR at alt_ft? Basic VFR below 10,000 MSL (Class E): 3 sm, 500 below / 1,000 above /
    2,000 horizontal from clouds (14 CFR 91.155). Model guidance only: GFS levels are ~1,500-2,000 ft apart."""
    lay = []
    for lo, hi in layers:
        cc = [c["cc"] or 0 for c in col if lo - 1 <= round(c["h_ft"], -2) <= hi + 1]
        pct = max(cc) if cc else 0
        lay.append({"base_ft": lo, "top_ft": hi, "cover": _cover(pct), "pct": round(pct)})
    solid = [l for l in lay if l["cover"] in ("BKN", "OVC")]
    ceiling = min((l["base_ft"] for l in solid), default=None)
    ceiling_agl = None if ceiling is None else max(0, int(round(ceiling - terrain_ft, -2)))
    vis_sm = None if vis_m is None else round(vis_m / 1609.34, 1)
    notes, status = [], "ok"
    conflict = [l for l in lay if l["base_ft"] - 500 < alt_ft < l["top_ft"] + 1000]
    solid_conflict = [l for l in conflict if l["cover"] in ("BKN", "OVC")]
    below = [l for l in solid if l["top_ft"] + 1000 <= alt_ft]
    under_max = None if ceiling is None else int((ceiling - 500) // 500 * 500)
    room = None if under_max is None else int(under_max - terrain_ft)
    surface_imc = (vis_sm is not None and vis_sm < 3) or (ceiling_agl is not None and ceiling_agl < 1000) or "fog" in wx
    if surface_imc:
        status = "imc"
        notes.append(f"IMC at the surface (ceiling {ceiling_agl if ceiling_agl is not None else '—'} ft AGL, vis {vis_sm} sm, {wx})")
    elif ceiling_agl is not None and ceiling_agl < 3000 or (vis_sm is not None and vis_sm < 5):
        status = "marginal"
        notes.append(f"Marginal VFR: ceiling {ceiling_agl} ft AGL, visibility {vis_sm} sm")
    if solid_conflict:
        if room is not None and room >= 1000 and not surface_imc:
            notes.append(f"{solid_conflict[0]['cover']} cloud {solid_conflict[0]['base_ft']:,}–{solid_conflict[0]['top_ft']:,} ft at your altitude: "
                         f"go under it (no higher than {under_max:,} ft, {room:,} ft above model terrain)")
            status = "below_layer" if status == "ok" else status
        else:
            notes.append(f"{solid_conflict[0]['cover']} cloud {solid_conflict[0]['base_ft']:,}–{solid_conflict[0]['top_ft']:,} ft at your altitude "
                         "and no usable room underneath")
            status = "imc"
    elif conflict:
        notes.append(f"{conflict[0]['cover']} cloud {conflict[0]['base_ft']:,}–{conflict[0]['top_ft']:,} ft near your altitude: deviate to keep 500 below / 1,000 above / 2,000 horizontal")
    if below and status in ("ok", "marginal"):
        notes.append(f"VFR on top: {below[0]['cover']} layer {below[0]['base_ft']:,}–{below[0]['top_ft']:,} ft below you — you need a reliable gap to get down")
        status = "on_top" if status == "ok" else status
    return {"status": status, "ceiling_ft_msl": ceiling, "ceiling_ft_agl": ceiling_agl, "visibility_sm": vis_sm,
            "max_alt_under_ceiling_ft": under_max, "layers": lay, "notes": notes}


async def route_profile(route: dict, flight_level: int, departure: datetime, tas_kt: float,
                        climb_fpm: float = 800, climb_tas_kt: float = 100, spacing_nm: float = 40) -> dict:
    alt_ft = flight_level * 100
    samples = _sample(route["waypoints"], spacing_nm)
    total = samples[-1]["dist_nm"]
    climb_h = alt_ft / climb_fpm / 60
    climb_nm = climb_h * climb_tas_kt

    def eta(d: float) -> datetime:
        h = d / climb_tas_kt if d <= climb_nm else climb_h + (d - climb_nm) / tas_kt
        return departure + timedelta(hours=h)

    # fetch whole 12-hour blocks so nearby departure times/altitudes reuse one cached request
    def _block(t: datetime, up: bool) -> datetime:
        t = t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        h = (t.hour // 12) * 12
        b = t.replace(hour=h)
        return b + timedelta(hours=12) if up else b
    end = _block(eta(total) + timedelta(hours=2), True)
    start = _block(departure - timedelta(hours=1), False)
    now = datetime.now(timezone.utc)
    if end > now + timedelta(days=15):
        raise ValueError("GFS guidance only reaches about 15 days ahead.")
    data = await fetch_gfs([s["lat"] for s in samples], [s["lon"] for s in samples], start, end)

    out = []
    for s, d in zip(samples, data):
        h = d["hourly"]
        times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in h["time"]]
        t_eta = eta(s["dist_nm"])
        i = min(range(len(times)), key=lambda k: abs((times[k] - t_eta).total_seconds()))
        col = []
        for lev in LEVELS:
            z = h.get(f"geopotential_height_{lev}hPa", [None])[i]
            if z is None:
                continue
            col.append({"hpa": lev, "h_ft": z * FT, "t": h[f"temperature_{lev}hPa"][i], "rh": h[f"relative_humidity_{lev}hPa"][i],
                        "cc": h[f"cloud_cover_{lev}hPa"][i], "wspd": h[f"wind_speed_{lev}hPa"][i], "wdir": h[f"wind_direction_{lev}hPa"][i]})
        elev_ft = (d.get("elevation") or 0) * FT
        col = sorted([c for c in col if c["h_ft"] > elev_ft - 200], key=lambda c: c["h_ft"])
        wdir, wspd = _wind_at(col, alt_ft)
        t_cruise = _interp_level(col, alt_ft, "t")
        rh_cruise = _interp_level(col, alt_ft, "rh")
        cc_cruise = _interp_level(col, alt_ft, "cc")
        clouds = _layers(col, lambda c: (c["cc"] or 0) >= 50 or (c["rh"] or 0) >= 92)
        ice = []
        for sev in ("moderate", "light", "trace"):
            for b in _layers(col, lambda c, sev=sev: _icing(c) == sev):
                ice.append({"severity": sev, "base_ft": b[0], "top_ft": b[1]})
        code = h["weather_code"][i]
        vis = (h.get("visibility") or [None] * (i + 1))[i]
        vfr = vfr_assessment(col, clouds, alt_ft, elev_ft, vis, WX_CODES.get(code, str(code)))
        in_cloud = any(lo - 300 <= alt_ft <= hi + 300 for lo, hi in clouds)
        ice_at_alt = [x["severity"] for x in ice if x["base_ft"] - 500 <= alt_ft <= x["top_ft"] + 500]
        out.append({
            "label": s["label"], "dist_nm": round(s["dist_nm"]), "lat": round(s["lat"], 2), "lon": round(s["lon"], 2),
            "time_et": et(t_eta), "time_utc": t_eta.strftime("%Y-%m-%d %H:%MZ"), "model_valid_utc": times[i].strftime("%d %H:00Z"),
            "terrain_ft": int(round(elev_ft, -1)),
            "freezing_level_ft": None if h["freezing_level_height"][i] is None else int(round(h["freezing_level_height"][i] * FT, -2)),
            "cruise": {"alt_ft": alt_ft, "temp_c": None if t_cruise is None else round(t_cruise, 1),
                       "rh_pct": None if rh_cruise is None else round(rh_cruise),
                       "cloud_pct": None if cc_cruise is None else round(cc_cruise),
                       "wind": None if wdir is None else f"{round(wdir):03d}/{round(wspd)}",
                       "wind_dir": None if wdir is None else round(wdir), "wind_kt": None if wspd is None else round(wspd),
                       "in_cloud": in_cloud, "icing_risk": ice_at_alt[0] if ice_at_alt else None},
            "cloud_layers_ft": clouds, "icing_layers": ice, "vfr": vfr,
            "surface": {"weather": WX_CODES.get(code, str(code)), "precip_mm_h": h["precipitation"][i],
                        "low_cloud_pct": h["cloud_cover_low"][i], "mid_cloud_pct": h["cloud_cover_mid"][i],
                        "high_cloud_pct": h["cloud_cover_high"][i],
                        "temp_c": h["temperature_2m"][i], "cape": h["cape"][i],
                        "wind": None if h["wind_direction_10m"][i] is None else
                        f"{round(h['wind_direction_10m'][i]):03d}/{round(h['wind_speed_10m'][i])}"
                        + (f"G{round(h['wind_gusts_10m'][i])}" if (h['wind_gusts_10m'][i] or 0) >= (h['wind_speed_10m'][i] or 0) + 8 else "")},
            "column": [{"hpa": c["hpa"], "alt_ft": int(round(c["h_ft"], -2)), "temp_c": c["t"], "rh": c["rh"], "cloud": c["cc"]} for c in col],
        })
    # route-average wind component along track at cruise
    comps = []
    for a, b in zip(out, out[1:]):
        if a["cruise"]["wind_dir"] is None:
            continue
        tc = awc.gc_course_true(a["lat"], a["lon"], b["lat"], b["lon"])
        comps.append(a["cruise"]["wind_kt"] * math.cos(math.radians(a["cruise"]["wind_dir"] - tc)))
    head = sum(comps) / len(comps) if comps else 0.0
    return {
        "route": route["path"], "flight_level": flight_level, "departure_et": et(departure),
        "arrival_et": et(eta(total)), "total_nm": round(total),
        "avg_headwind_kt": round(head), "est_groundspeed_kt": round(tas_kt - head),
        "points": out,
        "vfr_summary": {k: sum(1 for p in out if p["vfr"]["status"] == k) for k in ("ok", "on_top", "below_layer", "marginal", "imc")},
        "source": "NOAA GFS (0.25°) via Open-Meteo, timed to aircraft position. Icing = model temperature 0 to -20 °C with RH/cloud (a proxy, not an official icing forecast).",
    }


def summarize(profile: dict) -> list[dict]:
    """Compact per-point lines for chat."""
    rows = []
    for p in profile["points"]:
        c = p["cruise"]
        rows.append({"nm": p["dist_nm"], "time": p["time_et"], "fzl_ft": p["freezing_level_ft"], "temp_c": c["temp_c"],
                     "in_cloud": c["in_cloud"], "icing": c["icing_risk"], "wind": c["wind"],
                     "clouds_ft": p["cloud_layers_ft"], "wx": p["surface"]["weather"], "precip": p["surface"]["precip_mm_h"],
                     "sfc_wind": p["surface"]["wind"], "cape": p["surface"]["cape"],
                     "terrain_ft": p["terrain_ft"],
                     "vfr": p["vfr"]["status"], "ceiling_agl": p["vfr"]["ceiling_ft_agl"], "vis_sm": p["vfr"]["visibility_sm"],
                     "layers": [f"{l['cover']} {l['base_ft']}-{l['top_ft']}" for l in p["vfr"]["layers"]],
                     "vfr_notes": p["vfr"]["notes"]})
    return rows
