"""The report's "Weather maps" tab: GFS grids (gridwx) drawn on a canvas, synced to the takeoff-time slider."""
from __future__ import annotations

import json
from datetime import datetime

from .timefmt import ET


def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def route_data(prof: dict, dep: datetime, arr: datetime) -> dict:
    return {"pts": [[p["lat"], p["lon"], p["time_utc"].replace(" ", "T").replace("Z", ":00Z"), p["vfr"]["status"], p.get("label") or ""]
                    for p in prof["points"]],
            "dep": dep.strftime("%Y-%m-%dT%H:%M:00Z"), "arr": arr.strftime("%Y-%m-%dT%H:%M:00Z")}


CSS = """
.wx-ctl{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:8px 0}
.wx-ctl button{font:600 .85rem var(--f-body);padding:5px 10px;border-radius:6px;border:1px solid var(--line);background:var(--surface);color:var(--ink);cursor:pointer}
.wx-ctl button[aria-pressed=true]{background:var(--route);border-color:var(--route);color:#fff}
.wx-ctl label{font-size:.85rem;color:var(--muted);display:inline-flex;gap:4px;align-items:center;margin-right:8px}
.wx-time{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:6px 0}
.wx-time input[type=range]{flex:1;min-width:200px;accent-color:var(--route)}
.wx-time .now{font:600 1rem var(--f-mono)}
.wx-wrap{position:relative;border:1px solid var(--line);border-radius:8px;overflow:hidden;background:var(--surface)}
#wx-c{display:block;width:100%;height:auto;touch-action:pan-y}
.wx-read{position:absolute;left:8px;bottom:8px;background:color-mix(in srgb,var(--bg) 88%,transparent);border:1px solid var(--line);border-radius:6px;
  padding:6px 9px;font:.78rem/1.35 var(--f-mono);max-width:min(330px,70%);pointer-events:none}
.wx-read:empty{display:none}
.wx-leg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:.82rem;color:var(--muted);margin:8px 0}
.wx-leg i{display:inline-block;width:14px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px;border:1px solid var(--line)}
.wx-bar{display:inline-block;width:180px;height:10px;border-radius:3px;vertical-align:-1px;margin:0 6px;border:1px solid var(--line)}
.wx-wpc figcaption,.wx-wrap+.wx-leg,.note{overflow-wrap:anywhere}
.wx-wpc img{max-width:100%;height:auto;border:1px solid var(--line);border-radius:6px;background:#fff}
"""

JS = r"""<script>
(function(){
const W = __W__, R = __R__, B = __B__, ALT = __ALT__, BASE = __BASE__;
const $ = id => document.getElementById(id);
const cv = $("wx-c"); if (!cv) return;
const N = W.nx * W.ny, F = W.times.length, T0 = Date.parse(W.times[0]);
let D = null, layer = "cat", frame = 0, vi = BASE, ready = false;
const LIDX = Object.fromEntries(W.order.map((k, i) => [k, i]));
const g = (k, f, i) => D[(LIDX[k] * F + f) * N + i];
// ---- decode (zlib via the browser's DecompressionStream) ----
(async () => {
  const bin = Uint8Array.from(atob(W.data), c => c.charCodeAt(0));
  const ds = new Blob([bin]).stream().pipeThrough(new DecompressionStream("deflate"));
  D = new Uint8Array(await new Response(ds).arrayBuffer());
  ready = true; setVariant(vi); })().catch(e => { $("wx-read").textContent = "Could not load the map data: " + e; });
// ---- units ----
const dec = {
  ceil: q => q === 255 ? null : q * 100, tcc: q => q, calt: q => q, talt: q => q / 2 - 50, t2m: q => q / 2 - 50,
  u: q => q - 127, v: q => q - 127, pmsl: q => W.pmsl[0] + q * W.pmsl[1], prate: q => (q / 40) ** 2,
  vis: q => q / 10, frz: q => q === 255 ? null : q * 100, tfp: q => q === 255 ? null : (q - 127) / 25 };
const val = (k, f, i) => { const q = g(k, f, i); return dec[k] ? dec[k](q) : q; };
// ---- projection ----
const [S, Nn, Wl, E] = W.box, k0 = Math.cos((S + Nn) / 2 * Math.PI / 180);
let sc = 1, H = 0, Wd = 0, dpr = 1;
const px = lon => (lon - Wl) * k0 * sc, py = lat => (Nn - lat) * sc;
function size() {
  dpr = window.devicePixelRatio || 1;
  const w = cv.parentElement.clientWidth || 800;
  sc = w / ((E - Wl) * k0); Wd = w; H = (Nn - S) * sc;
  cv.width = Math.round(w * dpr); cv.height = Math.round(H * dpr); cv.style.height = H + "px";
}
// ---- colours ----
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || "#888";
function ramp(stops, x) { // stops: [[x, r,g,b], ...]
  if (x <= stops[0][0]) return stops[0].slice(1);
  for (let i = 1; i < stops.length; i++) if (x <= stops[i][0]) {
    const a = stops[i - 1], b = stops[i], t = (x - a[0]) / (b[0] - a[0]);
    return [0, 1, 2].map(j => a[j + 1] + (b[j + 1] - a[j + 1]) * t); }
  return stops[stops.length - 1].slice(1);
}
const TEMP = [[-30, 94, 60, 153], [-20, 59, 76, 192], [-10, 90, 160, 220], [-1, 200, 230, 245], [1, 235, 245, 215], [5, 190, 225, 140], [10, 254, 224, 120], [15, 253, 174, 97], [20, 244, 109, 67], [25, 215, 48, 39], [32, 140, 0, 30]];
const TBAR = 'linear-gradient(90deg,#5e3c99,#3b4cc0,#5aa0dc,#c8e6f5,#ebf5d7,#bee18c,#fee078,#fdae61,#f46d43,#d73027,#8c001e)';
const WIND = [[0, 240, 249, 232], [20, 186, 228, 188], [40, 123, 204, 196], [60, 67, 162, 202], [80, 8, 104, 172], [110, 8, 64, 129]];
const FRZ = [[0, 120, 40, 140], [2000, 158, 95, 180], [4000, 120, 150, 210], [7000, 150, 200, 225], [10000, 220, 235, 220], [14000, 250, 240, 200]];
const LAYERS = {
  cat: { name: "Flight category (ceiling & visibility)", smooth: false, col: (f, i) => {
      const c = g("cat", f, i), t = g("tcc", f, i) / 100;
      if (c === 3) return [200, 0, 200, 190]; if (c === 2) return [220, 40, 40, 175]; if (c === 1) return [40, 110, 230, 150];
      return [128, 128, 128, Math.round(t * 70)]; },
    legend: '<span><i style="background:rgba(40,110,230,.6)"></i>MVFR: ceiling 1,000–3,000 ft or vis 3–5 sm</span><span><i style="background:rgba(220,40,40,.7)"></i>IFR: &lt;1,000 ft or &lt;3 sm</span><span><i style="background:rgba(200,0,200,.75)"></i>LIFR: &lt;500 ft or &lt;1 sm</span><span><i style="background:rgba(128,128,128,.25)"></i>VFR, grey = total cloud cover</span>' },
  calt: { name: `Cloud at ${ALT.toLocaleString()} ft`, smooth: true, col: (f, i) => {
      const c = g("calt", f, i); return c < 5 ? [0, 0, 0, 0] : [90, 100, 120, Math.round(40 + c * 1.9)]; },
    legend: `<span>Model cloud fraction at your altitude: 0 % <span class="wx-bar" style="background:linear-gradient(90deg,rgba(90,100,120,.15),rgba(90,100,120,.95))"></span> 100 %. Dark = you'd be in cloud.</span>` },
  talt: { name: `Temperature at ${ALT.toLocaleString()} ft`, smooth: true, col: (f, i) => [...ramp(TEMP, val("talt", f, i)), 170], iso: ["talt", 0], thin: ["talt", [-30, -25, -20, -15, -10, -5, 5, 10, 15, 20, 25, 30]],
    legend: `<span>−30 °C <span class="wx-bar" style="background:${TBAR}"></span> +30 °C · thin lines every 5 °C, bold = 0 °C</span>` },
  t2m: { name: "Surface temperature", smooth: true, col: (f, i) => [...ramp(TEMP, val("t2m", f, i)), 170], iso: ["t2m", 0], thin: ["t2m", [-30, -25, -20, -15, -10, -5, 5, 10, 15, 20, 25, 30]],
    legend: `<span>−30 °C <span class="wx-bar" style="background:${TBAR}"></span> +30 °C · thin lines every 5 °C, bold = 0 °C. Sharp colour changes mark fronts.</span>` },
  frz: { name: "Freezing level", smooth: true, col: (f, i) => { const v = val("frz", f, i); return v === null ? [0, 0, 0, 0] : [...ramp(FRZ, v), 165]; }, iso: ["frz", ALT], thin: ["frz", [2000, 4000, 6000, 8000, 10000, 12000, 14000]],
    legend: `<span>Surface <span class="wx-bar" style="background:linear-gradient(90deg,#78288c,#9e5fb4,#7896d2,#96c8e1,#dcebdc,#faf0c8)"></span> 14,000 ft MSL · bold line = freezing level at your altitude (${ALT.toLocaleString()} ft): colder than 0 °C on the purple side</span>` },
  wind: { name: `Wind at ${ALT.toLocaleString()} ft`, smooth: true, col: (f, i) => [...ramp(WIND, Math.hypot(val("u", f, i), val("v", f, i))), 165], arrows: true,
    legend: '<span>0 kt <span class="wx-bar" style="background:linear-gradient(90deg,#f0f9e8,#bae4bc,#7bccc4,#43a2ca,#0868ac,#084081)"></span> 110 kt · arrows point downwind</span>' },
  prcp: { name: "Rain & snow, pressure, fronts", smooth: false, col: (f, i) => {
      const t = g("ptype", f, i), r = val("prate", f, i); if (!t) return [0, 0, 0, 0];
      const a = Math.round(Math.min(230, 70 + Math.sqrt(r) * 90));
      return t === 2 ? [40, 90, 220, a] : t === 3 ? [230, 60, 160, a] : [30, 160, 60, a]; },
    legend: '<span><i style="background:rgba(30,160,60,.7)"></i>rain</span><span><i style="background:rgba(40,90,220,.7)"></i>snow</span><span><i style="background:rgba(230,60,160,.7)"></i>freezing rain / ice pellets</span><span>darker = heavier</span>' },
};
// ---- marching squares ----
function contour(get, level, step) {
  const segs = [], nx = W.nx, ny = W.ny;
  for (let j = 0; j < ny - 1; j += step) for (let i = 0; i < nx - 1; i += step) {
    const i2 = Math.min(i + step, nx - 1), j2 = Math.min(j + step, ny - 1);
    const a = get(j * nx + i), b = get(j * nx + i2), c = get(j2 * nx + i2), d = get(j2 * nx + i);
    if (a === null || b === null || c === null || d === null) continue;
    const pts = [];
    const e = (v1, v2, x1, y1, x2, y2) => { if ((v1 < level) !== (v2 < level)) { const t = (level - v1) / (v2 - v1); pts.push([x1 + (x2 - x1) * t, y1 + (y2 - y1) * t]); } };
    e(a, b, i, j, i2, j); e(b, c, i2, j, i2, j2); e(d, c, i, j2, i2, j2); e(a, d, i, j, i, j2);
    if (pts.length >= 2) segs.push([pts[0], pts[1], j * nx + i]);
    if (pts.length === 4) segs.push([pts[2], pts[3], j * nx + i]);
  }
  return segs;
}
const gx = i => px(W.lon0 + i * W.d), gy = j => py(W.lat0 - j * W.d);
function drawSegs(ctx, segs, style) {
  for (const [p, q, cell] of segs) { ctx.strokeStyle = typeof style === "function" ? style(cell) : style;
    ctx.beginPath(); ctx.moveTo(gx(p[0]), gy(p[1])); ctx.lineTo(gx(q[0]), gy(q[1])); ctx.stroke(); }
}
// ---- route position at a time ----
const tm = s => Date.parse(s);
function posAt(r, t) {
  const p = r.pts; if (t < tm(r.dep)) return [p[0][0], p[0][1], "before"];
  if (t > tm(r.arr)) return [p[p.length - 1][0], p[p.length - 1][1], "after"];
  for (let k = 1; k < p.length; k++) if (t <= tm(p[k][2])) {
    const a = tm(p[k - 1][2]), b = tm(p[k][2]), f = (t - a) / Math.max(1, b - a);
    return [p[k - 1][0] + (p[k][0] - p[k - 1][0]) * f, p[k - 1][1] + (p[k][1] - p[k - 1][1]) * f, "flying"]; }
  return [p[p.length - 1][0], p[p.length - 1][1], "after"];
}
const VCOL = { ok: "--go", on_top: "--caution", below_layer: "--caution", marginal: "--caution", imc: "--nogo" };
// ---- draw ----
const off = document.createElement("canvas"); off.width = W.nx; off.height = W.ny;
function draw() {
  if (!ready || !cv.offsetParent) return;
  size();
  const ctx = cv.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, Wd, H);
  const L = LAYERS[layer], f = frame;
  const oc = off.getContext("2d"), img = oc.createImageData(W.nx, W.ny);
  for (let i = 0; i < N; i++) { const c = L.col(f, i); img.data.set([c[0], c[1], c[2], c[3]], i * 4); }
  oc.putImageData(img, 0, 0);
  ctx.imageSmoothingEnabled = L.smooth;
  ctx.drawImage(off, gx(-0.5), gy(-0.5), gx(W.nx - 0.5) - gx(-0.5), gy(W.ny - 0.5) - gy(-0.5));
  // basemap
  ctx.strokeStyle = css("--muted"); ctx.globalAlpha = .7; ctx.lineWidth = .8;
  for (const l of B) { ctx.beginPath(); for (let k = 0; k < l.length; k += 2) ctx[k ? "lineTo" : "moveTo"](px(l[k]), py(l[k + 1])); ctx.stroke(); }
  ctx.globalAlpha = 1;
  if (L.thin) { ctx.lineWidth = .8; for (const lv of L.thin[1]) drawSegs(ctx, contour(i => val(L.thin[0], f, i), lv, 1), "rgba(60,60,60,.55)"); }
  if (L.iso) { ctx.lineWidth = 2.2; drawSegs(ctx, contour(i => val(L.iso[0], f, i), L.iso[1], 1), css("--ink")); }
  if (L.arrows) {
    ctx.strokeStyle = css("--ink"); ctx.lineWidth = 1.1;
    const st = Math.max(4, Math.round(26 / (sc * W.d)));
    for (let j = st >> 1; j < W.ny; j += st) for (let i = st >> 1; i < W.nx; i += st) {
      const k = j * W.nx + i, u = val("u", f, k), v = val("v", f, k), s = Math.hypot(u, v); if (s < 3) continue;
      const len = 7 + Math.min(s, 100) * .18, x = gx(i), y = gy(j), ux = u / s, uy = -v / s;
      const x2 = x + ux * len, y2 = y + uy * len;
      ctx.beginPath(); ctx.moveTo(x - ux * len * .3, y - uy * len * .3); ctx.lineTo(x2, y2);
      ctx.lineTo(x2 - ux * 5 - uy * 3.5, y2 - uy * 5 + ux * 3.5); ctx.moveTo(x2, y2); ctx.lineTo(x2 - ux * 5 + uy * 3.5, y2 - uy * 5 - ux * 3.5); ctx.stroke(); }
  }
  if ($("wx-iso").checked) {
    ctx.lineWidth = 1; ctx.setLineDash([]);
    const lv = []; for (let p = 960; p <= 1052; p += 4) lv.push(p);
    for (const p of lv) drawSegs(ctx, contour(i => val("pmsl", f, i), p, 2), "rgba(110,80,60,.75)");
  }
  if ($("wx-front").checked) {
    ctx.lineWidth = 3.2; ctx.lineCap = "round";
    drawSegs(ctx, contour(i => val("tfp", f, i), 0, 1), cell => { const a = g("adv", f, cell); return a === 0 ? "#1f4fd8" : a === 2 ? "#d7263d" : "#8a2be2"; });
    ctx.lineCap = "butt";
  }
  // route
  const r = R[vi];
  if ($("wx-route").checked && r) {
    ctx.lineWidth = 5; ctx.strokeStyle = css("--bg"); ctx.beginPath();
    r.pts.forEach((p, k) => ctx[k ? "lineTo" : "moveTo"](px(p[1]), py(p[0]))); ctx.stroke();
    ctx.lineWidth = 2.4; ctx.strokeStyle = css("--ink"); ctx.beginPath();
    r.pts.forEach((p, k) => ctx[k ? "lineTo" : "moveTo"](px(p[1]), py(p[0]))); ctx.stroke();
    for (const p of r.pts) { ctx.fillStyle = css(VCOL[p[3]] || "--muted"); ctx.beginPath(); ctx.arc(px(p[1]), py(p[0]), 4.2, 0, 7); ctx.fill();
      ctx.strokeStyle = css("--bg"); ctx.lineWidth = 1.2; ctx.stroke(); }
    ctx.font = "600 13px " + css("--f-mono"); ctx.fillStyle = css("--ink");
    for (const p of [r.pts[0], r.pts[r.pts.length - 1]]) ctx.fillText(p[4], px(p[1]) + 7, py(p[0]) - 7);
    const [la, lo, st] = posAt(r, T0 + f * 3600e3);
    const x = px(lo), y = py(la);
    ctx.beginPath(); ctx.arc(x, y, 9, 0, 7); ctx.fillStyle = st === "flying" ? css("--ink") : "transparent"; ctx.fill();
    ctx.strokeStyle = css("--ink"); ctx.lineWidth = 2.2; ctx.stroke();
    ctx.fillStyle = css("--ink"); ctx.font = "600 12px " + css("--f-body");
    ctx.lineWidth = 3; ctx.strokeStyle = css("--bg"); const lab = st === "before" ? "not departed yet" : st === "after" ? "landed" : "✈ you";
    ctx.strokeText(lab, x + 12, y + 16); ctx.fillText(lab, x + 12, y + 16);
  }
  $("wx-leg").innerHTML = L.legend + ($("wx-iso").checked ? '<span><i style="background:rgba(110,80,60,.75);height:2px"></i>isobars every 4 hPa</span>' : "")
    + ($("wx-front").checked ? '<span><i style="background:#1f4fd8"></i>front, cold air advancing</span><span><i style="background:#d7263d"></i>warm air advancing</span><span><i style="background:#8a2be2"></i>stationary</span>' : "")
    + ($("wx-route").checked ? '<span>route dots: <b style="color:var(--go)">●</b> VFR <b style="color:var(--caution)">●</b> marginal/on top/under a layer <b style="color:var(--nogo)">●</b> IMC (at your time over each point)</span>' : "");
}
// ---- time ----
const fmt = t => new Date(t).toLocaleString("en-US", { timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric", hour: "numeric" }) + " ET";
const zt = t => new Date(t).toISOString().slice(11, 13) + "Z";
function setFrame(f) {
  frame = Math.max(0, Math.min(F - 1, f)); $("wx-t").value = frame;
  const t = T0 + frame * 3600e3;
  $("wx-now").textContent = `${fmt(t)} (${zt(t)})`;
  const r = R[vi]; let ph = "";
  if (r) { const d = tm(r.dep), a = tm(r.arr); ph = t < d - 1800e3 ? "before takeoff" : t > a + 1800e3 ? "after landing" : Math.abs(t - d) <= 1800e3 ? "takeoff" : Math.abs(t - a) <= 1800e3 ? "landing" : "en route"; }
  $("wx-phase").textContent = ph;
  draw();
}
function setVariant(i) { vi = i; if (!ready) return; const r = R[i]; setFrame(r ? Math.round((tm(r.dep) - T0) / 3600e3) : 0); }
window.wxSetVariant = setVariant;
$("wx-t").max = F - 1;
$("wx-t").addEventListener("input", e => setFrame(+e.target.value));
$("wx-dep").onclick = () => setFrame(Math.round((tm(R[vi].dep) - T0) / 3600e3));
$("wx-mid").onclick = () => setFrame(Math.round(((tm(R[vi].dep) + tm(R[vi].arr)) / 2 - T0) / 3600e3));
$("wx-arr").onclick = () => setFrame(Math.round((tm(R[vi].arr) - T0) / 3600e3));
document.querySelectorAll("#wx-layers button").forEach(b => b.onclick = () => {
  layer = b.dataset.l; document.querySelectorAll("#wx-layers button").forEach(x => x.setAttribute("aria-pressed", x === b)); draw(); });
["wx-iso", "wx-front", "wx-route"].forEach(id => $(id).onchange = draw);
window.addEventListener("resize", draw);
document.addEventListener("fp-tab", draw);
// ---- read-out ----
cv.addEventListener("mousemove", ev => {
  if (!ready) return;
  const rc = cv.getBoundingClientRect(), x = ev.clientX - rc.left, y = ev.clientY - rc.top;
  const lon = Wl + x / (k0 * sc), lat = Nn - y / sc;
  const i = Math.round((lon - W.lon0) / W.d), j = Math.round((W.lat0 - lat) / W.d);
  if (i < 0 || j < 0 || i >= W.nx || j >= W.ny) { $("wx-read").textContent = ""; return; }
  const k = j * W.nx + i, f = frame, c = val("ceil", f, k), u = val("u", f, k), v = val("v", f, k);
  const dir = Math.round(((Math.atan2(-u, -v) * 180 / Math.PI) + 360) % 360 / 10) * 10 || 360, sp = Math.round(Math.hypot(u, v));
  const pt = ["", "rain", "snow", "freezing rain/ice"][g("ptype", f, k)], fz = val("frz", f, k);
  $("wx-read").innerHTML = `${lat.toFixed(2)}°, ${lon.toFixed(2)}°<br>${["VFR", "MVFR", "IFR", "LIFR"][g("cat", f, k)]} · ceiling ${c === null ? "none" : c.toLocaleString() + " ft AGL"} · vis ${val("vis", f, k).toFixed(1)} sm<br>`
    + `cloud cover ${g("tcc", f, k)} % · at ${ALT.toLocaleString()} ft: ${g("calt", f, k)} %<br>`
    + `${ALT.toLocaleString()} ft: ${val("talt", f, k).toFixed(0)} °C, wind ${String(dir).padStart(3, "0")}/${sp} kt<br>`
    + `surface ${val("t2m", f, k).toFixed(0)} °C · ${val("pmsl", f, k).toFixed(0)} hPa${pt ? " · " + pt + " " + val("prate", f, k).toFixed(1) + " mm/h" : ""}<br>`
    + `freezing level ${fz === null ? "—" : fz.toLocaleString() + " ft"}`;
});
cv.addEventListener("mouseleave", () => $("wx-read").textContent = "");
})();
</script>"""


def tab_html(frames: dict, routes: list[dict], base_i: int, alt_ft: int, basemap: list, wpc: dict | None) -> str:
    run = datetime.fromisoformat(frames["run"].replace("Z", "+00:00"))
    run_txt = f"{run:%H}Z {run.astimezone(ET):%a %b %-d} (issued {run.astimezone(ET):%-I %p} ET)"
    layers = [("cat", "Flight category"), ("calt", "Cloud at altitude"), ("prcp", "Rain/snow & fronts"), ("talt", "Temp at altitude"),
              ("t2m", "Surface temp"), ("frz", "Freezing level"), ("wind", "Wind at altitude")]
    btns = "".join(f'<button type="button" data-l="{k}" aria-pressed="{str(k == "cat").lower()}">{esc(n)}</button>' for k, n in layers)
    wpc_html = ""
    if wpc:
        v = datetime.fromisoformat(wpc["valid_utc"].replace("Z", "+00:00"))
        wpc_html = (f'<section class="wx-wpc"><div class="eyebrow">Official fronts</div><h2>NOAA WPC day {wpc["day"]} surface forecast</h2>'
                    f'<p class="note">Valid {v.astimezone(ET):%a %b %-d, %-I %p} ET ({v:%H}Z). Forecasters\' fronts and pressure centres. '
                    f'Compare them with the model-diagnosed fronts above.</p>'
                    f'<figure><img src="{esc(wpc["file"])}" alt="WPC surface forecast chart" loading="lazy"><figcaption class="note">Source: {esc(wpc["source"])}, '
                    f'issued {datetime.fromisoformat(wpc["issued_utc"].replace("Z", "+00:00")).astimezone(ET):%a %b %-d %-I:%M %p} ET.</figcaption></figure></section>')
    html = f"""<section><div class="eyebrow">Weather maps</div><h2>Fronts, clouds and temperatures around your route</h2>
<p class="note">NOAA GFS model run {esc(run_txt)}, 0.25° grid (about 15 nm), hourly{"" if frames["hourly"] else " (beyond 5 days the model is 3-hourly, so in-between hours are interpolated)"}.
The map follows the <b>takeoff time</b> you pick on the Briefing tab. Move the time slider to watch the weather change while the ✈ marker flies the route. Hover or tap for values.</p>
<div class="wx-ctl" id="wx-layers">{btns}</div>
<div class="wx-ctl"><label><input type="checkbox" id="wx-front" checked> fronts</label><label><input type="checkbox" id="wx-iso" checked> isobars</label>
<label><input type="checkbox" id="wx-route" checked> route &amp; ✈</label></div>
<div class="wx-time"><span class="eyebrow">Valid time</span><input type="range" id="wx-t" min="0" max="0" step="1" value="0" aria-label="Map valid time">
<span class="now" id="wx-now"></span><span class="note" id="wx-phase"></span>
<span class="wx-ctl" style="margin:0"><button type="button" id="wx-dep">Takeoff</button><button type="button" id="wx-mid">Midway</button><button type="button" id="wx-arr">Landing</button></span></div>
<div class="wx-wrap"><canvas id="wx-c" aria-label="Weather map"></canvas><div class="wx-read" id="wx-read"></div></div>
<div class="wx-leg" id="wx-leg"></div>
<p class="note">Fronts are diagnosed from the model's 850 hPa (about 5,000 ft) temperature-and-moisture field: the edge of a strong gradient,
coloured by whether cold or warm air is pushing in. They're a model guide and won't match a forecaster's analysis exactly. The ceiling is the model's
lowest cloud base covering more than half the sky, and flight category uses that ceiling and the model's visibility. Model terrain and cloud are smoothed,
so expect lower ceilings over ridges than shown.</p></section>{wpc_html}"""
    js = (JS.replace("__W__", json.dumps(frames, separators=(",", ":")))
          .replace("__R__", json.dumps(routes, separators=(",", ":")))
          .replace("__B__", json.dumps(basemap, separators=(",", ":")))
          .replace("__ALT__", str(int(alt_ft))).replace("__BASE__", str(int(base_i))))
    return html + js
