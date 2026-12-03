"""Thin client for the aviationweather.gov Data API (https://aviationweather.gov/data/api/)."""
from __future__ import annotations

import asyncio
import math
from typing import Any

import httpx

BASE = "https://aviationweather.gov"
API = f"{BASE}/api/data"
HEADERS = {"User-Agent": "flightplanner/0.1 (personal flight planning tool)"}

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(headers=HEADERS, timeout=30.0, follow_redirects=True)
    return _client


async def _get(endpoint: str, params: dict) -> httpx.Response:
    """GET with retries: aviationweather.gov sometimes answers 502/503/504 or drops the connection."""
    params = {k: v for k, v in params.items() if v is not None}
    last: Exception | None = None
    for attempt in range(4):
        try:
            r = await client().get(f"{API}/{endpoint}", params=params)
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"{r.status_code} from aviationweather.gov", request=r.request, response=r)
            return r
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            last = e
            await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"aviationweather.gov /{endpoint} unavailable after retries: {last}")


async def _get_json(endpoint: str, **params: Any) -> Any:
    r = await _get(endpoint, params)
    if r.status_code == 204 or not r.content:
        return []
    r.raise_for_status()
    return r.json()


async def _get_text(endpoint: str, **params: Any) -> str:
    r = await _get(endpoint, params)
    r.raise_for_status()
    return r.text


# ---------------------------------------------------------------- route / geo

def gc_distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(a))


def gc_course_true(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def normalize_route(route: str) -> str:
    """'KDEN DBL KSLC' / 'KDEN-DBL-KSLC' -> 'KDEN.DBL.KSLC' (AWC flightpath format)."""
    parts = [p for p in route.upper().replace("-", " ").replace(",", " ").replace(".", " ").split() if p not in ("DCT", "DIRECT")]
    return ".".join(parts)


async def resolve_route(route: str) -> dict:
    """Resolve airports / navaids / fixes to coordinates using the AWC flightpath service."""
    path = normalize_route(route)
    data = await _get_json("flightpath", path=path)
    points = []
    for f in data.get("features", []):
        if f["geometry"]["type"] == "Point":
            lon, lat = f["geometry"]["coordinates"]
            pr = f["properties"]
            points.append({"id": pr.get("id"), "name": (pr.get("name") or "").strip(), "type": pr.get("type"),
                           "lat": lat, "lon": lon, "idx": pr.get("path_idx", len(points))})
    points.sort(key=lambda p: p["idx"])
    if len(points) < 2:
        raise ValueError(f"Could not resolve route '{route}' (normalized '{path}'). Use ICAO airport ids, navaid ids or fixes.")
    legs, total = [], 0.0
    for a, b in zip(points, points[1:]):
        d = gc_distance_nm(a["lat"], a["lon"], b["lat"], b["lon"])
        total += d
        legs.append({"from": a["id"], "to": b["id"], "dist_nm": round(d, 1),
                     "true_course": round(gc_course_true(a["lat"], a["lon"], b["lat"], b["lon"]))})
    return {"path": path, "waypoints": points, "legs": legs, "total_nm": round(total, 1)}


def route_bbox(points: list[dict], margin_deg: float = 1.5) -> tuple[float, float, float, float]:
    lats = [p["lat"] for p in points]
    lons = [p["lon"] for p in points]
    return (min(lats) - margin_deg, min(lons) - margin_deg, max(lats) + margin_deg, max(lons) + margin_deg)


def _poly_bbox(coords: list[dict]) -> tuple[float, float, float, float] | None:
    try:
        lats = [float(c["lat"]) for c in coords]
        lons = [float(c["lon"]) for c in coords]
    except (KeyError, TypeError, ValueError):
        return None
    if not lats:
        return None
    return (min(lats), min(lons), max(lats), max(lons))


def _bbox_overlap(a, b) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


# ---------------------------------------------------------------- products

async def metars(ids: str, hours: float = 2) -> list[dict]:
    data = await _get_json("metar", ids=ids, format="json", hours=hours)
    keep = ("icaoId", "name", "reportTime", "rawOb", "fltCat", "temp", "dewp", "wdir", "wspd", "wgst", "visib", "altim", "clouds", "wxString")
    return [{k: m.get(k) for k in keep if m.get(k) is not None} for m in data]


async def tafs(ids: str) -> list[dict]:
    data = await _get_json("taf", ids=ids, format="json")
    return [{"icaoId": t.get("icaoId"), "issueTime": t.get("issueTime"), "rawTAF": t.get("rawTAF")} for t in data]


async def pireps(station: str, distance_nm: int = 150, age_hours: float = 3, flight_level: int | None = None) -> list[dict]:
    data = await _get_json("pirep", id=station, distance=distance_nm, age=age_hours, format="json",
                           level=(flight_level * 100 if flight_level else None))
    return [{"rawOb": p.get("rawOb"), "acType": p.get("acType"), "fltLvl": p.get("fltLvl"),
             "obsTime": p.get("obsTime")} for p in data][:60]


async def advisories(points: list[dict], fl_low: int, fl_high: int) -> dict:
    """SIGMETs/convective SIGMETs, G-AIRMETs and CWAs whose area touches the route corridor."""
    box = route_bbox(points, 1.0)
    out: dict[str, list] = {"sigmets": [], "gairmets": [], "cwas": []}

    for s in await _get_json("airsigmet", format="json"):
        bb = _poly_bbox(s.get("coords") or [])
        if bb and _bbox_overlap(bb, box):
            out["sigmets"].append({"type": s.get("airSigmetType"), "hazard": s.get("hazard"), "severity": s.get("severity"),
                                   "alt_low": s.get("altitudeLow1"), "alt_high": s.get("altitudeHi1"),
                                   "raw": s.get("rawAirSigmet")})

    for g in await _get_json("gairmet", format="json"):
        bb = _poly_bbox(g.get("coords") or [])
        if not bb or not _bbox_overlap(bb, box):
            continue
        base, top = g.get("base"), g.get("top")
        # base/top are hundreds of feet strings ("SFC", "FZL", "120"); keep if the band could touch our altitudes
        def _num(v, dflt):
            try:
                return int(v)
            except (TypeError, ValueError):
                return dflt
        b, t = _num(base, 0), _num(top, 999)
        if g.get("hazard") not in ("FZLVL", "M_FZLVL") and (t < fl_low - 20 or b > fl_high + 20):
            continue
        out["gairmets"].append({"product": g.get("product"), "hazard": g.get("hazard"), "severity": g.get("severity"),
                                "forecastHour": g.get("forecastHour"), "validTime": g.get("validTime"),
                                "base": base, "top": top, "level": g.get("level"), "due_to": g.get("due_to")})

    for c in await _get_json("cwa", format="json"):
        bb = _poly_bbox(c.get("coords") or [])
        if bb and _bbox_overlap(bb, box):
            out["cwas"].append({"cwsu": c.get("cwsu"), "hazard": c.get("hazard"), "raw": c.get("rawText")})

    # G-AIRMETs come as many forecast snapshots; dedupe
    seen, dedup = set(), []
    for g in out["gairmets"]:
        key = (g["hazard"], g["forecastHour"], g["base"], g["top"], g["severity"], g["level"])
        if key not in seen:
            seen.add(key)
            dedup.append(g)
    out["gairmets"] = dedup[:80]
    return out


async def airports(ids: str) -> list[dict]:
    data = await _get_json("airport", ids=ids, format="json")
    keep = ("icaoId", "name", "state", "lat", "lon", "elev", "magdec", "tower", "freqs", "runways")
    return [{k: a.get(k) for k in keep if a.get(k) is not None} for a in data]


async def forecast_discussion(office: str) -> str:
    text = await _get_text("fcstdisc", cwa=office.lower(), type="afd")
    return text[:8000]


async def nearest_station(lat: float, lon: float) -> str | None:
    """Closest METAR/TAF station to a point (used for map centering)."""
    for span in (0.5, 1.0, 2.0):
        data = await _get_json("stationinfo", bbox=f"{lat-span:.3f},{lon-span:.3f},{lat+span:.3f},{lon+span:.3f}", format="json")
        if data:
            best = min(data, key=lambda s: gc_distance_nm(lat, lon, s["lat"], s["lon"]))
            return best.get("icaoId") or best.get("id")
    return None


def parse_magdec(v: str | None) -> float | None:
    """'08E' -> -8 (subtract east), '05W' -> +5. Returns value to ADD to true to get magnetic."""
    if not v:
        return None
    v = v.strip().upper()
    try:
        deg = float(v[:-1])
    except ValueError:
        return None
    return -deg if v.endswith("E") else deg
