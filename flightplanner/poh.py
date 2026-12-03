"""POH performance lookup (digitized Section 5 tables in data/poh/<AIRCRAFT_ID>.json).

Interpolates cruise (power %, temperature, pressure altitude), climb and descent the way the POH says to:
KTAS by interpolation at a chosen % power; fuel flow from the % BHP -> GPH table (the leaning schedule changes at 65%).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

POH_DIR = Path(__file__).resolve().parent.parent / "data" / "poh"
ISA_COLS = (("isa_minus", None), ("std", 0.0), ("isa_plus", None))


@lru_cache(maxsize=8)
def load(poh_id: str) -> dict | None:
    f = POH_DIR / f"{poh_id.upper()}.json"
    return json.loads(f.read_text()) if f.exists() else None


def _lerp(x, x0, x1, y0, y1):
    return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _interp(x: float, pts: list[tuple[float, float]]) -> float:
    pts = sorted(pts)
    if x <= pts[0][0]:
        return pts[0][1] if len(pts) == 1 else _lerp(x, *pts[0][:1], pts[1][0], pts[0][1], pts[1][1]) if x >= pts[0][0] else pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            return _lerp(x, x0, x1, y0, y1)
    return pts[-1][1]


def gph_for_power(d: dict, pct: float) -> float:
    table = {int(k): v for k, v in d["bhp_gph"].items()}
    lo = max(k for k in table if k <= max(pct, min(table)))
    hi = min((k for k in table if k >= pct), default=max(table))
    if lo == 64 and hi == 65:  # leaning schedule boundary: don't blend LOP and ROP fuel flows
        return table[65] if pct >= 64.5 else table[64]
    return round(_lerp(pct, lo, hi, table[lo], table[hi]) if hi != lo else table[lo], 1)


def _table_at(d: dict, alt: int, isa_dev: float, pct: float, rpm: int) -> dict:
    t = d["cruise"][str(alt)]
    temps = t["temps_c"]
    std = temps[1]
    devs = [temps[0] - std, 0.0, temps[2] - std]
    res = []
    for (col, _), dev in zip(ISA_COLS, devs):
        rows = [r for r in t["rows"] if r["rpm"] == rpm] or t["rows"]
        pmax = max(r[col]["bhp_pct"] for r in t["rows"])
        p = min(pct, max(r[col]["bhp_pct"] for r in rows))
        ktas = _interp(p, [(r[col]["bhp_pct"], r[col]["ktas"]) for r in rows])
        mp = _interp(p, [(r[col]["bhp_pct"], r["mp_inhg"]) for r in rows])
        res.append((dev, ktas, mp, p, pmax))
    ktas = _interp(isa_dev, [(r[0], r[1]) for r in res])
    mp = _interp(isa_dev, [(r[0], r[2]) for r in res])
    p = _interp(isa_dev, [(r[0], r[3]) for r in res])
    pmax = _interp(isa_dev, [(r[0], r[4]) for r in res])
    return {"ktas": ktas, "mp": mp, "pct": p, "pmax": pmax}


def cruise(d: dict, pa_ft: float, isa_dev: float = 0.0, power_pct: float = 65, rpm: int = 2500) -> dict:
    alts = sorted(int(a) for a in d["cruise"])
    pa = min(max(pa_ft, alts[0]), alts[-1])
    lo = max(a for a in alts if a <= pa)
    hi = min(a for a in alts if a >= pa)
    group = rpm
    a, b = _table_at(d, lo, isa_dev, power_pct, group), _table_at(d, hi, isa_dev, power_pct, group)
    out = {k: _lerp(pa, lo, hi, a[k], b[k]) for k in a}
    if out["pct"] < power_pct - 0.5 and group != 2700:  # can't make that power at this RPM: go to 2700
        group = 2700
        a, b = _table_at(d, lo, isa_dev, power_pct, group), _table_at(d, hi, isa_dev, power_pct, group)
        out = {k: _lerp(pa, lo, hi, a[k], b[k]) for k in a}
    pct = round(out["pct"])
    return {"power_pct": pct, "requested_power_pct": power_pct, "max_power_pct": round(out["pmax"]),
            "ktas": round(out["ktas"]), "gph": gph_for_power(d, pct),
            "setting": f"{group} RPM / {out['mp']:.1f} in MP",
            "mixture": "50°F rich of peak EGT" if pct >= 65 else "50°F lean of peak EGT",
            "pages": f"{d['cruise'][str(lo)]['page']}" + (f", {d['cruise'][str(hi)]['page']}" if hi != lo else "")}


def cruise_at_setting(d: dict, pa_ft: float, isa_dev: float, rpm: int, mp: float) -> dict:
    """KTAS and % power the POH gives for a fixed RPM / manifold pressure (interpolated by MP, temperature, altitude)."""
    alts = sorted(int(a) for a in d["cruise"])
    pa = min(max(pa_ft, alts[0]), alts[-1])
    lo = max(a for a in alts if a <= pa)
    hi = min(a for a in alts if a >= pa)

    def at(alt):
        t = d["cruise"][str(alt)]
        rows = [r for r in t["rows"] if r["rpm"] == rpm]
        if not rows:
            raise ValueError(f"No POH data for {rpm} RPM at {alt} ft")
        std = t["temps_c"][1]
        devs = [t["temps_c"][0] - std, 0.0, t["temps_c"][2] - std]
        k = [_interp(mp, [(r["mp_inhg"], r[c]["ktas"]) for r in rows]) for c, _ in ISA_COLS]
        p = [_interp(mp, [(r["mp_inhg"], r[c]["bhp_pct"]) for r in rows]) for c, _ in ISA_COLS]
        return _interp(isa_dev, list(zip(devs, k))), _interp(isa_dev, list(zip(devs, p)))
    (k0, p0), (k1, p1) = at(lo), at(hi)
    return {"ktas": round(_lerp(pa, lo, hi, k0, k1)), "power_pct": round(_lerp(pa, lo, hi, p0, p1)),
            "pages": f"{d['cruise'][str(lo)]['page']}" + (f", {d['cruise'][str(hi)]['page']}" if hi != lo else "")}


def climb(d: dict, field_ft: float, cruise_ft: float, isa_dev: float = 0.0, weight_col: int = 0) -> dict:
    """Time/fuel/distance from field elevation to cruise (max power, POH 5-12; 3400 lb column by default)."""
    rows = {int(a): v for a, v in d["climb"]["rows"].items()}
    base = (0.75, 0.3, 0.0)  # table values include 45 s takeoff/acceleration from sea level
    pts = {0: base} | {a: tuple(v[1][weight_col][1:]) for a, v in rows.items()}

    def at(alt):
        return tuple(_interp(alt, [(a, p[i]) for a, p in pts.items()]) for i in range(3))
    c, f = at(cruise_ft), at(field_ft)
    t, g, nm = (c[0] - f[0] + base[0], c[1] - f[1] + base[1], c[2] - f[2])
    roc = (cruise_ft - field_ft) / max(t - base[0], 0.1)
    adj = roc - (5.7 if isa_dev > 0 else 6.3) * isa_dev  # POH note: -57 fpm/10°C above ISA, +63 below
    k = roc / max(adj, roc * 0.5)
    t, g, nm = t * k, g * k, nm * k
    kias = _interp((cruise_ft + field_ft) / 2, [(a, v[0]) for a, v in rows.items()])
    return {"minutes": round(t, 1), "gal": round(g, 1), "nm": round(nm, 1), "avg_fpm": round(adj),
            "climb_kias": round(kias), "tas_kt": round(nm / max(t, 0.1) * 60) or 100, "gph": round(g / max(t, 0.1) * 60, 1),
            "page": d["climb"]["page"]}


def descent(d: dict, cruise_ft: float, field_ft: float, rate: str = "500fpm") -> dict:
    tab = {int(a): v for a, v in d["descent"][rate].items()}
    if cruise_ft > max(tab):
        tab = {int(a): v for a, v in d["descent"]["1000fpm"].items()}
        rate = "1000fpm"

    def at(alt):
        return [_interp(alt, [(a, v[i]) for a, v in tab.items()]) for i in range(4)]
    c, f = at(cruise_ft), at(field_ft)
    mins, gal, nm = c[1] - f[1], c[2] - f[2], c[3] - f[3]
    return {"rate": rate, "minutes": round(mins, 1), "gal": round(gal, 1), "nm": round(nm, 1),
            "tas_kt": round(nm / max(mins, 0.1) * 60) or 180, "gph": round(gal / max(mins, 0.1) * 60, 1),
            "fpm": int(rate.replace("fpm", "")), "page": d["descent"]["page"]}


def effective_aircraft(ac: dict, flight_level: int, isa_dev: float = 0.0, power_pct: float | None = None,
                       dep_elev_ft: float = 0.0, dest_elev_ft: float = 0.0) -> tuple[dict, dict | None]:
    """Aircraft dict with cruise/climb/descent replaced by POH values (if the aircraft has digitized POH data)."""
    d = load(ac["poh"]) if ac.get("poh") else None
    if not d:
        return ac, None
    alt = flight_level * 100
    cs = ac.get("cruise_setting")
    if cs and not power_pct:  # the pilot's own setting and measured fuel flow
        c = cruise_at_setting(d, alt, isa_dev, cs["rpm"], cs["mp"])
        cr = {"power_pct": c["power_pct"], "requested_power_pct": None, "max_power_pct": None, "ktas": c["ktas"],
              "gph": cs["gph"], "setting": f'{cs["rpm"]} RPM / {cs["mp"]:g} in MP',
              "mixture": f'your measured fuel flow, {cs["gph"]} GPH',
              "pages": c["pages"]}
    else:
        pw = power_pct or ac.get("default_power_pct", 65)
        cr = cruise(d, alt, isa_dev, pw)
    cl = climb(d, dep_elev_ft, alt, isa_dev)
    de = descent(d, alt, dest_elev_ft)
    eff = dict(ac, cruise_tas_kt=cr["ktas"], cruise_gph=cr["gph"],
               climb_fpm=max(cl["avg_fpm"], 100), climb_tas_kt=cl["tas_kt"], climb_gph=cl["gph"],
               descent_fpm=de["fpm"], descent_tas_kt=de["tas_kt"], descent_gph=max(de["gph"], 1.0))
    options = [cruise(d, alt, isa_dev, p) for p in (75, 70, 65, 60, 55)]
    usable = ac["usable_fuel_gal"]
    for o in options:
        o["endurance_h"] = round(usable / o["gph"], 1)
        o["range_nm_no_reserve_no_wind"] = round(usable / o["gph"] * o["ktas"])
    perf = {"source": f"POH digitized ({d['source']})", "cruise": cr, "climb": cl, "descent": de,
            "isa_dev_c": round(isa_dev, 1), "power_options": options}
    return eff, perf
