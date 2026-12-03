"""Screenshots of the aviationweather.gov Graphical Forecast for Aviation (GFA) and related charts.

Drives https://aviationweather.gov/gfa/ with a headless Chromium (Playwright):
tab (temps, winds, ice, ...), flight level slider, forecast hour, route overlay, map zoom,
and the "Flight Path & Vertical Cross Section" tool.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from pathlib import Path

from playwright.async_api import Browser, Page, async_playwright

from . import awc

log = logging.getLogger(__name__)

SHOTS_DIR = Path(__file__).resolve().parent.parent / "data" / "shots"
SHOTS_DIR.mkdir(parents=True, exist_ok=True)

GFA_URL = "https://aviationweather.gov/gfa/"
GFA_TABS = {
    "obs": "Observations (METAR station plots)",
    "cigvis": "Ceiling & visibility",
    "clouds": "Clouds (coverage, bases, tops)",
    "pcpn": "Precipitation / weather",
    "thunder": "Thunderstorms",
    "temps": "Temperature (by flight level)",
    "winds": "Winds (by flight level)",
    "turb": "Turbulence (by flight level)",
    "ice": "Icing (by flight level)",
    "sigmet": "SIGMETs",
    "gairmet": "G-AIRMETs",
    "cwa": "Center Weather Advisories",
    "progchart": "Prog charts",
    "taf": "TAF map",
}
VIEWPORT = {"width": 1400, "height": 900}

_pw = None
_browser: Browser | None = None
_lock = asyncio.Lock()
_sem = asyncio.Semaphore(2)
_xs_fetch_lock = asyncio.Lock()  # one cross-section computation at a time (server 504s otherwise)


async def _get_browser() -> Browser:
    global _pw, _browser
    async with _lock:
        if _browser is None or not _browser.is_connected():
            _pw = await async_playwright().start()
            _browser = await _pw.chromium.launch()
    return _browser


async def shutdown() -> None:
    global _pw, _browser
    if _browser:
        await _browser.close()
    if _pw:
        await _pw.stop()
    _browser = _pw = None


def _shot_path(prefix: str, ext: str = "jpg") -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", prefix)[:80]
    return SHOTS_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{safe}_{int(time.time()*1000)%1000:03d}.{ext}"


async def _open_flight_path_modal(page: Page) -> None:
    await page.click("#flight_path_button")
    await page.wait_for_selector("#fltpath_path", state="visible", timeout=10000)


async def _load_route(page: Page, path: str) -> None:
    await page.fill("#fltpath_path", path)
    await page.click("#fltpath_load_all")
    await page.wait_for_timeout(2500)


async def _set_level(page: Page, flight_level: int | None) -> str | None:
    """Click the closest flight-level tick on the GFA vertical slider. Returns the label used.

    Only visible numeric labels are considered: tabs without a level slider (clouds, cigvis, ...)
    keep hidden labels in the DOM, so return None right away for those.
    """
    if flight_level is None:
        return None
    labels = await page.locator("#level_slider text").evaluate_all(
        """ts => ts.map((t, i) => {
            const r = t.getBoundingClientRect();
            let vis = r.width > 0 && r.height > 0;
            for (let p = t; vis && p && p.nodeType === 1; p = p.parentNode) {
                const c = getComputedStyle(p);
                if (c.display === 'none' || c.visibility === 'hidden' || c.opacity === '0') vis = false;
            }
            return [i, (t.textContent || '').trim(), vis];
        })""")
    numeric = [(i, l, int(l)) for i, l, vis in labels if vis and l.isdigit()]
    if not numeric:
        return None
    idx, label, _ = min(numeric, key=lambda x: abs(x[2] - flight_level))
    try:
        await page.locator("#level_slider text").nth(idx).click(timeout=5000)
    except Exception as e:
        log.warning("GFA level click failed for %s: %s", label, e)
        return None
    await page.wait_for_timeout(800)
    return label


async def _step_forecast(page: Page, hours: int) -> None:
    btn = page.locator("button.prevnext", has_text=">" if hours > 0 else "<")
    for _ in range(abs(hours)):
        await btn.click()
        await page.wait_for_timeout(350)


async def _zoom_to_route(page: Page, points: list[dict]) -> bool:
    """Fit the Leaflet map (window.gfa.map) to the route with a margin. Returns True if it zoomed."""
    pts = [[float(p["lat"]), float(p["lon"])] for p in points if p.get("lat") is not None and p.get("lon") is not None]
    if not pts:
        return False
    await page.wait_for_function("() => window.gfa && window.gfa.map && window.L", timeout=10000)
    zoom = await page.evaluate(
        """pts => {
            const map = window.gfa.map;
            let b = L.latLngBounds(pts);
            if (pts.length === 1 || b.getNorth() - b.getSouth() + Math.abs(b.getEast() - b.getWest()) < 2)
                b = b.pad(1.5);  // very short route / single point: don't zoom in absurdly far
            // margins keep the route clear of the toolbar (top), level slider (right) and time slider (bottom)
            map.fitBounds(b, {paddingTopLeft: [90, 90], paddingBottomRight: [140, 150], maxZoom: 9, animate: false});
            return map.getZoom();
        }""", pts)
    await page.wait_for_timeout(500)
    log.info("GFA map zoomed to route: zoom %s", zoom)
    return isinstance(zoom, (int, float)) and zoom > 4


async def _settle(page: Page) -> None:
    """Wait for map layers to finish loading (network quiet and the progress bar gone)."""
    try:
        await page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    try:
        await page.wait_for_function(
            "() => ![...document.querySelectorAll('.progress, .progress-bar, [class*=loading]')].some(e => e.offsetParent)",
            timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(2000)


async def capture_gfa(tab: str, flight_level: int | None = None, forecast_hour: int = 0,
                      route_points: list[dict] | None = None, route_path: str | None = None) -> dict:
    """Screenshot a GFA tab. forecast_hour = hours ahead of now (0-18)."""
    if tab not in GFA_TABS:
        raise ValueError(f"Unknown GFA tab '{tab}'. Valid: {', '.join(GFA_TABS)}")
    async with _sem:
        browser = await _get_browser()
        page = await browser.new_page(viewport=VIEWPORT)
        zoomed = False
        try:
            await page.goto(f"{GFA_URL}#{tab}", wait_until="networkidle", timeout=60000)
            await page.wait_for_timeout(1500)
            if route_path:  # draw the route first: loading it resets the map view
                await _open_flight_path_modal(page)
                await _load_route(page, route_path)
                await page.click("#CSModal [data-bs-dismiss=modal]")
                await page.wait_for_selector("#CSModal", state="hidden", timeout=5000)
                await page.wait_for_timeout(500)
            if route_points:
                try:
                    zoomed = await _zoom_to_route(page, route_points)
                except Exception as e:  # fall back to the default CONUS view
                    log.warning("GFA zoom-to-route failed: %s", e)
            level_used = await _set_level(page, flight_level)
            if forecast_hour:
                await _step_forecast(page, forecast_hour)
            await _settle(page)
            valid = await page.evaluate(
                "() => [...document.querySelectorAll('*')].find(e => e.childElementCount===0 && /UTC (Mon|Tue|Wed|Thu|Fri|Sat|Sun)/.test(e.textContent||''))?.textContent?.trim()")
            path = _shot_path(f"gfa_{tab}_FL{level_used or 'sfc'}_F{forecast_hour:02d}")
            await page.screenshot(path=str(path), type="jpeg", quality=82)
        finally:
            await page.close()
    return {"path": path, "tab": tab, "level_used": level_used, "valid": valid, "zoomed": zoomed}


# Hooks the page's cross-section object (window.gfa.xsection) so we can tell when a load finished.
# The chart is drawn on <canvas id="canvas_cross_section">, so its "Loading..." text is not in the DOM.
_XS_HOOK = """() => {
    const x = window.gfa.xsection;
    if (x.__hooked) return;
    x.__hooked = true;
    x.__state = 'idle';
    const load = x.load.bind(x), plot = x.plot.bind(x), error = x.error.bind(x);
    x.load = (e) => { x.__state = 'loading'; return load(e); };
    x.error = (m) => { error(m); x.__state = 'error: ' + (m || 'Error loading data'); };
    x.plot = (e) => {
        try { plot(e); } catch (err) { x.__state = 'error: ' + err; return; }
        if (x.__state === 'loading') x.__state = 'ok';
    };
}"""


async def _wait_xsection(page: Page, statuses: list[int], timeout_ms: int) -> str:
    """Wait until the current cross-section load finished; returns 'ok', 'error: ...' or 'timeout'.

    `statuses` collects HTTP statuses of /data/cross/section/ responses (filled by a page listener),
    since the site turns e.g. a gateway 504 into an uncaught JSON parse error and keeps "Loading...".
    """
    n0 = len(statuses)
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        state = await page.evaluate("() => window.gfa.xsection.__state")
        if state and state not in ("loading", "idle"):
            return state
        bad = [st for st in statuses[n0:] if st != 200]
        if bad:
            await page.wait_for_timeout(300)  # let plot()/error() run if it is going to
            state = await page.evaluate("() => window.gfa.xsection.__state")
            return state if state not in ("loading", "idle") else f"error: HTTP {bad[0]}"
        await page.wait_for_timeout(250)
    return "timeout"


async def capture_cross_section(route_path: str, variable: str = "temp", top_fl: int = 480,
                                forecast_hour: int = 0) -> dict:
    """Vertical cross-section along a route: variable in temp | wind | edr (turbulence) | icing."""
    if variable not in ("temp", "wind", "edr", "icing"):
        raise ValueError("variable must be one of temp, wind, edr, icing")
    async with _sem:
        browser = await _get_browser()
        page = await browser.new_page(viewport={"width": 1400, "height": 1300})
        statuses: list[int] = []
        page.on("response", lambda r: statuses.append(r.status) if "/data/cross/section/" in r.url else None)
        try:
            await page.goto(f"{GFA_URL}#temps", wait_until="networkidle", timeout=60000)
            await page.wait_for_function("() => window.gfa && window.gfa.xsection && window.gfa.isecs", timeout=20000)
            await page.wait_for_timeout(1000)
            if forecast_hour:
                # moves the main timeline; gfa.voff / gfa.vsecs then hold the forecast offset / valid time
                await _step_forecast(page, forecast_hour)
            await _open_flight_path_modal(page)
            await page.evaluate(_XS_HOOK)
            await _load_route(page, route_path)
            tops = await page.locator("#select_cross_top option").evaluate_all("os => os.map(o => o.value)")
            nums = [int(t) for t in tops if t.isdigit()]  # values are feet: 48000, 42000, ...
            if nums:
                top = min(nums, key=lambda t: abs(t - top_fl * 100))
                await page.select_option("#select_cross_top", str(top))
            # The site never copies the timeline's offset into the cross-section (it stays at fhr=1,
            # valid time "now"), so set it explicitly before the variable change triggers the load.
            fhr = await page.evaluate(
                """() => { const g = window.gfa, x = g.xsection;
                           const off = Math.max(0, Math.round(g.voff || 0));
                           x.setForeHr(off); x.setVSecs(off ? g.vsecs : g.isecs || g.vsecs); return off; }""")
            # The cross-section is computed server-side (uncached ~15-20 s); the gateway answers 504
            # after ~20 s, which happens mostly when two are requested at once. So only one page
            # fetches at a time, and a failed / stuck load is retried.
            async with _xs_fetch_lock:
                await page.select_option("#select_cross_section", variable)
                state = await _wait_xsection(page, statuses, 75000)
                for attempt in range(2, 5):
                    if state == "ok":
                        break
                    log.warning("Cross-section %s %s F%02d attempt %d failed (%s); retrying",
                                variable, route_path, forecast_hour, attempt - 1, state)
                    await page.wait_for_timeout(3000)
                    await page.evaluate("() => window.gfa.xsection.load({})")
                    state = await _wait_xsection(page, statuses, 75000)
            if state != "ok":
                raise RuntimeError(f"Cross-section ({variable}, {route_path}, F{forecast_hour:02d}) did not render "
                                   f"after 4 attempts: {state}")
            await page.wait_for_timeout(500)
            valid = await page.evaluate("() => window.gfa.xsection.valtime || null")
            modal = page.locator("#CSModal .modal-content")
            path = _shot_path(f"xsect_{variable}_{route_path}_F{forecast_hour:02d}")
            await modal.screenshot(path=str(path), type="jpeg", quality=85)
        finally:
            await page.close()
    return {"path": path, "variable": variable, "forecast_hour_used": fhr, "valid": valid}


# ------------------------------------------------------------ static images

STATIC_REGIONS = ("us", "ne", "e", "se", "nc", "c", "sc", "nw", "w", "sw")


async def fetch_static_chart(kind: str, forecast_hour: int = 6, region: str = "us") -> dict:
    """GFA static PNGs (kind=clouds|sfc) or WPC surface prog (kind=prog)."""
    if kind in ("clouds", "sfc"):
        fh = min((3, 6, 9, 12, 15, 18), key=lambda h: abs(h - forecast_hour))
        url = f"{awc.BASE}/data/products/gfa/F{fh:02d}_gfa_{kind}_{region}.png"
        ext = "png"
    elif kind == "prog":
        fh = min((6, 12, 18, 24, 30, 36, 48, 60, 72), key=lambda h: abs(h - forecast_hour))
        url = f"{awc.BASE}/data/products/progs/F{fh:03d}_wpc_prog.gif"
        ext = "gif"
    else:
        raise ValueError("kind must be clouds, sfc or prog")
    r = await awc.client().get(url)
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image"):
        raise ValueError(f"Chart not available ({r.status_code}): {url}")
    path = _shot_path(f"{kind}_{region}_F{fh:02d}", ext)
    path.write_bytes(r.content)
    return {"path": path, "url": url, "forecast_hour": fh}
