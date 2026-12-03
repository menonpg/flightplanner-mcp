"""Gridded weather maps for the report's "Weather maps" tab, straight from NOAA GFS 0.25° on NOMADS (no API key, no quota).

One GRIB2 subset per forecast hour, cut to the route's box, cached in data/gfs_cache/<run>/. Fields are interpolated to
the cruise altitude, packed as uint8 layers and drawn in the browser (canvas). Also fetches the official WPC
medium-range surface prog (fronts) for days 3-7.

Packed layers (per frame, row 0 = north):
  cat   flight category from ceiling + visibility: 0 VFR, 1 MVFR, 2 IFR, 3 LIFR
  ceil  ceiling ft AGL / 100 (255 = no ceiling)       tcc   total cloud %        calt  cloud % at cruise altitude
  talt  temperature at cruise °C: q/2 - 50           t2m   2 m temperature °C: q/2 - 50
  u, v  wind at cruise kt: q - 127                     pmsl  sea-level pressure hPa: q/4 + 970 (approx; see PMSL_*)
  prate precipitation mm/h: (q/40)^2                   ptype 0 none, 1 rain, 2 snow, 3 freezing/mixed
  vis   visibility sm: q/10                            frz   freezing level ft MSL / 100
  tfp   thermal front parameter on 850 hPa theta-e (q - 127, 255 = not a frontal zone)
  adv   850 hPa temperature advection along the front: 0 cold air advancing, 1 neutral, 2 warm air advancing
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import shutil
import time
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "gfs_cache"
BASEMAP = Path(__file__).resolve().parent / "static" / "basemap_na.json"
FILTER = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25_1hr.pl"
PROD = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod"
LEVELS = [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500]
UA = {"User-Agent": "flightplanner-briefing/1.0"}
LAYERS = ["cat", "ceil", "tcc", "calt", "talt", "t2m", "u", "v", "pmsl", "prate", "ptype", "vis", "frz", "tfp", "adv"]
PMSL_BASE, PMSL_STEP = 960.0, 0.25
MS2KT = 1.943844


# ---------- fetching ----------

def _cycle_ok(cl: httpx.Client, run: datetime, max_fh: int) -> bool:
    d = f"{PROD}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{max_fh:03d}.idx"
    try:
        return cl.head(d, timeout=20).status_code == 200
    except httpx.HTTPError:
        return False


def latest_run(max_valid: datetime) -> datetime:
    """Newest GFS cycle whose files already reach `max_valid`."""
    now = datetime.now(timezone.utc)
    run = now.replace(minute=0, second=0, microsecond=0, hour=now.hour // 6 * 6)
    with httpx.Client(headers=UA, follow_redirects=True) as cl:
        for _ in range(8):
            fh = _fh_needed(run, max_valid)
            if fh <= 384 and _cycle_ok(cl, run, fh):
                return run
            run -= timedelta(hours=6)
    raise RuntimeError("No GFS run on NOMADS covers that time yet")


def _fh_needed(run: datetime, t: datetime) -> int:
    h = math.ceil((t - run).total_seconds() / 3600)
    return h if h <= 120 else int(math.ceil(h / 3) * 3)


def _avail_fhs(run: datetime, t: datetime) -> list[tuple[int, float]]:
    """Forecast hours (and weights) whose files bracket valid time t: hourly to 120 h, then 3-hourly."""
    h = (t - run).total_seconds() / 3600
    if h <= 120:
        return [(int(round(h)), 1.0)]
    lo = int(math.floor(h / 3) * 3)
    w = (h - lo) / 3
    return [(lo, 1 - w)] + ([(lo + 3, w)] if w > 1e-6 else [])


def _url(run: datetime, fh: int, box: tuple) -> str:
    s, n, w, e = box
    v = ["PRMSL", "VIS", "HGT", "TMP", "UGRD", "VGRD", "RH", "TCDC", "PRATE", "CRAIN", "CSNOW", "CFRZR", "CICEP"]
    lev = ["mean_sea_level", "surface", "cloud_ceiling", "0C_isotherm", "2_m_above_ground", "entire_atmosphere"] + [f"{p}_mb" for p in LEVELS]
    q = "&".join([f"dir=%2Fgfs.{run:%Y%m%d}%2F{run:%H}%2Fatmos", f"file=gfs.t{run:%H}z.pgrb2.0p25.f{fh:03d}"]
                 + [f"var_{x}=on" for x in v] + [f"lev_{x}=on" for x in lev]
                 + ["subregion=", f"toplat={n}", f"leftlon={w}", f"rightlon={e}", f"bottomlat={s}"])
    return f"{FILTER}?{q}"


def _fetch(cl: httpx.Client, run: datetime, fh: int, box: tuple) -> Path:
    d = CACHE / f"{run:%Y%m%d%H}" / "_".join(str(x) for x in box)
    f = d / f"f{fh:03d}.grb2"
    if f.exists() and f.stat().st_size > 1000:
        return f
    d.mkdir(parents=True, exist_ok=True)
    for k in range(4):
        try:
            r = cl.get(_url(run, fh, box), timeout=90)
            if r.status_code == 200 and r.content[:4] == b"GRIB":
                f.write_bytes(r.content)
                time.sleep(0.4)  # be polite to NOMADS
                return f
        except httpx.HTTPError:
            pass
        time.sleep(5 * (k + 1))
    raise RuntimeError(f"NOMADS download failed (GFS {run:%Y%m%d %H}Z f{fh:03d})")


def _prune(keep: datetime) -> None:
    if not CACHE.exists():
        return
    for d in CACHE.iterdir():
        if d.is_dir() and d.name < f"{keep - timedelta(hours=12):%Y%m%d%H}":
            shutil.rmtree(d, ignore_errors=True)


# ---------- decoding ----------

def _decode(path: Path) -> dict:
    import eccodes
    out: dict = {}
    with open(path, "rb") as fh:
        while (h := eccodes.codes_grib_new_from_file(fh)) is not None:
            try:
                if eccodes.codes_get(h, "stepType") != "instant":
                    continue
                key = (eccodes.codes_get(h, "shortName"), eccodes.codes_get(h, "typeOfLevel"), eccodes.codes_get(h, "level"))
                ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                vals = eccodes.codes_get_values(h).reshape(nj, ni).astype(np.float32)
                if eccodes.codes_get(h, "bitmapPresent"):
                    vals[vals == eccodes.codes_get(h, "missingValue")] = np.nan
                if eccodes.codes_get(h, "jScansPositively"):
                    vals = vals[::-1]
                out[key] = vals
                if "_lat" not in out:
                    lat1, lat2 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees"), eccodes.codes_get(h, "latitudeOfLastGridPointInDegrees")
                    lon1 = eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
                    out["_lat"] = (max(lat1, lat2), ni, nj, lon1 - 360 if lon1 > 180 else lon1)
            finally:
                eccodes.codes_release(h)
    return out


def _blend(fields: list[tuple[dict, float]]) -> dict:
    if len(fields) == 1:
        return fields[0][0]
    (a, wa), (b, wb) = fields
    out = {}
    for k, v in a.items():
        if k == "_lat" or k not in b:
            out[k] = v
        elif k[0] in ("crain", "csnow", "cfrzr", "cicep"):
            out[k] = v if wa >= wb else b[k]
        else:
            out[k] = v * wa + b[k] * wb
    return out


# ---------- derived fields ----------

def _smooth(a: np.ndarray, passes: int) -> np.ndarray:
    a = a.copy()
    for _ in range(passes):
        p = np.pad(a, 1, mode="edge")
        a = (p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:] + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:] + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]) / 9
    return a


def _at_altitude(g: dict, alt_m: float, var: str) -> np.ndarray:
    """Interpolate an isobaric field to a height (m MSL) using each level's geopotential height."""
    levs = [p for p in LEVELS if ("gh", "isobaricInhPa", p) in g and (var, "isobaricInhPa", p) in g]
    z = np.stack([g[("gh", "isobaricInhPa", p)] for p in levs])  # increasing height with decreasing p
    v = np.stack([g[(var, "isobaricInhPa", p)] for p in levs])
    out = np.full(z.shape[1:], np.nan, np.float32)
    out = np.where(alt_m <= z[0], v[0], out)
    for k in range(len(levs) - 1):
        lo, hi = z[k], z[k + 1]
        m = (alt_m > lo) & (alt_m <= hi)
        f = (alt_m - lo) / np.where(hi - lo == 0, 1, hi - lo)
        out = np.where(m, v[k] + (v[k + 1] - v[k]) * f, out)
    return np.where(alt_m > z[-1], v[-1], out)


def _fronts(g: dict, lat0: float, nj: int, ni: int) -> tuple[np.ndarray, np.ndarray]:
    """Thermal front parameter (Renard & Clarke 1965) on smoothed 850 hPa theta-e; NaN outside frontal zones."""
    t = g[("t", "isobaricInhPa", 850)]
    rh = g.get(("r", "isobaricInhPa", 850), np.full_like(t, 70))
    tc = t - 273.15
    e = np.clip(rh, 1, 100) / 100 * 6.112 * np.exp(17.67 * tc / (tc + 243.5))
    q = 0.622 * e / (850 - e)
    the = t * (1000 / 850) ** 0.2857 * np.exp(2.5e6 * q / (1004 * t))
    the = _smooth(the, 10)
    lats = lat0 - 0.25 * np.arange(nj)
    dy = 0.25 * 111.2 / 100  # units of 100 km
    dx = (0.25 * 111.2 * np.cos(np.radians(lats)) / 100)[:, None]
    gy, gx = np.gradient(the)
    gx, gy = gx / dx, -gy / dy  # row 0 is north
    mag = np.hypot(gx, gy)
    my, mx = np.gradient(mag)
    mx, my = mx / dx, -my / dy
    tfp = -(mx * gx + my * gy) / np.maximum(mag, 1e-6)
    zone = (mag > 2.5) & (mag < 40)
    u = g.get(("u", "isobaricInhPa", 850), np.zeros_like(t))
    v = g.get(("v", "isobaricInhPa", 850), np.zeros_like(t))
    adv = -(u * gx + v * gy) * 3.6  # K per hour (u in m/s, gradient per 100 km)
    return np.where(zone, tfp, np.nan), adv


def _pack(g: dict, alt_ft: float) -> dict[str, np.ndarray]:
    lat0, ni, nj, _ = g["_lat"]
    orog = g.get(("orog", "surface", 0), np.zeros((nj, ni), np.float32))
    ceil_m = g.get(("gh", "cloudCeiling", 0))
    ceil_agl = (ceil_m - orog) * 3.28084 if ceil_m is not None else np.full((nj, ni), np.nan, np.float32)
    ceil_agl = np.where(~np.isfinite(ceil_agl) | (ceil_agl > 40000), np.nan, np.maximum(ceil_agl, 0))
    vis_sm = g.get(("vis", "surface", 0), np.full((nj, ni), 24000.0)) / 1609.34
    cig = np.nan_to_num(ceil_agl, nan=1e9)
    cat = np.where((cig < 500) | (vis_sm < 1), 3, np.where((cig < 1000) | (vis_sm < 3), 2, np.where((cig <= 3000) | (vis_sm <= 5), 1, 0)))
    alt_m = alt_ft * 0.3048
    talt = _at_altitude(g, alt_m, "t") - 273.15
    ualt = _at_altitude(g, alt_m, "u") * MS2KT
    valt = _at_altitude(g, alt_m, "v") * MS2KT
    calt = _at_altitude(g, alt_m, "tcc") if ("tcc", "isobaricInhPa", 850) in g else np.zeros((nj, ni))
    tcc = g.get(("tcc", "atmosphere", 0), np.zeros((nj, ni)))
    t2m = g.get(("2t", "heightAboveGround", 2), np.full((nj, ni), 273.15)) - 273.15
    pmsl = g.get(("prmsl", "meanSea", 0), np.full((nj, ni), 101300.0)) / 100
    prate = g.get(("prate", "surface", 0), np.zeros((nj, ni))) * 3600  # kg/m2/s -> mm/h
    z = lambda k: g.get((k, "surface", 0), np.zeros((nj, ni)))
    ptype = np.where(prate < 0.05, 0, np.where((z("cfrzr") > 0.5) | (z("cicep") > 0.5), 3, np.where(z("csnow") > 0.5, 2, 1)))
    frz = g.get(("gh", "isothermZero", 0), np.full((nj, ni), np.nan)) * 3.28084
    tfp, adv = _fronts(g, lat0, nj, ni)

    def q(a, f, lo=0, hi=254):
        r = np.clip(np.round(f(a)), lo, hi)
        return np.where(np.isfinite(a), r, 255).astype(np.uint8)
    return {
        "cat": cat.astype(np.uint8), "ceil": q(ceil_agl, lambda a: a / 100), "tcc": q(tcc, lambda a: a, hi=100),
        "calt": q(calt, lambda a: a, hi=100), "talt": q(talt, lambda a: (a + 50) * 2), "t2m": q(t2m, lambda a: (a + 50) * 2),
        "u": q(ualt, lambda a: a + 127), "v": q(valt, lambda a: a + 127),
        "pmsl": q(pmsl, lambda a: (a - PMSL_BASE) / PMSL_STEP), "prate": q(prate, lambda a: np.sqrt(np.maximum(a, 0)) * 40),
        "ptype": ptype.astype(np.uint8), "vis": q(vis_sm, lambda a: np.minimum(a, 25) * 10), "frz": q(frz, lambda a: a / 100),
        "tfp": q(tfp, lambda a: a * 25 + 127, lo=0, hi=254),
        "adv": np.where(adv < -0.15, 0, np.where(adv > 0.15, 2, 1)).astype(np.uint8),
    }


# ---------- public ----------

def route_box(points: list[dict], pad_lat: float = 3.0, pad_lon: float = 4.0) -> tuple[int, int, int, int]:
    lats = [p["lat"] for p in points]
    lons = [p["lon"] for p in points]
    s, n = math.floor(min(lats) - pad_lat), math.ceil(max(lats) + pad_lat)
    w, e = math.floor(min(lons) - pad_lon), math.ceil(max(lons) + pad_lon)
    # keep a reasonable aspect for the map
    mid = math.cos(math.radians((s + n) / 2))
    while (e - w) * mid < (n - s) * 0.75:
        w, e = w - 1, e + 1
    while (n - s) < (e - w) * mid * 0.55:
        s, n = s - 1, n + 1
    return (s, n, w, e)


def basemap(box: tuple) -> list[list[float]]:
    s, n, w, e = box
    out = []
    for line in json.loads(BASEMAP.read_text()):
        pts = list(zip(line[::2], line[1::2]))
        cur: list[float] = []
        for x, y in pts:
            if w - 1 <= x <= e + 1 and s - 1 <= y <= n + 1:
                cur += [x, y]
            elif cur:
                if len(cur) > 2:
                    out.append(cur)
                cur = []
        if len(cur) > 2:
            out.append(cur)
    return out


def build_frames(points: list[dict], alt_ft: float, t0: datetime, t1: datetime) -> dict:
    """Hourly packed frames from t0 to t1 (UTC) over the route's box. Blocking: run it in a thread."""
    t0 = t0.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    t1 = t1.astimezone(timezone.utc)
    times = []
    t = t0
    while t <= t1 + timedelta(minutes=59):
        times.append(t)
        t += timedelta(hours=1)
    run = latest_run(times[-1])
    _prune(run)
    box = route_box(points)
    frames, meta = {k: [] for k in LAYERS}, None
    with httpx.Client(headers=UA, follow_redirects=True) as cl:
        decoded: dict[int, dict] = {}
        for t in times:
            parts = []
            for fh, w in _avail_fhs(run, t):
                if fh not in decoded:
                    decoded[fh] = _decode(_fetch(cl, run, fh, box))
                parts.append((decoded[fh], w))
            g = _blend(parts)
            meta = meta or g["_lat"]
            for k, a in _pack(g, alt_ft).items():
                frames[k].append(a)
            for old in [k for k in decoded if k < _avail_fhs(run, t)[0][0]]:
                decoded.pop(old)
    lat0, ni, nj, lon0 = meta
    return {
        "run": run.strftime("%Y-%m-%dT%H:00Z"), "box": box, "lat0": lat0, "lon0": lon0, "nx": ni, "ny": nj, "d": 0.25,
        "times": [x.strftime("%Y-%m-%dT%H:%MZ") for x in times],
        "hourly": all(len(_avail_fhs(run, x)) == 1 for x in times),
        "pmsl": [PMSL_BASE, PMSL_STEP],
        "order": LAYERS,  # zlib(layer-major uint8: layer, frame, row, col), base64
        "data": base64.b64encode(zlib.compress(b"".join(np.stack(frames[k]).tobytes() for k in LAYERS), 9)).decode(),
    }


async def frames_async(points: list[dict], alt_ft: float, t0: datetime, t1: datetime) -> dict:
    return await asyncio.to_thread(build_frames, points, alt_ft, t0, t1)


WPC_DAY = {3: "9jhwbg", 4: "9khwbg", 5: "9lhwbg", 6: "9mhwbg", 7: "9nhwbg"}


def wpc_prog(day_utc: datetime, out_dir: Path) -> dict | None:
    """Official WPC surface prog (fronts, pressure) valid 12Z on `day_utc`'s date, if it's 3-7 days out."""
    with httpx.Client(headers=UA, follow_redirects=True, timeout=30) as cl:
        for n, code in WPC_DAY.items():
            url = f"https://www.wpc.ncep.noaa.gov/medr/{code}_conus.gif"
            try:
                h = cl.head(url)
                issued = parsedate_to_datetime(h.headers["last-modified"]).astimezone(timezone.utc)
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                continue
            valid = (issued.replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=n))
            if valid.date() == day_utc.astimezone(timezone.utc).date():
                r = cl.get(url)
                if r.status_code != 200:
                    return None
                name = f"wpc_day{n}.gif"
                (out_dir / name).write_bytes(r.content)
                return {"file": name, "valid_utc": valid.strftime("%Y-%m-%dT%H:%MZ"), "day": n,
                        "issued_utc": issued.strftime("%Y-%m-%dT%H:%MZ"), "source": url}
    return None
