"""FAA NASR 28-day subscription (CSV): frequencies, ARTCC boundaries, AWOS/ASOS phones, FSS.

Downloaded on first use for the current AIRAC cycle into data/nasr/ and cached; nothing is sent anywhere.
Source: https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/
"""
from __future__ import annotations

import csv
import io
import math
import threading
import zipfile
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import httpx

NASR_DIR = Path(__file__).resolve().parent.parent / "data" / "nasr"
BASE = "https://nfdc.faa.gov/webContent/28DaySub/extra"
DATASETS = ("FRQ", "ARB", "AWOS", "FSS", "APT")
_REF_CYCLE = date(2025, 1, 23)  # a known NASR effective date; cycles are every 28 days
_lock = threading.Lock()


def current_cycle(today: date | None = None) -> date:
    today = today or date.today()
    n = (today - _REF_CYCLE).days // 28
    return _REF_CYCLE + timedelta(days=28 * n)


def _cycle_dir(cycle: date) -> Path:
    return NASR_DIR / cycle.isoformat()


def ensure_data() -> Path:
    """Download the needed CSV datasets for the current cycle (falls back to the newest cached cycle)."""
    with _lock:
        cycle = current_cycle()
        d = _cycle_dir(cycle)
        if all((d / f"{ds}.ok").exists() for ds in DATASETS):
            return d
        d.mkdir(parents=True, exist_ok=True)
        tag = cycle.strftime("%d_%b_%Y")
        try:
            with httpx.Client(timeout=120, follow_redirects=True) as c:
                for ds in DATASETS:
                    if (d / f"{ds}.ok").exists():
                        continue
                    r = c.get(f"{BASE}/{tag}_{ds}_CSV.zip")
                    r.raise_for_status()
                    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                        for name in z.namelist():
                            if name.endswith(".csv"):
                                (d / Path(name).name).write_bytes(z.read(name))
                    (d / f"{ds}.ok").write_text("ok")
            return d
        except Exception:
            cached = sorted(p for p in NASR_DIR.glob("20*") if all((p / f"{ds}.ok").exists() for ds in DATASETS))
            if cached:
                return cached[-1]
            raise


def _rows(name: str) -> list[dict]:
    with open(ensure_data() / name, newline="", encoding="utf-8", errors="replace") as f:
        return list(csv.DictReader(f))


def cycle_effective() -> str:
    return ensure_data().name


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def dist_nm(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(a))


def bearing(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def is_vhf_voice(freq: str) -> bool:
    f = _f(freq)
    return f is not None and 118.0 <= f < 137.0 and f != 121.5


@lru_cache(maxsize=1)
def frequencies() -> list[dict]:
    return _rows("FRQ.csv")


@lru_cache(maxsize=1)
def _by_serviced() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in frequencies():
        out.setdefault(r["SERVICED_FACILITY"], []).append(r)
    return out


def airport_frequencies(ident: str) -> list[dict]:
    """All frequency records that serve an airport (its own CTAF/tower/ground/ATIS/AWOS plus the
    approach/departure/clearance facilities that serve it). ident without the K: 'BTP'."""
    ident = ident.upper()
    if len(ident) == 4 and ident.startswith("K"):
        ident = ident[1:]
    return _by_serviced().get(ident, [])


@lru_cache(maxsize=1)
def artcc_polygons() -> dict[str, list[tuple[float, float]]]:
    polys: dict[str, list[tuple[int, float, float]]] = {}
    for r in _rows("ARB_SEG.csv"):
        if r["TYPE"] == "ARTCC" and r["ALTITUDE"] == "LOW":
            lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
            if lat is not None and lon is not None:
                polys.setdefault(r["LOCATION_ID"], []).append((int(r["POINT_SEQ"]), lat, lon))
    return {k: [(la, lo) for _, la, lo in sorted(v)] for k, v in polys.items()}


@lru_cache(maxsize=1)
def artcc_names() -> dict[str, str]:
    return {r["LOCATION_ID"]: r["LOCATION_NAME"].title() for r in _rows("ARB_BASE.csv")}


def _in_poly(lat: float, lon: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    for (la1, lo1), (la2, lo2) in zip(poly, poly[1:] + poly[:1]):
        if (la1 > lat) != (la2 > lat):
            x = lo1 + (lat - la1) * (lo2 - lo1) / (la2 - la1)
            if lon < x:
                inside = not inside
    return inside


def artcc_at(lat: float, lon: float) -> str | None:
    for ident, poly in artcc_polygons().items():
        if ident.startswith("Z") and len(ident) == 3 and _in_poly(lat, lon, poly):
            return ident
    return None


@lru_cache(maxsize=1)
def rcag_low_sites() -> list[dict]:
    """Center remote sites with low-altitude sector VHF frequencies."""
    sites: dict[tuple, dict] = {}
    for r in frequencies():
        if r["FACILITY_TYPE"] != "RCAG" or "LOW" not in r["SECTORIZATION"] or not is_vhf_voice(r["FREQ"]):
            continue
        lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
        if lat is None:
            continue
        # The site's own record carries its location; airport-serviced rows carry the airport's location.
        key = (r["FACILITY"], r["ARTCC_OR_FSS_ID"])
        s = sites.setdefault(key, {"site": r["FACILITY"].title(), "artcc": r["ARTCC_OR_FSS_ID"], "freqs": set(),
                                   "lat": None, "lon": None, "pts": []})
        s["freqs"].add(r["FREQ"])
        if r["SERVICED_SITE_TYPE"] == "RCAG":
            s["lat"], s["lon"] = lat, lon
        s["pts"].append((lat, lon))
    out = []
    for s in sites.values():
        if s["lat"] is None:
            s["lat"] = sum(p[0] for p in s["pts"]) / len(s["pts"])
            s["lon"] = sum(p[1] for p in s["pts"]) / len(s["pts"])
        out.append({"site": s["site"], "artcc": s["artcc"], "freqs": sorted(s["freqs"], key=float),
                    "lat": s["lat"], "lon": s["lon"]})
    return out


@lru_cache(maxsize=1)
def approach_facilities() -> list[dict]:
    """Approach controls (TRACON/RAPCON) with their VHF approach sectors, located at their main airport."""
    fac: dict[str, dict] = {}
    for r in frequencies():
        if r["FACILITY_TYPE"] not in ("ATCT-TRACON", "TRACON", "ATCT-RAPCON", "ATCT-RATCF", "CERAP"):
            continue
        if r["FACILITY"] != r["SERVICED_FACILITY"] or not is_vhf_voice(r["FREQ"]):
            continue
        use = r["FREQ_USE"]
        if not ("APCH" in use or "DEP" in use) or "STAR" in use or " DP" in use or use.endswith("DP"):
            continue
        lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
        f = fac.setdefault(r["FACILITY"], {"id": r["FACILITY"], "call": (r["PRIMARY_APPROACH_RADIO_CALL"] or r["FAC_NAME"]).title(),
                                           "lat": lat, "lon": lon, "sectors": []})
        f["sectors"].append({"freq": r["FREQ"], "sector": r["SECTORIZATION"].strip(), "use": use})
    return list(fac.values())


def pick_sector(sectors: list[dict], brg: float, alt_ft: int) -> list[dict]:
    """Approach sectors matching a bearing from the facility and altitude (from strings like
    '120-295 8000 FT & BLW', '246-074 ABV 8000 FT', 'ABV 6000 FT')."""
    import re

    def ok(sec: str) -> bool:
        m = re.search(r"(\d{3})-(\d{3})", sec)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            inside = a <= brg <= b if a <= b else (brg >= a or brg <= b)
            if not inside:
                return False
        m = re.search(r"(\d{3,5}) FT & BLW", sec)
        if m and alt_ft > int(m.group(1)):
            return False
        m = re.search(r"ABV (\d{3,5}) FT", sec)
        if m and alt_ft <= int(m.group(1)):
            return False
        return True

    seen, out = set(), []
    for s in sectors:
        if "/P" in s["use"] or "APCH/DEP/P" in s["use"]:
            if ok(s["sector"]) and s["freq"] not in seen:
                seen.add(s["freq"])
                out.append(s)
    if not out:
        out = [s for s in sectors if "/P" in s["use"]][:2]
    return out


@lru_cache(maxsize=1)
def fss_names() -> dict[str, str]:
    return {r["FSS_ID"]: r["VOICE_CALL"].title() for r in _rows("FSS_BASE.csv")}


@lru_cache(maxsize=1)
def fss_outlets() -> list[dict]:
    out = []
    for r in frequencies():
        if r["FACILITY_TYPE"] == "RCO" and is_vhf_voice(r["FREQ"]):
            lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
            if lat is not None:
                out.append({"outlet": r["FAC_NAME"].title(), "fss": r["ARTCC_OR_FSS_ID"], "freq": r["FREQ"],
                            "lat": lat, "lon": lon})
    return out


@lru_cache(maxsize=1)
def awos() -> dict[str, dict]:
    return {r["ASOS_AWOS_ID"]: r for r in _rows("AWOS.csv")}


@lru_cache(maxsize=1)
def airports() -> dict[str, dict]:
    """Open public-use airports (APT_BASE) keyed by FAA id, with runways and attendance attached."""
    out = {}
    for r in _rows("APT_BASE.csv"):
        if r["SITE_TYPE_CODE"] != "A" or r["ARPT_STATUS"] != "O":
            continue
        lat, lon = _f(r["LAT_DECIMAL"]), _f(r["LONG_DECIMAL"])
        if lat is None or lon is None:
            continue
        out[r["ARPT_ID"]] = {"id": r["ARPT_ID"], "icao": r["ICAO_ID"] or r["ARPT_ID"], "name": r["ARPT_NAME"].title(),
                             "city": r["CITY"].title(), "state": r["STATE_CODE"], "lat": lat, "lon": lon,
                             "elev_ft": _f(r["ELEV"]), "use": r["FACILITY_USE_CODE"], "fuel": r["FUEL_TYPES"],
                             "tower": r["TWR_TYPE_CODE"], "landing_fee": r["LNDG_FEE_FLAG"] == "Y",
                             "part139": r["FAR_139_TYPE_CODE"], "services": r["OTHER_SERVICES"],
                             "airframe_repair": r["AIRFRAME_REPAIR_SER_CODE"], "engine_repair": r["PWR_PLANT_REPAIR_SER"],
                             "lighting": r["LGT_SKED"], "runways": [], "attendance": []}
    for r in _rows("APT_RWY.csv"):
        a = out.get(r["ARPT_ID"])
        if a is not None and _f(r["RWY_LEN"]):
            a["runways"].append({"id": r["RWY_ID"], "len_ft": int(_f(r["RWY_LEN"])), "width_ft": int(_f(r["RWY_WIDTH"]) or 0),
                                 "surface": r["SURFACE_TYPE_CODE"], "lights": r["RWY_LGT_CODE"]})
    for r in _rows("APT_ATT.csv"):
        a = out.get(r["ARPT_ID"])
        if a is not None:
            a["attendance"].append({"month": r["MONTH"], "day": r["DAY"], "hours": r["HOUR"]})
    return out
