"""Winds and temperatures aloft at a flight level along a route.

aviationweather.gov retired its FD wind/temp tables (NAM retirement, SCN26-47), so numeric values
come from the NOAA GFS model via the free Open-Meteo API. Use the GFA winds/temps screenshots
from aviationweather.gov to cross-check visually.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone

from . import awc


class QuotaError(RuntimeError):
    """Open-Meteo daily quota exhausted."""


OPEN_METEO = "https://api.open-meteo.com/v1/gfs"
_cache: dict[str, tuple[float, list]] = {}  # the 10-day fetch doesn't depend on departure time: reuse it
LEVELS_HPA = [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200, 150, 100]


def pressure_at_ft(alt_ft: float) -> float:
    """ISA pressure (hPa) for a pressure altitude in feet."""
    if alt_ft <= 36089:
        return 1013.25 * (1 - 6.8755856e-6 * alt_ft) ** 5.2558797
    return 226.32 * math.exp(-4.80634e-5 * (alt_ft - 36089))


def isa_temp_c(alt_ft: float) -> float:
    return 15 - 1.98 * alt_ft / 1000 if alt_ft <= 36089 else -56.5


def _bracket(p: float) -> tuple[int, int, float]:
    """Pressure levels above/below p and log-pressure interpolation weight toward the upper level."""
    for hi, lo in zip(LEVELS_HPA, LEVELS_HPA[1:]):  # hi = higher pressure (lower altitude)
        if lo <= p <= hi:
            w = (math.log(hi) - math.log(p)) / (math.log(hi) - math.log(lo))
            return hi, lo, w
    edge = LEVELS_HPA[0] if p > LEVELS_HPA[0] else LEVELS_HPA[-1]
    return edge, edge, 0.0


def sample_route(points: list[dict], spacing_nm: float = 80) -> list[dict]:
    """Waypoints plus intermediate points, each tagged with leg index and along-route distance."""
    samples, cum = [], 0.0
    for i, (a, b) in enumerate(zip(points, points[1:])):
        d = awc.gc_distance_nm(a["lat"], a["lon"], b["lat"], b["lon"])
        n = max(1, math.ceil(d / spacing_nm))
        for k in range(n):
            f = k / n
            samples.append({"leg": i, "lat": a["lat"] + (b["lat"] - a["lat"]) * f,
                            "lon": a["lon"] + (b["lon"] - a["lon"]) * f,
                            "dist_nm": cum + d * f, "label": a["id"] if k == 0 else None})
        cum += d
    last = points[-1]
    samples.append({"leg": len(points) - 2, "lat": last["lat"], "lon": last["lon"], "dist_nm": cum, "label": last["id"]})
    return samples


async def winds_temps_along_route(points: list[dict], flight_level: int, departure_utc: str | None = None,
                                  groundspeed_guess_kt: float = 150) -> dict:
    alt_ft = flight_level * 100
    p = pressure_at_ft(alt_ft)
    hi, lo, w = _bracket(p)
    samples = sample_route(points)
    vars_ = []
    for lev in sorted({hi, lo}):
        vars_ += [f"wind_speed_{lev}hPa", f"wind_direction_{lev}hPa", f"temperature_{lev}hPa"]
    params = {
        "latitude": ",".join(f"{s['lat']:.3f}" for s in samples),
        "longitude": ",".join(f"{s['lon']:.3f}" for s in samples),
        "hourly": ",".join(vars_),
        "wind_speed_unit": "kn",
        "forecast_days": 10,
        "timezone": "GMT",
    }
    import time as _time
    key = repr(sorted(params.items()))
    hit = _cache.get(key)
    last, data = None, None
    if hit and _time.time() - hit[0] < 1800:
        data = hit[1]
    for attempt in range(0 if data is not None else 5):  # transient errors / rate limits: retry with backoff
        try:
            r = await awc.client().get(OPEN_METEO, params=params)
            if r.status_code == 429:
                if "daily" in r.text.lower():  # daily quota exhausted: retrying won't help until tomorrow
                    raise QuotaError("Open-Meteo daily request limit reached (free GFS source); try again after midnight UTC. "
                                       "Existing reports are unchanged.")
                last = RuntimeError("rate limited (429)")
                await asyncio.sleep(20 + 10 * attempt)
                continue
            r.raise_for_status()
            data = r.json()
            _cache[key] = (_time.time(), data)
            break
        except QuotaError:
            raise
        except Exception as e:
            last = e
            await asyncio.sleep(1.5 * (attempt + 1))
    if data is None:
        raise RuntimeError(f"Winds aloft unavailable after retries ({type(last).__name__}: {last})")
    if isinstance(data, dict):
        data = [data]

    dep = datetime.now(timezone.utc)
    if departure_utc:
        dep = datetime.fromisoformat(departure_utc.replace("Z", "+00:00"))
        if dep.tzinfo is None:
            dep = dep.replace(tzinfo=timezone.utc)

    out = []
    for s, d in zip(samples, data):
        hourly = d["hourly"]
        times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in hourly["time"]]
        eta = dep.timestamp() + s["dist_nm"] / groundspeed_guess_kt * 3600
        idx = min(range(len(times)), key=lambda i: abs(times[i].timestamp() - eta))

        def uv(lev):
            spd = hourly[f"wind_speed_{lev}hPa"][idx] or 0.0
            dr = hourly[f"wind_direction_{lev}hPa"][idx] or 0.0
            rad = math.radians(dr)
            return -spd * math.sin(rad), -spd * math.cos(rad), hourly[f"temperature_{lev}hPa"][idx]

        u1, v1, t1 = uv(hi)
        u2, v2, t2 = uv(lo)
        u, v = u1 + (u2 - u1) * w, v1 + (v2 - v1) * w
        temp = None if t1 is None or t2 is None else t1 + (t2 - t1) * w
        spd = math.hypot(u, v)
        wdir = (math.degrees(math.atan2(-u, -v)) + 360) % 360
        out.append({
            "label": s["label"], "leg": s["leg"], "lat": round(s["lat"], 2), "lon": round(s["lon"], 2),
            "dist_nm": round(s["dist_nm"]), "valid_utc": times[idx].strftime("%Y-%m-%d %H:%MZ"),
            "wind_dir_true": round(wdir), "wind_kt": round(spd),
            "temp_c": None if temp is None else round(temp, 1),
            "isa_dev_c": None if temp is None else round(temp - isa_temp_c(alt_ft), 1),
        })
    return {
        "flight_level": flight_level,
        "pressure_hpa": round(p),
        "interpolated_between_hpa": [hi, lo],
        "source": "NOAA GFS via Open-Meteo (aviationweather.gov FD winds tables are discontinued)",
        "samples": out,
    }
