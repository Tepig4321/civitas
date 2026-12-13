"""
TabulaAmericaBenchmarks
-----------------------
Same map/UI as TabulaAmericaElectionsCensusSVG.py (county layer only), with the
presidential numbers swapped for "what would it take for a Democrat to win this
state by 0.01" benchmarks.

    margin  = (D - R) / (D + R + other) * 100
    shift_y = TARGET_MARGIN - statewide_margin_y       (y = 2024, 2020, 2016; + = toward D)
    county shifted margin_y = county margin_y + shift_y

Tabs in the output map (all computed live in the page, driven by the Target Margin box):
    "Average"      = turnout-weighted average of the three shifted maps:
                     sum(votes_y * shifted margin_y) / sum(votes_y)
    "2024 Margin"  = only 2024 results, shifted
    "2020 Margin"  = only 2020 results, shifted
    "2016 Margin"  = only 2016 results, shifted

Each county's D/R vote counts are rebuilt from its shifted margin (other-party
votes and total votes are kept), so the numbers the original UI shows stay
internally consistent. The map opens on the Average at D+0.01.

Requires TabulaAmericaElectionsCounty.geojson (produced by the elections program).
The original program is imported, never modified.
"""
import json
import os
import re
import sys
import warnings
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

DATA_DIR      = Path(r"C:\Users\danny\Desktop\100K Project\CensusTracker")
OUT_DIR       = Path(os.environ.get("BENCH_OUT_DIR", DATA_DIR))
SRC_COUNTY    = DATA_DIR / "TabulaAmericaElectionsCounty.geojson"
OUT_COUNTY    = OUT_DIR / "TabulaAmericaBenchmarksCounty.geojson"
OUT_HTML      = OUT_DIR / "TabulaAmericaBenchmarks.html"
POP_SRC       = DATA_DIR / "TabulaAmericaCensusTrackerCounty.geojson"      # S_total_pop per county (same ids)

TARGET_MARGIN = 0.01        # Democrat wins each state by this many points
YEARS         = ("24", "20", "16")      # presidential years used in the benchmarks

# The map's single visible layer is the original UI's "2024 President" slot; every tab writes into it.
SLOT = dict(d="G24PreD", r="G24PreR", o="G24PreO", m="S_pres_margin", raw="S_margin_raw", tot="S_total_votes")


def _num(s):
    return pd.to_numeric(s, errors="coerce")


def _votes_from_margin(tot, other, margin):
    """Rebuild integer D/R counts from a margin (pts), keeping total and other-party votes."""
    two = (tot - other).clip(lower=0)
    diff = margin / 100.0 * tot
    d = ((two + diff) / 2).round().clip(lower=0, upper=two)
    return d, two - d


def _attach_population(gdf):
    """Adds S_total_pop (county population) - used by the page to decide which labels must be shown."""
    pop = None
    try:
        from pyogrio import read_dataframe
        df = read_dataframe(POP_SRC, columns=["id", "S_total_pop"], read_geometry=False)
        pop = gdf["id"].map(df.drop_duplicates("id").set_index("id")["S_total_pop"])
    except Exception as e:
        print(f"  Could not read {POP_SRC.name}: {e}")
    if pop is None or pop.isna().mean() > 0.05:
        print("  Falling back to population = density x area")
        area_km2 = gdf.to_crs("EPSG:5070").geometry.area / 1e6
        pop = _num(gdf["S_pop_density"]) * area_km2
    gdf["S_total_pop"] = _num(pop).round()
    print(f"  County population attached ({int((gdf['S_total_pop'] >= 100000).sum())} counties >= 100,000)")
    return gdf


def build_benchmarks(gdf):
    gdf = _attach_population(gdf.copy())
    st = gdf["id"].astype(str).str.split("-").str[0]

    # untouched inputs for every year, read before any column is overwritten
    base = {}
    for yr in YEARS:
        d, r, o = (_num(gdf[f"G{yr}Pre{k}"]).fillna(0) for k in "DRO")
        base[yr] = dict(d=d, r=r, o=o, tot=d + r + o)
        base[yr]["m"] = (d - r) / base[yr]["tot"].replace(0, np.nan) * 100

    state_rows = []
    for abbr in sorted(st.unique()):
        row = {"state": abbr}
        wsum = wtot = 0.0
        for yr in YEARS:
            b, idx = base[yr], st == abbr
            tot = b["tot"][idx].sum()
            row[f"margin{yr}"] = (b["d"][idx].sum() - b["r"][idx].sum()) / tot * 100
            row[f"shift{yr}"] = TARGET_MARGIN - row[f"margin{yr}"]
            wsum += tot * row[f"shift{yr}"]
            wtot += tot
        row["shift_avg"] = wsum / wtot          # turnout-weighted, like the county average
        state_rows.append(row)
    states = pd.DataFrame(state_rows).set_index("state")

    shifted = {yr: base[yr]["m"] + st.map(states[f"shift{yr}"]) for yr in YEARS}

    out = gdf.copy()

    # --- blank every non-presidential race and the unused presidential slots ----------------
    for c in out.columns:
        if re.match(r"^G(20|16)Pre", c):
            out[c] = 0
        elif re.match(r"^S(20|16)_(pres|margin_raw|total_votes)", c):
            out[c] = np.nan
        elif re.match(r"^G\d\d", c) and not re.match(r"^G24Pre", c):
            out[c] = 0
        elif re.match(r"^S\d*_(sen|gov|spc)", c):
            out[c] = np.nan

    # --- default view (Average, turnout-weighted) written into the visible slot ---------------
    wts = {yr: base[yr]["tot"] for yr in YEARS}
    wsum = sum(wts.values()).replace(0, np.nan)
    avg_margin = sum(shifted[yr].fillna(0) * wts[yr] for yr in YEARS) / wsum
    avg_tot = (sum(base[yr]["tot"] for yr in YEARS) / len(YEARS)).round()
    avg_oth = (sum(base[yr]["o"] for yr in YEARS) / len(YEARS)).round()
    d, r = _votes_from_margin(avg_tot, avg_oth, avg_margin)
    out[SLOT["d"]], out[SLOT["r"]], out[SLOT["o"]] = d, r, avg_oth
    out[SLOT["tot"]] = avg_tot
    out[SLOT["raw"]] = d - r
    out[SLOT["m"]] = ((d - r) / avg_tot.replace(0, np.nan) * 100).round(2)
    vap, cvap = _num(out["S_vap"]).replace(0, np.nan), _num(out["S_cvap"]).replace(0, np.nan)
    out["S_turnout"] = (avg_tot / vap * 100).round(1)
    out["S_turnout_cvap"] = (avg_tot / cvap * 100).round(1)

    # untouched originals, used by the in-page tabs / Target Margin control to re-shift live
    for yr in YEARS:
        out[f"B{yr}D"], out[f"B{yr}R"], out[f"B{yr}O"] = base[yr]["d"], base[yr]["r"], base[yr]["o"]

    # sanity: statewide margin of each single-year rebuilt map should be ~TARGET
    for yr in YEARS:
        dd, rr = _votes_from_margin(base[yr]["tot"], base[yr]["o"], shifted[yr])
        states[f"check_{yr}"] = (dd - rr).groupby(st).sum() / base[yr]["tot"].groupby(st).sum() * 100
    return out, states


BENCH_TABS_HTML = """<div class="tab-row" id="bm-modes">
    <button class="tab-btn active" id="bmm-bench" data-m="bench">Benchmarks</button>
    <button class="tab-btn"        id="bmm-shift" data-m="shift">Shifts</button>
  </div>
  <div class="tab-row" id="bm-tabs">
    <button class="tab-btn active" id="bmt-avg" data-v="avg">Average</button>
    <button class="tab-btn"        id="bmt-24"  data-v="24">2024 Margin</button>
    <button class="tab-btn"        id="bmt-20"  data-v="20">2020 Margin</button>
    <button class="tab-btn"        id="bmt-16"  data-v="16">2016 Margin</button>
  </div>
  """

_INPUT_STYLE = ("font-size:12px;padding:5px 6px;border:1px solid var(--btn-border);border-radius:5px;"
                "background:var(--btn-bg);color:var(--text);font-family:'Inter',sans-serif;")
_BTN_STYLE = ("padding:5px 10px;font-size:11px;font-weight:600;cursor:pointer;border:1px solid var(--btn-border);"
              "border-radius:5px;background:var(--btn-bg);color:var(--text-sub);font-family:'Inter',sans-serif;")
_NOTE_STYLE = ("display:block;width:0;min-width:100%;line-height:1.35;margin-top:4px;font-size:10px;"
               "color:var(--text-sub);font-family:'Inter',sans-serif;")

BENCH_CONTROL_HTML = f"""
  <div id="bm-box" style="margin-top:8px;padding-top:8px;border-top:1px solid var(--divider);">
    <span class="bl-label">Target Margin</span>
    <div style="display:flex;gap:6px;align-items:center;margin-top:4px;">
      <select id="bm-party" class="layer-sw-select" style="width:auto;">
        <option value="D">Dem +</option><option value="R">Rep +</option>
      </select>
      <input id="bm-val" type="number" step="0.01" value="0.01" style="width:72px;{_INPUT_STYLE}">
      <button id="bm-apply" style="{_BTN_STYLE}">Apply</button>
    </div>
    <span id="bm-note" style="{_NOTE_STYLE}">Every state is shifted so this party wins it by this margin (points).</span>
  </div>
  <div id="sh-box" style="display:none;margin-top:8px;padding-top:8px;border-top:1px solid var(--divider);">
    <span class="bl-label">Shift Every State</span>
    <div id="sh-pv" style="margin-top:3px;font-size:10px;line-height:1.35;color:var(--text-sub);font-family:'Inter',sans-serif;"></div>
    <div style="display:flex;gap:6px;align-items:center;margin-top:4px;">
      <select id="sh-party" class="layer-sw-select" style="width:auto;">
        <option value="D">Toward Dem</option><option value="R">Toward Rep</option>
      </select>
      <input id="sh-val" type="number" step="0.01" min="0" value="0" style="width:72px;{_INPUT_STYLE}">
      <button id="sh-apply" style="{_BTN_STYLE}">Apply</button>
    </div>
    <span id="sh-note" style="{_NOTE_STYLE}">Every county's margin moves by this many points; the same amount in every state.</span>
  </div>"""

# Re-shifts every county live from the untouched 2024/2020/2016 numbers (B24*/B20*/B16*) for the
# selected mode / tab / amount, writes the result into the visible presidential slot, and refreshes the map.
#   Benchmarks: each state gets its own shift so the chosen party wins it by the target margin.
#   Shifts:     every state gets the same shift (points of margin toward the chosen party).
BENCH_JS = """<script>
(function(){
  var P=_PROPS_COUNTY, byState={}, YRS=["24","20","16"];
  Object.keys(P).forEach(function(id){var s=id.split("-")[0];(byState[s]=byState[s]||[]).push(P[id]);});
  function v(p,k){return +p[k]||0;}
  function cm(p,y){var D=v(p,"B"+y+"D"),R=v(p,"B"+y+"R"),O=v(p,"B"+y+"O"),t=D+R+O;return {t:t,o:O,m:t?(D-R)/t*100:0};}
  var stM={};   // statewide actual margin per year
  Object.keys(byState).forEach(function(st){stM[st]={};YRS.forEach(function(y){
    var d=0,r=0,t=0;byState[st].forEach(function(p){var D=v(p,"B"+y+"D"),R=v(p,"B"+y+"R"),O=v(p,"B"+y+"O");d+=D;r+=R;t+=D+R+O;});
    stM[st][y]=t?(d-r)/t*100:0;});});
  var cur={mode:"bench",view:"avg",bench:{party:"D",val:0.01},shift:{party:"D",val:0}};
  function sgn(party){return party==="R"?-1:1;}
  function recompute(){
    var target=sgn(cur.bench.party)*cur.bench.val, flat=sgn(cur.shift.party)*cur.shift.val;
    Object.keys(byState).forEach(function(st){
      var sh={};YRS.forEach(function(y){sh[y]=cur.mode==="bench"?target-stM[st][y]:flat;});
      byState[st].forEach(function(p){
        var margin,tot,oth;
        if(cur.view==="avg"){
          var num=0,den=0,ts=0,os=0;
          YRS.forEach(function(y){var c=cm(p,y);num+=c.t*(c.m+sh[y]);den+=c.t;ts+=c.t;os+=c.o;});
          margin=den?num/den:0; tot=Math.round(ts/YRS.length); oth=Math.round(os/YRS.length);
        }else{
          var c1=cm(p,cur.view); margin=c1.m+sh[cur.view]; tot=c1.t; oth=c1.o;
        }
        var two=Math.max(0,tot-oth), diff=margin/100*tot;
        var d=Math.min(two,Math.max(0,Math.round((two+diff)/2))), r=two-d;
        p.G24PreD=d; p.G24PreR=r; p.G24PreO=oth; p.S_total_votes=tot; p.S_margin_raw=d-r;
        p.S_pres_margin=tot?Math.round((d-r)/tot*10000)/100:0;
        if(p.S_vap>0)p.S_turnout=Math.round(tot/p.S_vap*1000)/10;
        if(p.S_cvap>0)p.S_turnout_cvap=Math.round(tot/p.S_cvap*1000)/10;
      });
    });
    popularVote();
    if(typeof setMetric==="function")setMetric(activeMetric);
    if(typeof _updateSelPanel==="function")_updateSelPanel();
  }
  function popularVote(){                      // nationwide total of every county's D / R / other votes
    var el=document.getElementById("sh-pv"); if(!el)return;
    var d=0,r=0,o=0;
    Object.keys(P).forEach(function(id){var p=P[id];d+=p.G24PreD||0;r+=p.G24PreR||0;o+=p.G24PreO||0;});
    var t=d+r+o; if(!t){el.textContent="";return;}
    var m=(d-r)/t*100, win=m>=0?"D":"R", wc=m>=0?"#2060d0":"#e02020";
    el.innerHTML="<b style='color:var(--text);'>National Popular Vote</b><br>"
      +"<span style='color:#2060d0;'>D "+(d/t*100).toFixed(1)+"%</span> &middot; "
      +"<span style='color:#e02020;'>R "+(r/t*100).toFixed(1)+"%</span> &middot; "
      +"<b style='color:"+wc+";'>"+win+"+"+Math.abs(m).toFixed(1)+"</b>";
  }
  var NAMES={avg:"turnout-weighted avg. of 2024, 2020, 2016",24:"2024 results only",20:"2020 results only",16:"2016 results only"};
  function note(){
    var b=cur.bench, s=cur.shift;
    document.getElementById("bm-note").textContent="Every state shifted so "+(b.party==="R"?"Republicans":"Democrats")+" win it by "+Math.abs(b.val)+" pts ("+NAMES[cur.view]+").";
    document.getElementById("sh-note").textContent=s.val?("Every county shifted "+Math.abs(s.val)+" pts toward "+(s.party==="R"?"Republicans":"Democrats")+" ("+NAMES[cur.view]+")."):("No shift: actual results ("+NAMES[cur.view]+").");
  }
  function go(kind){
    var val=parseFloat(document.getElementById(kind==="bench"?"bm-val":"sh-val").value);
    if(isNaN(val))return;
    cur[kind]={party:document.getElementById(kind==="bench"?"bm-party":"sh-party").value,val:val};
    recompute(); note();
  }
  [["bench","bm"],["shift","sh"]].forEach(function(k){
    document.getElementById(k[1]+"-apply").addEventListener("click",function(){go(k[0]);});
    document.getElementById(k[1]+"-party").addEventListener("change",function(){go(k[0]);});
    document.getElementById(k[1]+"-val").addEventListener("keydown",function(e){if(e.key==="Enter"){e.preventDefault();go(k[0]);}});
  });
  document.querySelectorAll("#bm-tabs .tab-btn").forEach(function(b){
    b.addEventListener("click",function(){
      cur.view=b.getAttribute("data-v");
      document.querySelectorAll("#bm-tabs .tab-btn").forEach(function(x){x.classList.remove("active");});
      b.classList.add("active");
      recompute(); note();
    });
  });
  document.querySelectorAll("#bm-modes .tab-btn").forEach(function(b){
    b.addEventListener("click",function(){
      cur.mode=b.getAttribute("data-m");
      document.querySelectorAll("#bm-modes .tab-btn").forEach(function(x){x.classList.remove("active");});
      b.classList.add("active");
      document.getElementById("bm-box").style.display=cur.mode==="bench"?"":"none";
      document.getElementById("sh-box").style.display=cur.mode==="shift"?"":"none";
      recompute(); note();
    });
  });
  popularVote();
  window.applyBenchmark=function(party,val,view){cur.mode="bench";cur.bench={party:party,val:val};if(view)cur.view=view;recompute();note();};
})();
</script>"""


# Button under the screenshot button: toggles margin labels in the middle of each selected county.
BENCH_LABELS_HTML = """<button class="layer-toggle-btn" id="bm-labels-btn" style="display:none;" title="Show the margin on each selected county">%</button>
    """

BENCH_LABELS_JS = """<script>
(function(){
  var on=false, NS="http://www.w3.org/2000/svg", g=null;
  function ensureG(){
    if(g&&g.parentNode)return g;
    var z=document.getElementById("zoom-g"); if(!z)return null;
    g=document.createElementNS(NS,"g"); g.id="bm-labels"; g.style.pointerEvents="none"; z.appendChild(g); return g;
  }
  function fmt(m){return (m>=0?"D+":"R+")+Math.abs(m).toFixed(1);}
  function charW(){                                   // real width of one bold digit-ish character, per unit of font size
    if(charW.v)return charW.v;
    var g0=ensureG(), t=document.createElementNS(NS,"text");
    t.setAttribute("font-size","100"); t.setAttribute("font-weight","700"); t.setAttribute("font-family","Inter,sans-serif");
    t.textContent="D+88.8"; g0.appendChild(t);
    var w=t.getBBox().width/6/100; g0.removeChild(t);
    charW.v=(w>0.3&&w<1)?w:0.6; return charW.v;
  }
  function render(){
    var gg=ensureG(); if(!gg)return;
    while(gg.firstChild)gg.removeChild(gg.firstChild);
    if(!on||typeof _selectedLayers==="undefined"||!_selectedLayers.size||_selectedLayers.size>800)return;
    var k=(window._svgEl&&window.d3)?d3.zoomTransform(window._svgEl).k:1;
    var MAXF=9/k, MINF=6.5/k, STEP=0.5/k, cw=charW(), MUST_POP=100000;
    var svg=document.getElementById("map-svg");
    var canTest=!!(svg&&svg.createSVGPoint);
    var pt=canTest?svg.createSVGPoint():null;
    var items=[];
    _selectedLayers.forEach(function(l){
      var pr=l.feature.properties, m=pr.S_pres_margin;
      if(m==null||!l._path)return;
      var bb=l._path.getBBox(); if(!bb.width||!bb.height)return;
      items.push({path:l._path,bb:bb,txt:fmt(m),pop:+pr.S_total_pop||0,area:bb.width*bb.height});
    });
    // most populous counties first: they claim their spot, smaller ones only get what is left
    items.sort(function(a,b){return (b.pop-a.pop)||(b.area-a.area);});
    var placed=[], texts=gg.appendChild(document.createElementNS(NS,"g"));
    function hit(r){
      for(var i=0;i<placed.length;i++){var q=placed[i];
        if(r.x<q.x+q.w&&r.x+r.w>q.x&&r.y<q.y+q.h&&r.y+r.h>q.y)return true;}
      return false;
    }
    function box(cx,cy,w,h,pad){return {x:cx-w/2-pad,y:cy-h/2-pad,w:w+2*pad,h:h+2*pad};}
    function inFill(path,x,y){pt.x=x;pt.y=y;return path.isPointInFill(pt);}
    function candidates(it){                               // points really inside the county, nearest its middle first
      var bb=it.bb, cx=bb.x+bb.width/2, cy=bb.y+bb.height/2, out=[], N=11;
      for(var i=0;i<N;i++)for(var j=0;j<N;j++){
        var x=bb.x+bb.width*(i+0.5)/N, y=bb.y+bb.height*(j+0.5)/N;
        if(inFill(it.path,x,y))out.push({x:x,y:y,d:(x-cx)*(x-cx)+(y-cy)*(y-cy)});
      }
      out.sort(function(a,b){return a.d-b.d;});
      return out;
    }
    items.forEach(function(it){
      var n=it.txt.length, pos=null, fs=MINF, must=it.pop>=MUST_POP, cands=[];
      var hasGeo=canTest&&!!it.path.isPointInFill;
      if(hasGeo)cands=candidates(it);
      var cx0=it.bb.x+it.bb.width/2, cy0=it.bb.y+it.bb.height/2;
      var ax=cands.length?cands[0].x:cx0, ay=cands.length?cands[0].y:cy0;
      var roomy=it.bb.width>=n*cw*MINF*0.85&&it.bb.height>=MINF*1.15*0.85;
      if(hasGeo&&roomy){
        for(var f=MAXF;f>=MINF-1e-9&&!pos;f-=STEP){          // biggest size that fits wins
          var w=n*cw*f, h=f*1.15, pad=f*0.15, hw=w/2, hh=h/2;
          for(var pass=0;pass<2&&!pos;pass++){               // pass 0: whole label inside; pass 1: mostly inside (>=3 corners)
            for(var c=0;c<cands.length&&!pos;c++){
              var x=cands[c].x, y=cands[c].y, r=box(x,y,w,h,pad);
              if(hit(r))continue;
              if(!(inFill(it.path,x-hw,y)&&inFill(it.path,x+hw,y)))continue;
              var corners=(inFill(it.path,x-hw,y-hh)?1:0)+(inFill(it.path,x+hw,y-hh)?1:0)+(inFill(it.path,x-hw,y+hh)?1:0)+(inFill(it.path,x+hw,y+hh)?1:0);
              if(pass===0?corners===4:corners>=3){pos={x:x,y:y,r:r};fs=f;}
            }
          }
        }
      }
      if(!pos&&hasGeo&&cands.length&&it.bb.width>=n*cw*MINF*0.55&&it.bb.height>=MINF*1.15*0.5){
        // too snug to sit fully inside, but the county is close: smallest size, centred in the county,
        // allowed to spill a little over its neighbours as long as it does not touch another label
        fs=MINF; var w3=n*cw*fs, h3=fs*1.15, pad3=fs*0.15;
        for(var c3=0;c3<cands.length&&c3<24&&!pos;c3++){
          var r3=box(cands[c3].x,cands[c3].y,w3,h3,pad3);
          if(!hit(r3))pos={x:cands[c3].x,y:cands[c3].y,r:r3};
        }
      }
      if(!pos&&must){                                        // 100,000+ people: always shown, smallest size, as close to the county as a free spot allows
        fs=MINF; var w2=n*cw*fs, h2=fs*1.15, pad2=fs*0.15;
        search:
        for(var ring=0;ring<=8;ring++){
          var dist=ring*h2*0.7, steps=ring?16:1;
          for(var q=0;q<steps;q++){
            var ang=q*Math.PI*2/steps, x2=ax+Math.cos(ang)*dist*1.6, y2=ay+Math.sin(ang)*dist, r2=box(x2,y2,w2,h2,pad2);
            if(!hit(r2)){pos={x:x2,y:y2,r:r2};break search;}
          }
        }
        if(!pos)pos={x:ax,y:ay,r:box(ax,ay,w2,h2,pad2)};      // crowded: show it anyway
      }
      if(!pos)return;                                        // small county with no room: hidden
      placed.push(pos.r);
      var t=document.createElementNS(NS,"text");
      t.setAttribute("x",pos.x); t.setAttribute("y",pos.y);
      t.setAttribute("text-anchor","middle"); t.setAttribute("dominant-baseline","central");
      t.setAttribute("font-size",fs); t.setAttribute("font-weight","700"); t.setAttribute("font-family","Inter,sans-serif");
      t.setAttribute("fill","#111"); t.setAttribute("stroke","#fff"); t.setAttribute("stroke-width",fs*0.22);
      t.setAttribute("paint-order","stroke"); t.setAttribute("stroke-linejoin","round");
      t.textContent=it.txt;
      texts.appendChild(t);
    });
  }
  function sync(){                                         // button only exists while something is selected
    var btn=document.getElementById("bm-labels-btn");
    if(btn)btn.style.display=(typeof _selectedLayers!=="undefined"&&_selectedLayers.size>0)?"":"none";
    render();
  }
  var raf=null; function soon(){if(raf)clearTimeout(raf); raf=setTimeout(function(){raf=null;render();},60);}   // debounced: zoom bursts redraw once
  document.getElementById("bm-labels-btn").addEventListener("click",function(){
    on=!on; this.classList.toggle("active",on); render();
  });
  var orig=window._updateSelPanel;                  // selection / margin changes -> redraw labels
  window._updateSelPanel=function(){var r=orig.apply(this,arguments); sync(); return r;};
  var tries=0, iv=setInterval(function(){           // zoom/pan -> redraw labels (resize with the map)
    if(window._svgZoom){window._svgZoom.on("zoom.bmlabels",soon);clearInterval(iv);}
    else if(++tries>100)clearInterval(iv);
  },100);
})();
</script>"""


def _patch_html(html):
    """Trim the original UI down to the benchmark view."""
    html = html.replace("<title>Tabula America Elections</title>", "<title>Tabula America Benchmarks</title>")
    html = html.replace("Suffragium", "Permutator")       # screenshot watermark (2 places) and the loading-screen sub-brand

    # Elements are hidden (not deleted) so the original UI scripts that reference them keep working.
    hide = ("#year-row,#race-row,#layer-row,#btn-3d-off,#btn-3d-main,#btn-hexview-on,#layer-toggle-3d-menu,"
            "#layer-sw-section,#adv-toggle,#adv-panel,#shift-toggle-btn,#shift-box{display:none!important}")
    html = f"<style>{hide}</style>" + html
    html = html.replace('placeholder="e.g. NH-2, Texas, Midwest"', 'placeholder="e.g. Texas, Wake County"')

    # new tabs (top-left legend) and target-margin control (under the search box)
    html = html.replace('<div class="tab-row" id="year-row">', BENCH_TABS_HTML + '<div class="tab-row" id="year-row">', 1)
    html = html.replace('<span id="search-msg"></span>', '<span id="search-msg"></span>' + BENCH_CONTROL_HTML, 1)
    html = html.replace("</body>", BENCH_JS + BENCH_LABELS_JS + "</body>", 1)
    html = html.replace('<button class="layer-toggle-btn" id="btn-screenshot"', BENCH_LABELS_HTML + '<button class="layer-toggle-btn" id="btn-screenshot"', 1)

    # tooltips: drop the turnout line (and the "turnout above 100%" warning)
    html = html.replace('+"<br>"+sp+"Turnout: "+toStr+se;', ';')
    html = html.replace('+"<br>"+sp+"Turnout: "+toStr+se+rows', '+rows')
    html = html.replace('else if(toVal!=null&&toVal>100)warn=', 'else if(false)warn=')

    # selection panel (top right): margin only
    html = html.replace('+"%</b>&nbsp;("+winner+"+"+raw+")"]', '+"%</b>"]')
    for row in ('["D Votes",totD.toLocaleString()+" ("+dPct+"%)"],',
                '["R Votes",totR.toLocaleString()+" ("+rPct+"%)"],',
                '["Total",totTV.toLocaleString()],',
                '["Turnout VAP",toVAP],',
                '["Turnout CVAP",toCVAP],'):
        html = html.replace(row, "", 1)
    html = html.replace('+_selectedLayers.size+" districts</span>"', '+_selectedLayers.size+" counties</span>"', 1)

    groups = [{"label": "Benchmark", "items": [{"key": "e24p", "label": "Margin"}]}]
    html = re.sub(r"var _ELEC_GROUPS\s*=.*?;\n", lambda m: f"var _ELEC_GROUPS     = {json.dumps(groups, separators=(',', ':'))};\n", html, count=1)
    return html


def main():
    if not SRC_COUNTY.exists():
        sys.exit(f"Missing {SRC_COUNTY} - run TabulaAmericaElectionsCensusSVG.py first.")
    sys.path.insert(0, str(DATA_DIR))
    import TabulaAmericaElectionsCensusSVG as T      # original program, imported unmodified

    print("=== Tabula America Benchmarks ===")
    gdf = gpd.read_file(SRC_COUNTY)
    out, states = build_benchmarks(gdf)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out.to_file(OUT_COUNTY, driver="GeoJSON", COORDINATE_PRECISION=5)
    print(f"  County benchmark GeoJSON saved: {OUT_COUNTY}")

    T.OUT_HTML = str(OUT_HTML)
    T.build_map(county_geojson_path=str(OUT_COUNTY))
    html = OUT_HTML.read_text(encoding="utf-8")
    OUT_HTML.write_text(_patch_html(html), encoding="utf-8")

    names = T.STATE_NAMES
    print(f"\n{'State':<22}{'2024 margin':>12}{'2024 shift':>12}{'2020 margin':>12}{'2020 shift':>12}{'2016 margin':>12}{'2016 shift':>12}{'Avg shift':>11}")
    for abbr, r in states.sort_values("shift_avg", ascending=False).iterrows():
        print(f"{names.get(abbr, abbr):<22}{r.margin24:>12.2f}{r.shift24:>12.2f}{r.margin20:>12.2f}{r.shift20:>12.2f}{r.margin16:>12.2f}{r.shift16:>12.2f}{r.shift_avg:>11.2f}")
    worst = states[[f"check_{y}" for y in YEARS]].sub(TARGET_MARGIN).abs().max().max()
    print(f"\nMax deviation of rebuilt single-year statewide margins from D+{TARGET_MARGIN}: {worst:.3f} pts (vote rounding / clamping)")
    print(f"Map saved: {OUT_HTML}")


if __name__ == "__main__":
    main()
