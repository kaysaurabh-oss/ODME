"""Read-only analysis handoff; not a scan worker, trading rule or order API."""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timezone
from urllib.parse import urlencode

VERSION = 'SB_GPT_COMMENTARY_20261206_V3'
POLICY = 'SB_JOURNEY_20261206_V3'
CORE = 'SB_EDGE_ODME_20261022_V2'
TAB = 'SB_GPT_SCAN'
HEADERS = ['scan_id','instrument','completed_at_utc','rulebook_version','commentary_version',
           'expiry','edge_live','odme_live','odme_scan_at_utc','status','edge_context_json',
           'tv_rows_json','odme_json','entry_matrix_json','campaign_json','context_json']
MAX_CELL = 45000


def _plain(x):
    if x is None or isinstance(x, (str, bool, int)):
        return x
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _plain(v) for k,v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    if isinstance(x, (date, datetime)):
        return x.isoformat()
    if type(x).__name__ in {'NAType','NaTType'}:
        return None
    if hasattr(x, 'item'):
        return _plain(x.item())
    raise TypeError('Unsupported handoff evidence type: '+type(x).__name__)


def json_cell(value):
    s=json.dumps(_plain(value),ensure_ascii=False,allow_nan=False,separators=(',',':'))
    if len(s)>MAX_CELL:
        raise ValueError('Handoff evidence exceeds safe Sheet cell size; no incomplete receipt published.')
    return s


# Additive transport revision; V3 receipt schema and effective trading rules stay compatible.
MAJOR_TREND_REVISION = 'SB_GPT_PINE_MAJOR_TREND_20261207_R4'
MS_FIELDS = ('major_trend','major_trend_tf','major_trend_reason','major_trend_bar_time',
             'bull_origin_price','bull_origin_time','bull_origin_kind','bull_origin_status','bull_origin_protected',
             'bear_origin_price','bear_origin_time','bear_origin_kind','bear_origin_status','bear_origin_protected')


def _tf_key(v):
    s=str(v or '').strip().upper()
    if s.endswith('M'):s=s[:-1]
    try:
        n=float(s)
        return str(int(n)) if math.isfinite(n) and n.is_integer() and n>0 else ''
    except (ValueError,TypeError):return ''


def _positive(v):
    try:
        if isinstance(v,bool):return None
        n=float(v)
        return n if math.isfinite(n) and n>0 else None
    except (ValueError,TypeError,OverflowError):return None


def extract_major_trend(packet, edge, *, edge_live=False):
    """Read Pine output only; never derive trend from price, OF or a manual selection.

    `verified` is integrity/identity of a timestamped observation, not live permission.
    `live` additionally requires the existing EDGE live gate and a current bar.
    """
    def fail(reason):
        return dict(source='EDGE_PINE',revision=MAJOR_TREND_REVISION,verified=False,
                    live=False,trend=None,tf=None,observed_at=None,fields={},reason=reason)
    row=edge.get('row') or {}; tf=_tf_key(row.get('tf')); req=_tf_key(row.get('edge_required_exec_tf') or row.get('exec_tf'))
    instrument=str(packet.get('instrument') or '').strip().upper()
    if (not instrument or str(row.get('instrument') or '').strip().upper()!=instrument or
        str(row.get('source') or '').strip().upper()!='EDGE' or not tf or tf!=req or
        tf!=_tf_key(edge.get('exec_tf')) or str(row.get('edge_tracking_state') or '').strip().upper()!='ACTIVE'):
        return fail('No authoritative same-TF ACTIVE EDGE row.')
    bar=_positive(row.get('bar_time'))
    if bar is None or bar<1e12 or not bar.is_integer():return fail('Invalid EDGE candle time.')
    # A newer control/STATE row must not be hidden by an older ACTIVE row.
    tv=packet.get('tv_rows'); tv=tv.to_dict('records') if hasattr(tv,'to_dict') else (tv or [])
    for other in tv:
        if not isinstance(other,dict) or str(other.get('source') or '').strip().upper()!='EDGE' or str(other.get('instrument') or '').strip().upper()!=instrument:continue
        stamp=_positive(other.get('bar_time')); otf=_tf_key(other.get('tf')); oreq=_tf_key(other.get('edge_required_exec_tf') or other.get('exec_tf'))
        if stamp and (stamp>bar or (stamp==bar and oreq and oreq!=tf)):
            return fail('Newer or conflicting EDGE timeframe state; current authority unresolved.')
    try:
        raw=row.get('raw_json'); raw=json.loads(raw) if isinstance(raw,str) else raw
    except (ValueError,TypeError):return fail('EDGE raw_json is invalid.')
    if not isinstance(raw,dict) or any(k not in raw for k in MS_FIELDS):return fail('Major Trend fields missing from EDGE; fresh feed required.')
    fields={k:raw[k] for k in MS_FIELDS}
    trend=fields['major_trend']; stamp=_positive(fields['major_trend_bar_time'])
    if trend not in ('BULLISH','BEARISH','SIDEWAYS') or _tf_key(fields['major_trend_tf'])!=tf or stamp!=bar:
        return fail('Major Trend TF, candle or classification mismatch.')
    for side in ('bull','bear'):
        prefix=side+'_origin_'; price=fields[prefix+'price']; time=fields[prefix+'time']; kind=fields[prefix+'kind']; status=fields[prefix+'status']; protected=fields[prefix+'protected']
        if type(protected) is not bool or status not in ('Protected','Breached','Not formed') or protected!=(status=='Protected'):
            return fail('Inconsistent '+side+' origin protection.')
        if status=='Not formed':
            if price is not None or time is not None:return fail('Unformed '+side+' origin has a level or timestamp.')
        else:
            origin_time=_positive(time)
            if _positive(price) is None or origin_time is None or origin_time<1e12 or not origin_time.is_integer() or origin_time>bar or kind not in ('Original','Continuation'):
                return fail('Invalid '+side+' origin level, timestamp or classification.')
    bull=fields['bull_origin_protected']; bear=fields['bear_origin_protected']
    # Integrity check only: do not create a trend when Pine output is absent.
    consistency={ (True,False):('BULLISH','Bull protected'),(False,True):('BEARISH','Bear protected'),
                  (True,True):('SIDEWAYS','Both protected'),(False,False):('SIDEWAYS','Neither protected') }
    if (trend,fields['major_trend_reason'])!=consistency[(bull,bear)]:return fail('Pine trend and origin status disagree.')
    try:
        observed=datetime.fromtimestamp(bar/1000,timezone.utc)
        completed=datetime.fromisoformat(str(packet.get('_gpt_completed_at') or '').replace('Z','+00:00'))
        age=(completed-observed).total_seconds()
        if age<0:return fail('Major Trend candle is later than the scan.')
    except (ValueError,TypeError,OverflowError,OSError):return fail('Invalid scan/candle timestamp.')
    current=bool(edge_live and not packet.get('_scan_failed') and age<=int(tf)*60+90)
    return dict(source='EDGE_PINE',revision=MAJOR_TREND_REVISION,verified=True,live=current,
                trend=trend,tf=tf,observed_at=observed.isoformat(),fields=fields,
                reason=fields['major_trend_reason'] if current else 'Historical/non-live observation: '+fields['major_trend_reason'])


def build_row(packet, *, rulebook_version, edge, edge_live, odme_summary, assessment,
              level_map, entries, campaigns, context, strikes):
    """Preserve exact scan identity, actual live ODME result even if not persisted.

    An incomplete ODME scan is marked blocked, without asserting old saved positioning.
    """
    if packet.get('_scan_failed') or not packet.get('_gpt_scan_id') or not packet.get('_gpt_completed_at'):
        raise ValueError('No successful scan receipt.')
    if rulebook_version!=POLICY or context.get('effective_rulebook_version')!=POLICY or context.get('core_compatibility_version')!=CORE:
        raise ValueError('Wrong effective or compatibility policy version.')
    symbol=str(packet.get('instrument') or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9_:-]+',symbol):
        raise ValueError('Invalid instrument')
    mapping=packet.get('mapping') or {}
    option_enabled=bool(mapping.get('odme_scan_enabled'))
    expiry=str(mapping.get('selected_expiry') or '') if option_enabled else ''
    outcome=packet.get('odme_outcome') or {}
    meta=outcome.get('meta') or {}
    live=outcome.get('result') or {}
    notes=str(meta.get('notes') or '')
    unfetched=re.search(r'\bunfetched=(\d+)\b',notes)
    odme_time=str(meta.get('ts') or live.get('ts') or '') if option_enabled else ''
    odme_live=bool(option_enabled and packet.get('odme_live') and odme_time and expiry
                   and str(meta.get('expiry') or '')==expiry
                   and str(meta.get('instrument') or '').upper()==symbol
                   and int(outcome.get('usable') or 0)>=10 and int(outcome.get('contracts') or 0)>0
                   and float(outcome.get('future_ltp') or 0)>0
                   and unfetched is not None and int(unfetched.group(1))==0
                   and not live.get('error') and strikes)
    session=context.get('session') or {}
    edge_live=bool(edge_live and session.get('is_open') is True)
    mt=extract_major_trend(packet,edge,edge_live=edge_live)
    # A caller-supplied manual trend must never override the same-candle Pine result.
    context=dict(context,trend=mt['trend'],trend_tf=mt['tf'],trend_observed_at=mt['observed_at'],
                 trend_source=mt['source'],trend_verified=mt['verified'],trend_live=mt['live'],
                 major_trend_revision=MAJOR_TREND_REVISION,major_trend_evidence=mt)
    status='READY' if edge_live and mt['live'] and (odme_live or not option_enabled) else 'REVIEW_ONLY'
    # No stale summary masquerading as current ODME; carry actual partial results
    # explicitly labelled as unverified when the original scan returned them.
    odme={'verified':odme_live,'scan_meta':meta if option_enabled else {},
          'usable_oi_count':outcome.get('usable'),'contracts':outcome.get('contracts'),
          'unfetched_count':int(unfetched.group(1)) if unfetched else None,
          'saved_changed_snapshot':bool(outcome.get('saved')),'positioning_changed':bool(outcome.get('changed')),
          'summary':odme_summary if option_enabled and packet.get('odme_live') else {},
          'assessment':assessment if odme_live else {},'listed_strikes':strikes if odme_live else [],
          'error':('ODME unavailable or incomplete; no live options authorisation.' if option_enabled and not odme_live else '')}
    tv=packet.get('tv_rows')
    tv=tv.to_dict('records') if hasattr(tv,'to_dict') else (tv or [])
    # The exact authoritative raw EDGE book is in edge_context_json. All other
    # current typed rows remain available in TV_TEST_CURRENT, linked by TF/bar.
    # Avoid duplicating huge raw payloads in this single-cell index.
    tv_index=[{k:r.get(k) for k in ('instrument','source','tf','bar_time','updated_at','close','exec_of','exec_of_score','edge_required_exec_tf','edge_tracking_state')} for r in tv if isinstance(r,dict)]
    ctx=dict(context,option_enabled=option_enabled,level_map=level_map,
             selected_expiry=expiry,scan_mode=packet.get('mode'),
             setup_error=bool(packet.get('setup_error')),superbrain_build=packet.get('superbrain_build'))
    return [str(packet['_gpt_scan_id']),symbol,str(packet['_gpt_completed_at']),rulebook_version,VERSION,
            expiry,str(bool(edge_live)).upper(),str(odme_live).upper(),odme_time,status,
            json_cell(edge),json_cell(tv_index),json_cell(odme),json_cell(entries),json_cell(campaigns),json_cell(ctx)]


def prompt_for(row):
    scan_id,symbol,completed,rulebook,protocol,expiry,edge_live,odme_live,odme_at,status=row[:10]
    ctx=json.loads(row[15])
    return (f'SuperBrain journey scan {symbol}. Exact app receipt ID: {scan_id}; market scan {ctx.get("market_scan_id")}; completed UTC: {completed}; '
            f'expiry: {expiry or "EDGE-only"}; ODME scan UTC: {odme_at or "not verified"}; effective rulebook: {rulebook}; commentary protocol: {protocol}; receipt: {status}. '
            f'Major Trend: {ctx.get("trend") or "UNVERIFIED"}; EDGE execution TF: {ctx.get("trend_tf") or "unverified"}; Pine candle UTC: {ctx.get("trend_observed_at") or "unverified"}; trend live: {ctx.get("trend_live") is True}; source revision: {ctx.get("major_trend_revision")}. '
            'Major Trend and both origin states come only from the verified same-candle required-TF EDGE raw_json. Revalidate the latest complete authoritative EDGE packet; do not ask for or reuse a manual Trend. If unavailable, stale or mismatched, withhold Trend-dependent authorisation and continue unaffected campaign risk review. A closed-session origin is historical only. '
            'Read current ODME_Angel_Memory SUPERBRAIN_RULES and SB_RULE_METADATA; verify effective policy S34 and core compatibility S2, exact SB_GPT_SCAN receipt, latest required-TF EDGE, ODME freshness if applicable, actual SB_EXECUTION_LEDGER and legacy campaigns. '
            'Review exposure first; independently judge both destinations, using nearest relevant FP or active destination-side Defender/Challenger Location when FP is absent; give exact bounds/TF, travel and expected reaction, rate arrival and reaction separately LOW/MODERATE/HIGH, use exact locked Structural Bias / Most Likely / Alternate Route / Why This View / Event Risk / Next Action Recommendation headings. Integrate material ODME positioning, POC/value area/walls and directional expansion into Why This View; integrate ODME-specific trade rationale into Next Action Recommendation. No separate GPT ODME or campaign management heading. Review each actual campaign first within Next Action Recommendation: structural accumulation/hold/reduce/exit via user Renko, eligible covered hedge sell/hold/roll/close with verified strike/expiry/rank and risk, then optional gated long/short scalping preference with strict user-managed SL. Omit irrelevant/NA branches. Use concise natural prose; no price ladder or intermediate Location levels: assess those internally for travel and reaction. Retrieve and explain verified current relevant news/events and forthcoming catalysts as before; if not verified say so. '
            'Structural cash/futures only via user-managed Renko; prefer continuing accumulation on aligned Renko signals while the verified confirmed origin, compatible Trend and structural journey survive; no fresh FP event, elapsed-bar, large-decline, distance-travelled or distant-target veto; do not request Renko state or SL for journey commentary. Covered L1/L2 hedges only with actual average, coverage and adverse expansion gates. Optional strict-SL Scalper only under GPT_SCALPING. '
            'App is scan/evidence only, not forecast authority. No standalone options, tactical Renko, invented prices, auto scans, orders or recording unless explicitly requested.')


def publish(store,row):
    """One append-only receipt, RAW cells. Never modify other worksheets."""
    if len(row)!=len(HEADERS):
        raise ValueError('Wrong handoff column count')
    ws=store.sheet.worksheet(TAB)
    if list(ws.row_values(1))!=HEADERS:
        raise ValueError('SB_GPT_SCAN schema mismatch')
    # Idempotent retries after uncertain API responses; no full historical payload read.
    if str(row[0]) in ws.col_values(1):
        raise ValueError('Scan ID already exists; rescan rather than re-publishing an ambiguous receipt.')
    result=ws.append_row(row,value_input_option='RAW',insert_data_option='INSERT_ROWS',table_range='A1:P')
    if int((result.get('updates') or {}).get('updatedRows') or 0)!=1:
        raise RuntimeError('Sheet did not confirm one written receipt')
    return prompt_for(row)


def chatgpt_url(prompt):
    return 'https://chatgpt.com/?'+urlencode({'q':prompt})


def recent_receipt(completed_at, *, now=None, max_minutes=5):
    try:
        t=datetime.fromisoformat(str(completed_at).replace('Z','+00:00'))
        age=((now or datetime.now(timezone.utc))-t).total_seconds()
        return 0 <= age <= max_minutes*60
    except (TypeError,ValueError):
        return False
