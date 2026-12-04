"""Campaign-plan contract shared with Level 2 v3.9. No trading or network calls."""
from __future__ import annotations
from datetime import datetime, timezone
import math
import json

POLICY = 'GPT_CAMPAIGN_PLAN_ALERTS_20261204_V1'


def number(value):
    if isinstance(value, bool): return None
    try:
        n=float(str(value).replace(',','').strip())
        return n if math.isfinite(n) else None
    except (TypeError, ValueError): return None


def positive(value):
    n=number(value)
    return n if n is not None and n>0 else None


def direction(value):
    d=str(value or '').upper().strip()
    return 'LONG' if d in ('LONG','BULLISH','BUY','SHORT_PE') else 'SHORT' if d in ('SHORT','BEARISH','SELL','SHORT_CE') else ''


def exposure_direction(side, contract):
    side=str(side or '').upper(); contract=str(contract or '').upper()
    if side not in ('BUY','SELL') or contract not in ('CE','PE','FUT','CASH','OTHER'): return ''
    return 'LONG' if (side=='SELL' if contract=='PE' else side=='BUY') else 'SHORT'


def obj(v):
    if isinstance(v, dict): return v
    try:
        x=json.loads(v or '{}'); return x if isinstance(x,dict) else {}
    except (TypeError, ValueError): return {}


def ms(v):
    if isinstance(v,bool): return None
    n=number(v)
    if n is not None: return int(n if n>=1e11 else n*1000) if n>0 else None
    try:
        dt=datetime.fromisoformat(str(v).replace('Z','+00:00'))
        return int(dt.timestamp()*1000) if dt.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError): return None


def now_iso(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def fp_identity(zone, tf=None):
    z=zone or {}
    zid=str(z.get('zone_id') or z.get('zoneId') or '').strip()
    side=str(z.get('side') or '').upper()
    low=positive(z.get('low')); high=positive(z.get('high')); t=positive(z.get('tf') or tf)
    if not zid or side not in ('DEMAND','SUPPLY') or None in (low, high, t) or low>=high:
        raise ValueError('Exact FP identity, side, timeframe and full bounds are required.')
    return {'zone_id':zid,'side':side,'tf':t,'low':low,'high':high}


def build_plan(kind, direct, sl, target, *, protective_fp=None, target_source='', target_fp=None,
               stamp=None, old=None, entry=None, price=None, confirmed=False, renko_state=None,
               event_source='', allow_reconcile=False):
    if not confirmed: raise ValueError('Explicit user confirmation of the executed campaign/changed levels is required.')
    kind=str(kind or '').upper(); direct=direction(direct); sl=positive(sl); target=positive(target)
    if kind not in ('STRUCTURAL','TACTICAL') or not direct: raise ValueError('Select Structural/Tactical and the underlying direction.')
    if sl is None or target is None or (sl>=target if direct=='LONG' else sl<=target): raise ValueError('Enter valid underlying SL and target in the correct directional order.')
    if not str(target_source or '').strip(): raise ValueError('Target source/reason is required.')
    stamp=stamp or now_iso()
    if ms(stamp) is None: raise ValueError('Confirmation timestamp is invalid.')
    q={'trade_type':kind,'direction':direct,'sl':sl,'target':target,'sl_revision':1,'target_revision':1,
       'sl_locked_at':stamp,'target_locked_at':stamp,'confirmed_by_user':True,
       'sl_source':'FP' if kind=='STRUCTURAL' else 'RENKO','target_source':str(target_source).strip()}
    if kind=='STRUCTURAL':
        f=fp_identity(protective_fp); t=fp_identity(target_fp)
        if direct=='LONG' and (f['side']!='DEMAND' or f['low']!=sl or t['side']!='SUPPLY' or t['low']!=target):
            raise ValueError('LONG: SL must be Demand FP distal; target must be Supply FP proximal.')
        if direct=='SHORT' and (f['side']!='SUPPLY' or f['high']!=sl or t['side']!='DEMAND' or t['high']!=target):
            raise ValueError('SHORT: SL must be Supply FP distal; target must be Demand FP proximal.')
        if not str(event_source or '').strip(): raise ValueError('Record the verified structural event/continuation evidence and confirmation source.')
        q.update(protective_fp=f,target_fp=t,event_source=str(event_source).strip(),confirmation_basis='EXACT_FP_RUN_OR_TWO_ADJACENT_SAME_TF_CLOSES')
    else:
        required='BUY' if direct=='LONG' else 'SELL'
        if (not old or sl!=old['sl']) and str(renko_state or '').upper()!=required:
            raise ValueError('Explicit same-direction Renko state is required for tactical recording.')
        q.update(renko_state=required,confirmation_basis='OBSERVED_UNDERLYING_TOUCH')
    if old:
        if old['trade_type']!=kind or old['direction']!=direct: raise ValueError('Do not reclassify or reverse an existing campaign.')
        if (sl<old['sl'] if direct=='LONG' else sl>old['sl']): raise ValueError('Stop widening is prohibited.')
        if sl==old['sl'] and q.get('protective_fp')!=old.get('protective_fp'): raise ValueError('Do not silently replace FP identity at unchanged SL.')
        if target==old['target'] and old.get('target_fp') and q.get('target_fp')!=old.get('target_fp'): raise ValueError('Do not replace target identity at unchanged target.')
        for key in ('sl','target'):
            change=q[key]!=old[key]
            q[key+'_revision']=int(old[key+'_revision'])+int(change)
            q[key+'_locked_at']=stamp if change else old[key+'_locked_at']
        if sl==old['sl'] and kind=='STRUCTURAL': q['event_source']=old.get('event_source') or q['event_source']
    e=positive(entry); p=positive(price)
    if not old and not allow_reconcile and e is not None and not (sl<e<target if direct=='LONG' else target<e<sl):
        raise ValueError('Initial entry reference must lie between SL and target.')
    if p is not None and (not old or sl!=old['sl']) and not (sl<p if direct=='LONG' else sl>p):
        raise ValueError('New stop must be on the protective side of the verified current price.')
    if p is not None and (not old or target!=old['target']) and not (p<target if direct=='LONG' else p>target):
        raise ValueError('New target must be ahead of the verified current price.')
    return q


def read_plan(trade):
    """Validate exact alert contract; no historical rank/price fallback."""
    q=obj(trade.get('metadata_json')).get('campaign_plan')
    if not isinstance(q,dict) or q.get('confirmed_by_user') is not True: return None
    d=direction(q.get('direction')); kind=q.get('trade_type'); sl=positive(q.get('sl')); t=positive(q.get('target'))
    if kind not in ('STRUCTURAL','TACTICAL') or not d or d!=direction(trade.get('direction')) or None in (sl,t): return None
    if sl!=positive(trade.get('invalidation')) or t!=positive(trade.get('target')) or (sl>=t if d=='LONG' else sl<=t):return None
    for k in ('sl','target'):
        r=positive(q.get(k+'_revision')); at=ms(q.get(k+'_locked_at'))
        if r is None or not r.is_integer() or at is None or at>ms(now_iso()): return None
    if kind=='STRUCTURAL':
        try: f=fp_identity(q.get('protective_fp'))
        except ValueError: return None
        if (d=='LONG' and (f['side']!='DEMAND' or sl!=f['low'])) or (d=='SHORT' and (f['side']!='SUPPLY' or sl!=f['high'])):return None
    return dict(q,direction=d,sl=sl,target=t)


def evaluate_plan(plan, row, hurdles=(), tape=(), *, live=False):
    """Observed-close evaluation mirrors Level 2 v3.9. Never infer intrabar touch."""
    p=positive(row.get('close')); tm=ms(row.get('bar_time')); tf=positive(row.get('tf'))
    if not live or None in (p,tm,tf): return {'action':'REVIEW','reason':'No verified live EDGE close.'}
    d=plan['direction']; sl=plan['sl']; target=plan['target']; locked=ms(plan['sl_locked_at']); tl=ms(plan['target_locked_at'])
    if tm<=locked: return {'action':'REVIEW','reason':'Await a confirmed EDGE observation after SL confirmation.'}
    bad=lambda x:x<sl if d=='LONG' else x>sl
    if plan['trade_type']=='TACTICAL' and (p<=sl if d=='LONG' else p>=sl):return {'action':'EXIT','reason':'Locked tactical underlying Renko SL reached on observed EDGE close.'}
    if plan['trade_type']=='STRUCTURAL' and bad(p):
        f=plan['protective_fp']; confirmed=False
        if tf==number(f['tf']):
            for z in hurdles:
                try: same=fp_identity(z,tf)==fp_identity(f)
                except ValueError: same=False
                event=ms(z.get('event_time') or z.get('eventTime'))
                pending=str(z.get('breach_pending',z.get('breachPending',''))).upper() in ('TRUE','1','YES')
                state=str(z.get('context') or z.get('context_state') or z.get('contextState') or '').upper()
                if same and str(z.get('status','')).upper()=='RUN' and str(z.get('event_type') or z.get('eventType') or '').upper()=='RUN_CONFIRMED' and event and locked<event<=tm and not pending and state not in ('BREACH_PENDING','WAITING_CONFIRM'):
                    confirmed=True;break
            if not confirmed:
                for c in tape:
                    if c.get('synthetic') or str(c.get('source') or '').upper() not in ('','EDGE'):continue
                    prev=positive(c.get('close')); at=ms(c.get('bar_ms') or c.get('bar_time'))
                    if prev is not None and at and locked<at and tm-at==tf*60000 and number(c.get('tf'))==tf and bad(prev):confirmed=True;break
        return {'action':'EXIT' if confirmed else 'EXIT REVIEW','reason':'Confirmed exact structural FP invalidation.' if confirmed else 'Locked FP boundary crossed; verify exact RUN or two adjacent confirmed closes on recorded TF.'}
    if tm>tl and (p>=target if d=='LONG' else p<=target):return {'action':'REVIEW','reason':'Locked underlying target reached — review profit booking or verified continuation/trailing. No automatic extension.'}
    return {'action':'HOLD','reason':'Locked underlying SL not invalidated on the observed EDGE close; target not reached.'}
