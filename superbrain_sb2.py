"""V8 scan adapter. Read source-owned SB2 STATE and central hold publication.
No Pine, ODME or hold-score recalculation, automatic trading or legacy EDGE fallback.
"""
from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any
from superbrain_market_sessions import market_of, _as_dt, _periods, IST

import pandas as pd

POLICY = 'SB_SUPERBRAIN_20261214_V8_ALERTS_R1'
HOLD_REVISION = 'SB8_HOLD_R1'
BUILD = 'SB8_APP_20261214_R1'
FEED = '5.0_FP_ROUTER'
EDGE_BUILD = '8.1.1_TRANSPORT'
BIAS = {-2:'STRONG_BEARISH', -1:'BEARISH', 0:'NEUTRAL', 1:'BULLISH', 2:'STRONG_BULLISH'}
STATE_COLUMNS = ['instrument','tv_ticker','updated_at','route_bar_ms','required_tf','route_state','state_tf','state_bar_ms','state_close','exec_fp_bias','exec_fp_bias_code','macro','defender_tf','challenger_tf','delivery_status','history_status','state_packet_key','raw_json','route_packet_key','router_snapshot_time']
HOLD_COLUMNS = ['instrument','rulebook_version','engine_revision','state_packet_key','state_bar_ms','exec_tf','grades_json','observation_json','published_at']
EVENT_COLUMNS = ['event_key','instrument','tf','zone_key','event_time','event_type','sources','conflict']
VALID_STATES = {'ACTIVE_FRESH','FRESH','ACTIVE','TESTED','TOUCHED','TOUCHED_REDUCED','DEFENDED','REDUCED','UNTOUCHED'}
QUALIFIED_GRADES = {'HIGH','MODERATE','LOW'}


def _s(v):
    return '' if v is None else str(v).strip()


def _n(v):
    try:
        if v in (None,'') or isinstance(v,bool): return None
        n=float(v)
        return n if math.isfinite(n) else None
    except (TypeError,ValueError,OverflowError): return None


def _ms(v):
    n=_n(v)
    return int(n) if n is not None and n.is_integer() and n>=10**12 else None


def _tf(v):
    s=_s(v).upper()
    if s in {'D','W'}: return s
    n=_n(s)
    return str(int(n)) if n is not None and n.is_integer() and n>0 else ''


def _truth(v): return v is True or _s(v).upper() in {'TRUE','1','YES'}


def _obj(v):
    try: return json.loads(v) if isinstance(v,str) else v
    except (TypeError,ValueError): return None


def _bias(name, code):
    n=_n(code)
    return int(n) if n in BIAS and BIAS[n]==name else None


def _rows(values, headers=None):
    if not values or len(set(values[0]))!=len(values[0]):
        raise ValueError('Missing or ambiguous Sheet header')
    h=list(values[0])
    if headers is not None and h!=headers:
        raise ValueError('Unexpected source schema: '+','.join(h))
    return [dict(zip(h,list(row)+['']*max(0,len(h)-len(row)))) for row in values[1:] if any(_s(x) for x in row)]


def _batch(store, ranges):
    result=store.sheet.values_batch_get(ranges).get('valueRanges') or []
    if len(result)!=len(ranges): raise RuntimeError('Incomplete Sheets response')
    return [r.get('values') or [] for r in result]


def _one(rows,symbol):
    a=[r for r in rows if _s(r.get('instrument')).upper()==symbol]
    if len(a)!=1: raise ValueError('Missing or duplicate source row for '+symbol)
    return a[0]


def build_instrument_map(store):
    """Use published SB2 instruments only; retain exact-match ODME settings."""
    state,settings,odme=_batch(store,["'SB2_CURRENT'!A1:G", "'instrument_settings'!A1:I", "'odme_snapshots'!D2:D"])
    current=_rows(state,STATE_COLUMNS[:7]); settings_rows=_rows(settings)
    conf={_s(r['instrument']).upper():r for r in settings_rows if _s(r.get('instrument'))}
    if len(conf)!=len([r for r in settings_rows if _s(r.get('instrument'))]):
        raise ValueError('Duplicate instrument settings')
    if len({_s(r['instrument']).upper() for r in current})!=len(current):
        raise ValueError('Duplicate SB2 instrument rows')
    seen={_s(r[0]).upper() for r in odme if r and _s(r[0])}
    out=[]
    for r in current:
        inst=_s(r['instrument']).upper()
        if not inst: continue
        c=conf.get(inst,{})
        expiry=_s(c.get('selected_expiry'))
        enabled=bool(_truth(c.get('active')) and _truth(c.get('scan_enabled')) and expiry)
        out.append(dict(instrument=inst,tv_sources='EDGE',tv_tfs=_s(r.get('required_tf')),
                        odme_snapshot_match=inst in seen,odme_scan_enabled=enabled,
                        selected_expiry=expiry,mode_hint='TV + ODME' if enabled else 'TV only'))
    return pd.DataFrame(out,columns=['instrument','tv_sources','tv_tfs','odme_snapshot_match','odme_scan_enabled','selected_expiry','mode_hint']).drop_duplicates('instrument').sort_values('instrument').reset_index(drop=True)


def validate_state(row, symbol):
    """Validate source identity, completeness and route authority; no new signal."""
    p=_obj(row.get('raw_json'))
    if not isinstance(p,dict): raise ValueError('SB2 raw STATE missing')
    tf=_tf(row.get('state_tf')); bar=_ms(row.get('state_bar_ms')); ticker=_s(row.get('tv_ticker'))
    if not tf.isdigit() or bar is None: raise ValueError('Invalid execution TF or bar')
    key='|'.join((symbol,ticker,tf,str(bar),FEED,EDGE_BUILD))
    raw_inst=_s(p.get('instrument')).upper()
    # Exact canonical instrument or the source continuous-contract alias accepted by V18.
    alias=re.fullmatch(re.escape(symbol)+r'\d+!',raw_inst)
    bias=_bias(p.get('exec_fp_bias'),p.get('exec_fp_bias_code'))
    snap=_ms(p.get('router_snapshot_time'))
    checks=[
        _s(row.get('instrument')).upper()==symbol, raw_inst==symbol or alias is not None,
        p.get('schema_version')=='SB2',p.get('source')=='EDGE',p.get('event_type')=='STATE',
        p.get('edge_build')==EDGE_BUILD,p.get('edge_feed_version')==FEED,
        row.get('route_state')=='ACTIVE',row.get('delivery_status')=='COMPLETE',
        p.get('edge_tracking_state')=='ACTIVE', _tf(row.get('required_tf'))==tf,
        _tf(p.get('tf'))==tf,_tf(p.get('exec_tf'))==tf,_tf(p.get('edge_required_exec_tf'))==tf,
        _ms(p.get('bar_time'))==bar, _ms(row.get('route_bar_ms'))==bar,
        _n(p.get('close'))==_n(row.get('state_close')) and (_n(p.get('close')) or 0)>0,
        p.get('tv_ticker')==ticker, row.get('state_packet_key')==key, row.get('route_packet_key')==key,
        p.get('all_router_sources_ready') is True,p.get('exec_ready') is True,
        snap is not None and snap<=bar and snap==_ms(row.get('router_snapshot_time')),
        bias is not None and bias==_bias(row.get('exec_fp_bias'),row.get('exec_fp_bias_code')),
        _ms(p.get('exec_structural_bar_time'))==bar,
        isinstance(p.get('fp_hurdle_book'),dict),isinstance(p.get('edge_router_map'),list),
        isinstance(p.get('structural_candles'),dict),
    ]
    if not all(checks): raise ValueError('SB2 STATE incomplete, conflicting, or required-TF handoff pending')
    if not isinstance(p['fp_hurdle_book'].get('hurdles'),list): raise ValueError('FP hurdle book missing')
    hierarchy=p.get('hierarchy'); nodes=p['edge_router_map']
    if not isinstance(hierarchy,list) or any(not isinstance(n,dict) for n in nodes) or [_tf(n.get('tf')) for n in nodes]!=[_tf(t) for t in hierarchy]:
        raise ValueError('SB2 Router hierarchy mismatch')
    for n in nodes:
        stamp=_ms(n.get('source_bar_time'))
        if n.get('ready') is not True or _bias(n.get('fp_bias'),n.get('fp_bias_code')) is None or stamp is None or stamp>bar: raise ValueError('SB2 Router source not ready')
    return p


def zones_for(p):
    out=[]
    for z in p['fp_hurdle_book'].get('hurdles',[]):
        if isinstance(z,dict) and z.get('structurally_eligible') is True and _tf(z.get('tf'))==_tf(p.get('tf')):
            out.append(dict(z,role='EXECUTION'))
    for role in ('defender','challenger'):
        z=p.get(role+'_zone')
        if isinstance(z,dict) and p.get(role+'_state')=='ACTIVE' and _tf(z.get('tf'))==_tf(p.get(role+'_tf')) and z.get('side')==p.get(role+'_side'):
            out.append(dict(z,role=role.upper()))
    return out


def _native_bias(p,z):
    if z['role']=='EXECUTION': return _bias(p.get('exec_fp_bias'),p.get('exec_fp_bias_code'))
    n=[n for n in p['edge_router_map'] if _tf(n.get('tf'))==_tf(z.get('tf'))]
    if len(n)!=1 or n[0].get('ready') is not True: return None
    return _bias(n[0].get('fp_bias'),n[0].get('fp_bias_code'))


def _phase(p,z):
    low,high=_n(p.get('low')),_n(p.get('high'))
    lo,hi=_n(z.get('low')),_n(z.get('high'))
    hit=all(n is not None for n in (low,high,lo,hi)) and low<=hi and high>=lo
    event=_ms(z.get('event_time'))==_ms(p.get('bar_time')) and _s(z.get('event_type')).startswith('DEFENCE_')
    return 'INTERACTION' if hit or z.get('interacting') is True or event else 'PRE_ARRIVAL'


def _trend_state(p):
    b,a=p.get('bull_origin_protected'),p.get('bear_origin_protected')
    if type(b) is not bool or type(a) is not bool: return None
    expected={ (True,False):('BULLISH','Bull protected',1), (False,True):('BEARISH','Bear protected',-1), (True,True):('SIDEWAYS','Both protected',0), (False,False):('SIDEWAYS','Neither protected',0)}[(b,a)]
    if (p.get('major_trend'),p.get('major_trend_reason'))!=expected[:2] or _tf(p.get('major_trend_tf'))!=_tf(p.get('tf')) or _ms(p.get('major_trend_bar_time'))!=_ms(p.get('bar_time')):return None
    for side,protected in [('bull',b),('bear',a)]:
        state=p.get(side+'_origin_status')
        if state not in ('Protected','Breached','Not formed') or (state=='Protected')!=protected:return None
    return (expected[2],b,a)


def _of_direction(p):
    s=_s(p.get('exec_of'))
    if s=='NEUTRAL': return 0
    if s in {'MILD_BULLISH','BULLISH','STRONG_BULLISH'}: return 1
    if s in {'MILD_BEARISH','BEARISH','STRONG_BEARISH'}: return -1
    return None


def same_session_pair(symbol, prior, bar):
    """Do not bridge a closed interval or a session boundary with one-bar tolerance."""
    market=market_of(symbol)
    if market=='CRYPTO': return True
    a,b=_as_dt(prior),_as_dt(bar)
    if market=='UNKNOWN' or a is None or b is None: return False
    a,b=a.astimezone(IST),b.astimezone(IST)
    if a.date()!=b.date(): return False
    midnight=a.replace(hour=0,minute=0,second=0,microsecond=0)
    return any(midnight+timedelta(minutes=start)<a<b<=midnight+timedelta(minutes=end)
               for start,end in _periods(market,a.date()))


def match_grades(row,p,hold,events):
    """Only validate published scores/grades, never compute them.
    At scan time a one-completed-candle lag is allowed if still structurally
    comparable. Exact event-time defence Telegram enrichment is unchanged.
    """
    bar=_ms(p.get('bar_time')); tf=_tf(p.get('tf')); symbol=row['instrument']
    out={'rulebook_version':POLICY,'engine_revision':HOLD_REVISION,'edge_state_packet_key':row['state_packet_key'],'edge_bar_ms':bar,'grade_state_packet_key':None,'grade_bar_ms':None,'lag_candles':None,'grade_status':'UNRESOLVED','grades':[], 'reason':''}
    current=zones_for(p)
    def fail(reason):
        out['reason']=reason
        out['grades']=[dict(zone_key=z.get('zone_key'),role=z['role'],tf=_tf(z.get('tf')),side=z.get('side'),low=z.get('low'),high=z.get('high'),grade='UNRESOLVED',reason=reason) for z in current]
        return out
    if not isinstance(hold,dict): return fail('CENTRAL_GRADE_NOT_PUBLISHED')
    if hold.get('instrument')!=symbol or hold.get('rulebook_version')!=POLICY or hold.get('engine_revision')!=HOLD_REVISION or _tf(hold.get('exec_tf'))!=tf:
        return fail('CENTRAL_GRADE_IDENTITY_OR_VERSION_MISMATCH')
    prior=_ms(hold.get('state_bar_ms'))
    if prior is None or bar is None or not tf.isdigit(): return fail('CENTRAL_GRADE_BAR_UNVERIFIED')
    lag=bar-prior
    if lag not in (0,int(tf)*60000): return fail('CENTRAL_GRADE_MORE_THAN_ONE_CANDLE_OR_FUTURE')
    if lag and not same_session_pair(symbol,prior,bar): return fail('CENTRAL_GRADE_SESSION_BOUNDARY')
    key='|'.join((symbol,row['tv_ticker'],tf,str(prior),FEED,EDGE_BUILD))
    if hold.get('state_packet_key')!=key: return fail('CENTRAL_GRADE_PACKET_KEY_MISMATCH')
    grades=_obj(hold.get('grades_json')); obs=_obj(hold.get('observation_json'))
    if not isinstance(grades,list) or any(not isinstance(g,dict) for g in grades) or not isinstance(obs,dict) or _ms(obs.get('ms'))!=prior or _tf(obs.get('tf'))!=tf:
        return fail('CENTRAL_GRADE_PAYLOAD_INVALID')
    if not isinstance(events,list): return fail('EVENT_LEDGER_UNVERIFIED')
    out.update(grade_state_packet_key=key,grade_bar_ms=prior,lag_candles=int(bool(lag)),published_at=hold.get('published_at'))
    history_flags=_s(row.get('history_status'))
    lag_history_bad=history_flags not in {'BASELINE_ONLY','BASELINE_PLUS_BOUNDED_REPLAY','CONTIGUOUS','COMPLETE','CONTIGUOUS_OBSERVED'}
    for z in current:
        keyz=z.get('zone_key'); role=z['role']; side=z.get('side'); ztf=_tf(z.get('tf'))
        base=dict(zone_key=keyz,role=role,side=side,tf=ztf,low=z.get('low'),high=z.get('high'),phase=_phase(p,z),grade='UNRESOLVED')
        matching=[g for g in grades if g.get('zone_key')==keyz and g.get('role')==role]
        related=[e for e in events if e.get('instrument')==symbol and e.get('zone_key')==keyz and (_ms(e.get('event_time')) or 0)<=bar]
        if any(_truth(e.get('conflict')) for e in related): reason='CONFLICTING_ZONE_EVENT'
        elif any(e.get('event_type')=='RUN_CONFIRMED' and not _truth(e.get('conflict')) for e in related) or z.get('status')=='RUN':
            out['grades'].append(dict(base,grade='INVALIDATED',reason='CONFIRMED_RUN')); continue
        elif z.get('breach_pending') is True or z.get('status') not in VALID_STATES: reason='PENDING_BREACH_OR_UNVERIFIED_ZONE'
        elif len(matching)!=1: reason='NO_EXACT_ZONE_GRADE'
        else:
            g=matching[0]; n=_native_bias(p,z)
            if g.get('grade')=='INVALIDATED':
                out['grades'].append(dict(base,grade='INVALIDATED',reason=g.get('reason') or 'CENTRAL_INVALIDATION'));continue
            if g.get('grade') not in QUALIFIED_GRADES: reason=g.get('reason') or 'CENTRAL_GRADE_UNRESOLVED'
            elif _tf(g.get('tf'))!=ztf or g.get('side')!=side or _n(g.get('low'))!=_n(z.get('low')) or _n(g.get('high'))!=_n(z.get('high')): reason='ZONE_GEOMETRY_CHANGED'
            elif n is None or _n(g.get('fp_bias_code'))!=n: reason='NATIVE_FP_BIAS_CHANGED_OR_UNVERIFIED'
            elif g.get('phase')!=base['phase']: reason='ZONE_INTERACTION_PHASE_CHANGED'
            elif lag and lag_history_bad: reason='UNVERIFIED_INTERVENING_EVENT_HISTORY'
            elif _trend_state(p)!=(obs.get('trend'),obs.get('bull'),obs.get('bear')): reason='MAJOR_TREND_OR_ORIGIN_CHANGED'
            elif lag and any((_ms(p.get(side+'_origin_time')) or 0)>prior for side in ('bull','bear')): reason='NEW_ORIGIN_SINCE_GRADE'
            elif _of_direction(p) is None or not isinstance(obs.get('of'),dict) or _of_direction(p)!=obs['of'].get('dir'): reason='OF_DIRECTION_CHANGED_OR_UNVERIFIED'
            elif lag and (any(prior<(_ms(e.get('event_time')) or 0)<=bar for e in related) or prior<(_ms(z.get('event_time')) or 0)<=bar): reason='INTERVENING_ZONE_EVENT'
            else:
                # Consume published qualitative grade; do not recalculate from points.
                out['grades'].append(dict(g,grade_bar_ms=prior,edge_bar_ms=bar,lag_candles=int(bool(lag)),grade_source='SB8_HOLD_CURRENT'));continue
        out['grades'].append(dict(base,reason=reason))
    available=sum(g.get('grade') in QUALIFIED_GRADES for g in out['grades'])
    out['grade_status']=('EXACT' if not lag else 'ONE_CANDLE_LAG') if available else 'UNRESOLVED'
    if available<len(current): out['reason']='Some or all current zones lack a usable published grade.'
    if not current: out['reason']='No verified eligible current zone to grade.'
    return out


def read_scan_evidence(store,symbol):
    state,hold,event,opt=_batch(store,["'SB2_CURRENT'!A1:T","'SB8_HOLD_CURRENT'!A1:I","'SB2_FP_EVENTS'!A1:H","'TV_TEST_CURRENT'!A1:KK"])
    # Optional sources are explicitly not a fallback EDGE path.
    optional=[r for r in _rows(opt) if _s(r.get('instrument')).upper()==symbol and _s(r.get('source')).upper()=='LIQUIDITY']
    try:
        row=_one(_rows(state,STATE_COLUMNS),symbol);p=validate_state(row,symbol)
    except (ValueError,KeyError,TypeError) as exc:
        return {'tv_rows':pd.DataFrame(optional),'sb2_state':{},'hold_context':{'grade_status':'UNRESOLVED','grades':[],'reason':str(exc)},'edge_error':str(exc),'event_index':[]}
    try: h=_one(_rows(hold,HOLD_COLUMNS),symbol)
    except (ValueError,KeyError,TypeError): h=None
    try: e=[x for x in _rows(event,EVENT_COLUMNS) if x.get('instrument')==symbol]
    except (ValueError,KeyError,TypeError): e=None
    grade=match_grades(row,p,h,e)
    edge=dict({k:v for k,v in p.items() if not isinstance(v,(dict,list))},instrument=symbol,source='EDGE',tf=_tf(row['state_tf']),raw_json=row['raw_json'],state_packet_key=row['state_packet_key'],delivery_status=row['delivery_status'],history_status=row['history_status'])
    # A small, explicitly bounded source event index; full authoritative ledger remains in Sheets.
    recent=sorted((x for x in e or [] if (_ms(x.get('event_time')) or 0)<=p['bar_time']),key=lambda x:_ms(x.get('event_time')) or 0)[-40:]
    return {'tv_rows':pd.DataFrame([edge]+optional).fillna(''),'sb2_state':{k:v for k,v in row.items() if k!='raw_json'},'hold_context':grade,'edge_error':'','event_index':recent,'event_index_bounded':True,'event_ledger_read_verified':e is not None}


def prepare_superbrain_scan(store,instrument):
    """Preserve the existing user-initiated ODME scan, then read newest EDGE."""
    from angel_connector import AngelConnector,load_angel_credentials
    from scan_service import run_odme_scan
    symbol=_s(instrument).upper()
    mapping=build_instrument_map(store)
    match=mapping[mapping['instrument'].eq(symbol)]
    if len(match)!=1: raise ValueError(symbol+' has no unique active SB2 instrument')
    map_row=match.iloc[0].to_dict()
    out={};odme_live=False;odme_error='';latest={}
    try:
        trades=store.list_superbrain_trades(instrument=symbol,open_only=True)
        actual=trades.fillna('').to_dict('records');exposure_ok=True;exposure_error=''
    except Exception as exc: actual=[];exposure_ok=False;exposure_error=type(exc).__name__+': '+str(exc)
    if map_row['odme_scan_enabled']:
        try:
            angel=AngelConnector(load_angel_credentials());angel.login_automatic();master=angel.load_instrument_master()
            out=run_odme_scan(store,angel,master,symbol,map_row['selected_expiry'],save_only_if_changed=True);odme_live=True
        except Exception as exc: odme_error=f'{type(exc).__name__}: {exc}'
        # The existing run_odme_scan uses the exact-expiry saved anchor. Historical
        # snapshots are read independently by GPT; never substitute them for the live chain.
    evidence=read_scan_evidence(store,symbol)
    return dict(evidence,instrument=symbol,mode='TV + ODME' if odme_live else 'TV only',mapping=map_row,
                odme_live=odme_live,odme_error=odme_error,odme_outcome=out,latest_odme=latest,
                open_trades=actual,exposure_verified=exposure_ok,exposure_error=exposure_error,
                analysis={},memory={},setup_rows=[],setup_error='',tv_sources=sorted(set(evidence['tv_rows'].get('source',[]))),
                _sj_market_scan_id='SB8SCAN-'+uuid.uuid4().hex,superbrain_build=BUILD)

