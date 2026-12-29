"""Manual alert checklist: browser-only interaction, no scans, orders or external calls."""
from __future__ import annotations

import json
import math

from odme_config import REFRESH_INTERVAL_SECONDS
from odme_expansion import expansion_view


def _positive_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _payload(instrument, expiry, outcome):
    """Called only after the existing app's verified same-scan completeness gate."""
    result = outcome.get("result") or {}
    meta = outcome.get("meta") or {}
    bands = expansion_view(result.get("assessment"))
    return {
        "instrument": str(instrument),
        "expiry": str(expiry),
        "scanTime": str(meta.get("ts") or ""),
        "maxAgeSeconds": int(REFRESH_INTERVAL_SECONDS),
        "up": bands["upside_expansion_band"],
        "down": bands["downside_expansion_band"],
        "spot": _positive_number(outcome.get("future_ltp")),
        "saferPE": _positive_number(result.get("safer_sell_pe")),
        "saferCE": _positive_number(result.get("safer_sell_ce")),
    }


def render_quick_trade_check(instrument, expiry, outcome):
    from streamlit.components.v1 import html

    # JSON is embedded as data, never interpolated into executable HTML.
    data = json.dumps(_payload(instrument, expiry, outcome), allow_nan=False)
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    html(_HTML.replace("__SCAN_DATA__", data), height=420, scrolling=True)


_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root { color-scheme: light dark; font-family: system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  --bg:#ffffff; --ink:#17212f; --muted:#536275; --line:#d6dee7; --button:#173e78; --buttonText:#fff;
  --good:#126343; --goodBg:#e6f5ed; --bad:#a52630; --badBg:#ffe8e9; --caution:#855400; --cautionBg:#fff1d1; }
@media(prefers-color-scheme:dark) { :root { --bg:#171c26; --ink:#edf2f7; --muted:#aab7c8; --line:#3d495a;
  --button:#3568b5; --good:#8de1b8; --goodBg:#1b3b33; --bad:#ffb1b4; --badBg:#482a31; --caution:#ffdb86; --cautionBg:#42351b; } }
* { box-sizing:border-box; }
body { margin:0; padding:2px; background:transparent; color:var(--ink); font-size:16px; line-height:1.4; }
#panel { width:100%; max-width:540px; margin:0 auto; padding:16px; border:1px solid var(--line); border-radius:13px; background:var(--bg); }
header { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:9px; }
h1 { font-size:19px; margin:0; font-weight:700; letter-spacing:-.025em; }
h2 { font-size:18px; font-weight:650; margin:10px 0 14px; }
p { margin:8px 0; } .small { color:var(--muted); font-size:13px; } .subline { font-size:14px; color:var(--muted); margin-bottom:8px; }
.path { margin:9px 0 3px; font-size:14px; color:var(--muted); overflow-wrap:anywhere; }
label { font-weight:600; display:block; margin:11px 0 5px; font-size:14px; }
select,input { width:100%; min-height:44px; font-family:inherit; font-size:16px; padding:9px 10px; color:var(--ink); background:var(--bg);
 border:1px solid var(--line); border-radius:7px; }
button { font-family:inherit; font-size:16px; font-weight:650; min-height:44px; padding:9px 14px; cursor:pointer; border:1px solid var(--line);
 border-radius:8px; color:var(--ink); background:var(--bg); width:100%; margin-top:9px; }
button.primary { background:var(--button); border-color:var(--button); color:var(--buttonText); }
button:disabled { cursor:not-allowed; opacity:.42; }
button.back { width:auto; min-height:30px; font-weight:550; padding:3px 8px; font-size:14px; margin:0; }
button:focus-visible,select:focus-visible,input:focus-visible { outline:3px solid #5999f1; outline-offset:2px; }
.status { border-radius:7px; padding:9px 11px; font-size:14px; font-weight:650; margin-top:9px; }
.good { color:var(--good); background:var(--goodBg); }
.bad { color:var(--bad); background:var(--badBg); }
.caution { color:var(--caution); background:var(--cautionBg); }
.result { font-size:25px; font-weight:750; letter-spacing:-.035em; margin:14px 0 9px; }
.detail { padding-top:9px; border-top:1px solid var(--line); }
.prices { display:grid; grid-template-columns:1fr; gap:0; }
@media(min-width:430px) { .prices { grid-template-columns:repeat(3,minmax(0,1fr)); gap:8px; } }
</style>
</head>
<body>
<section id="panel" aria-label="Quick Trade Check">
<header><h1>Quick Trade Check</h1><button id="back" class="back" type="button" hidden>Back</button></header>
<div class="subline" id="context"></div>
<div id="path" class="path"></div>
<div id="content" aria-live="polite"></div>
</section>
<script type="application/json" id="scan-data">__SCAN_DATA__</script>
<script>
"use strict";
/* Pure rules — shared by the browser UI and the offline tests. */
const RULES = Object.freeze({
  "Demand Defence": {side:"PE", type:"defence", stop:"Demand zone RUN"},
  "Supply Defence": {side:"CE", type:"defence", stop:"Supply zone RUN"},
  "Demand RUN": {side:"CE", type:"run", stop:"Demand zone reclaim"},
  "Supply RUN": {side:"PE", type:"run", stop:"Supply zone reclaim"},
  "BUY": {side:"PE", type:"trend", direction:"BUY"},
  "BUY+": {side:"PE", type:"trend", direction:"BUY", addition:true},
  "SELL": {side:"CE", type:"trend", direction:"SELL"},
  "SELL+": {side:"CE", type:"trend", direction:"SELL", addition:true}
});
const GRADES = Object.freeze({"VERY STRONG":1,"STRONG":1,"MODERATE":3,"WEAK":null});
const BANDS = new Set(["LOW","WATCH","ELEVATED","HIGH"]);
function expansionGate(event, scan) {
  const rule=RULES[event];
  if (!rule) return {ok:false, reason:"Select a valid alert."};
  const band=rule.side==="PE" ? scan.down : scan.up;
  const name=rule.side==="PE" ? "Downside" : "Upside";
  if (band==="ELEVATED" || band==="HIGH")
    return {ok:false, reason:name+" expansion "+band+" — adverse.", name,band};
  if (!BANDS.has(scan.up) || !BANDS.has(scan.down))
    return {ok:false, reason:"Both ODME expansion bands must be verified.", name,band};
  return {ok:true, reason:name+" expansion "+band+" — clear", name,band};
}
function positive(value) {
  return typeof value==="number" && Number.isFinite(value) && value>0;
}
function saferBoundary(event, scan) {
  const rule=RULES[event], side=rule?.side;
  const strike=side==="PE" ? scan.saferPE : scan.saferCE;
  if (!positive(strike) || !positive(scan.spot) || (side==="PE" ? strike>=scan.spot : strike<=scan.spot))
    return null;
  return strike;
}
function scanIsUsable(scan, now=Date.now()) {
  let stamp=String(scan.scanTime || "").trim();
  if (!stamp) return false;
  // The ODME source uses UTC ISO timestamps; tolerate a timestamp without zone as UTC.
  if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(stamp)) stamp += "Z";
  const t=Date.parse(stamp), age=now-t;
  return Number.isFinite(t) && age >= -60000 &&
    positive(scan.maxAgeSeconds) && age <= scan.maxAgeSeconds*1000;
}
function rrResult(direction, e, t, s) {
  const values=[e,t,s].map(v=>String(v).trim());
  if (!values.every(v=>/^\d+(?:\.\d+)?$/.test(v) && Number.isFinite(Number(v)) && Number(v)>0 && v.length<=30))
    return {ok:false, reason:"Enter three valid positive prices."};
  // Decimal integer conversion avoids a floating-point false rejection of exact 1:1.
  const scale=Math.max(...values.map(v=>(v.split(".")[1] || "").length));
  const n=values.map(v=>{ const [a,b=""]=v.split("."); return BigInt(a+b.padEnd(scale,"0")); });
  const [entry,target,stop]=n;
  const risk=direction==="BUY" ? entry-stop : stop-entry;
  const reward=direction==="BUY" ? target-entry : entry-target;
  if (!["BUY","SELL"].includes(direction) || risk<=0n || reward<=0n)
    return {ok:false, reason:direction==="BUY" ? "BUY requires SL < entry < target." : "SELL requires target < entry < SL."};
  const ratio=Number(reward)/Number(risk);
  if (!Number.isFinite(ratio)) return {ok:false,reason:"R:R could not be calculated."};
  return {ok:reward>=risk, preferred:reward>=2n*risk, ratio, reason:reward<risk ? "R:R below 1.":""};
}
</script>
<script>
"use strict";
const scan=JSON.parse(document.getElementById("scan-data").textContent);
let state={type:"",event:"",grade:"",step:"type",history:[],entry:"",target:"",sl:"",aurora:"",additionConfirmed:false};
const panel=document.getElementById("content"), path=document.getElementById("path"), back=document.getElementById("back");
const typeOptions=["EDGE","Trend"];
const eventOptions={EDGE:["Demand Defence","Supply Defence","Demand RUN","Supply RUN"],Trend:["BUY","SELL","BUY+","SELL+"]};
const make=(tag, text, cls)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;};
function add(tag,text,cls) {const el=make(tag,text,cls);panel.append(el);return el;}
function btn(text, fn, primary=false) {let b=make("button",text,primary?"primary":"");b.type="button";b.addEventListener("click",fn);panel.append(b);return b;}
function showStatus(ok,text){add("div",text,"status "+(ok?"good":"bad"));}
function go(step){state.history.push(state.step);state.step=step;render();}
function backOne(){const prev=state.history.pop();if(prev){state.step=prev;render();}}
function reset(){state={type:"",event:"",grade:"",step:"type",history:[],entry:"",target:"",sl:"",aurora:"",additionConfirmed:false};render();}
function choice(label,options,current,fn){
  let lab=add("label",label);lab.htmlFor="choice";
  let select=make("select");select.id="choice";
  const placeholder=make("option","Select…");placeholder.value="";placeholder.disabled=true;select.append(placeholder);
  for(const val of options){const o=make("option",val);o.value=val;select.append(o);}
  select.value=options.includes(current)?current:"";panel.append(select);
  const next=btn("Continue",()=>fn(select.value),true);next.disabled=!select.value;
  select.addEventListener("change",()=>{next.disabled=!select.value;});
}
function noTrade(reason){add("div","NO TRADE","result");showStatus(false,reason);btn("Start over",reset);}
function chooseEvent(event){
  state.event=event;state.grade="";state.aurora="";state.additionConfirmed=false;state.entry="";state.target="";state.sl="";
  const gate=expansionGate(event,scan);
  if(!gate.ok){go("expansion-block");return;}
  const rule=RULES[event];
  if(rule.type==="defence")go("grade");
  else if(rule.type==="run")go("option");
  else if(rule.addition)go("addition");
  else go("aurora");
}
function showOption(){
  const rule=RULES[state.event];
  const rank=rule.type==="defence"?GRADES[state.grade]:2;
  if(!rank){noTrade("WEAK or unconfirmed hold does not qualify.");return;}
  const safer=saferBoundary(state.event,scan);
  if(safer===null){noTrade("ODME safer strike missing or on the wrong side of the scan price.");return;}
  add("div","SELL "+rule.side+" — Level "+rank,"result");
  add("div",rule.type==="trend"?"Non-Arrival · conditional plan":"Zone alert · conditional plan","small");
  add("p","Protection: Level "+rank+" or farther; "+(rule.side==="PE"?"at or below ":"at or above ")+safer.toLocaleString("en-IN",{maximumFractionDigits:8})+" (ODME safer "+rule.side+").","detail");
  if(rule.stop)add("p","Structural SL: "+rule.stop);
  else add("p","Set protective exit plan before entry.");
  add("p","Verify the chart level, listed strike, holding-window protection, quote and risk. No automatic orders.","small");
  btn("Start over",reset);
}
function showRR(){
  add("h2","Entry, target & SL");
  let grid=add("div",undefined,"prices");
  for(const [name,label] of [["entry","Entry price"],["target","Opposing zone target"],["sl","AURORA SL"]]){
    const col=make("div");const l=make("label",label);l.htmlFor=name;const inp=make("input");inp.id=name;inp.type="number";inp.step="any";inp.min="0";inp.inputMode="decimal";inp.value=state[name];inp.placeholder="Price";
    inp.addEventListener("input",()=>{state[name]=inp.value;check.disabled=![state.entry,state.target,state.sl].every(v=>v.trim()!=="");});
    col.append(l,inp);grid.append(col);
  }
  const check=btn("Check R:R",()=>go("rr-result"),true);check.disabled=![state.entry,state.target,state.sl].every(v=>v.trim()!=="");
}
function render(){
  panel.replaceChildren();back.hidden=state.history.length===0;back.onclick=backOne;
  const context=document.getElementById("context");
  context.textContent=scan.instrument+" · "+scan.expiry+" · Scan "+scan.scanTime;
  path.textContent=[state.type,state.event,state.grade].filter(Boolean).join(" · ");
  if(!scanIsUsable(scan)){back.hidden=true;add("div","Scan again","result");showStatus(false,"Current ODME scan is missing or expired. Use the existing Scan now button.");return;}
  if(state.event && state.step!=="event" && state.step!=="type"){
    const gate=expansionGate(state.event,scan);
    if(!gate.ok){noTrade(gate.reason);return;}
    showStatus(true,gate.reason);
  }
  switch(state.step){
    case "type":
      choice("Alert type",typeOptions,state.type,v=>{state.type=v;state.event="";state.grade="";go("event");});
      add("p","Chart eligibility and existing exposure checked manually.","small");break;
    case "event": choice("Alert received",eventOptions[state.type],state.event,chooseEvent);break;
    case "grade": choice("Hold Grade",Object.keys(GRADES),state.grade,v=>{state.grade=v;go("option");});break;
    case "expansion-block": noTrade(expansionGate(state.event,scan).reason);break;
    case "addition":
      add("h2","Matching position and add risk confirmed?");
      btn("Yes",()=>{state.additionConfirmed=true;go("aurora");},true);
      btn("No / Unsure",()=>go("addition-block"));break;
    case "addition-block":noTrade("BUY+ / SELL+ requires matching actual exposure and independent add eligibility.");break;
    case "aurora":
      add("h2","Renko AURORA aligned on execution TF?");
      btn("Yes",()=>{state.aurora="yes";go("rr");},true);
      btn("No",()=>{state.aurora="no";go("fp");});
      btn("Not confirmed",()=>go("aurora-unknown"));break;
    case "aurora-unknown":noTrade("Verify AURORA on execution TF first.");break;
    case "rr":showRR();break;
    case "rr-result":{
      const rule=RULES[state.event];const rr=rrResult(rule.direction,state.entry,state.target,state.sl);
      if(rr.ratio!==undefined)add("div","R:R "+rr.ratio.toLocaleString("en-IN",{maximumFractionDigits:4})+" : 1","result");
      if(!rr.ok){noTrade(rr.reason);break;}
      add("div",rr.preferred?"Preferred R:R":"R:R allowed","status "+(rr.preferred?"good":"caution"));
      add("h2",rule.direction==="BUY"?"Cash / Futures LONG":"Cash / Futures SHORT");
      add("p","Entry: "+state.entry+" · Target: "+state.target+" · SL: "+state.sl);
      add("p","Confirm suitable instrument, actual entry, costs, margin, exposure and risk before execution.","small");
      btn("Start over",reset);break;
    }
    case "fp":
      add("h2","FP Bias aligned with the signal?");
      btn("Yes",()=>go("option"),true);
      btn("No / Unsure",()=>go("fp-block"));break;
    case "fp-block":noTrade("FP Bias does not confirm the signal.");break;
    case "option":showOption();break;
  }
}
render();
// Check stale scan only when interacting or returning to the page; no timers or network polling.
window.addEventListener("focus",()=>{if(!scanIsUsable(scan))render();});
</script>
</body>
</html>"""
