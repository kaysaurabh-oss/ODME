"""V3 policy identity and unchanged ledger/hedge helpers.
Legacy forecast helper retained for backward compatibility only; V3 app never invokes it.
The live Sheet and independent GPT judgement control V3 destinations and structural accumulation.
"""
from __future__ import annotations
import math
from datetime import datetime
from collections import defaultdict
from statistics import median

VERSION='SB_JOURNEY_20261206_V3'
CORE_VERSION='SB_EDGE_ODME_20261022_V2'
LEDGER_TAB='SB_EXECUTION_LEDGER'
HEADERS=['event_id','executed_at','instrument','campaign_id','leg_id','category','contract_type','contract_id','expiry','strike','side','effect','quantity','quantity_unit','multiplier','fill_price','currency','fees','underlying_sl','roll_id','scan_id','recorded_at','notes']
TRENDS={'BULLISH','BEARISH','SIDEWAYS'}
BAD={'RUN','BROKEN','INVALID','INACTIVE','NONE','CONSUMED','FAILED'}
CONFIRMED={'DEFENCE_CONFIRMED','RUN_CONFIRMED','RECLAIM_CONFIRMED'}

def up(x): return str(x or '').strip().upper()
def num(x):
    try:
        f=float(str(x).replace(',',''));return f if math.isfinite(f) else None
    except (ValueError,TypeError):return None

def yes(x):return x is True or up(x) in {'TRUE','YES','1'}
def direction(x):
    x=up(x)
    if 'BULLISH' in x and 'BEARISH' not in x:return 'LONG'
    if 'BEARISH' in x and 'BULLISH' not in x:return 'SHORT'
    return {'LONG':'LONG','SHORT':'SHORT','UPSIDE':'LONG','DOWNSIDE':'SHORT'}.get(x,'')

def flip(d):return {'LONG':'SHORT','SHORT':'LONG'}.get(d,'')
def side_for(d):return {'LONG':'DEMAND','SHORT':'SUPPLY'}.get(d,'')
def event_direction(z):
    d={'DEMAND':'LONG','SUPPLY':'SHORT'}.get(up(z.get('side')),'')
    return flip(d) if up(z.get('event_type'))=='RUN_CONFIRMED' else d

def zones(ctx):
    row=ctx.get('row') or {};tf=str(ctx.get('exec_tf') or '')
    raw=list(ctx.get('hurdles') or [])
    for prefix,side in [('fp_',up(row.get('fp_side'))),('fp_d_','DEMAND'),('fp_s_','SUPPLY')]:
        if row.get(prefix+'zone_id') not in ('',None):
            raw.append(dict(zone_id=row[prefix+'zone_id'],side=side,**{k:row.get(prefix+k) for k in ('low','high','valid','status','event_type','event_time','bars_since_event','breach_pending','strength')}))
    out={}; conflicts=set()
    for x in raw:
        if not isinstance(x,dict):continue
        lo,hi=num(x.get('low')),num(x.get('high'));zid=str(x.get('zone_id') or x.get('zoneId') or '');s=up(x.get('side'))
        if not zid or s not in {'DEMAND','SUPPLY'} or lo is None or hi is None or lo>hi:continue
        z=dict(zone_id=zid,side=s,low=lo,high=hi,tf=str(x.get('tf') or tf),status=up(x.get('status')),event_type=up(x.get('event_type') or x.get('eventType')),event_time=num(x.get('event_time') or x.get('eventTime')),bars_since_event=num(x.get('bars_since_event')),strength=up(x.get('strength')),breach=yes(x.get('breach_pending')),valid=x.get('valid') not in (False,'false','FALSE',0,'0'))
        key=(zid,s,z['tf'],lo,hi)
        if key in out:
            old=out[key]
            if old['event_time']==z['event_time'] and old['event_type'] and z['event_type'] and old['event_type']!=z['event_type']:conflicts.add(key)
            if (z['event_time'] or 0)<(old['event_time'] or 0):continue
            if z['event_time']==old['event_time']:
                for field in ('status','event_type','strength','bars_since_event'):
                    if z[field] in ('',None):z[field]=old[field]
                z['valid']=z['valid'] and old['valid'];z['breach']=z['breach'] or old['breach']
        out[key]=z
    return [dict(z,conflict=k in conflicts) for k,z in out.items()]

def alive(z):return z['valid'] and not z['conflict'] and not z['breach'] and z['status'] not in BAD and z['event_type']!='RUN_CONFIRMED'
def event_live(z,ctx):
    row=ctx.get('row') or {};bar=num(row.get('bar_time'));tf=num(ctx.get('exec_tf'));px=num(ctx.get('price'));at=z.get('event_time');age=z.get('bars_since_event')
    if None in (bar,tf,px,at,age) or tf<=0 or not 0<=age<=3 or not 0<=bar-at<=(age+1.5)*tf*60000 or z['conflict'] or z['breach']:return False
    if z['event_type']=='RUN_CONFIRMED':return z['status']=='RUN' and (px<z['low'] if z['side']=='DEMAND' else px>z['high'])
    if z['event_type'] not in {'DEFENCE_CONFIRMED','RECLAIM_CONFIRMED'} or not alive(z):return False
    return px>=z['high'] if z['side']=='DEMAND' else px<=z['low']

def nearest(zs,px,d):
    if px is None:return None
    pool=[z for z in zs if alive(z) and (z['side']=='SUPPLY' and z['high']>=px if d=='LONG' else z['side']=='DEMAND' and z['low']<=px)]
    return min(pool,key=lambda z:(max(0,z['low']-px) if d=='LONG' else max(0,px-z['high']),z['zone_id']),default=None)

def tape_progress(ctx,tape):
    r=ctx.get('row') or {};tf=num(ctx.get('exec_tf'));at=num(r.get('bar_time'));px=num(ctx.get('price'))
    if None in (tf,at,px) or tf<=0:return '',None,None
    points={num(x.get('bar_ms')):num(x.get('close')) for x in tape if isinstance(x,dict) and num(x.get('tf'))==tf and not x.get('synthetic') and not x.get('synthetic_price_only') and num(x.get('bar_ms')) is not None and num(x.get('bar_ms'))<=at and num(x.get('close')) is not None}
    points[at]=px; seq=[(at,px)]
    for k in range(1,7):
        t=at-k*tf*60000
        if t not in points:break
        seq.insert(0,(t,points[t]))
    if len(seq)<3:return '',None,None
    diff=[b[1]-a[1] for a,b in zip(seq,seq[1:])];net=seq[-1][1]-seq[0][1]
    progress='LONG' if net>0 and sum(x>0 for x in diff)>len(diff)/2 else 'SHORT' if net<0 and sum(x<0 for x in diff)>len(diff)/2 else ''
    return progress,median(abs(x) for x in diff),net

def fmt_zone(z):
    return 'Not verified' if not z else f"{z['side'].title()} FP {z['low']:,.2f}–{z['high']:,.2f} · {z['tf']}m · ID {z['zone_id']}"

def forecast(ctx,trend,odme=None,tape=(),events=(),healthy=False,option_enabled=False):
    """Legacy V2 helper; unused in V3 and not a V3 policy implementation."""
    t=up(trend);px=num(ctx.get('price'));zs=zones(ctx);row=ctx.get('row') or {};odme=odme or {};of=direction(row.get('exec_of'));op=direction(odme.get('direction'));exp=direction(odme.get('expansion_direction'));sev=up(odme.get('expansion_risk'))
    progress,step,net=tape_progress(ctx,tape);td=direction(t)
    roles=[r for r in (ctx.get('defender') or {},ctx.get('challenger') or {}) if r and up(r.get('state')) not in BAD]
    defender=next((r for r in roles if up(r.get('role'))=='DEFENDER'),{})
    preferred=td or {'DEMAND':'LONG','SUPPLY':'SHORT'}.get(up(defender.get('side')),'')
    support=next((r for r in roles if up(r.get('side'))==side_for(preferred)),{})
    now=num(row.get('bar_time'))
    evs=sorted([z for z in zs if z['event_type'] in CONFIRMED and z['event_time'] is not None and now is not None and z['event_time']<=now and not z['conflict']],key=lambda z:z['event_time'],reverse=True)
    # Do not let an older qualifying event override a newer contrary event.
    # Keep the most recent still-relevant accepted event as journey context,
    # separately from the short-lived fresh-entry qualification.
    def event_relevant(z):
        if px is None or z['conflict'] or z['breach']:return False
        if z['event_type']=='RUN_CONFIRMED':
            return z['status']=='RUN' and (px<z['low'] if z['side']=='DEMAND' else px>z['high'])
        return alive(z) and (px>=z['high'] if z['side']=='DEMAND' else px<=z['low'])
    ev=evs[0] if evs and event_relevant(evs[0]) else None
    fresh_event=bool(ev and event_live(ev,ctx));ed=event_direction(ev) if ev else ''
    # Reconcile retained actual L2 events with the exact current zone identity.
    # A retained event never creates a new live entry by itself.
    history=[]
    for e in events:
        if not isinstance(e,dict) or up(e.get('kind'))!='FP' or up(e.get('type')) not in CONFIRMED:continue
        at=num(e.get('at'));lo=num(e.get('low'));hi=num(e.get('high'));etf=num(e.get('tf'))
        if None in (at,lo,hi,etf) or now is None or at>now:continue
        z=next((x for x in zs if x['zone_id']==str(e.get('zone_id')) and x['side']==up(e.get('side')) and num(x['tf'])==etf and abs(x['low']-lo)<1e-7 and abs(x['high']-hi)<1e-7),None)
        if z:history.append(dict(z,event_type=up(e['type']),event_time=at,history_only=True))
    def correct_half(z,d):
        anchor=next((b for b in tape if num(b.get('bar_ms'))==z['event_time'] and num(b.get('tf'))==num(ctx.get('exec_tf')) and not b.get('synthetic') and not b.get('synthetic_price_only')),None)
        pct=num((anchor or {}).get('battlefield_pct'))
        if pct is None and z['event_time']==now:pct=num((ctx.get('raw') or {}).get('battlefield_range_position_pct'))
        return pct is not None and (pct<50 if d=='LONG' else pct>50)
    def survived(z):
        cur=next((x for x in zs if x['zone_id']==z['zone_id'] and x['side']==z['side'] and x['low']==z['low'] and x['high']==z['high'] and x['tf']==z['tf']),None)
        if not cur or not alive(cur):return False
        for e in history:
            if e['zone_id']==z['zone_id'] and e['side']==z['side'] and e['tf']==z['tf'] and e['low']==z['low'] and e['high']==z['high'] and e['event_time']>z['event_time'] and e['event_type']=='RUN_CONFIRMED':return False
        return True
    all_origins=sorted([z for z in evs+history if z['event_type'] in {'DEFENCE_CONFIRMED','RECLAIM_CONFIRMED'} and survived(z)],key=lambda z:z['event_time'],reverse=True)
    by_direction={d:[z for z in all_origins if event_direction(z)==d and (t!='SIDEWAYS' or correct_half(z,d))] for d in ('LONG','SHORT')}
    if t=='SIDEWAYS' and progress and progress==of and by_direction.get(progress) and (op==progress or not option_enabled):
        # Stronger achieved control can outweigh the default Defender preference.
        preferred=progress
        support=next((r for r in roles if up(r.get('side'))==side_for(preferred)),{})
    origin=(by_direction.get(preferred) or [None])[0]
    # Initial route from recent confirmed event. Only flip on corroborated actual progress.
    dominant=ed or preferred or progress or of or op
    if progress and progress==of and progress!=dominant and (op==progress or not option_enabled):dominant=progress
    if not dominant:dominant='LONG' if nearest(zs,px,'LONG') else 'SHORT' if nearest(zs,px,'SHORT') else ''
    alt=flip(dominant); primary=nearest(zs,px,dominant); alternate=nearest(zs,px,alt)
    if not primary and alternate:dominant,alt=alt,dominant;primary,alternate=alternate,primary
    atr=num((ctx.get('raw') or {}).get('exec_atr')) or num((ctx.get('raw') or {}).get('fp_atr'))
    def route(d,z):
        if not d or not z:return dict(direction=d,destination=z,travel='UNKNOWN',reaction='UNKNOWN',conviction='LOW',reaction_conviction='LOW',room=False)
        dist=max(0,z['low']-px) if d=='LONG' else max(0,px-z['high'])
        room=dist>0 and ((atr is not None and atr>0 and dist>=atr) or (step is not None and step>0 and dist>=2*step))
        adverse=sev in {'HIGH','ELEVATED'} and exp==flip(d)
        support_count=sum(x==d for x in (ed,of,progress,op if option_enabled else ''))
        contradictions=sum(x==flip(d) for x in (ed,of,progress,op if option_enabled else ''))
        # An intervening opposite strategic boundary is relevant even when not the destination.
        barrier=any((num(r.get('proximal')) is not None and (px<num(r['proximal'])<z['low'] if d=='LONG' else z['high']<num(r['proximal'])<px)) for r in roles if up(r.get('side'))==('SUPPLY' if d=='LONG' else 'DEMAND'))
        q='LOW'
        if healthy and t in TRENDS and ctx.get('book_available') and room and not adverse:
            if ed==of==progress==d and (not option_enabled or op==d) and contradictions==0 and not barrier:q='HIGH'
            elif support_count>=2 and contradictions<=1:q='MODERATE'
        travel='SHARP' if exp==d and sev in {'HIGH','ELEVATED'} and progress==d else 'GRIND' if progress==d and of==d else 'CHOPPY'
        # Break on arrival is never established by arrival confidence alone.
        weak='WEAK' in z.get('strength','') or 'MILD' in z.get('strength','')
        br=weak and of==progress==d and exp==d and sev in {'HIGH','ELEVATED'}
        reaction='BREAK' if br else 'DEFEND'
        repeated={x['event_time'] for x in evs+history if x['zone_id']==z['zone_id'] and x['side']==z['side'] and x['tf']==z['tf'] and x['low']==z['low'] and x['high']==z['high'] and x['event_type']=='DEFENCE_CONFIRMED'}
        strong='STRONG' in z.get('strength','')
        rq='MODERATE' if br or (strong and not (exp==d and sev in {'HIGH','ELEVATED'})) else 'LOW'
        # High reaction conviction is independent of arrival: require repeated verified
        # defence and ineffective approaching control; never a fixed default.
        if healthy and reaction=='DEFEND' and strong and len(repeated)>=2 and of==flip(d) and progress!=d and not (exp==d and sev in {'HIGH','ELEVATED'}):rq='HIGH'
        if reaction=='BREAK' and q=='HIGH' and weak and len(repeated)>=2 and exp==d and sev in {'HIGH','ELEVATED'}:rq='HIGH'
        return dict(direction=d,destination=z,travel=travel,reaction=reaction,conviction=q,reaction_conviction=rq if healthy else 'LOW',room=room,distance=dist)
    p,a=route(dominant,primary),route(alt,alternate)
    reason=[f"Trend {t or 'not selected'}; EDGE OF {up(row.get('exec_of')) or 'unverified'}." ]
    if ev:reason.append(f"Latest relevant {ev['side']} {ev['event_type']} (ID {ev['zone_id']})."+('' if fresh_event else ' Earlier event is journey context only; no fresh entry permission.'))
    else:reason.append('No still-actionable confirmed FP event verified; no new accumulation signal.')
    if progress:reason.append(f"Observed contiguous same-TF closes progress {progress.lower()} ({net:+,.2f} points).")
    else:reason.append('Effective directional price progress not established from contiguous tape.')
    if option_enabled:reason.append(f"ODME direction {up(odme.get('direction')) or 'UNVERIFIED'}; expansion {up(odme.get('expansion_direction')) or 'UNVERIFIED'} {sev or 'UNVERIFIED'}.")
    if t=='SIDEWAYS':reason.append('Defender is default priority, not a proven reversal; origin requires correct-half evidence.')
    if not p['room']:reason.append('Remaining route room is not verified; avoid chasing.')
    if not healthy:reason.append('Historical or unavailable current EDGE; no live action.')
    permitted=(t=='SIDEWAYS' and bool(by_direction.get(dominant))) or td==dominant
    trade_support=next((r for r in roles if up(r.get('side'))==side_for(dominant)),{})
    distal=num(trade_support.get('distal'))
    support_valid=bool(trade_support and px is not None and distal is not None and (px>=distal if dominant=='LONG' else px<=distal))
    # A current event is not a chase invitation. Keep the pre-existing app
    # 1.5 ATR move-away check as conservative geometry context, not a Pine change.
    moved=None if not ev or px is None else (px-ev['high'] if ed=='LONG' else ev['low']-px)
    played_out=bool(moved is not None and atr is not None and atr>0 and moved>=1.5*atr)
    if played_out:reason.append('The earlier reaction has moved materially away; wait for a fresh interaction.')
    action='WAIT'
    if healthy and permitted and fresh_event and ed==dominant and p['conviction'] in {'MODERATE','HIGH'} and support_valid and not played_out:
        # Same-side fresh event plus route room; user independently checks actual Renko/SL.
        action='BUILD '+dominant+' — only on user-confirmed aligned Renko and acceptable risk'
    scalp=None
    if healthy and t in TRENDS and p['room'] and p['conviction'] in {'MODERATE','HIGH'} and (not option_enabled or (exp==dominant and sev in {'HIGH','ELEVATED'})):
        scalp=dominant
    return dict(trend=t,preferred=preferred,origin=origin,support=support,latest_event=ev,primary=p,alternate=a,why=' '.join(reason),action=action,scalp=scalp,healthy=bool(healthy),of=of,odme_direction=op,expansion_direction=exp,expansion_risk=sev)

def _time(v):
    try:
        x=datetime.fromisoformat(str(v).replace('Z','+00:00'));return x.timestamp() if x.tzinfo else None
    except (TypeError,ValueError,OverflowError):return None

def ledger_summary(values,instrument):
    """Actual fill-only weighted average / realised gross and net by leg. Fail closed on malformed data."""
    if not values or list(values[0])!=HEADERS:return {'ok':False,'error':'Execution ledger header mismatch','legs':[],'totals':[]}
    ins=up(instrument);rows=[];seen=set();errors=[];legs={}
    for n,cells in enumerate(values[1:],2):
        if not any(str(x).strip() for x in cells):continue
        r=dict(zip(HEADERS,list(cells)+['']*len(HEADERS)))
        if up(r['instrument'])!=ins:continue
        eid=str(r['event_id']).strip();at=_time(r['executed_at'])
        if not eid or eid in seen or at is None:errors.append(f'Row {n}: duplicate/missing event ID or offset execution time');continue
        seen.add(eid);rows.append((at,n,r))
    for _,n,r in sorted(rows):
        cat,ct,side,effect=map(up,(r['category'],r['contract_type'],r['side'],r['effect']));qty,mul,price,fee=map(num,(r['quantity'],r['multiplier'],r['fill_price'],r['fees']));key=(r['campaign_id'],r['leg_id'])
        if not all(key) or not r['contract_id'] or not r['currency'] or cat not in {'STRUCTURAL','HEDGE','SCALP'} or side not in {'BUY','SELL'} or effect not in {'OPEN','ADD','REDUCE','CLOSE'} or qty is None or mul is None or price is None or qty<=0 or mul<=0 or price<=0 or not r['quantity_unit'] or (r['fees'] not in ('',None) and (fee is None or fee<0)) or (cat=='HEDGE' and (ct not in {'CE','PE'} or not r['expiry'] or num(r['strike']) is None)) or (cat!='HEDGE' and ct not in {'CASH','FUT','FUTURES','SPOT'}):
            errors.append(f'Row {n}: incomplete/invalid actual fill');continue
        ident=(cat,ct,str(r['contract_id']),str(r['expiry']),num(r['strike']),up(r['quantity_unit']),mul,up(r['currency']))
        l=legs.get(key);signed=qty if side=='BUY' else -qty
        if l is None:
            if effect!='OPEN' or (cat=='HEDGE' and side!='SELL'):errors.append(f'Row {n}: opening fill required');continue
            l=legs[key]={'campaign_id':key[0],'leg_id':key[1],'identity':ident,'category':cat,'contract_type':ct,'contract_id':ident[2],'expiry':ident[3],'strike':ident[4],'quantity_unit':ident[5],'multiplier':mul,'currency':ident[-1],'quantity':0.,'average':None,'gross':0.,'fees':0.,'fees_known':True}
        if l['identity']!=ident:errors.append(f'Row {n}: inconsistent contract/quantity unit/multiplier');continue
        old=l['quantity'];new=old+signed
        if effect in {'OPEN','ADD'}:
            if (effect=='OPEN' and old!=0) or (effect=='ADD' and (old==0 or old*signed<=0)) or (cat=='HEDGE' and signed>0):errors.append(f'Row {n}: invalid open/add');continue
            l['average']=(abs(old)*(l['average'] or 0)+qty*price)/abs(new)
        else:
            if old*signed>=0 or abs(signed)>abs(old)+1e-9 or (effect=='CLOSE' and abs(new)>1e-9) or (effect=='REDUCE' and abs(new)<=1e-9):errors.append(f'Row {n}: invalid reduce/close quantity');continue
            l['gross']+=(price-l['average'])*qty*mul*(1 if old>0 else -1)
            if abs(new)<1e-9:l['average']=None;new=0.
        l['quantity']=new;l['fees']+=fee or 0;l['fees_known'] &= fee is not None
        l['underlying_sl']=num(r['underlying_sl']) if r['underlying_sl'] not in ('',None) else l.get('underlying_sl')
    totals=defaultdict(lambda:dict(gross=0.,fees=0.,fees_known=True));campaign_totals=defaultdict(lambda:dict(gross=0.,fees=0.,fees_known=True))
    for l in legs.values():
        l.pop('identity');l['net']=l['gross']-l['fees'] if l['fees_known'] else None
        k=(l['category'],l['currency']);q=totals[k];q['gross']+=l['gross'];q['fees']+=l['fees'];q['fees_known'] &= l['fees_known']
        k=(l['campaign_id'],l['currency'],'SCALP' if l['category']=='SCALP' else 'STRUCTURAL_AND_HEDGE');q=campaign_totals[k];q['gross']+=l['gross'];q['fees']+=l['fees'];q['fees_known'] &= l['fees_known']
    return {'ok':not errors,'error':'; '.join(errors[:8]),'legs':list(legs.values()),'totals':[dict(category=k[0],currency=k[1],gross=v['gross'],net=v['gross']-v['fees'] if v['fees_known'] else None) for k,v in totals.items()], 'campaign_totals':[dict(campaign_id=k[0],currency=k[1],category=k[2],gross=v['gross'],net=v['gross']-v['fees'] if v['fees_known'] else None) for k,v in campaign_totals.items()]}

def hedge_candidate(option,average,of,odme,ladder,strikes,quote):
    """Rank/average/barrier candidate only; caller must verify coverage & compatible contract specs."""
    opt=up(option);avg=num(average);expected='SHORT' if opt=='CE' else 'LONG' if opt=='PE' else ''
    fail=lambda why:dict(status='WAIT',reason=why)
    if not expected or avg is None or avg<=0:return fail('Actual underlying average/side missing.')
    exp=direction(odme.get('expansion_direction'));sev=up(odme.get('expansion_risk'));od=direction(odme.get('direction'))
    if sev not in {'LOW','WATCH','ELEVATED','HIGH'} or (sev in {'ELEVATED','HIGH'} and not exp):return fail('Expansion evidence unresolved.')
    if sev in {'ELEVATED','HIGH'} and exp==flip(expected):return dict(status='AVOID',reason='Adverse HIGH/ELEVATED expansion.')
    votes=int(direction(of)==expected)+int(od==expected)
    if not votes:return fail('No alignment for sold hedge.')
    rank=1 if votes==2 else 2;groups=ladder.get('above' if opt=='CE' else 'below') or []
    if not ladder.get('level_rank_reliable') or len(groups)<rank:return fail('Verified rank map unavailable.')
    bound=num(groups[rank-1].get('far'))
    if bound is None:return fail('Verified rank far boundary missing.')
    ss=sorted({v for x in strikes if (v:=num(x)) is not None and v>0},reverse=opt=='PE')
    for k in ss:
        if not ((k>bound and k>=avg) if opt=='CE' else (k<bound and k<=avg)):continue
        barrier=any(set(g.get('sources') or [])&{'FP','DEFENDER','CHALLENGER'} and num(g.get('far')) is not None and (k>num(g['far']) if opt=='CE' else k<num(g['far'])) for g in groups)
        if not barrier:continue
        q=quote(opt,k)
        if q and num(q.get('premium')) is not None and num(q['premium'])>0:return dict(status='CANDIDATE',option_type=opt,rank=rank,boundary=bound,strike=k,quote=q,average=avg,reason='Rank, actual average and structural barrier pass; verify matched quantity, exact contract, costs and settlement before execution.')
    return fail('No listed qualifying strike beyond rank and on/OTM of actual average with valid quote and independent barrier.')
