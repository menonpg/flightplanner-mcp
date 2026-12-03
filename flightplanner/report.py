"""Local HTML briefing report: route weather side view, stage-by-stage narrative, nav log, fuel, comms plan
and annotated screenshots. Written to data/reports/<stamp>_<slug>/index.html (self-contained folder) and
opened in the local browser. Nothing is uploaded anywhere."""
from __future__ import annotations

import asyncio
import html
import math
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import awc, comms, gfa, gridwx, poh, profile, stops, wb, wxmap
from .timefmt import ET, et, parse_time

REPORTS_DIR = Path(__file__).resolve().parent.parent / "data" / "reports"


# ------------------------------------------------------------------ helpers

def md(text: str | None) -> str:
    """Tiny Markdown subset: paragraphs, '-' bullets, **bold**, *italic*, `code`."""
    if not text:
        return ""
    out, in_list = [], False
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        if all(re.match(r"\s*[-*•]\s+", l) for l in lines):
            out.append("<ul>" + "".join(f"<li>{_inline(re.sub(r'^\s*[-*•]\s+', '', l))}</li>" for l in lines) + "</ul>")
        else:
            out.append("<p>" + "<br>".join(_inline(l) for l in lines) + "</p>")
    return "\n".join(out)


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"<i>\1</i>", s)
    return re.sub(r"`(.+?)`", r"<code>\1</code>", s)


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def sun_elevation(lat: float, lon: float, when: datetime) -> float:
    """Approximate solar elevation (deg) — good to ~1°, enough to mark dusk/night on the profile."""
    t = when.astimezone(timezone.utc)
    doy = t.timetuple().tm_yday
    hr = t.hour + t.minute / 60
    g = 2 * math.pi / 365 * (doy - 1 + (hr - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    tst = hr * 60 + eqt + 4 * lon
    ha = math.radians(tst / 4 - 180)
    la = math.radians(lat)
    cosz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return 90 - math.degrees(math.acos(max(-1, min(1, cosz))))


# ------------------------------------------------------------------ side view SVG

def profile_svg(p: dict, cruise_ft: int, toc_nm: float, tod_nm: float) -> str:
    pts = p["points"]
    total = pts[-1]["dist_nm"] or 1
    top = max(18000, int(math.ceil((cruise_ft + 6000) / 2000) * 2000))
    X0, X1, Y0, Y1 = 64, 976, 372, 34

    def x(nm): return X0 + (X1 - X0) * nm / total
    def y(ft): return Y0 - (Y0 - Y1) * max(0, min(ft, top)) / top

    def span(i):
        a = pts[i - 1]["dist_nm"] if i > 0 else pts[i]["dist_nm"]
        b = pts[i + 1]["dist_nm"] if i < len(pts) - 1 else pts[i]["dist_nm"]
        return (pts[i]["dist_nm"] + a) / 2, (pts[i]["dist_nm"] + b) / 2

    g = []
    step = 4000 if top > 20000 else 2000
    for ft in range(0, top + 1, step):
        g.append(f'<line class="grid" x1="{X0}" y1="{y(ft):.1f}" x2="{X1}" y2="{y(ft):.1f}"/>'
                 f'<text x="{X0 - 8}" y="{y(ft) + 4:.1f}" text-anchor="end">{"SFC" if ft == 0 else f"{ft:,}"}</text>')
    # clouds (per point, per layer) with opacity from cloud fraction
    for i, pt in enumerate(pts):
        a, b = span(i)
        for c in pt["column"]:
            cc = c.get("cloud") or 0
            if cc < 30 and (c.get("rh") or 0) < 92:
                continue
            g.append(f'<rect class="cloud" x="{x(a):.1f}" y="{y(c["alt_ft"] + 900):.1f}" width="{max(1, x(b) - x(a)):.1f}" '
                     f'height="{max(1, y(c["alt_ft"] - 900) - y(c["alt_ft"] + 900)):.1f}" style="opacity:{0.15 + 0.55 * min(cc, 100) / 100:.2f}"/>')
    # precipitation
    for i, pt in enumerate(pts):
        pr = pt["surface"]["precip_mm_h"] or 0
        if pr >= 0.1:
            a, b = span(i)
            base = min([l[0] for l in pt["cloud_layers_ft"]] or [3000])
            snow = "snow" in pt["surface"]["weather"] or "freezing" in pt["surface"]["weather"]
            g.append(f'<rect fill="url(#{"snowp" if snow else "rainp"})" x="{x(a):.1f}" y="{y(base):.1f}" '
                     f'width="{max(1, x(b) - x(a)):.1f}" height="{y(pt["terrain_ft"]) - y(base):.1f}"/>')
    # icing layers
    for i, pt in enumerate(pts):
        a, b = span(i)
        for ic in pt["icing_layers"]:
            g.append(f'<rect class="ice-{ic["severity"]}" x="{x(a):.1f}" y="{y(ic["top_ft"]):.1f}" width="{max(1, x(b) - x(a)):.1f}" '
                     f'height="{max(1, y(ic["base_ft"]) - y(ic["top_ft"])):.1f}"/>')
    # terrain
    terr = " ".join(f"L{x(pt['dist_nm']):.1f},{y(pt['terrain_ft']):.1f}" for pt in pts)
    g.append(f'<path class="terrain" d="M{X0},{Y0} {terr} L{X1},{Y0} Z"/>')
    # freezing level
    fz = [(x(pt["dist_nm"]), y(pt["freezing_level_ft"])) for pt in pts if pt["freezing_level_ft"] is not None]
    if fz:
        g.append('<polyline class="frz" points="' + " ".join(f"{a:.1f},{b:.1f}" for a, b in fz) + '"/>')
        g.append(f'<text class="frzt" x="{fz[0][0] + 6:.1f}" y="{fz[0][1] - 6:.1f}">freezing level</text>')
    # sunset / dark
    for pt in pts:
        when = datetime.strptime(pt["time_utc"], "%Y-%m-%d %H:%MZ").replace(tzinfo=timezone.utc)
        if sun_elevation(pt["lat"], pt["lon"], when) < -0.8:
            xs = x(pt["dist_nm"])
            right = xs > X1 - 220
            g.append(f'<rect class="night" x="{xs:.1f}" y="{Y1}" width="{X1 - xs:.1f}" height="{Y0 - Y1}"/>'
                     f'<text class="nightt" x="{xs + (-5 if right else 5):.1f}" y="{Y1 + 14}" text-anchor="{"end" if right else "start"}">'
                     f'dark after ≈{esc(pt["time_et"].split(", ")[-1])}</text>')
            break
    # cruise profile
    dep_t, arr_t = pts[0]["terrain_ft"], pts[-1]["terrain_ft"]
    g.append(f'<path class="route" d="M{x(0):.1f},{y(dep_t):.1f} L{x(toc_nm):.1f},{y(cruise_ft):.1f} '
             f'L{x(tod_nm):.1f},{y(cruise_ft):.1f} L{x(total):.1f},{y(arr_t):.1f}"/>')
    g.append(f'<text class="routet" x="{x(toc_nm) + 6:.1f}" y="{y(cruise_ft) - 7:.1f}">{cruise_ft:,} ft</text>')
    # axis labels: every ~quarter of the route
    idx = sorted({0, len(pts) - 1} | {round(k * (len(pts) - 1) / 5) for k in range(1, 5)})
    for i in idx:
        pt = pts[i]
        anchor = "start" if i == 0 else "end" if i == len(pts) - 1 else "middle"
        clock = pt["time_et"].split(", ")[-1].replace(" EST", "").replace(" EDT", "")
        name = pt["label"] or f"{pt['dist_nm']} nm"
        g.append(f'<text class="lbl" x="{x(pt["dist_nm"]):.1f}" y="{Y0 + 18}" text-anchor="{anchor}">{esc(name)}</text>'
                 f'<text x="{x(pt["dist_nm"]):.1f}" y="{Y0 + 33}" text-anchor="{anchor}">{esc(clock)} ET</text>')
    defs = ('<defs><pattern id="rainp" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(18)">'
            '<line x1="0" y1="0" x2="0" y2="7" class="rainl"/></pattern>'
            '<pattern id="snowp" width="9" height="9" patternUnits="userSpaceOnUse"><circle cx="4" cy="4" r="1.4" class="snowd"/></pattern></defs>')
    return (f'<svg viewBox="0 0 1000 420" role="img" aria-label="Route side view">{defs}' + "".join(g) + "</svg>")


# ------------------------------------------------------------------ page

CSS = """
:root{--bg:#f5f7f9;--surface:#fff;--ink:#14202b;--muted:#5a6b7a;--line:#d6dee5;--route:#c0158f;--caution:#b86e00;--nogo:#c23030;--go:#1f8a4c;
--cloud:#8296aa;--terrain:#7a5a3a;--frz:#0096a6;--rain:#2e9a5a;--snow:#5b6bd6;--night:#1b2a4a;--ice-trace:#8fd3e8;--ice-light:#6aa2e8;--ice-moderate:#2f5fe0;
--f-display:"Barlow Condensed","Arial Narrow",system-ui,sans-serif;--f-body:"IBM Plex Sans",system-ui,-apple-system,"Segoe UI",sans-serif;--f-mono:"IBM Plex Mono",ui-monospace,Menlo,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#0e151c;--surface:#16202a;--ink:#e4ebf1;--muted:#93a4b3;--line:#2a3946;--route:#ff4fc4;--caution:#f0a23a;--nogo:#ff6b6b;--go:#4cc985;--cloud:#6f8396;--terrain:#a07a52;--frz:#38d0dc;--rain:#4cc27e;--snow:#8f9bff;--night:#000;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 var(--f-body)}
.wrap{max-width:1100px;margin:0 auto;padding:28px max(16px,env(safe-area-inset-right)) 64px max(16px,env(safe-area-inset-left));display:grid;gap:36px}
h1,h2,h3{font-family:var(--f-display);font-weight:600;margin:0;line-height:1.1;text-wrap:balance}h1{font-size:clamp(2rem,5vw,2.9rem)}h2{font-size:1.65rem}h3{font-size:1.25rem}
p{margin:0;max-width:72ch}ul{margin:0;padding-left:1.2em;display:grid;gap:4px}
.eyebrow{font:600 .76rem/1 var(--f-mono);letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.strip{display:flex;flex-wrap:wrap;gap:6px 22px;font:.9rem var(--f-mono);color:var(--muted)}.strip b{color:var(--ink);font-weight:500}
header{display:grid;gap:12px}section{display:grid;gap:14px;min-width:0;grid-template-columns:minmax(0,1fr)}.note{font-size:.86rem;color:var(--muted)}
.verdict{display:grid;gap:10px;padding:18px 20px;background:var(--surface);border:1px solid var(--line);border-left:6px solid var(--caution);border-radius:6px}
.verdict.go{border-left-color:var(--go)}.verdict.nogo{border-left-color:var(--nogo)}.verdict h2{font-size:1.4rem}
.fig{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:12px;overflow-x:auto}
.fig svg{display:block;min-width:780px;width:100%;height:auto}
svg text{font-family:var(--f-mono);font-size:11px;fill:var(--muted)}svg .lbl{fill:var(--ink);font-size:12px}
.grid{stroke:var(--line)}.cloud{fill:var(--cloud)}.terrain{fill:var(--terrain);opacity:.9}.frz{fill:none;stroke:var(--frz);stroke-width:2;stroke-dasharray:7 5}.frzt{fill:var(--frz)}
.route{fill:none;stroke:var(--route);stroke-width:3;stroke-linejoin:round}.routet{fill:var(--route);font-weight:600}
.ice-trace{fill:var(--ice-trace);opacity:.55}.ice-light{fill:var(--ice-light);opacity:.65}.ice-moderate{fill:var(--ice-moderate);opacity:.75}
.rainl{stroke:var(--rain);stroke-width:1.4}.snowd{fill:var(--snow)}.night{fill:var(--night);opacity:.12}.nightt{fill:var(--caution)}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:.84rem;color:var(--muted);padding-top:8px}.legend span{display:inline-flex;gap:6px;align-items:center}
.sw{width:16px;height:10px;border-radius:2px;display:inline-block}
.stage{display:grid;grid-template-columns:170px minmax(0,1fr);gap:18px;padding:16px 0;border-top:1px solid var(--line)}
.stage .when{font:600 1.15rem/1.2 var(--f-display)}.stage .body{display:grid;gap:8px;min-width:0}
.chip{justify-self:start;font:600 .7rem/1 var(--f-mono);letter-spacing:.08em;text-transform:uppercase;padding:5px 8px;border-radius:3px;border:1px solid currentColor}
.chip.go{color:var(--go)}.chip.caution{color:var(--caution)}.chip.nogo{color:var(--nogo)}
.tbl{overflow-x:auto;background:var(--surface);border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%;font-size:.88rem}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font:600 .72rem var(--f-mono);text-transform:uppercase;letter-spacing:.06em;color:var(--muted);white-space:nowrap}
td.n{text-align:right;font-family:var(--f-mono);font-variant-numeric:tabular-nums;white-space:nowrap}td.m{font-family:var(--f-mono);white-space:nowrap}
td.say{font-style:italic;min-width:300px}td.step{min-width:120px}td.who{min-width:190px}td.who b{font-weight:600}tr.ice td{background:color-mix(in srgb,var(--ice-light) 14%,transparent)}
.warn{color:var(--caution)}.bad{color:var(--nogo)}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px}.gallery figure{margin:0;display:grid;gap:6px}
.gallery img{width:100%;border:1px solid var(--line);border-radius:4px}.gallery figcaption{font-size:.88rem;color:var(--muted)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:18px}
code{font-family:var(--f-mono);font-size:.9em}
@media (max-width:640px){.stage{grid-template-columns:1fr;gap:8px}}
@media print{.fig svg{min-width:0}}
"""


_VFR_TXT = {"ok": "VFR OK", "on_top": "on top of a layer", "below_layer": "only under the layer", "marginal": "marginal VFR", "imc": "IMC — not VFR"}
_VFR_CLS = {"ok": "", "on_top": "warn", "below_layer": "warn", "marginal": "warn", "imc": "bad"}


def write_index(src: Path | None = None) -> Path:
    """index.html listing every report folder in src (default data/reports), grouped VFR / IFR."""
    REPORTS = src or REPORTS_DIR
    REPORTS.mkdir(parents=True, exist_ok=True)
    groups: dict[str, list[str]] = {"VFR": [], "IFR": []}
    def _key(p: Path):
        m = re.search(r"_(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)_(\d\d)_", p.name)
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        return (0, months.index(m.group(1)), int(m.group(2)), p.name.split("_", 2)[-1]) if m else (1, 0, 0, p.name)
    for d in sorted((p for p in REPORTS.iterdir() if (p / "index.html").exists()), key=_key):
        text = (d / "index.html").read_text(errors="ignore")
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        v = re.search(r'<div class="verdict (\w+)"><h2>(.*?)</h2>', text, re.S)
        rm = re.search(r"Cruise <b>[^<]*?(VFR|IFR)</b>", text)
        groups[rm.group(1) if rm else "IFR"].append(f'<li class="{v.group(1) if v else ""}"><a href="{html.escape(d.name)}/index.html">{m.group(1) if m else html.escape(d.name)}</a>'
                     f'<span>{v.group(2) if v else ""}</span><small>{html.escape(d.name[:13].replace("_", " "))}</small></li>')
    page = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>Flight briefings</title><style>{CSS} li{{list-style:none;display:grid;gap:2px;padding:12px 14px;border:1px solid var(--line);'
            f'border-left:5px solid var(--caution);border-radius:6px;background:var(--surface)}}li.go{{border-left-color:var(--go)}}li.nogo{{border-left-color:var(--nogo)}}'
            f'li a{{font:600 1.15rem var(--f-display);color:var(--ink)}}li span{{color:var(--muted)}}li small{{font:.75rem var(--f-mono);color:var(--muted)}}'
            f'ul{{padding:0;gap:10px}}</style></head><body><div class="wrap"><header><div class="eyebrow">Local reports · this computer only</div>'
            f'<h1>Flight briefings</h1></header>'
            + "".join(f'<section><div class="eyebrow">{k} plans</div><h2>{"VFR plans (no instrument rating needed)" if k == "VFR" else "IFR plans"}</h2>'
                      f'<ul>{"".join(v) or "<li>None yet</li>"}</ul></section>' for k, v in groups.items())
            + '</div></body></html>')
    out = REPORTS / "index.html"
    out.write_text(page)
    return out


def _perf_note(perf: dict | None) -> str:
    if not perf:
        return '<p class="note">Performance: typical book figures from the aircraft profile (no digitized POH data).</p>'
    c, cl, de = perf["cruise"], perf["climb"], perf["descent"]
    opts = "".join(f'<tr><td class="n">{o["power_pct"]}%</td><td class="m">{esc(o["setting"])}</td><td class="n">{o["ktas"]}</td>'
                   f'<td class="n">{o["gph"]}</td><td class="n">{o["endurance_h"]} h</td><td class="n">{o["range_nm_no_reserve_no_wind"]}</td></tr>'
                   for o in perf["power_options"])
    return (f'<p class="note"><b>From your POH:</b> cruise {c["power_pct"]}% power — {esc(c["setting"])}, mixture {esc(c["mixture"])} — '
            f'{c["ktas"]} KTAS at {c["gph"]} GPH (pages {esc(c["pages"])}, temperature ISA{perf["isa_dev_c"]:+.0f} °C). '
            f'Climb {cl["minutes"]} min / {cl["gal"]} gal / {cl["nm"]} nm at {cl["climb_kias"]} KIAS (page {cl["page"]}, 3,400 lb). '
            f'Descent {de["rate"].replace("fpm", " fpm")} at 180 KIAS: {de["minutes"]} min / {de["gal"]} gal / {de["nm"]} nm (page {de["page"]}).</p>'
            f'<div class="tbl"><table><thead><tr><th>Power</th><th>Setting</th><th>KTAS</th><th>GPH</th><th>Endurance (usable)</th>'
            f'<th>Range nm (no reserve, no wind)</th></tr></thead><tbody>{opts}</tbody></table></div>')


STOP_CSS = """
.wrap{grid-template-columns:minmax(0,1fr)}.wrap>*,[data-tab]{min-width:0}
[data-tab]>*,section>*{min-width:0}
.two{grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr))}
.strip{flex-wrap:wrap}h1,h2{overflow-wrap:anywhere}
.tabs{display:flex;gap:4px;margin:14px 0 0;border-bottom:2px solid var(--line)}
.tabs button{font:600 1rem var(--f-display);letter-spacing:.02em;padding:8px 16px;border:1px solid var(--line);border-bottom:none;border-radius:8px 8px 0 0;background:var(--surface);color:var(--muted);cursor:pointer;margin-bottom:-2px}
.tabs button[aria-selected=true]{color:var(--ink);background:var(--bg);border-bottom:2px solid var(--bg)}
[data-tab][hidden]{display:none}
.wbgrid{display:grid;gap:18px;grid-template-columns:minmax(0,1fr)}
@media(min-width:1000px){.wbgrid{grid-template-columns:minmax(0,1.1fr) minmax(0,1fr)}}
.pagesbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
.pagesbar[hidden]{display:none}
.pagesbar button{font:600 .9rem var(--f-body);padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:var(--surface);color:var(--ink);cursor:pointer}
.pagesbar #fp-update{border-color:var(--route)}
.pagesbar input{font:.85rem var(--f-mono);padding:5px 8px;border:1px solid var(--line);border-radius:5px;background:var(--bg);color:var(--ink);width:min(100%,320px)}
.pagesbar ul{margin:6px 0 0;padding-left:18px}
.slider{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:10px 0 12px;margin:0 0 8px}
.slider .row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.slider input[type=range]{flex:1;min-width:200px;accent-color:var(--route)}
.slider .now{font:600 1.05rem var(--f-mono)}
.ticks{display:flex;gap:4px;margin-top:8px;flex-wrap:wrap}
.ticks button{font:500 .78rem var(--f-mono);border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:5px;
  padding:4px 7px;cursor:pointer;border-bottom:4px solid var(--caution)}
.ticks button.go{border-bottom-color:var(--go)}.ticks button.nogo{border-bottom-color:var(--nogo)}
.ticks button.sel{outline:2px solid var(--route);outline-offset:1px}
.slider .why{font-size:.85rem;color:var(--muted);margin-top:4px}
.basenote{display:none;background:var(--surface);border:1px dashed var(--caution);padding:8px 12px;border-radius:6px;font-size:.9rem;margin:8px 0}
.stopsug{display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
.stopsug .card{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:var(--surface)}
.stopsug .card h4{margin:0 0 4px;font:600 1.05rem var(--f-display)}
"""


TABS_JS = """<script>
(function(){
 const tabs=[...document.querySelectorAll('.tabs button')];
 function sel(name){ tabs.forEach(b=>b.setAttribute("aria-selected", b.dataset.for===name));
   document.querySelectorAll('[data-tab]').forEach(d=>d.hidden = d.dataset.tab!==name);
   try{history.replaceState(null,"",name==="brief"?location.pathname+location.search:"#"+name)}catch(e){}
   document.dispatchEvent(new CustomEvent("fp-tab",{detail:name})); }
 tabs.forEach(b=>b.addEventListener("click",()=>sel(b.dataset.for)));
 const h=location.hash.slice(1); if (tabs.some(b=>b.dataset.for===h)) sel(h);
})();
</script>"""

PAGES_JS = """<script>
(function(){
 const C = window.FP_PAGES; if (!C) return;           // only on the published GitHub Pages copy
 const $ = id => document.getElementById(id);
 $("pagesbar").hidden = false;
 const KEY = "fp-gh-token";
 const tok = () => { try { return localStorage.getItem(KEY) || "" } catch(e) { return "" } };
 const runPage = `https://github.com/${C.repo}/actions/workflows/${C.workflow}`;
 $("fp-savetok").onclick = () => { try { localStorage.setItem(KEY, $("fp-token").value.trim()); $("fp-token").value = ""; $("fp-status").textContent = "Token saved in this browser."; } catch(e) {} };
 $("fp-cleartok").onclick = () => { try { localStorage.removeItem(KEY); $("fp-status").textContent = "Token removed."; } catch(e) {} };
 const fmt = s => new Date(s).toLocaleString("en-US", {timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}) + " ET";
 const mine = document.querySelector('meta[name="fp-data-time"]').content;
 fetch("versions.json", {cache: "no-store"}).then(r => r.ok ? r.json() : []).then(vs => {
   const here = location.pathname.split("/").pop() || "index.html";
   $("fp-versions-sum").textContent = "Prepared as of " + fmt(mine) + (vs.length > 1 ? ` · ${vs.length} versions` : "");
   $("fp-versions").innerHTML = vs.slice().reverse().map(v => `<li><a href="${v.file}">${fmt(v.data_time)}</a>${v.file === "index.html" ? " (latest)" : ""}${v.file === here || (here === "" && v.file === "index.html") ? " ← you are here" : ""}</li>`).join("");
 }).catch(() => { $("fp-versions-sum").textContent = "Prepared as of " + fmt(mine); });
 $("fp-update").onclick = async () => {
   const t = tok();
   if (!t) { window.open(runPage, "_blank"); $("fp-status").innerHTML = `Opened GitHub: click <b>Run workflow</b>, paste <code>${C.report}</code> as the report, and run. This page updates in ~3 min.`; return; }
   $("fp-status").textContent = "Starting refresh…";
   const r = await fetch(`https://api.github.com/repos/${C.repo}/actions/workflows/${C.workflow}/dispatches`, {method: "POST",
     headers: {"Authorization": "Bearer " + t, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
     body: JSON.stringify({ref: C.ref, inputs: {report: C.report}})});
   if (r.status === 204) {
     $("fp-status").innerHTML = `Refresh started (<a href="${runPage}" target="_blank">watch it</a>). Reloading when the new version is published…`;
     const t0 = Date.now();
     const poll = async () => {
       try { const html = await (await fetch("index.html?" + Date.now(), {cache: "no-store"})).text();
             const m = html.match(/name="fp-data-time" content="([^"]+)"/);
             if (m && m[1] !== mine) { location.href = "index.html?" + Date.now(); return; } } catch(e) {}
       if (Date.now() - t0 < 15 * 60e3) setTimeout(poll, 20e3); else $("fp-status").textContent = "Still not published after 15 min — check the Actions run.";
     };
     setTimeout(poll, 60e3);
   } else { $("fp-status").textContent = `GitHub said ${r.status}. Check the token (Actions: read & write on ${C.repo}).`; }
 };
})();
</script>"""


def _point_rows(prof: dict, vfr_mode: bool) -> str:
    rows = []
    for pt in prof["points"]:
        c = pt["cruise"]
        layers = ", ".join(f"{a:,}–{b:,}" for a, b in pt["cloud_layers_ft"]) or "clear"
        ice = c["icing_risk"] or ""
        rows.append(f'<tr class="{"ice" if ice else ""}"><td class="m">{esc(pt["time_et"].split(", ")[-1])}</td>'
                    f'<td class="n">{pt["dist_nm"]}</td><td>{esc(pt["label"] or "")}</td><td class="n">{pt["terrain_ft"]:,}</td>'
                    f'<td>{esc(layers)}</td><td class="n">{"" if pt["freezing_level_ft"] is None else f"{pt["freezing_level_ft"]:,}"}</td>'
                    f'<td class="n">{esc(c["temp_c"])}°</td><td>{"in cloud" if c["in_cloud"] else "clear"}</td>'
                    f'<td class="{"bad" if ice == "moderate" else "warn" if ice else ""}">{esc(ice or "—")}</td>'
                    f'<td class="m">{esc(c["wind"])}</td><td>{esc(pt["surface"]["weather"])}</td>'
                    + (f'<td class="{_VFR_CLS.get(pt["vfr"]["status"], "")}" title="{esc("; ".join(pt["vfr"]["notes"]))}">'
                       f'{esc(_VFR_TXT.get(pt["vfr"]["status"], pt["vfr"]["status"]))}'
                       f'<br><small>ceiling {esc("none" if pt["vfr"]["ceiling_ft_agl"] is None else f"{pt["vfr"]["ceiling_ft_agl"]:,} AGL")}'
                       f'{esc("" if pt["vfr"]["visibility_sm"] is None else f" · {min(pt["vfr"]["visibility_sm"], 10):g} sm")}</small></td>' if vfr_mode else "")
                    + '</tr>')
    return "".join(rows)


def _att_cls(a: str | None) -> str:
    return {"attended": "", "check": "warn", "on call": "warn"}.get(a or "", "bad")


def _stops_html(sug: dict, all_c: list[dict], vfr_mode: bool) -> str:
    def card(c, why):
        d = stops.describe(c)
        return (f'<div class="card"><div class="eyebrow">{esc(why)}</div><h4>{esc(d["airport"])} · {esc(d["name"])}</h4>'
                f'<div class="note">{esc(d["city"])} · {d["along_nm"]} nm along, {d["off_route_nm"]} nm off route · ETA <b>{esc((d["eta_et"] or "").split(", ")[-1])}</b></div>'
                f'<div>⛽ {esc(d["fuel"])} · 🛬 {esc(d["runway"])}</div>'
                f'<div>📻 {esc(d["tower"])} · {esc(d["weather_freq"])}</div>'
                f'<div class="{_att_cls(d["attended_at_eta"])}">👤 {esc(d["attended_at_eta"] or "—")} at ETA ({esc(d["attended_hours_local"])} local)'
                f'{" · 🚻 restroom/FBO likely" if d["restroom_likely"] else ""}</div>'
                f'<div class="note">{esc(_VFR_TXT.get(d["vfr_at_eta"], d["vfr_at_eta"] or "")) + " · " if vfr_mode else ""}{esc(d["weather_at_eta"])}, wind {esc(d["surface_wind_at_eta"])}'
                f'{" · landing fee" if d["landing_fee"] else ""}{" · airline airport" if d["airline_airport"] else ""}{" · rental cars" if d["car_rental"] else ""}</div></div>')
    cards = [card(c, f"Fuel stop option {i + 1} (mid-route)") for i, c in enumerate(sug["fuel_stop"][:2])]
    shown = {c["id"] for c in sug["fuel_stop"][:2]}
    for h in sug["rest_stops"]:
        pick = next((c for c in h["best"] if c["id"] not in shown), None)
        if pick:
            shown.add(pick["id"])
            cards.append(card(pick, f"Rest stop ≈ {h['hour']} h after takeoff"))
    rows = "".join(
        f'<tr><td class="m">{esc(stops.describe(c)["eta_et"].split(", ")[-1])}</td><td class="n">{c["along_nm"]}</td><td class="n">{c["off_route_nm"]}</td>'
        f'<td><b>{esc(c["icao"])}</b> {esc(c["name"])}<div class="note">{esc(c["city"])}, {esc(c["state"])}</div></td>'
        f'<td class="{"" if c["has_100ll"] else "warn"}">{esc(c["fuel"] or "none")}</td>'
        f'<td class="n">{c["runway"]["len_ft"]:,}{"" if c["lighted"] else " (unlit)"}</td>'
        f'<td>{"Tower" if c["towered"] else "CTAF"}</td><td class="{_att_cls(c["attended_at_eta"])}">{esc(c["attended_at_eta"])}</td>'
        + (f'<td class="{_VFR_CLS.get(c["vfr_at_eta"], "")}">{esc(_VFR_TXT.get(c["vfr_at_eta"], ""))}</td>' if vfr_mode else "")
        + '</tr>' for c in all_c)
    return (f'<div class="stopsug">{"".join(cards)}</div>'
            f'<details><summary>All {len(all_c)} airports within reach of the route (paved, public)</summary>'
            f'<div class="tbl"><table><thead><tr><th>ETA</th><th>nm along</th><th>nm off</th><th>Airport</th><th>Fuel</th><th>Longest rwy ft</th>'
            f'<th>ATC</th><th>Attended at ETA</th>{"<th>VFR there</th>" if vfr_mode else ""}</tr></thead><tbody>{rows}</tbody></table></div></details>')


async def _variant(args: dict, ac0: dict, r: dict, dep_time: datetime) -> dict:
    """Everything on the page that depends on the takeoff time."""
    from .tools import run_tool
    fl = args["flight_level"]
    alt = fl * 100
    rules = args.get("flight_rules", "IFR")
    vfr_mode = rules.upper() == "VFR"
    nav = (await run_tool("compute_nav_log", {"route": args["route"], "aircraft_id": args["aircraft_id"], "flight_level": fl,
                                              "departure_utc": dep_time.isoformat(), "flight_rules": rules,
                                              "alternate": args.get("alternate"), "power_pct": args.get("power_pct"),
                                              "fuel_gal": args.get("_fuel_on_board")})).data
    perf = nav.get("performance")
    ac, _ = poh.effective_aircraft(ac0, fl, perf["isa_dev_c"] if perf else 0.0, args.get("power_pct"))
    prof = await profile.route_profile(r, fl, dep_time, ac["cruise_tas_kt"], ac["climb_fpm"], ac["climb_tas_kt"])
    plan = comms.comms_plan(r, ac, fl, dep_time, args.get("callsign", ""), rules, args.get("alternate"), prof.get("est_groundspeed_kt"))
    toc, tod = nav["top_of_climb_nm_from_dep"], nav["top_of_descent_nm_from_dep"]
    t = nav["totals"]
    times = nav.get("times") or {}
    legs = "".join(f'<tr><td>{esc(l["leg"])}</td><td class="n">{l["dist_nm"]}</td><td class="n">{l["true_course"]}°</td>'
                   f'<td class="m">{esc(l["wind"])}</td><td class="n">{l["wca"]:+d}°</td><td class="n">{l["mag_heading"]}°</td>'
                   f'<td class="n">{l["cruise_gs_kt"]}</td><td class="n">{l["ete"]}</td><td class="n">{l["fuel_gal"]}</td></tr>' for l in nav["legs"])
    fuel_rows = [("Trip incl. taxi", t["trip_fuel_gal"] + t["taxi_fuel_gal"]),
                 (f"Alternate {esc(args.get('alternate') or '')} ({t.get('alternate_nm') or 0} nm)", t.get("alternate_fuel_gal", 0)),
                 (f"Reserve {t['reserve_minutes']} min", t["reserve_fuel_gal"]), ("Required", t["minimum_required_gal"]),
                 ("Fuel on board (usable)", t["usable_fuel_gal"]), (f"Spare (≈{t.get('spare_minutes')} min)", t.get("spare_fuel_gal"))]
    fuel = "".join(f'<tr><td>{a}</td><td class="n">{b:.1f}</td></tr>' for a, b in fuel_rows if b is not None)
    warn = "".join(f"<li>{esc(w)}</li>" for w in nav.get("warnings", []))
    nav_html = (f'<div class="tbl"><table><thead><tr><th>Leg</th><th>nm</th><th>TC</th><th>Wind</th><th>WCA</th><th>MH</th><th>GS</th><th>ETE</th><th>Fuel gal</th></tr></thead><tbody>{legs}</tbody></table></div>'
                f'{_perf_note(perf)}<div class="two"><div class="tbl"><table><thead><tr><th>Fuel plan</th><th>gal</th></tr></thead><tbody>{fuel}</tbody></table></div>'
                f'<div class="tbl"><table><thead><tr><th>Times</th><th></th></tr></thead><tbody>'
                + "".join(f'<tr><td>{esc(k.replace("_", " ").title())}</td><td class="m">{esc(v)}</td></tr>' for k, v in times.items())
                + f'<tr><td>Total ETE</td><td class="m">{esc(t["ete"])}</td></tr></tbody></table></div></div>'
                + (f'<ul class="warn">{warn}</ul>' if warn else "")
                + f'<p class="note">{esc(nav.get("aircraft"))}. Winds: {esc(nav.get("wind_source"))}.</p>')
    steps = "".join(f'<tr><td class="m">{esc(s["time_et"].split(", ")[-1])}</td><td class="step">{esc(s["phase"])}</td>'
                    f'<td class="who"><b>{esc(s["who"])}</b>' + (f'<div class="note">{esc(s["where"])}</div>' if s.get("where") else "")
                    + f'</td><td class="m">{esc(s["freq"])}</td><td class="say">{esc(s["say"])}</td><td class="note">{esc(s["notes"])}</td></tr>'
                    for s in plan["steps"])
    stops_html = ""
    if args.get("stops", True):
        cands = stops.annotate(stops.candidates(r, args.get("stops_max_off_nm", 12), args.get("stops_min_runway_ft", 3000)),
                               prof["points"], rules)
        stops_html = _stops_html(stops.suggest(cands, r["total_nm"], prof["est_groundspeed_kt"]), cands, vfr_mode)
    # one-glance rating for the slider strip
    worst_vfr = [p["vfr"]["status"] for p in prof["points"]]
    ices = [p["cruise"]["icing_risk"] for p in prof["points"] if p["cruise"]["icing_risk"]]
    dest = r["waypoints"][-1]
    h, m = map(int, t["ete"].split(":"))
    arr = dep_time + timedelta(hours=h, minutes=m)
    dark = sun_elevation(dest["lat"], dest["lon"], arr) < -0.8
    why = []
    if vfr_mode:
        n_imc = worst_vfr.count("imc")
        n_marg = sum(worst_vfr.count(k) for k in ("marginal", "on_top", "below_layer"))
        if n_imc:
            why.append(f"IMC at {n_imc} point{'s' if n_imc > 1 else ''}")
        if n_marg:
            why.append(f"{n_marg} marginal/on-top")
    if "moderate" in ices:
        why.append("moderate icing at altitude")
    elif ices:
        why.append("light icing at altitude")
    if dark:
        why.append("lands after dark")
    if (t.get("spare_fuel_gal") or 0) < 0:
        why.append("fuel stop required")
    bad = (vfr_mode and "imc" in worst_vfr) or "moderate" in ices or (t.get("spare_fuel_gal") or 0) < 0
    level = "nogo" if bad else ("caution" if why else "go")
    return {"label": dep_time.astimezone(ET).strftime("%-I:%M %p").replace(":00 ", " "), "level": level,
            "why": ", ".join(why) or ("VFR the whole way" if vfr_mode else "no icing or fuel issues flagged") + (", daylight arrival" if not dark else ""),
            "strip": f'<span>Off <b>{esc(times.get("departure", et(dep_time)))}</b></span><span>On <b>{esc(times.get("arrival", prof["arrival_et"]))}</b></span>'
                     f'<span>ETE <b>{esc(t["ete"])}</b></span><span>Spare fuel <b>{t.get("spare_fuel_gal")} gal</b></span>',
            "svg": profile_svg(prof, alt, toc, tod), "rows": _point_rows(prof, vfr_mode),
            "hw": f"Average wind component along track {prof['avg_headwind_kt']:+d} kt ({'headwind' if prof['avg_headwind_kt'] > 0 else 'tailwind'}); est. groundspeed {prof['est_groundspeed_kt']} kt.",
            "nav": nav_html, "steps": steps, "stops": stops_html,
            "_plan": plan, "_nav": nav, "_prof": prof, "_dep": dep_time, "_arr": arr}


async def build(args: dict, ac: dict) -> Path:
    import json as _json
    dep_time = parse_time(args["departure_time"])
    fl = args["flight_level"]
    alt = fl * 100
    rules = args.get("flight_rules", "IFR")
    vfr_mode = rules.upper() == "VFR"
    r = await awc.resolve_route(args["route"])

    # takeoff-time slider: default 3 h before to 3 h after the planned time, hourly (never in the past)
    sl = args.get("time_slider") or {}
    step = int(sl.get("step_minutes", 60))
    start = parse_time(sl["start"]) if sl.get("start") else dep_time - timedelta(hours=3)
    end = parse_time(sl["end"]) if sl.get("end") else dep_time + timedelta(hours=3)
    now = datetime.now(timezone.utc) + timedelta(minutes=30)
    deps, tcur = [], start
    while tcur <= end:
        if tcur >= now:
            deps.append(tcur)
        tcur += timedelta(minutes=step)
    if dep_time not in deps:
        deps = sorted(deps + [dep_time])
    deps = deps[:13]
    # fuel on board: as given, else the most weight & balance allows with this loading (capped at full tanks)
    ac_wb = dict(ac, default_loading={**(ac.get("default_loading") or {}), **(args.get("loading") or {})})
    fob = args.get("fuel_gal")
    if not fob and wb.data_for(ac):
        fob = math.floor(wb.compute(ac_wb)["max_fuel_gal_at_this_loading"] * 2) / 2
    args = dict(args, _fuel_on_board=fob)
    variants = []
    for d in deps:
        variants.append(await _variant(args, ac, r, d))
    base_i = deps.index(dep_time)
    base = variants[base_i]
    plan, nav = base["_plan"], base["_nav"]

    stamp = time.strftime("%Y%m%d_%H%M")
    slug = re.sub(r"[^A-Za-z0-9]+", "_", args["title"]).strip("_")[:60]
    out_dir = Path(args["_out_dir"]) if args.get("_out_dir") else REPORTS_DIR / f"{stamp}_{slug}"
    written = args.get("_narrative_written") or et(datetime.now(timezone.utc))
    (out_dir / "shots").mkdir(parents=True, exist_ok=True)
    figs = []
    for s in args.get("screenshots") or []:
        src = gfa.SHOTS_DIR / Path(s["file"]).name
        if src.exists():
            shutil.copy2(src, out_dir / "shots" / src.name)
            figs.append(f'<figure><img src="shots/{esc(src.name)}" alt="{esc(s["caption"][:80])}" loading="lazy">'
                        f'<figcaption>{_inline(s["caption"])}</figcaption></figure>')
    level = args.get("verdict_level", "caution")
    stages = "".join(
        f'<article class="stage"><div class="when">{esc(st.get("when", ""))}</div><div class="body">'
        f'<h3>{esc(st["title"])}</h3>'
        + (f'<span class="chip {esc(st["status"])}">{ {"go": "OK", "caution": "Caution", "nogo": "Hazard"}.get(st["status"], st["status"]) }</span>' if st.get("status") else "")
        + f'{md(st["body_markdown"])}</div></article>' for st in (args.get("stages") or []))
    da, aa = plan["departure_airport"], plan["destination_airport"]

    def apt_card(a: dict) -> str:
        wx = ", ".join(f'{esc(w["what"])} {esc(w["freq"])}' for w in a.get("weather", []))
        return (f'<div class="tbl"><table><tr><th colspan="2">{esc(a.get("airport"))} · {esc(a.get("name"))}</th></tr>'
                f'<tr><td>Weather</td><td class="m">{wx or "—"}{(" · ☎ " + esc(a["weather_phone"])) if a.get("weather_phone") else ""}</td></tr>'
                f'<tr><td>CTAF / UNICOM</td><td class="m">{esc(a.get("ctaf"))} / {esc(a.get("unicom"))}</td></tr>'
                f'<tr><td>Clearance</td><td class="m">{esc(a.get("clearance"))}</td></tr>'
                f'<tr><td>Ground / Tower</td><td class="m">{esc(a.get("ground"))} / {esc(a.get("tower"))}'
                f'{(" (hrs " + esc(a["tower_hours_local"]) + " local)") if a.get("tower_hours_local") else ""}</td></tr>'
                f'<tr><td>Approach / Departure</td><td class="m">{esc(", ".join(sorted({x["call"] + " " + x["freq"] for x in a.get("approach_departure", [])})))}</td></tr>'
                f'</table></div>')

    pub = [{k: v for k, v in x.items() if not k.startswith("_")} for x in variants]
    maps_tab = ""
    if args.get("weather_maps", True):
        try:  # NOAA GFS grids from NOMADS: one download per forecast hour, cached; no quota
            frames = await gridwx.frames_async(r["waypoints"], alt, min(x["_dep"] for x in variants), max(x["_arr"] for x in variants))
            wpc = await asyncio.to_thread(gridwx.wpc_prog, dep_time, out_dir)
            maps_tab = wxmap.tab_html(frames, [wxmap.route_data(x["_prof"], x["_dep"].astimezone(timezone.utc), x["_arr"].astimezone(timezone.utc)) for x in variants],
                                      base_i, alt, gridwx.basemap(frames["box"]), wpc)
        except Exception as e:  # the briefing still works without the maps
            print(f"weather maps skipped: {type(e).__name__}: {e}", file=sys.stderr)
    if fob:
        ac_wb["usable_fuel_gal_loaded"] = fob
    wb_tab = wb.tab_html(ac_wb, [x["_nav"]["totals"]["trip_fuel_gal"] for x in variants], base_i) if wb.data_for(ac) else ""
    ticks = "".join(f'<button type="button" class="{v["level"]}" data-i="{i}" title="{esc(v["why"])}">{esc(v["label"])}</button>'
                    for i, v in enumerate(pub))
    gen = et(datetime.now(timezone.utc))
    script = """<script>
const V=%s, BASE=%d, BASELABEL=%s;
const $=id=>document.getElementById(id);
function show(i){const v=V[i];
 for (const k of ["strip","svg","rows","hw","nav","steps","stops"]) { const el=$("v-"+k); if (el) el.innerHTML=v[k]; }
 $("v-now").textContent=v.label+" takeoff"; $("v-why").textContent=v.why; $("slider").value=i;
 if (window.wbSetVariant) window.wbSetVariant(i);
 if (window.wxSetVariant) window.wxSetVariant(i);
 document.querySelectorAll(".ticks button").forEach(b=>b.classList.toggle("sel", +b.dataset.i===i));
 $("basenote").style.display = i===BASE ? "none" : "block";
 try{localStorage.setItem(location.pathname+":dep", i)}catch(e){}
}
$("slider").addEventListener("input", e=>show(+e.target.value));
document.querySelectorAll(".ticks button").forEach(b=>b.addEventListener("click", ()=>show(+b.dataset.i)));
let start=BASE; try{const s=localStorage.getItem(location.pathname+":dep"); if(s!==null && V[+s]) start=+s}catch(e){}
show(start);
</script>""" % (_json.dumps(pub).replace("</", "<\\/"), base_i, _json.dumps(base["label"]))
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(args['title'])}</title><meta name="fp-data-time" content="{datetime.now(timezone.utc).isoformat(timespec="seconds")}">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600&family=IBM+Plex+Sans:wght@400;600&family=IBM+Plex+Mono:wght@400;500&display=swap">
<style>{CSS}{STOP_CSS}{wxmap.CSS}</style></head><body><div class="wrap">
<header><div class="eyebrow">Pilot's briefing · weather data {esc(gen)}{(" · notes written " + esc(written)) if written != gen else ""}</div><h1>{esc(args['title'])}</h1>
<div class="strip"><span>Route <b>{esc(r['path'].replace('.', ' '))}</b></span><span>Distance <b>{r['total_nm']} nm</b></span>
<span>Aircraft <b>{esc(ac['name'].split(' - ')[0])}</b></span><span>Cruise <b>{alt:,} ft {esc(rules)}</b></span></div>
<div class="strip" id="v-strip">{base['strip']}</div>
<div class="pagesbar" id="pagesbar" hidden><button type="button" id="fp-update">⟳ Update with latest weather</button>
<span id="fp-status" class="note"></span><details id="fp-versions-wrap"><summary id="fp-versions-sum">Prepared as of …</summary><ul id="fp-versions"></ul></details>
<details id="fp-tokwrap"><summary class="note">One-click setup</summary><p class="note">Paste a fine-grained GitHub token with <b>Actions: Read and write</b> on this repository only.
It is stored in this browser only (localStorage), never in the page. Without it, the button opens GitHub's “Run workflow” page instead.</p>
<input id="fp-token" type="password" placeholder="github_pat_…" autocomplete="off"> <button type="button" id="fp-savetok">Save</button> <button type="button" id="fp-cleartok">Forget</button></details></div></header>
{('<div class="tabs" role="tablist"><button type="button" role="tab" aria-selected="true" data-for="brief">Briefing</button>'
   + ('<button type="button" role="tab" aria-selected="false" data-for="maps">Weather maps</button>' if maps_tab else '')
   + ('<button type="button" role="tab" aria-selected="false" data-for="wb">Weight &amp; Balance</button>' if wb_tab else '') + '</div>') if (wb_tab or maps_tab) else ''}
<div data-tab="brief">
<div class="slider"><div class="row"><span class="eyebrow">Takeoff time</span><input type="range" id="slider" min="0" max="{len(pub) - 1}" step="1" value="{base_i}" aria-label="Takeoff time">
<span class="now" id="v-now">{esc(base['label'])} takeoff</span></div><div class="ticks">{ticks}</div><div class="why" id="v-why">{esc(base['why'])}</div></div>
<div class="basenote" id="basenote">The verdict and the stage-by-stage notes were written for the <b>{esc(base['label'])}</b> takeoff. Everything below them (side view, table, nav log, radio times, stops) is recomputed for the time you picked.</div>
<div class="verdict {esc(level)}"><h2>{esc(args.get('verdict') or 'Briefing')}</h2>{md(args.get('summary_markdown'))}</div>
{f'<section><div class="eyebrow">Stage by stage</div><h2>What you will see, feel and do</h2><div>{stages}</div></section>' if stages else ''}
<section><div class="eyebrow">Side view</div><h2>What's along the route, timed to when you're there</h2>
<p class="note">NOAA GFS model columns every ~40 nm at your estimated time over each point. Clouds shaded by model cloud fraction; icing layers are a model proxy (0 to −20 °C in saturated air), not an official icing forecast.</p>
<div class="fig"><div id="v-svg">{base['svg']}</div>
<div class="legend"><span><i class="sw" style="background:var(--route)"></i>your altitude</span><span><i class="sw" style="background:var(--cloud)"></i>cloud</span>
<span><i class="sw" style="background:var(--rain)"></i>rain</span><span><i class="sw" style="background:var(--snow)"></i>snow / freezing precip</span>
<span><i class="sw" style="background:var(--frz)"></i>freezing level</span><span><i class="sw" style="background:var(--ice-trace)"></i>trace ice</span>
<span><i class="sw" style="background:var(--ice-light)"></i>light</span><span><i class="sw" style="background:var(--ice-moderate)"></i>moderate</span>
<span><i class="sw" style="background:var(--terrain)"></i>model terrain</span></div></div></section>
<section><div class="eyebrow">Point by point</div><h2>Conditions at {alt:,} ft along the route</h2>
<div class="tbl"><table><thead><tr><th>Time ET</th><th>nm</th><th></th><th>Terrain</th><th>Cloud layers (ft MSL)</th><th>Freezing lvl</th><th>Temp</th><th>At altitude</th><th>Icing risk</th><th>Wind</th><th>Surface</th>{'<th>VFR?</th>' if vfr_mode else ''}</tr></thead>
<tbody id="v-rows">{base['rows']}</tbody></table></div><p class="note" id="v-hw">{esc(base['hw'])}</p></section>
{f'<section><div class="eyebrow">Stops</div><h2>Fuel and rest stops along the way</h2><p class="note">Public airports with a paved runway ≥ {args.get("stops_min_runway_ft", 3000):,} ft within {args.get("stops_max_off_nm", 12)} nm of the route (FAA NASR {esc(plan["nasr_cycle"])}). "Attended" uses the FAA-published hours in local time; an attended field with fuel almost always has an FBO with a restroom, but call ahead — FAA data doesn\'t list restrooms, and fuel can be self-serve only or out.</p><div id="v-stops">{base["stops"]}</div></section>' if base['stops'] else ''}
<section><div class="eyebrow">Numbers</div><h2>Nav log and fuel</h2><div id="v-nav">{base['nav']}</div></section>
<section><div class="eyebrow">Radio</div><h2>Who to call, when, and what to say</h2>
<div class="two">{apt_card(da)}{apt_card(aa)}</div>
<div class="tbl"><table><thead><tr><th>Time ET</th><th>Step</th><th>Who</th><th>Freq</th><th>Say</th><th>Notes</th></tr></thead><tbody id="v-steps">{base['steps']}</tbody></table></div>
<ul class="note"><li>Emergency: {esc(plan['always']['emergency'])}</li><li>Lost comms: {esc(plan['always']['lost_comms'])}</li>
<li>Flight Service: {esc(plan['always']['flight_service'])}</li>{''.join(f'<li>{esc(c)}</li>' for c in plan['caveats'])}</ul></section>
{f'<section><div class="eyebrow">Source charts</div><h2>aviationweather.gov</h2><div class="gallery">{"".join(figs)}</div></section>' if figs else ''}
<section class="note"><h3>Before you go</h3><ul><li>Check NOTAMs and TFRs (not included here) and get an official briefing: 1-800-WX-BRIEF / 1800wxbrief.com.</li>
<li>Planning aid only — it doesn't replace your POH, current charts and approach plates, or your judgment as pilot in command.</li>
<li>Sources: aviationweather.gov (NOAA AWC), NOAA GFS via Open-Meteo and NOMADS (maps), NOAA WPC, FAA NASR cycle {esc(plan['nasr_cycle'])}. Generated {esc(gen)}.</li></ul></section>
</div>
{f'<div data-tab="maps" hidden>{maps_tab}</div>' if maps_tab else ''}
{f'<div data-tab="wb" hidden>{wb_tab}</div>' if wb_tab else ''}
</div>{script}{TABS_JS if (wb_tab or maps_tab) else ''}{PAGES_JS}</body></html>"""
    path = out_dir / "index.html"
    path.write_text(page)
    import json as _j  # inputs, so the report can be refreshed later with new weather (python -m flightplanner.refresh)
    keep = {k: v for k, v in args.items() if not k.startswith("_") and k != "open_in_browser"}
    (out_dir / "report_args.json").write_text(_j.dumps(keep | {"_narrative_written": written}, indent=1, default=str))
    write_index()
    if args.get("open_in_browser", True) and sys.platform == "darwin":
        subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path
