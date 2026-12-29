"use strict";
// Minimal Streamlit v1 component handshake. Only Record Trade sends a widget value.
let scan=null, parentOrigin="*", lastHeight=0, lastAck="", receipt=null, pending=false, submission=null;
const panel=document.getElementById("content"), path=document.getElementById("path");
const back=document.getElementById("back"), start=document.getElementById("reset");
const typeOptions=["EDGE","Trend"];
const eventOptions={EDGE:["Demand Defence","Supply Defence","Demand RUN","Supply RUN"],Trend:["BUY","SELL","BUY+","SELL+"]};
const newState=()=>({type:"",event:"",grade:"",step:"type",history:[],entry:"",target:"",sl:"",aurora:"",fpBias:"",additionConfirmed:false,thesis:""});
let state=newState();
function post(type,data={},origin=parentOrigin) {
  window.parent.postMessage({isStreamlitMessage:true,type,...data},origin);
}
function resize(){
  const h=Math.ceil(document.body.getBoundingClientRect().height)+4;
  if(h>0&&h!==lastHeight){lastHeight=h;post("streamlit:setFrameHeight",{height:h});}
}
const make=(tag,text,cls)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;};
function add(tag,text,cls,parent=panel){const el=make(tag,text,cls);parent.append(el);return el;}
function btn(text,fn,primary=false,parent=panel){let b=make("button",text,primary?"primary":"");b.type="button";b.addEventListener("click",fn);parent.append(b);return b;}
function showStatus(ok,text,parent=panel){return add("div",text,"status "+(ok?"good":"bad"),parent);}
function clearRecord(){receipt=null;submission=null;state.thesis="";}
function go(step){state.history.push(state.step);state.step=step;render();}
function backOne(){
  if(pending)return;
  const prev=state.history.pop();
  if(prev){state.step=prev;clearRecord();if(prev==="type"){state.type="";state.event="";state.grade="";}else if(prev==="event"){state.event="";state.grade="";}else if(prev==="grade"){state.grade="";}render();}
}
function reset(){if(pending)return;state=newState();clearRecord();render();}
function choice(label,options,fn){
  const lab=add("label",label);lab.htmlFor="choice";
  const select=make("select");select.id="choice";
  const ph=make("option","Select…");ph.value="";ph.disabled=true;select.append(ph);
  for(const val of options){const o=make("option",val);o.value=val;select.append(o);}
  select.value="";panel.append(select);
  select.addEventListener("change",()=>{if(options.includes(select.value))fn(select.value);});
}
function noTrade(reason){add("div","NO TRADE","result");showStatus(false,reason);}
function chooseEvent(event){
  clearRecord();state.event=event;state.grade="";state.aurora="";state.fpBias="";state.additionConfirmed=false;state.entry="";state.target="";state.sl="";
  const gate=expansionGate(event,scan);
  if(!gate.ok){go("expansion-block");return;}
  const rule=RULES[event];
  if(rule.type==="defence")go("grade");
  else if(rule.type==="run")go("option");
  else if(rule.addition)go("addition");
  else go("aurora");
}
function uuid(){
  if(globalThis.crypto?.randomUUID)return crypto.randomUUID();
  const b=crypto.getRandomValues(new Uint8Array(16));b[6]=(b[6]&15)|64;b[8]=(b[8]&63)|128;
  const h=Array.from(b,x=>x.toString(16).padStart(2,"0")).join("");
  return [h.slice(0,8),h.slice(8,12),h.slice(12,16),h.slice(16,20),h.slice(20)].join("-");
}
function recordTrade(){
  if(pending||receipt?.ok||!state.thesis.trim()||!scanIsUsable(scan))return;
  if(submission&&!receipt?.ok) {
    submission={...submission,attempt:submission.attempt+1};
  } else {
    submission={recordId:uuid(),attempt:1,scanKey:scan.scanKey,event:state.event,grade:state.grade,aurora:state.aurora,
      fpBias:state.fpBias,additionConfirmed:state.additionConfirmed,entry:state.entry,target:state.target,sl:state.sl,thesis:state.thesis.trim()};
  }
  receipt=null;pending=true;render();
  post("streamlit:setComponentValue",{value:submission,dataType:"json"});
}
function recordBox(parent){
  const label=add("label","Trade thesis",undefined,parent);label.htmlFor="thesis";
  const input=add("textarea",undefined,undefined,parent);input.id="thesis";input.maxLength=4000;
  input.placeholder="Why this trade? Include actual strike/fill, quantity and risk if known.";
  input.value=state.thesis;input.readOnly=pending||!!submission||!!receipt?.ok;
  const button=btn(pending?"Recording…":receipt?.ok?"Recorded":receipt&&!receipt.ok?"Retry record":"Record Trade",recordTrade,true,parent);
  button.disabled=pending||!!receipt?.ok||!state.thesis.trim();
  input.addEventListener("input",()=>{state.thesis=input.value;button.disabled=!state.thesis.trim();});
  if(receipt)showStatus(receipt.ok,receipt.message,parent);
}
function showOption(){
  const rule=RULES[state.event];const rank=rule.type==="defence"?GRADES[state.grade]:2;
  if(!rank){noTrade("WEAK or unconfirmed hold does not qualify.");return;}
  const safer=saferBoundary(state.event,scan);
  if(safer===null){noTrade("ODME safer strike missing or on the wrong side of the scan price.");return;}
  add("div","SELL "+rule.side+" — Level "+rank,"result");
  add("div",rule.type==="trend"?"Non-Arrival · conditional plan":"Zone alert · conditional plan","small");
  add("p","Protection: Level "+rank+" or farther; "+(rule.side==="PE"?"at or below ":"at or above ")+safer.toLocaleString("en-IN",{maximumFractionDigits:8})+" (ODME safer "+rule.side+").","detail");
  add("p",rule.stop?"Structural SL: "+rule.stop:"Set protective exit plan before entry.");
  add("p","Verify chart level, listed strike, holding-window protection, quote and risk.","small");
  recordBox(panel);
}
function showRR(){
  add("h2","Entry, target & SL");
  const grid=add("div",undefined,"prices"), out=make("div");
  const update=()=>{
    out.replaceChildren();
    if(![state.entry,state.target,state.sl].every(v=>v.trim()!=="")){resize();return;}
    const rule=RULES[state.event], rr=rrResult(rule.direction,state.entry,state.target,state.sl);
    if(rr.ratio!==undefined)add("div","R:R "+rr.ratio.toLocaleString("en-IN",{maximumFractionDigits:4})+" : 1","result",out);
    if(!rr.ok){showStatus(false,"NO TRADE — "+rr.reason,out);resize();return;}
    add("div",rr.preferred?"Preferred R:R":"R:R allowed","status "+(rr.preferred?"good":"caution"),out);
    add("h2",rule.direction==="BUY"?"Cash / Futures LONG":"Cash / Futures SHORT",undefined,out);
    add("p","Confirm suitable instrument, actual entry, costs, margin, exposure and risk.","small",out);
    recordBox(out);resize();
  };
  for(const [name,label] of [["entry","Entry price"],["target","Opposing zone target"],["sl","AURORA SL"]]){
    const col=make("div"),l=make("label",label);l.htmlFor=name;
    const inp=make("input");inp.id=name;inp.type="number";inp.step="any";inp.min="0";inp.inputMode="decimal";inp.value=state[name];inp.placeholder="Price";
    inp.readOnly=pending||!!submission||!!receipt?.ok;
    inp.addEventListener("input",()=>{state[name]=inp.value;update();});
    col.append(l,inp);grid.append(col);
  }
  panel.append(out);update();
}
function render(){
  panel.replaceChildren();
  back.hidden=state.history.length===0;back.disabled=pending;back.onclick=backOne;
  start.hidden=state.step==="type";start.disabled=pending;start.onclick=reset;
  if(!scan){document.getElementById("context").textContent="Loading verified scan…";resize();return;}
  document.getElementById("context").textContent=scan.instrument+" · "+scan.expiry+" · Scan "+scan.scanTime;
  path.textContent=[state.type,state.event,state.grade].filter(Boolean).join(" · ");
  if(!scanIsUsable(scan)&&!receipt?.ok){back.hidden=true;add("div","Scan again","result");showStatus(false,"Current ODME scan expired. Use the existing Scan now button.");resize();return;}
  if(state.event&&state.step!=="event"&&state.step!=="type"){
    const gate=expansionGate(state.event,scan);
    if(!gate.ok){noTrade(gate.reason);resize();return;}
    showStatus(true,gate.reason);
  }
  switch(state.step){
    case "type":
      choice("Alert type",typeOptions,v=>{state.type=v;state.event="";state.grade="";go("event");});
      add("p","Chart eligibility and existing exposure checked manually.","small");break;
    case "event": choice("Alert received",eventOptions[state.type],chooseEvent);break;
    case "grade": choice("Hold Grade",Object.keys(GRADES),v=>{clearRecord();state.grade=v;go("option");});break;
    case "expansion-block":noTrade(expansionGate(state.event,scan).reason);break;
    case "addition":
      add("h2","Matching position and add risk confirmed?");
      btn("Yes",()=>{state.additionConfirmed=true;go("aurora");},true);
      btn("No / Unsure",()=>{state.additionConfirmed=false;go("addition-block");});break;
    case "addition-block":noTrade("BUY+ / SELL+ requires matching actual exposure and independent add eligibility.");break;
    case "aurora":
      add("h2","Renko AURORA aligned on execution TF?");
      btn("Yes",()=>{clearRecord();state.aurora="yes";state.fpBias="";go("rr");},true);
      btn("No",()=>{clearRecord();state.aurora="no";state.fpBias="";go("fp");});
      btn("Not confirmed",()=>go("aurora-unknown"));break;
    case "aurora-unknown":noTrade("Verify AURORA on execution TF first.");break;
    case "rr":showRR();break;
    case "fp":
      add("h2","FP Bias aligned with the signal?");
      btn("Yes",()=>{clearRecord();state.fpBias="yes";go("option");},true);
      btn("No / Unsure",()=>{state.fpBias="no";go("fp-block");});break;
    case "fp-block":noTrade("FP Bias does not confirm the signal.");break;
    case "option":showOption();break;
  }
  resize();
}
function restore(req){
  if(!req||!RULES[req.event])return;
  const rule=RULES[req.event];state=newState();
  state.type=rule.type==="trend"?"Trend":"EDGE";state.event=req.event;
  for(const k of ["grade","aurora","fpBias","entry","target","sl","thesis"])state[k]=typeof req[k]==="string"?req[k]:"";
  state.additionConfirmed=req.additionConfirmed===true;
  state.history=["type","event"];
  if(rule.type==="defence")state.history.push("grade");
  if(rule.addition)state.history.push("addition");
  if(rule.type==="trend"){state.history.push("aurora");if(state.aurora==="no")state.history.push("fp");}
  state.step=state.aurora==="yes"?"rr":"option";
}
window.addEventListener("message",event=>{
  if(event.source!==window.parent||event.data?.type!=="streamlit:render")return;
  if(parentOrigin!=="*"&&event.origin!==parentOrigin)return;
  parentOrigin=event.origin;
  const args=event.data.args;if(!args?.scan)return;
  const changed=scan?.scanKey!==args.scan.scanKey;
  if(changed){state=newState();pending=false;clearRecord();lastAck="";}
  scan=args.scan;
  const ack=args.receipt;
  const token=ack?String(ack.recordId)+":"+String(ack.attempt):"";
  if(ack&&token!==lastAck&&(!submission||ack.recordId===submission.recordId)){
    lastAck=token;receipt=ack;pending=false;
    if(!submission){restore(ack.request);submission=ack.request;}
  }
  render();
});
if(typeof ResizeObserver!=="undefined")new ResizeObserver(resize).observe(document.getElementById("panel"));
window.addEventListener("focus",()=>{if(scan&&!scanIsUsable(scan)&&!receipt?.ok)render();});
post("streamlit:componentReady",{apiVersion:1},"*");render();
