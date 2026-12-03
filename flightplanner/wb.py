"""Weight & balance from the POH (Section 6) and the airplane's own empty weight / CG.

Data: data/poh/<ID>.json["weight_balance"] (stations, limits, envelope) and the aircraft profile's
"empty_weight" and "default_loading". compute() checks ramp/takeoff/landing/zero-fuel weight, CG at
takeoff, zero fuel and landing against the envelope, baggage limits, and the most fuel you can carry.
"""
from __future__ import annotations

import html
import json
import math

from . import poh

SEAT_STATION = {"front_left": "front_seats", "front_right": "front_seats", "rear_left": "rear_seats",
                "rear_right": "rear_seats", "rear_seat_items": "rear_seats", "baggage_zone_a": "baggage_zone_a",
                "baggage_middle": "baggage_middle", "baggage_zone_b": "baggage_zone_b", "rear_shelf": "rear_shelf"}
LABELS = {"front_left": "Pilot (front left)", "front_right": "Front passenger (right)", "rear_left": "Rear left seat",
          "rear_right": "Rear right seat", "rear_seat_items": "Items on rear seat / floor",
          "baggage_zone_a": "Baggage compartment – forward (Zone A)", "baggage_middle": "Baggage compartment – spread (Point M)",
          "baggage_zone_b": "Baggage compartment – aft (Zone B)", "rear_shelf": "Rear baggage shelf"}
BAGGAGE = ("baggage_zone_a", "baggage_middle", "baggage_zone_b", "rear_shelf")


def data_for(ac: dict) -> dict | None:
    d = poh.load(ac["poh"]) if ac.get("poh") else None
    if not d or "weight_balance" not in d or "empty_weight" not in ac:
        return None
    return d["weight_balance"]


def _interp_line(line, cg):
    (x0, y0), (x1, y1) = line
    return y0 + (y1 - y0) * (cg - x0) / (x1 - x0)


def fwd_limit(wb: dict, w: float) -> float:
    env = wb["limits"]["envelope"]  # [(103,2240),(103,2500),(107,3400),(110,3400),(110,2500)]
    if w <= env[1][1]:
        return env[0][0]
    return env[1][0] + (env[2][0] - env[1][0]) * (w - env[1][1]) / (env[2][1] - env[1][1])


def aft_limit(wb: dict, w: float) -> float:
    return wb["limits"]["envelope"][3][0]


def _point(wb, name, w, m):
    cg = m / w
    lo, hi = fwd_limit(wb, w), aft_limit(wb, w)
    min_w = _interp_line(wb["limits"]["min_flight_line"], cg)
    return {"name": name, "weight_lb": round(w, 1), "moment": round(m, 1), "cg_in": round(cg, 2),
            "fwd_limit_in": round(lo, 2), "aft_limit_in": hi, "cg_margin_fwd_in": round(cg - lo, 2),
            "cg_margin_aft_in": round(hi - cg, 2), "in_envelope": lo <= cg <= hi and w >= min_w - 0.5}


def compute(ac: dict, loading: dict | None = None, fuel_gal: float | None = None, burn_gal: float | None = None) -> dict:
    wb = data_for(ac)
    if not wb:
        raise ValueError("No weight & balance data for this aircraft (needs POH weight_balance + empty_weight).")
    ld = dict(ac.get("default_loading") or {})
    ld.update({k: v for k, v in (loading or {}).items() if k in SEAT_STATION and v is not None})
    lb_gal = wb["fuel_lb_per_gal"]
    usable = ac["usable_fuel_gal"]
    fuel_gal = usable if fuel_gal is None else min(fuel_gal, usable)
    taxi = ac.get("taxi_fuel_gal", 1.0)
    st = wb["stations"]
    rows, w, m = [], ac["empty_weight"]["lb"], ac["empty_weight"]["moment"]
    rows.append({"item": "Basic empty weight", "weight_lb": w, "arm_in": ac["empty_weight"]["arm"], "moment": m})
    for k, v in ld.items():
        if not v:
            continue
        arm = st[SEAT_STATION[k]]["arm"]
        rows.append({"item": LABELS[k], "weight_lb": v, "arm_in": arm, "moment": round(v * arm, 1)})
        w += v
        m += v * arm
    zf_w, zf_m = w, m
    farm = st["fuel"]["arm"]
    ramp_w, ramp_m = zf_w + fuel_gal * lb_gal, zf_m + fuel_gal * lb_gal * farm
    to_fuel = max(0.0, fuel_gal - taxi)
    to_w, to_m = zf_w + to_fuel * lb_gal, zf_m + to_fuel * lb_gal * farm
    rows.append({"item": f"Fuel {fuel_gal:g} gal × {lb_gal:g} lb", "weight_lb": round(fuel_gal * lb_gal, 1), "arm_in": farm,
                 "moment": round(fuel_gal * lb_gal * farm, 1)})
    points = [_point(wb, "Ramp", ramp_w, ramp_m), _point(wb, "Takeoff", to_w, to_m)]
    land = None
    if burn_gal is not None:
        lf = max(0.0, to_fuel - burn_gal)
        land = _point(wb, f"Landing ({lf:.0f} gal left)", zf_w + lf * lb_gal, zf_m + lf * lb_gal * farm)
        points.append(land)
    zf = _point(wb, "Zero fuel", zf_w, zf_m)
    points.append(zf)
    lim = wb["limits"]
    mzfw = _interp_line(lim["max_zero_fuel_line"], zf["cg_in"])
    bag = sum(ld.get(k, 0) or 0 for k in BAGGAGE)
    issues, notes = [], []
    if ramp_w > lim["max_ramp_lb"] + 0.05:
        issues.append(f"Ramp weight {ramp_w:.0f} lb is over the {lim['max_ramp_lb']} lb limit by {ramp_w - lim['max_ramp_lb']:.0f} lb.")
    if to_w > lim["max_takeoff_lb"] + 0.05:
        issues.append(f"Takeoff weight {to_w:.0f} lb is over {lim['max_takeoff_lb']} lb.")
    if land and land["weight_lb"] > lim["max_landing_lb"]:
        issues.append(f"Landing weight {land['weight_lb']:.0f} lb is over the {lim['max_landing_lb']} lb max landing weight.")
    if zf_w > mzfw + 0.05:
        issues.append(f"Zero-fuel weight {zf_w:.0f} lb is above the max zero fuel weight line ({mzfw:.0f} lb at CG {zf['cg_in']:.2f}).")
    for p in points:
        if not p["in_envelope"]:
            issues.append(f"{p['name']}: CG {p['cg_in']:.2f} in is outside the envelope ({p['fwd_limit_in']:.2f}–{p['aft_limit_in']:.2f} in).")
    if bag > wb["baggage_total_max_lb"]:
        issues.append(f"Baggage compartment {bag} lb is over the {wb['baggage_total_max_lb']} lb limit.")
    if (ld.get("rear_shelf") or 0) > st["rear_shelf"]["max_lb"]:
        issues.append(f"Rear shelf over {st['rear_shelf']['max_lb']} lb.")
    max_fuel = min(usable, (lim["max_ramp_lb"] - zf_w) / lb_gal)
    if ld.get("rear_seat_items"):
        notes.append("Secure items on the rear seat/floor with the seat belt or a strap — they're computed at the rear-seat arm (141.4 in).")
    if ld.get("baggage_zone_a") and not ld.get("baggage_zone_b"):
        notes.append("Compartment bag computed in Zone A (155.7 in), per the POH: load the forward area first.")
    return {"ok": not issues, "issues": issues, "notes": notes, "rows": rows, "points": points,
            "zero_fuel_weight_lb": round(zf_w, 1), "max_zero_fuel_at_cg_lb": round(mzfw, 1),
            "useful_load_lb": round(lim["max_ramp_lb"] - ac["empty_weight"]["lb"], 1),
            "payload_lb": round(zf_w - ac["empty_weight"]["lb"], 1), "baggage_compartment_lb": bag,
            "fuel_gal": fuel_gal, "max_fuel_gal_at_this_loading": math.floor(max_fuel * 10) / 10,
            "empty_weight_source": ac["empty_weight"].get("source"), "loading": ld}


def tab_html(ac: dict, burn_by_variant: list[float], base_i: int) -> str:
    """Weight & balance tab: editable loading, live calculation and envelope chart (all in the browser)."""
    wb = data_for(ac)
    if not wb:
        return ""
    cfg = {"empty": ac["empty_weight"], "stations": wb["stations"], "seat_station": SEAT_STATION, "labels": LABELS,
           "baggage": list(BAGGAGE), "limits": wb["limits"], "lb_gal": wb["fuel_lb_per_gal"], "usable": ac["usable_fuel_gal"],
           "taxi": ac.get("taxi_fuel_gal", 1.0), "bag_max": wb["baggage_total_max_lb"],
           "loading": ac.get("default_loading") or {}, "burn": burn_by_variant, "base": base_i,
           "fuel0": ac.get("usable_fuel_gal_loaded") or ac["usable_fuel_gal"]}
    src = html.escape(ac["empty_weight"].get("source", ""))
    return f"""
<section><div class="eyebrow">Weight &amp; balance</div><h2>Loading for this flight</h2>
<p class="note">Your airplane's empty weight {ac['empty_weight']['lb']:,} lb at {ac['empty_weight']['arm']} in ({src}). Arms and limits from the POH, Sections 2 and 6.
Change any number and everything recalculates. Landing fuel follows the takeoff time picked on the Briefing tab. <b>Confirm the empty weight against your current W&amp;B record</b> — equipment changes since then aren't included.</p>
<div class="wbgrid"><div><div class="tbl"><table id="wb-in"><thead><tr><th>Item</th><th>lb</th><th>Arm in</th><th>Moment</th></tr></thead><tbody></tbody></table></div>
<div id="wb-res"></div></div><div id="wb-chart"></div></div></section>
<script>
const WB={json.dumps(cfg)};
(function(){{
 const $=id=>document.getElementById(id), L=WB.limits;
 const st=WB.stations, keys=Object.keys(WB.labels);
 const fwd=w=>w<=L.envelope[1][1]?L.envelope[0][0]:L.envelope[1][0]+(L.envelope[2][0]-L.envelope[1][0])*(w-L.envelope[1][1])/(L.envelope[2][1]-L.envelope[1][1]);
 const aft=w=>L.envelope[3][0];
 const lineAt=(ln,cg)=>ln[0][1]+(ln[1][1]-ln[0][1])*(cg-ln[0][0])/(ln[1][0]-ln[0][0]);
 let state=Object.assign({{fuel:WB.fuel0}}, WB.loading), vi=WB.base;
 const tb=$("wb-in").querySelector("tbody");
 const inp=(k,v)=>`<input type="number" min="0" step="1" value="${{v||0}}" data-k="${{k}}" style="width:5.5em">`;
 function rowsHTML(){{
   let h=`<tr><td>Basic empty weight</td><td class="n">${{WB.empty.lb.toFixed(1)}}</td><td class="n">${{WB.empty.arm}}</td><td class="n">${{Math.round(WB.empty.moment).toLocaleString()}}</td></tr>`;
   for(const k of keys){{const a=st[WB.seat_station[k]].arm; h+=`<tr><td>${{WB.labels[k]}}</td><td class="n">${{inp(k,state[k])}}</td><td class="n">${{a}}</td><td class="n" data-m="${{k}}"></td></tr>`;}}
   h+=`<tr><td>Fuel (gal, usable ${{WB.usable}}) × ${{WB.lb_gal}} lb</td><td class="n">${{inp("fuel",state.fuel)}}</td><td class="n">${{st.fuel.arm}}</td><td class="n" data-m="fuel"></td></tr>`;
   tb.innerHTML=h;
   tb.querySelectorAll("input").forEach(i=>i.addEventListener("input",()=>{{state[i.dataset.k]=+i.value||0; calc();}}));
 }}
 const pt=(name,w,m)=>{{const cg=m/w; const lo=fwd(w), hi=aft(w); const mn=lineAt(L.min_flight_line,cg);
   return {{name,w,m,cg,lo,hi,ok: cg>=lo-1e-9 && cg<=hi+1e-9 && w>=mn-0.5}}}};
 function calc(){{
   let w=WB.empty.lb, m=WB.empty.moment, bag=0;
   for(const k of keys){{const v=+state[k]||0, a=st[WB.seat_station[k]].arm; w+=v; m+=v*a; if(WB.baggage.includes(k)) bag+=v;
     const c=tb.querySelector(`[data-m="${{k}}"]`); if(c) c.textContent=v?Math.round(v*a).toLocaleString():"";}}
   const fuel=Math.min(+state.fuel||0, WB.usable), lb=fuel*WB.lb_gal, fa=st.fuel.arm;
   tb.querySelector('[data-m="fuel"]').textContent=Math.round(lb*fa).toLocaleString();
   const burn=(WB.burn[vi]??null), tof=Math.max(0,fuel-WB.taxi), lf=burn==null?null:Math.max(0,tof-burn);
   const P=[pt("Ramp",w+lb,m+lb*fa), pt("Takeoff",w+tof*WB.lb_gal,m+tof*WB.lb_gal*fa)];
   if(lf!=null) P.push(pt(`Landing (${{lf.toFixed(0)}} gal left)`,w+lf*WB.lb_gal,m+lf*WB.lb_gal*fa));
   const zf=pt("Zero fuel",w,m); P.push(zf);
   const issues=[];
   if(P[0].w>L.max_ramp_lb+0.05) issues.push(`Ramp weight ${{P[0].w.toFixed(0)}} lb is over ${{L.max_ramp_lb}} lb by ${{(P[0].w-L.max_ramp_lb).toFixed(0)}} lb — carry at most ${{(Math.floor((L.max_ramp_lb-w)/WB.lb_gal*10)/10).toFixed(1)}} gal.`);
   if(lf!=null && P[2].w>L.max_landing_lb) issues.push(`Landing weight ${{P[2].w.toFixed(0)}} lb is over the ${{L.max_landing_lb}} lb max landing weight.`);
   const mz=lineAt(L.max_zero_fuel_line,zf.cg); if(w>mz+0.05) issues.push(`Zero-fuel weight ${{w.toFixed(0)}} lb is above the max zero fuel line (${{mz.toFixed(0)}} lb at this CG).`);
   for(const p of P) if(!p.ok) issues.push(`${{p.name}}: CG ${{p.cg.toFixed(2)}} in is outside ${{p.lo.toFixed(2)}}–${{p.hi.toFixed(2)}} in.`);
   if(bag>WB.bag_max) issues.push(`Baggage compartment ${{bag}} lb is over ${{WB.bag_max}} lb.`);
   if((+state.rear_shelf||0)>st.rear_shelf.max_lb) issues.push(`Rear shelf over ${{st.rear_shelf.max_lb}} lb.`);
   const ok=!issues.length;
   $("wb-res").innerHTML=`<div class="verdict ${{ok?"go":"nogo"}}" style="margin-top:12px"><h2>${{ok?"Within limits":"Out of limits"}}</h2>
    ${{ok?"":"<ul>"+issues.map(i=>`<li>${{i}}</li>`).join("")+"</ul>"}}
    <div class="tbl"><table><thead><tr><th></th><th>Weight lb</th><th>CG in</th><th>Allowed CG</th><th>Margin</th></tr></thead><tbody>${{P.map(p=>`<tr><td>${{p.name}}</td><td class="n">${{p.w.toFixed(0)}}</td><td class="n">${{p.cg.toFixed(2)}}</td><td class="n">${{p.lo.toFixed(2)}}–${{p.hi.toFixed(2)}}</td><td class="n ${{p.ok?"":"bad"}}">${{Math.min(p.cg-p.lo,p.hi-p.cg).toFixed(2)}} in ${{(p.cg-p.lo)<(p.hi-p.cg)?"from fwd":"from aft"}}</td></tr>`).join("")}}</tbody></table></div>
    <p class="note">Max takeoff/ramp ${{L.max_ramp_lb}} lb · max landing ${{L.max_landing_lb}} lb · max zero fuel at this CG ${{mz.toFixed(0)}} lb · payload ${{(w-WB.empty.lb).toFixed(0)}} lb · most fuel at this loading ${{Math.min(WB.usable,Math.floor((L.max_ramp_lb-w)/WB.lb_gal*10)/10).toFixed(1)}} gal · baggage compartment ${{bag}} / ${{WB.bag_max}} lb.
    ${{lf==null?"":`Landing fuel uses the trip burn for the ${{document.getElementById("v-now")?document.getElementById("v-now").textContent:"planned"}} (taxi ${{WB.taxi}} gal before takeoff).`}}</p></div>`;
   chart(P,zf);
 }}
 function chart(P,zf){{
   const X0=70,X1=640,Y0=380,Y1=20, cx=c=>X0+(c-101)/(111-101)*(X1-X0), wy=w=>Y0-(w-2100)/(3500-2100)*(Y0-Y1);
   let s=`<svg viewBox="0 0 680 420" role="img" aria-label="CG envelope" style="width:100%;max-width:680px;font:15px var(--f-mono)">`;
   for(let c=101;c<=111;c++) s+=`<line x1="${{cx(c)}}" x2="${{cx(c)}}" y1="${{Y1}}" y2="${{Y0}}" stroke="var(--line)"/><text x="${{cx(c)}}" y="${{Y0+16}}" text-anchor="middle" fill="var(--muted)">${{c}}</text>`;
   for(let w=2100;w<=3500;w+=100) s+=`<line x1="${{X0}}" x2="${{X1}}" y1="${{wy(w)}}" y2="${{wy(w)}}" stroke="var(--line)"/><text x="${{X0-6}}" y="${{wy(w)+4}}" text-anchor="end" fill="var(--muted)">${{w}}</text>`;
   s+=`<polygon points="${{L.envelope.map(p=>cx(p[0])+","+wy(p[1])).join(" ")}}" fill="var(--go)" fill-opacity=".12" stroke="var(--go)" stroke-width="2"/>`;
   const ml=L.max_zero_fuel_line; s+=`<line x1="${{cx(ml[0][0])}}" y1="${{wy(ml[0][1])}}" x2="${{cx(ml[1][0])}}" y2="${{wy(ml[1][1])}}" stroke="var(--caution)" stroke-dasharray="6 4" stroke-width="2"/><text x="${{cx(ml[0][0])+4}}" y="${{wy(ml[0][1])-6}}" fill="var(--caution)">max zero fuel</text>`;
   s+=`<line x1="${{cx(103)}}" x2="${{cx(110)}}" y1="${{wy(L.max_landing_lb)}}" y2="${{wy(L.max_landing_lb)}}" stroke="var(--nogo)" stroke-dasharray="3 3"/><text x="${{cx(103.2)}}" y="${{wy(L.max_landing_lb)-5}}" fill="var(--nogo)">max landing ${{L.max_landing_lb}}</text>`;
   const path=P.filter(p=>p.name!=="Ramp"); s+=`<polyline points="${{path.map(p=>cx(p.cg)+","+wy(p.w)).join(" ")}}" fill="none" stroke="var(--route)" stroke-width="2"/>`;
   for(const p of P){{ const lab=p.name.split(" (")[0]; s+=`<circle cx="${{cx(p.cg)}}" cy="${{wy(p.w)}}" r="${{lab==="Ramp"?3:6}}" fill="${{p.ok?"var(--route)":"var(--nogo)"}}"/>`;
     if(lab!=="Ramp"){{ const right=cx(p.cg)<X1-190; s+=`<text x="${{right?cx(p.cg)+10:cx(p.cg)-10}}" y="${{wy(p.w)+(lab==="Takeoff"?18:5)}}" text-anchor="${{right?"start":"end"}}" fill="var(--ink)" font-weight="600">${{lab}} ${{p.w.toFixed(0)}} lb · ${{p.cg.toFixed(2)}}"</text>`; }} }}
   s+=`<text x="${{(X0+X1)/2}}" y="${{Y0+34}}" text-anchor="middle" fill="var(--muted)">CG (inches aft of spinner)</text><text x="16" y="${{(Y0+Y1)/2}}" transform="rotate(-90 16 ${{(Y0+Y1)/2}})" text-anchor="middle" fill="var(--muted)">Weight (lb)</text></svg>`;
   $("wb-chart").innerHTML=s;
 }}
 window.wbSetVariant=i=>{{vi=i; calc();}};
 rowsHTML(); calc();
}})();
</script>"""
