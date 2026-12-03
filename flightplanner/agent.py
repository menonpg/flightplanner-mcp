"""Claude-driven flight-planning conversation (Messages API + client-side tools)."""
from __future__ import annotations

import asyncio
import base64
import os
from datetime import datetime, timezone
from typing import Awaitable, Callable

import anthropic

from .tools import TOOLS, run_tool, to_json

MODEL = os.environ.get("FLIGHTPLANNER_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("FLIGHTPLANNER_EFFORT", "high")

SYSTEM_PROMPT = """You are a flight-planning and weather-briefing assistant for general aviation and business-aviation pilots in the United States.
Your weather source is aviationweather.gov (NOAA Aviation Weather Center); you reach it through your tools, including live screenshots of its Graphical Forecast for Aviation (GFA).

How to work:
- Collect what you need: departure, destination, route (or direct), aircraft, cruise altitude / flight level, departure time (pilot usually gives US Eastern), VFR or IFR, tail number. Ask briefly for anything missing that matters; assume sensible defaults (direct route, departure now, IFR for FL180+) and say so.
- Ask whether the pilot is instrument rated before planning anything that involves cloud. Never plan a non-instrument-rated pilot through, into or between cloud layers.
- VFR plans (pass flight_rules "VFR" to every tool):
  - altitudes: magnetic course 0–179° uses odd thousands + 500 (5,500, 7,500, 9,500); 180–359° uses even thousands + 500 (4,500, 6,500, 8,500); only above 3,000 ft AGL
  - basic VFR below 10,000 ft MSL: 3 sm visibility; stay 500 ft below, 1,000 ft above and 2,000 ft horizontally from clouds
  - route_weather_profile returns a per-point "vfr" check: ok / on_top / below_layer / marginal / imc, with the ceiling AGL, visibility and notes. Treat "imc" anywhere on the route as a no-go or a reroute.
  - Treat "on_top" as a caution: VFR on top needs a reliable way down. Treat "below_layer" as flying under the ceiling: compare the room left with terrain and ridges. GFS terrain is smoothed, so real ridges are higher.
  - Check departure and destination ceilings and visibility against the pilot's personal minimums (suggest at least 3,000 ft and 5 sm across mountains). Name AIRMET Sierra mountain obscuration. Plan daylight arrivals.
  - VFR comms: flight following, opening and closing the VFR flight plan with Flight Service, establishing two-way contact before entering Class D, staying out of Class B until cleared, and VFR lost comms (91.185(b)).
- Keep IFR and VFR plans as separate reports; label the title with VFR or IFR.
- For a full plan, gather in parallel where you can: resolve_route; METARs and TAFs for departure, destination and an alternate; route advisories (SIGMET/G-AIRMET/CWA) for the altitude band; PIREPs near the route at the planned altitude; winds/temps aloft at the planned flight level; GFA screenshots at that flight level for the departure-time forecast hour (winds, temps, ice, turb, plus clouds and cigvis); a cross-section along the route when icing, turbulence or freezing level matters; then compute_nav_log.
- Look at every screenshot you capture and describe what it shows along the route — don't just attach it.
- Freezing level vs. cruise altitude and the cloud picture decide icing risk; say that explicitly. Compare winds at alternative altitudes if it would save time or fuel.
- Present the plan: route and altitude, nav log table (legs, TC, wind, WCA, MH, GS, dist, ETE, fuel), fuel summary with reserve, departure/enroute/destination weather, hazards, alternate recommendation, and a go/no-go assessment with reasons. Then offer to save it with save_flight_plan.
- Times: show every time humanized in US Eastern, e.g. "Thu Nov 26, 2:07 PM ET"; add Zulu in parentheses only where ATC, filing or forecast validity needs it. Interpret times the pilot gives without a zone as Eastern.
- Future days (beyond ~18 h, where GFA/G-AIRMETs/TAFs don't reach): use route_weather_profile (GFS, up to ~10 days) for each candidate day/time and compare them; add get_static_chart prog charts and the forecast discussions. Say how confidence drops with lead time.
- Describe the flight from the pilot's seat, stage by stage: clouds (in/on top/below), rain/snow, temperature and icing risk at altitude, wind and ride, terrain, light (sunset), and what to do / escape options.
- Radio: use get_comms_plan for who to call, when, on which frequency and what to say at every step (ask for the tail number). En-route frequencies are the expected ones; ATC assigns the actual ones.
- Reports: finish every flight plan with build_briefing_report (local HTML; it opens automatically and saves its inputs). Use refresh_reports to update saved upcoming reports with new weather; then say what changed versus the written verdict. It includes a takeoff-time slider (default 3 h either side, hourly) and fuel/rest stops. The tool also publishes reports to the pilot's GitHub Pages site when that's enabled; give the report_url. Never publish reports any other way (no claude.ai Artifacts).
- Stops: use find_stops for fuel or bathroom stops (100LL, attended at ETA, runway, CTAF/tower, VFR there at ETA). For flights over about 3 h, or when fuel spare is under 1 h, name a specific fuel stop.
- Be concise and operational; use Markdown tables.
- Aircraft profiles are typical book figures unless the user saved their own; say so and offer to save their POH numbers.
- Numeric winds aloft come from NOAA GFS (FD tables were discontinued); cross-check them with the GFA winds screenshot.

Safety: this tool supplements, and does not replace, an official briefing (1800wxbrief.com / Leidos), NOTAMs, TFRs, the POH/AFM and the pilot in command's judgment. You do not have NOTAMs or TFRs; remind the pilot to check them. Never overstate certainty about weather."""


Emit = Callable[[dict], Awaitable[None]]


def _image_block(path) -> dict:
    ext = path.suffix.lower().lstrip(".")
    media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif"}[ext]
    return {"type": "image", "source": {"type": "base64", "media_type": media,
                                        "data": base64.standard_b64encode(path.read_bytes()).decode()}}


class Conversation:
    def __init__(self) -> None:
        self.client = anthropic.AsyncAnthropic()
        self.messages: list = []

    async def _call_tool(self, block, emit: Emit) -> dict:
        await emit({"type": "tool_start", "id": block.id, "name": block.name, "input": block.input})
        try:
            res = await run_tool(block.name, dict(block.input))
            content: list[dict] = [{"type": "text", "text": to_json(res.data)}]
            content += [_image_block(p) for p in res.images]
            await emit({"type": "tool_end", "id": block.id, "name": block.name, "ok": True,
                        "images": [f"/shots/{p.name}" for p in res.images],
                        "summary": to_json(res.data)[:400]})
            return {"type": "tool_result", "tool_use_id": block.id, "content": content}
        except Exception as e:  # report tool failures to Claude so it can adapt
            await emit({"type": "tool_end", "id": block.id, "name": block.name, "ok": False, "summary": str(e)[:400]})
            return {"type": "tool_result", "tool_use_id": block.id, "is_error": True, "content": f"{type(e).__name__}: {e}"}

    async def send(self, user_text: str, emit: Emit) -> None:
        start_len = len(self.messages)
        try:
            await self._send(user_text, emit)
        except Exception:
            del self.messages[start_len:]  # never leave a dangling tool_use in history
            raise

    async def _send(self, user_text: str, emit: Emit) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        start_len = len(self.messages)
        self.messages.append({"role": "user", "content": f"[Current time: {now}]\n{user_text}"})
        while True:
            try:
                resp = await self.client.beta.messages.create(
                    model=MODEL,
                    max_tokens=16000,
                    system=SYSTEM_PROMPT,
                    tools=TOOLS,
                    messages=self.messages,
                    output_config={"effort": EFFORT},
                    cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
            except anthropic.AuthenticationError:
                await emit({"type": "error", "text": "Claude authentication failed. Set ANTHROPIC_API_KEY (or run `ant auth login`) and restart."})
                del self.messages[start_len:]
                await emit({"type": "done"})
                return
            except anthropic.RateLimitError:
                await emit({"type": "error", "text": "Rate limited by the Claude API — wait a minute and try again."})
                del self.messages[start_len:]
                await emit({"type": "done"})
                return
            except anthropic.APIStatusError as e:
                await emit({"type": "error", "text": f"Claude API error {e.status_code}: {e.message}"})
                del self.messages[start_len:]
                await emit({"type": "done"})
                return
            except anthropic.APIConnectionError:
                await emit({"type": "error", "text": "Could not reach the Claude API (network)."})
                del self.messages[start_len:]
                await emit({"type": "done"})
                return
            except TypeError as e:  # raised by the SDK when no credentials are configured
                await emit({"type": "error", "text": "No Claude credentials found. Export ANTHROPIC_API_KEY (or run `ant auth login`) and restart the server." if "authentication" in str(e) else f"Error: {e}"})
                del self.messages[start_len:]
                await emit({"type": "done"})
                return

            # keep the full content (thinking, tool_use, fallback blocks) — history is append-only
            self.messages.append({"role": "assistant", "content": resp.content})
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    await emit({"type": "text", "text": b.text})

            if resp.stop_reason == "tool_use":
                calls = [b for b in resp.content if b.type == "tool_use"]
                results = await asyncio.gather(*(self._call_tool(b, emit) for b in calls))
                self.messages.append({"role": "user", "content": list(results)})
                continue
            if resp.stop_reason == "pause_turn":
                continue
            if resp.stop_reason == "refusal":
                await emit({"type": "error", "text": "Claude declined this request."})
            elif resp.stop_reason == "max_tokens":
                await emit({"type": "error", "text": "Response hit the length limit — ask me to continue."})
            break
        await emit({"type": "done"})
