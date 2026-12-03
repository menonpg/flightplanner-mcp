"""Aircraft profiles and the navigation log / fuel computation."""
from __future__ import annotations

import json
import math
from pathlib import Path

AIRCRAFT_FILE = Path(__file__).resolve().parent / "aircraft.json"
CUSTOM_FILE = Path(__file__).resolve().parent.parent / "data" / "my_aircraft.json"

REQUIRED_FIELDS = ("name", "cruise_tas_kt", "cruise_gph", "climb_fpm", "climb_tas_kt", "climb_gph",
                   "descent_fpm", "descent_tas_kt", "descent_gph", "ceiling_fl", "usable_fuel_gal")


def load_aircraft() -> dict:
    data = {k: v for k, v in json.loads(AIRCRAFT_FILE.read_text()).items() if not k.startswith("_")}
    if CUSTOM_FILE.exists():
        data.update(json.loads(CUSTOM_FILE.read_text()))
    return data


def save_aircraft(aircraft_id: str, profile: dict) -> dict:
    missing = [f for f in REQUIRED_FIELDS if f not in profile]
    if missing:
        raise ValueError(f"Missing fields: {', '.join(missing)}")
    profile.setdefault("taxi_fuel_gal", 1.0)
    profile.setdefault("fuel_type", "100LL")
    profile.setdefault("pressurized", False)
    custom = json.loads(CUSTOM_FILE.read_text()) if CUSTOM_FILE.exists() else {}
    custom[aircraft_id.upper()] = profile
    CUSTOM_FILE.parent.mkdir(parents=True, exist_ok=True)
    CUSTOM_FILE.write_text(json.dumps(custom, indent=2))
    return {aircraft_id.upper(): profile}


def _wind_triangle(tc: float, tas: float, wdir: float, wspd: float) -> tuple[float, float]:
    """Returns (wind correction angle deg, groundspeed kt). wdir is direction wind blows FROM (true)."""
    angle = math.radians(wdir - tc)
    cross = wspd * math.sin(angle)
    head = wspd * math.cos(angle)
    if tas <= abs(cross):
        raise ValueError("Crosswind component exceeds TAS")
    wca = math.degrees(math.asin(cross / tas))
    gs = tas * math.cos(math.radians(wca)) - head
    return wca, gs


def _mean_wind(samples: list[dict]) -> tuple[float, float, float | None]:
    u = sum(-s["wind_kt"] * math.sin(math.radians(s["wind_dir_true"])) for s in samples) / len(samples)
    v = sum(-s["wind_kt"] * math.cos(math.radians(s["wind_dir_true"])) for s in samples) / len(samples)
    temps = [s["isa_dev_c"] for s in samples if s.get("isa_dev_c") is not None]
    return (math.degrees(math.atan2(-u, -v)) + 360) % 360, math.hypot(u, v), (sum(temps) / len(temps) if temps else None)


def _fmt_hm(hours: float) -> str:
    m = round(hours * 60)
    return f"{m // 60}:{m % 60:02d}"


def compute_nav_log(route: dict, aircraft: dict, flight_level: int, winds: dict, mag_var_add: float,
                    dep_elev_ft: float, dest_elev_ft: float, reserve_minutes: float = 45,
                    flight_rules: str = "IFR", departure=None, alternate_nm: float | None = None) -> dict:
    alt = flight_level * 100
    legs_in = route["legs"]
    total = sum(l["dist_nm"] for l in legs_in)
    warnings: list[str] = []

    # climb / descent geometry (still-air distance; good enough for planning)
    climb_hr = max(0.0, alt - dep_elev_ft) / aircraft["climb_fpm"] / 60
    desc_hr = max(0.0, alt - dest_elev_ft) / aircraft["descent_fpm"] / 60
    climb_nm = climb_hr * aircraft["climb_tas_kt"]
    desc_nm = desc_hr * aircraft["descent_tas_kt"]
    if climb_nm + desc_nm > total:
        scale = total / (climb_nm + desc_nm)
        warnings.append(f"Route too short to reach FL{flight_level:03d}; climb/descent scaled ({scale:.0%}). Consider a lower altitude.")
        climb_nm, desc_nm = climb_nm * scale, desc_nm * scale
    toc, tod = climb_nm, total - desc_nm

    if flight_level > aircraft["ceiling_fl"]:
        warnings.append(f"FL{flight_level:03d} is above the profile's service ceiling (FL{aircraft['ceiling_fl']:03d}).")
    if not aircraft.get("pressurized"):
        if alt > 15000:
            warnings.append("Above 15,000 ft MSL: supplemental oxygen required for crew and must be provided to every occupant (14 CFR 91.211).")
        elif alt > 14000:
            warnings.append("Above 14,000 ft MSL: required flight crew must use oxygen the entire time (14 CFR 91.211).")
        elif alt > 12500:
            warnings.append("Above 12,500 ft MSL: crew oxygen required for portions over 30 minutes (14 CFR 91.211).")
    if alt >= 18000 and flight_rules.upper() == "VFR":
        warnings.append("FL180 and above is Class A airspace: IFR only.")

    legs_out, cum, tot_time, tot_fuel = [], 0.0, 0.0, 0.0
    for i, leg in enumerate(legs_in):
        leg_samples = [s for s in winds["samples"] if s["leg"] == i] or winds["samples"]
        wdir, wspd, isa = _mean_wind(leg_samples)
        tc = leg["true_course"]
        start, end = cum, cum + leg["dist_nm"]
        segments = (  # (phase, nm in this leg, tas, gph)
            ("climb", max(0.0, min(end, toc) - start), aircraft["climb_tas_kt"], aircraft["climb_gph"]),
            ("cruise", max(0.0, min(end, tod) - max(start, toc)), aircraft["cruise_tas_kt"], aircraft["cruise_gph"]),
            ("descent", max(0.0, end - max(start, tod)), aircraft["descent_tas_kt"], aircraft["descent_gph"]),
        )
        t = f = 0.0
        cruise_wca, cruise_gs = _wind_triangle(tc, aircraft["cruise_tas_kt"], wdir, wspd)
        for phase, nm, tas, gph in segments:
            if nm <= 0:
                continue
            # climbing/descending through lower winds: use half the FL wind as a rough approximation
            w = wspd if phase == "cruise" else wspd * 0.5
            _, gs = _wind_triangle(tc, tas, wdir, w)
            t += nm / gs
            f += nm / gs * gph
        th = (tc + cruise_wca) % 360
        legs_out.append({
            "leg": f"{leg['from']} -> {leg['to']}", "dist_nm": leg["dist_nm"], "true_course": tc,
            "wind": f"{round(wdir):03d}/{round(wspd)}", "isa_dev_c": None if isa is None else round(isa),
            "wca": round(cruise_wca), "true_heading": round(th), "mag_heading": round((th + mag_var_add) % 360),
            "cruise_gs_kt": round(cruise_gs), "ete": _fmt_hm(t), "fuel_gal": round(f, 1),
            "phases": ", ".join(p for p, nm, *_ in segments if nm > 0),
        })
        cum = end
        tot_time += t
        tot_fuel += f

    # hemispheric altitude check on overall magnetic course
    first, last = route["waypoints"][0], route["waypoints"][-1]
    from .awc import gc_course_true
    mc = (gc_course_true(first["lat"], first["lon"], last["lat"], last["lon"]) + mag_var_add) % 360
    if alt < 18000:
        thousands = alt // 1000
        odd = thousands % 2 == 1
        if flight_rules.upper() == "VFR":
            ok = alt % 1000 == 500 and alt > 3000 and (odd if mc < 180 else not odd)
            rule = "VFR (91.159): MC 0-179 odd thousands +500, 180-359 even thousands +500"
        else:
            ok = alt % 1000 == 0 and (odd if mc < 180 else not odd)
            rule = "IFR (91.179): MC 0-179 odd thousands, 180-359 even thousands"
        if not ok:
            warnings.append(f"Altitude {alt} ft does not match the hemispheric rule for magnetic course {mc:.0f}° — {rule}.")
    else:
        fl_hundreds = alt // 100
        ok = (fl_hundreds % 20 == 10) if mc < 180 else (fl_hundreds % 20 == 0)
        if not ok and alt <= 41000:
            warnings.append(f"FL{flight_level:03d} does not match IFR eastbound-odd / westbound-even for MC {mc:.0f}°.")

    taxi = aircraft.get("taxi_fuel_gal", 1.0)
    reserve = reserve_minutes / 60 * aircraft["cruise_gph"]
    alt_fuel = 0.0
    if alternate_nm:
        # missed approach + climb + cruise to the alternate at cruise TAS, plus 10 minutes for the approach
        alt_fuel = (alternate_nm / aircraft["cruise_tas_kt"] + 10 / 60) * aircraft["cruise_gph"] + 0.3 * aircraft["climb_gph"] / 6
    required = taxi + tot_fuel + alt_fuel + reserve
    usable = aircraft["usable_fuel_gal"]
    if required > usable:
        warnings.append(f"Required fuel {required:.1f} gal exceeds usable {usable} gal — fuel stop needed.")
    times = {}
    if departure is not None:
        from datetime import timedelta
        from .timefmt import et_z
        climb_t = toc / max(aircraft["climb_tas_kt"], 1)
        times = {"departure": et_z(departure), "top_of_climb": et_z(departure + timedelta(hours=climb_t)),
                 "top_of_descent": et_z(departure + timedelta(hours=tot_time - (total - tod) / aircraft["descent_tas_kt"])),
                 "arrival": et_z(departure + timedelta(hours=tot_time))}
    return {
        "times": times,
        "aircraft": aircraft["name"], "flight_level": f"FL{flight_level:03d}", "flight_rules": flight_rules.upper(),
        "total_nm": round(total, 1), "top_of_climb_nm_from_dep": round(toc), "top_of_descent_nm_from_dep": round(tod),
        "magnetic_variation_applied": f"{abs(mag_var_add):.0f}°{'E' if mag_var_add < 0 else 'W'}",
        "legs": legs_out,
        "totals": {
            "ete": _fmt_hm(tot_time), "trip_fuel_gal": round(tot_fuel, 1), "taxi_fuel_gal": taxi,
            "reserve_fuel_gal": round(reserve, 1), "reserve_minutes": reserve_minutes,
            "alternate_fuel_gal": round(alt_fuel, 1), "alternate_nm": alternate_nm,
            "spare_fuel_gal": round(usable - required, 1),
            "spare_minutes": round((usable - required) / aircraft["cruise_gph"] * 60),
            "minimum_required_gal": round(required, 1), "usable_fuel_gal": usable, "fuel_on_board_gal": usable,
            "endurance_full_tanks": _fmt_hm(usable / aircraft["cruise_gph"]),
            "fuel_type": aircraft.get("fuel_type"),
        },
        "warnings": warnings,
        "wind_source": winds.get("source"),
    }
