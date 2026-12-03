"""Tool definitions exposed to Claude, and their implementations."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

from . import awc, comms, gfa, navlog, poh, profile, report, stops, winds
from .timefmt import parse_time

PLANS_DIR = Path(__file__).resolve().parent.parent / "data" / "plans"
PLANS_DIR.mkdir(parents=True, exist_ok=True)

ROUTE_DESC = "Route as space- or dot-separated ICAO airport ids, navaids and fixes, e.g. 'KDEN DBL KSLC'."
TIME_DESC = ("Departure time. ISO with zone ('2026-11-26T19:00Z', '2026-11-26T14:00-05:00') or a naive local "
             "time which is taken as US Eastern ('2026-11-26T14:00'). Default now.")

TOOLS: list[dict] = [
    {
        "name": "resolve_route",
        "description": "Resolve a route string to waypoint coordinates, leg distances and true courses using aviationweather.gov. Call this first for any route.",
        "input_schema": {"type": "object", "properties": {"route": {"type": "string", "description": ROUTE_DESC}}, "required": ["route"]},
    },
    {
        "name": "get_airport_info",
        "description": "Airport data from aviationweather.gov: elevation, magnetic variation, runways, frequencies, tower.",
        "input_schema": {"type": "object", "properties": {"ids": {"type": "string", "description": "Comma-separated ICAO ids"}}, "required": ["ids"]},
    },
    {
        "name": "get_metars",
        "description": "Current and recent METARs (with flight category) for airports.",
        "input_schema": {"type": "object", "properties": {
            "ids": {"type": "string", "description": "Comma-separated ICAO ids"},
            "hours": {"type": "number", "description": "Hours of history (default 2)"}}, "required": ["ids"]},
    },
    {
        "name": "get_tafs",
        "description": "Terminal Aerodrome Forecasts for airports. If the destination has no TAF, request nearby airports.",
        "input_schema": {"type": "object", "properties": {"ids": {"type": "string", "description": "Comma-separated ICAO ids"}}, "required": ["ids"]},
    },
    {
        "name": "get_pireps",
        "description": "Pilot reports within a radius of a station, optionally filtered to +/-3000 ft of a flight level.",
        "input_schema": {"type": "object", "properties": {
            "station": {"type": "string"}, "distance_nm": {"type": "integer", "description": "Default 150"},
            "age_hours": {"type": "number", "description": "Default 3"},
            "flight_level": {"type": "integer", "description": "e.g. 90 for 9000 ft; omit for all altitudes"}}, "required": ["station"]},
    },
    {
        "name": "get_route_advisories",
        "description": "SIGMETs, convective SIGMETs, G-AIRMETs (Sierra/Tango/Zulu incl. freezing level) and Center Weather Advisories that touch the route corridor and altitude band.",
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "fl_low": {"type": "integer", "description": "Lowest flight level of interest in hundreds of ft (e.g. 0)"},
            "fl_high": {"type": "integer", "description": "Highest flight level of interest (e.g. cruise FL)"}}, "required": ["route", "fl_low", "fl_high"]},
    },
    {
        "name": "get_forecast_discussion",
        "description": "NWS Area Forecast Discussion (aviation section is near the end) for a Weather Forecast Office, e.g. 'BOU' (Denver), 'SLC', 'OKX'.",
        "input_schema": {"type": "object", "properties": {"office": {"type": "string"}}, "required": ["office"]},
    },
    {
        "name": "get_winds_temps_aloft",
        "description": "Numeric wind direction/speed, temperature and ISA deviation at the flight level along the route, timed for the departure time. Source: NOAA GFS (aviationweather.gov FD tables are discontinued).",
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "flight_level": {"type": "integer", "description": "Hundreds of feet, e.g. 90 or 240"},
            "departure_utc": {"type": "string", "description": "ISO time, e.g. 2026-11-23T18:00Z. Default now."},
            "groundspeed_guess_kt": {"type": "number", "description": "Used to time samples along the route"}}, "required": ["route", "flight_level"]},
    },
    {
        "name": "capture_gfa_map",
        "description": ("Screenshot of the aviationweather.gov Graphical Forecast for Aviation map. Tabs: " +
                        "; ".join(f"{k} = {v}" for k, v in gfa.GFA_TABS.items()) +
                        ". temps/winds/turb/ice/clouds use the flight-level slider. The image is returned to you and shown to the user."),
        "input_schema": {"type": "object", "properties": {
            "tab": {"type": "string", "enum": list(gfa.GFA_TABS)},
            "flight_level": {"type": "integer", "description": "Hundreds of feet; nearest slider level is used"},
            "forecast_hour": {"type": "integer", "description": "Hours ahead of now, 0-18 (GFA range)"},
            "route": {"type": "string", "description": "Optional: zoom to and draw this route. " + ROUTE_DESC}}, "required": ["tab"]},
    },
    {
        "name": "capture_cross_section",
        "description": "Screenshot of the GFA vertical cross-section along the route (temperature, wind speed, turbulence EDR or icing) from the surface to top_fl.",
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "variable": {"type": "string", "enum": ["temp", "wind", "edr", "icing"]},
            "top_fl": {"type": "integer", "description": "Top of cross-section in hundreds of ft, e.g. 180 or 480"},
            "forecast_hour": {"type": "integer", "description": "Hours ahead of now"}}, "required": ["route", "variable"]},
    },
    {
        "name": "get_static_chart",
        "description": "Static chart image: kind=clouds or sfc (GFA, regions us/ne/e/se/nc/c/sc/nw/w/sw, forecast hours 3-18) or kind=prog (WPC surface prognostic chart, 6-72 h).",
        "input_schema": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["clouds", "sfc", "prog"]},
            "forecast_hour": {"type": "integer"},
            "region": {"type": "string", "description": "GFA region code, default us"}}, "required": ["kind"]},
    },
    {
        "name": "list_aircraft",
        "description": "List saved aircraft performance profiles (built-in typical figures plus the user's custom ones).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "save_aircraft",
        "description": "Save or update a custom aircraft performance profile from the user's POH numbers.",
        "input_schema": {"type": "object", "properties": {
            "aircraft_id": {"type": "string", "description": "Short id, e.g. N123AB or C182T"},
            "profile": {"type": "object", "description": "Fields: " + ", ".join(navlog.REQUIRED_FIELDS) + ", optional taxi_fuel_gal, fuel_type, pressurized"}},
            "required": ["aircraft_id", "profile"]},
    },
    {
        "name": "compute_nav_log",
        "description": "Compute the navigation log for route + aircraft + flight level: per-leg wind, WCA, true/magnetic heading, groundspeed, ETE, fuel, TOC/TOD, totals with reserve, and regulatory warnings (ceiling, oxygen, hemispheric altitude, fuel).",
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "aircraft_id": {"type": "string"},
            "flight_level": {"type": "integer"},
            "departure_utc": {"type": "string", "description": TIME_DESC},
            "flight_rules": {"type": "string", "enum": ["VFR", "IFR"]},
            "alternate": {"type": "string", "description": "Alternate airport ICAO id; adds alternate fuel"},
            "reserve_minutes": {"type": "number", "description": "Default 45 (IFR / VFR night) or 30 (VFR day)"},
            "fuel_gal": {"type": "number", "description": "Usable fuel on board at engine start (default: full usable). Use the weight & balance max when full tanks would be over gross."},
            "power_pct": {"type": "number", "description": "Cruise power, % BHP (aircraft with digitized POH data; default from the profile, e.g. 65). "
                          "The result lists TAS/fuel/range for 75-55% so you can compare."}},
            "required": ["route", "aircraft_id", "flight_level"]},
    },
    {
        "name": "route_weather_profile",
        "description": ("What the airplane will fly through, point by point (~every 40 nm), timed to when it gets there: "
                        "cloud layers by altitude, freezing level, icing-risk layers, in-cloud and icing at the cruise altitude, "
                        "wind/temperature at cruise, surface weather/precip, terrain. NOAA GFS model, works up to ~10 days ahead, "
                        "so use it for future days (e.g. 'Thursday or Friday?') and to describe the flight stage by stage. "
                        "Times are US Eastern. For departures within ~18 h also use the aviationweather.gov products."),
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "aircraft_id": {"type": "string"},
            "flight_level": {"type": "integer", "description": "Hundreds of feet, e.g. 80 for 8,000 ft"},
            "departure_time": {"type": "string", "description": TIME_DESC}},
            "required": ["route", "aircraft_id", "flight_level", "departure_time"]},
    },
    {
        "name": "get_comms_plan",
        "description": ("Communications plan for every step of the flight: who to call, when (US Eastern), on which frequency, "
                        "and what to say — briefing/filing, weather, clearance, taxi, takeoff, departure, expected Center and approach "
                        "handoffs along the route, Flight Service outlets, arrival weather, approach, tower/CTAF, ground, alternate, "
                        "lost comms. FAA NASR frequencies (current 28-day cycle). En-route frequencies are the expected ones."),
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "aircraft_id": {"type": "string"},
            "flight_level": {"type": "integer"},
            "departure_time": {"type": "string", "description": TIME_DESC},
            "callsign": {"type": "string", "description": "Tail number, e.g. N350CL (ask the pilot)"},
            "flight_rules": {"type": "string", "enum": ["VFR", "IFR"]},
            "alternate": {"type": "string"}},
            "required": ["route", "aircraft_id", "flight_level", "departure_time"]},
    },
    {
        "name": "get_airport_comms",
        "description": "All published frequencies for an airport from FAA NASR: AWOS/ASOS/ATIS (with phone), CTAF, UNICOM, clearance, ground, tower (+hours), approach/departure sectors.",
        "input_schema": {"type": "object", "properties": {"ids": {"type": "string", "description": "Comma-separated ids"}}, "required": ["ids"]},
    },
    {
        "name": "find_stops",
        "description": ("Fuel / rest (bathroom) stops along a route from the FAA airport database: public airports with a paved runway "
                        "near the route, 100LL, runway length/lights, tower or CTAF, attended hours and whether someone is there at "
                        "your ETA (attended + fuel = FBO/restroom likely), landing fee, and the forecast (VFR status) there at your ETA. "
                        "Suggests the best mid-route fuel stop and a rest stop about every hour."),
        "input_schema": {"type": "object", "properties": {
            "route": {"type": "string", "description": ROUTE_DESC},
            "aircraft_id": {"type": "string"},
            "flight_level": {"type": "integer"},
            "departure_time": {"type": "string", "description": TIME_DESC},
            "flight_rules": {"type": "string", "enum": ["VFR", "IFR"]},
            "power_pct": {"type": "number"},
            "max_off_route_nm": {"type": "number", "description": "Default 12"},
            "min_runway_ft": {"type": "integer", "description": "Default 3000 (paved)"}},
            "required": ["route", "aircraft_id", "flight_level", "departure_time"]},
    },
    {
        "name": "weight_balance",
        "description": ("Weight & balance for the pilot's airplane from its POH (Section 6 arms/limits) and actual empty weight: "
                        "ramp/takeoff/landing/zero-fuel weight and CG vs the envelope, max landing and max zero-fuel weight, baggage "
                        "limits, most fuel you can carry. Weights in lb. Omitted stations use the saved default loading."),
        "input_schema": {"type": "object", "properties": {
            "aircraft_id": {"type": "string"},
            "front_left": {"type": "number", "description": "Pilot"}, "front_right": {"type": "number"},
            "rear_left": {"type": "number"}, "rear_right": {"type": "number"},
            "rear_seat_items": {"type": "number", "description": "Bags secured on rear seat / rear floor"},
            "baggage_zone_a": {"type": "number", "description": "Compartment, forward area (load first)"},
            "baggage_middle": {"type": "number", "description": "Compartment, spread evenly"},
            "baggage_zone_b": {"type": "number"}, "rear_shelf": {"type": "number", "description": "Max 20 lb"},
            "fuel_gal": {"type": "number", "description": "Fuel at engine start (default full usable)"},
            "trip_burn_gal": {"type": "number", "description": "Fuel burned takeoff to landing (from compute_nav_log trip fuel)"},
            "save_as_default": {"type": "boolean", "description": "Save these weights as the default loading"}},
            "required": ["aircraft_id"]},
    },
    {
        "name": "refresh_reports",
        "description": ("Rebuild saved local briefing reports in place with the latest weather/winds/FAA data (verdict and stage notes "
                        "are kept as written). Default: every report whose flight hasn't happened yet. Afterwards, read the slider "
                        "ratings and tell the pilot if anything changed versus the written verdict."),
        "input_schema": {"type": "object", "properties": {
            "folders": {"type": "array", "items": {"type": "string"}, "description": "Report folders; omit for all upcoming"}}},
    },
    {
        "name": "build_briefing_report",
        "description": ("Build the pilot's briefing as a local HTML report (saved under data/reports/ and opened in the browser on this "
                        "computer — nothing is uploaded). It computes and draws the route weather profile (side view with clouds, "
                        "freezing level, icing, precip, terrain, cruise altitude), the nav log, fuel and the full comms plan, and "
                        "includes your verdict, stage-by-stage narrative and the screenshots you captured with captions. "
                        "Use after gathering the weather. Times shown in US Eastern."),
        "input_schema": {"type": "object", "properties": {
            "title": {"type": "string"},
            "route": {"type": "string", "description": ROUTE_DESC},
            "aircraft_id": {"type": "string"},
            "flight_level": {"type": "integer"},
            "departure_time": {"type": "string", "description": TIME_DESC},
            "flight_rules": {"type": "string", "enum": ["VFR", "IFR"]},
            "callsign": {"type": "string"},
            "alternate": {"type": "string"},
            "verdict": {"type": "string", "description": "One-line go / conditional / no-go headline"},
            "verdict_level": {"type": "string", "enum": ["go", "caution", "nogo"]},
            "summary_markdown": {"type": "string", "description": "Key points (Markdown bullets)"},
            "stages": {"type": "array", "description": "Stage-by-stage narrative from the pilot's seat", "items": {"type": "object", "properties": {
                "title": {"type": "string"}, "when": {"type": "string", "description": "e.g. '2:10–2:40 PM ET'"},
                "status": {"type": "string", "enum": ["go", "caution", "nogo"]},
                "body_markdown": {"type": "string", "description": "Clouds, rain, temp/ice, wind/ride, what to do"}},
                "required": ["title", "body_markdown"]}},
            "screenshots": {"type": "array", "items": {"type": "object", "properties": {
                "file": {"type": "string", "description": "File name returned by a capture tool"},
                "caption": {"type": "string"}}, "required": ["file", "caption"]}},
            "open_in_browser": {"type": "boolean", "description": "Default true"},
            "power_pct": {"type": "number", "description": "Cruise % power (POH aircraft)"},
            "time_slider": {"type": "object", "description": "Takeoff-time slider range. Default: 3 h before to 3 h after departure_time, hourly.",
                            "properties": {"start": {"type": "string"}, "end": {"type": "string"}, "step_minutes": {"type": "integer"}}},
            "stops": {"type": "boolean", "description": "Include fuel/rest stops along the route (default true)"},
            "publish": {"type": "boolean", "description": "Also publish to the GitHub Pages site if enabled in data/publish.json (default true)"},
            "loading": {"type": "object", "description": "Weight & balance loading in lb (front_left, front_right, rear_left, rear_right, rear_seat_items, baggage_zone_a, baggage_middle, baggage_zone_b, rear_shelf); default = saved loading"},
            "fuel_gal": {"type": "number", "description": "Fuel at engine start for the W&B tab (default full usable)"},
            "stops_max_off_nm": {"type": "number", "description": "Max distance off the route for stops (default 12)"},
            "stops_min_runway_ft": {"type": "integer", "description": "Minimum paved runway length (default 3000)"}},
            "required": ["title", "route", "aircraft_id", "flight_level", "departure_time"]},
    },
    {
        "name": "save_flight_plan",
        "description": "Save the final briefing / flight plan as a Markdown file the user can keep. Include nav log tables, weather summary, hazards, alternates and go/no-go considerations. Reference screenshots by their file names.",
        "input_schema": {"type": "object", "properties": {
            "title": {"type": "string"}, "markdown": {"type": "string"}}, "required": ["title", "markdown"]},
    },
]


class ToolResult:
    def __init__(self, data: Any, images: list[Path] | None = None):
        self.data = data
        self.images = images or []


async def _route(route: str) -> dict:
    return await awc.resolve_route(route)


def _aircraft(aircraft_id: str) -> dict:
    fleet = navlog.load_aircraft()
    ac_id = aircraft_id.upper()
    if ac_id not in fleet:
        raise ValueError(f"Unknown aircraft '{ac_id}'. Known: {', '.join(fleet)}. Use save_aircraft to add it.")
    return fleet[ac_id]


async def run_tool(name: str, args: dict) -> ToolResult:
    if name == "resolve_route":
        return ToolResult(await _route(args["route"]))

    if name == "get_airport_info":
        return ToolResult(await awc.airports(args["ids"]))

    if name == "get_metars":
        return ToolResult(await awc.metars(args["ids"], args.get("hours", 2)) or "No METARs found")

    if name == "get_tafs":
        return ToolResult(await awc.tafs(args["ids"]) or "No TAFs found for these ids")

    if name == "get_pireps":
        return ToolResult(await awc.pireps(args["station"], args.get("distance_nm", 150), args.get("age_hours", 3),
                                           args.get("flight_level")) or "No PIREPs found")

    if name == "get_route_advisories":
        r = await _route(args["route"])
        return ToolResult(await awc.advisories(r["waypoints"], args["fl_low"], args["fl_high"]))

    if name == "get_forecast_discussion":
        return ToolResult(await awc.forecast_discussion(args["office"]))

    if name == "get_winds_temps_aloft":
        r = await _route(args["route"])
        return ToolResult(await winds.winds_temps_along_route(r["waypoints"], args["flight_level"], args.get("departure_utc"),
                                                              args.get("groundspeed_guess_kt", 150)))

    if name == "capture_gfa_map":
        points, path = None, None
        if args.get("route"):
            r = await _route(args["route"])
            points, path = r["waypoints"], r["path"]
        res = await gfa.capture_gfa(args["tab"], args.get("flight_level"), args.get("forecast_hour", 0), points, path)
        return ToolResult({"file": res["path"].name, "tab": res["tab"], "flight_level_shown": res["level_used"],
                           "valid": res["valid"], "zoomed_to_route": res.get("zoomed")}, [res["path"]])

    if name == "capture_cross_section":
        r = await _route(args["route"])
        res = await gfa.capture_cross_section(r["path"], args["variable"], args.get("top_fl", 480), args.get("forecast_hour", 0))
        return ToolResult({"file": res["path"].name, "variable": res["variable"], "route": r["path"],
                           "valid": res.get("valid"), "forecast_hour_used": res.get("forecast_hour_used")}, [res["path"]])

    if name == "get_static_chart":
        res = await gfa.fetch_static_chart(args["kind"], args.get("forecast_hour", 6), args.get("region", "us"))
        return ToolResult({"file": res["path"].name, "source": res["url"], "forecast_hour": res["forecast_hour"]}, [res["path"]])

    if name == "list_aircraft":
        return ToolResult(navlog.load_aircraft())

    if name == "save_aircraft":
        return ToolResult(navlog.save_aircraft(args["aircraft_id"], args["profile"]))

    if name == "compute_nav_log":
        fleet = navlog.load_aircraft()
        ac_id = args["aircraft_id"].upper()
        if ac_id not in fleet:
            raise ValueError(f"Unknown aircraft '{ac_id}'. Known: {', '.join(fleet)}. Use save_aircraft to add it.")
        ac = fleet[ac_id]
        r = await _route(args["route"])
        wps = r["waypoints"]
        apts = {a["icaoId"]: a for a in await awc.airports(f"{wps[0]['id']},{wps[-1]['id']}")}
        dep, dest = apts.get(wps[0]["id"], {}), apts.get(wps[-1]["id"], {})
        mv = [m for m in (awc.parse_magdec(dep.get("magdec")), awc.parse_magdec(dest.get("magdec"))) if m is not None]
        mag_add = sum(mv) / len(mv) if mv else 0.0
        dep_time = parse_time(args.get("departure_utc") or args.get("departure_time"))
        wind_note = None
        try:
            w = await winds.winds_temps_along_route(wps, args["flight_level"], dep_time.isoformat(), ac["cruise_tas_kt"])
        except Exception as e:  # don't lose the whole nav log over the wind feed
            wind_note = f"Winds aloft unavailable ({e}); nav log computed with ZERO wind — cross-check the GFA winds map."
            w = {"samples": [{"leg": i, "wind_dir_true": 0, "wind_kt": 0, "isa_dev_c": None} for i in range(len(r["legs"]))],
                 "source": "none (zero wind)"}
        rules = args.get("flight_rules", "IFR")
        alt_nm = None
        if args.get("alternate"):
            a = (await awc.airports(args["alternate"]))
            if a:
                alt_nm = round(awc.gc_distance_nm(wps[-1]["lat"], wps[-1]["lon"], a[0]["lat"], a[0]["lon"]), 1)
        isas = [s["isa_dev_c"] for s in w["samples"] if s.get("isa_dev_c") is not None]
        ac, perf = poh.effective_aircraft(ac, args["flight_level"], sum(isas) / len(isas) if isas else 0.0, args.get("power_pct"),
                                          float(dep.get("elev", 0)) * 3.28084, float(dest.get("elev", 0)) * 3.28084)
        if args.get("fuel_gal"):
            ac = dict(ac, usable_fuel_gal=min(float(args["fuel_gal"]), ac["usable_fuel_gal"]))
        log = navlog.compute_nav_log(r, ac, args["flight_level"], w, mag_add,
                                     float(dep.get("elev", 0)) * 3.28084, float(dest.get("elev", 0)) * 3.28084,
                                     args.get("reserve_minutes", 45), rules, dep_time, alt_nm)
        if wind_note:
            log["warnings"].insert(0, wind_note)
        if perf:
            log["performance"] = perf
        if ac.get("fuel_note"):
            log["warnings"].append(ac["fuel_note"])
        if not mv:
            log["warnings"].append("Magnetic variation unknown for endpoints; magnetic headings equal true headings.")
        return ToolResult(log)

    if name == "route_weather_profile":
        ac, _ = poh.effective_aircraft(_aircraft(args["aircraft_id"]), args["flight_level"], 0.0, args.get("power_pct"))
        r = await _route(args["route"])
        p = await profile.route_profile(r, args["flight_level"], parse_time(args["departure_time"]), ac["cruise_tas_kt"],
                                        ac["climb_fpm"], ac["climb_tas_kt"])
        return ToolResult({k: v for k, v in p.items() if k != "points"} | {"points": profile.summarize(p)})

    if name == "get_comms_plan":
        ac, _ = poh.effective_aircraft(_aircraft(args["aircraft_id"]), args["flight_level"], 0.0, args.get("power_pct"))
        r = await _route(args["route"])
        return ToolResult(comms.comms_plan(r, ac, args["flight_level"], parse_time(args["departure_time"]),
                                           args.get("callsign", ""), args.get("flight_rules", "IFR"), args.get("alternate")))

    if name == "get_airport_comms":
        return ToolResult([comms.airport_comms(i.strip()) for i in args["ids"].split(",") if i.strip()])

    if name == "find_stops":
        ac, _ = poh.effective_aircraft(_aircraft(args["aircraft_id"]), args["flight_level"], 0.0, args.get("power_pct"))
        r = await _route(args["route"])
        p = await profile.route_profile(r, args["flight_level"], parse_time(args["departure_time"]), ac["cruise_tas_kt"],
                                        ac["climb_fpm"], ac["climb_tas_kt"])
        cands = stops.annotate(stops.candidates(r, args.get("max_off_route_nm", 12), args.get("min_runway_ft", 3000)), p["points"],
                               args.get("flight_rules", "VFR"))
        sug = stops.suggest(cands, r["total_nm"], p["est_groundspeed_kt"])
        return ToolResult({"route": r["path"], "total_nm": r["total_nm"], "est_groundspeed_kt": p["est_groundspeed_kt"],
                           "suggested_fuel_stops": [stops.describe(c) for c in sug["fuel_stop"]],
                           "suggested_rest_stops": [{"about_hours_after_takeoff": h["hour"], "options": [stops.describe(c) for c in h["best"]]}
                                                    for h in sug["rest_stops"]],
                           "all_candidates": [stops.describe(c) for c in cands],
                           "note": "FAA data has no restroom info; attended + fuel almost always means an FBO with a restroom. Call ahead."})

    if name == "weight_balance":
        from . import wb as _wb
        ac = _aircraft(args["aircraft_id"])
        ld = {k: args[k] for k in _wb.SEAT_STATION if k in args}
        res = _wb.compute(ac, ld, args.get("fuel_gal"), args.get("trip_burn_gal"))
        if args.get("save_as_default"):
            prof = dict(ac, default_loading=res["loading"])
            navlog.save_aircraft(args["aircraft_id"], prof)
            res["saved_as_default"] = True
        return ToolResult(res)

    if name == "refresh_reports":
        from . import refresh as _refresh
        dirs = _refresh._targets(args.get("folders") or [])
        return ToolResult({"refreshed": await _refresh.refresh(dirs)})

    if name == "build_briefing_report":
        ac = _aircraft(args["aircraft_id"])
        path = await report.build(args, ac)
        out = {"saved": str(path), "folder": str(path.parent), "opened": args.get("open_in_browser", True)}
        if args.get("publish", True):
            from . import publish as _pub
            try:
                pub = await asyncio.to_thread(_pub.publish, f"Briefing: {args['title']}")
                if pub.get("published"):
                    pub["report_url"] = pub["url"] + path.parent.name + "/"
                out["github_pages"] = pub
            except Exception as e:  # never lose the local report over a publish problem
                out["github_pages"] = {"published": False, "error": f"{type(e).__name__}: {e}"}
        return ToolResult(out)

    if name == "save_flight_plan":
        slug = re.sub(r"[^A-Za-z0-9]+", "_", args["title"]).strip("_")[:60]
        path = PLANS_DIR / f"{time.strftime('%Y%m%d_%H%M')}_{slug}.md"
        md = re.sub(r"\]\((?!https?:|\.\./shots/)([^)]+\.(?:jpg|png|gif))\)", r"](../shots/\1)", args["markdown"])
        path.write_text(md)
        return ToolResult({"saved": str(path), "file": path.name})

    raise ValueError(f"Unknown tool {name}")


def to_json(data: Any) -> str:
    return data if isinstance(data, str) else json.dumps(data, default=str)
