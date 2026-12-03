---
description: Plan a flight (VFR by default) with aviationweather.gov data and build the local HTML briefing
argument-hint: e.g. KBTP KBKV Saturday 10 AM at 8,500 (add "IFR" for an IFR plan)
---
Plan this flight using the flightplanner MCP tools, following the server's instructions: $ARGUMENTS

Defaults unless I say otherwise:
- **VFR**, because I'm not instrument rated. Use VFR cruising altitudes (thousands + 500 by magnetic course) and pass flight_rules "VFR" everywhere. If I ask for IFR, make it a separate IFR plan.
- My airplane: aircraft_id COL350 (POH performance), 62% power lean of peak unless I say otherwise. Times are US Eastern.

Steps:
1. Within about 18 hours of departure, gather in parallel: METARs/TAFs, route advisories (AIRMET Sierra/Tango/Zulu), PIREPs, winds/temps aloft, and GFA screenshots at my altitude for the departure hour. Describe what each screenshot shows along the route.
2. Always run route_weather_profile and read its per-point VFR check. For future days, compare the candidate days and times.
3. Run compute_nav_log (POH numbers), find_stops, and get_comms_plan.
4. **Always finish with build_briefing_report** (local HTML, also auto-published to my GitHub Pages site; give me the report_url). It needs:
   - a verdict and summary
   - stage-by-stage notes from the pilot's seat
   - the takeoff-time slider (default ±3 h)
   - the fuel and rest stops section
   Read the slider ratings in the result and mention the best takeoff window.
5. Give me the go/no-go in chat with the report path. Remind me to check NOTAMs and TFRs and to get an official briefing.

If I ask to "refresh" or "update" my plans, run refresh_reports and tell me what changed compared with the written verdicts.
