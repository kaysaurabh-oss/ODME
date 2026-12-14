"""Read-only analysis handoff; not a scan worker, trading rule or order API."""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timezone
from urllib.parse import urlencode

# Same 16-column transport schema; new prompt/policy identity.
VERSION = 'SB_GPT_COMMENTARY_20261214_V8_R1'
# Separate UI cache revision; keep the 16-column Sheet transport schema unchanged.
PROMPT_REVISION = VERSION + '_SB2_CENTRAL_HOLD_AUDIT_R1'
from superbrain_sb2 import POLICY, HOLD_REVISION, BUILD as SB8_BUILD
LEGACY_JOURNEY = 'SB_JOURNEY_20261206_V3'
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
    if packet.get('_scan_failed') or not packet.get('_gpt_scan_id') or not packet.get('_gpt_completed_at') or packet.get('superbrain_build')!=SB8_BUILD:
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
    # READY means evidence transport is ready, never that a trade is authorised.
    status='READY' if edge_live and mt['live'] and (odme_live or not option_enabled) and context.get('exposure_verified') is True and (context.get('execution_ledger') or {}).get('ok') is True else 'REVIEW_ONLY'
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
    # Exact validated SB2 STATE is in edge_context_json. Optional Liquidity remains
    # in TV_TEST_CURRENT, linked by source/TF/bar; never use legacy EDGE there.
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
    return (
        f'SuperBrain — Get Commentary for {symbol}. Exact SB_GPT_SCAN receipt ID: {scan_id}; '
        f'market scan ID: {ctx.get("market_scan_id")}; completed UTC: {completed}; '
        f'expiry: {expiry or "EDGE-only"}; ODME scan UTC: {odme_at or "not verified"}; '
        f'EDGE live: {edge_live}; ODME live: {odme_live}; receipt status: {status}; '
        f'rulebook at scan: {rulebook}; handoff protocol: {protocol}. '
        'First read the CURRENT SUPERBRAIN_RULES tab of ODME_Angel_Memory '
        '(https://docs.google.com/spreadsheets/d/14kiqCPXDI_K33HZV8b1-wYvoStqNx9JvXGHibNY77SA/edit#gid=1904567890). '
        'It is the sole authoritative trading and presentation policy; verify RULEBOOK_VERSION, LOCKED status and applicable in-row metadata. '
        'The version at scan is not a substitute for the current Sheet. If policy or receipt compatibility cannot be verified, '
        'withhold affected live authorisation and continue supported review under the verified current rules. '
        'Read the exact receipt in SB_GPT_SCAN and independently validate identity, instrument, expiry, timestamps, session, '
        'latest complete confirmed required-execution-TF SB2_CURRENT STATE, its raw_json and stable state_packet_key, same-bar Pine Major Trend/origins, and matching current ODME/Angel data where applicable. '
        'SB2_CURRENT and SB2_FP_EVENTS are the only current EDGE authorities; never use legacy TV_TEST_CURRENT EDGE, old app setup or stale memory. '
        'Consume centrally published zone grades from SB8_HOLD_CURRENT (SB8_HOLD_R1) and the exact receipt central_hold context; no independent hold calculation. '
        'Verify the current zone key, role, native TF, bounds, FP Bias, phase, origin state, OF direction, version and packet/bar identity. '
        'Accept a grade one immediately preceding completed same-execution-TF candle behind the current EDGE state only under DATA_AUTHORITY scan-only tolerance: same session, unchanged qualifying zone and evidence, no intervening RUN, breach, zone event, incompatible TF, or unverified history gap. '
        'Label lag when material; otherwise unavailable grade is UNRESOLVED, not a reconstructed grade. No stale receipt or multiple-candle extrapolation. A verified current publication may supersede the receipt grade only after matching latest EDGE state and revalidating receipt freshness, current actual exposure and ODME. '
        'Use SB8_HOLD_HISTORY and validated SB2_INBOX/SB2_DELIVERY packets for comparable historical observations only; do not use raw unaccepted packets as current market truth. Read matching-expiry ODME snapshots as required. '
        'Follow current rules for immediate execution FP versus canonical native-TF barriers, OF-led actual price progress and conditional subsequent destinations. '
        'Renko remains a manually checked execution condition under current locked ST rules: state what alignment and stop method the user must verify; never require an app/GPT input or assume a Renko signal. Keep the HIGH verified liquidity sweep/reclaim exception. Read relevant verified Liquidity evidence when needed. '
        'Read actual open campaigns from superbrain_memory and SB_EXECUTION_LEDGER and evaluate existing exposure before new risk. '
        'Apply the current Sheet universal and HARD_GATE rules first, then only applicable independent branches. '
        'The app is an evidence transport, not analytical or trading authority. READY is not a trade approval; '
        'legacy app fields and compatibility tags are not policy. Never infer explicit directional expansion from a score or tilt. '
        'When the current locked rules support independent expansion bands, read the explicit ODME upside_expansion_band and downside_expansion_band; never substitute the retired aggregate score. '
        'Use the exact current locked commentary presentation (MARKET_STORY, PRICE_JOURNEY, PRICE_MAP, ACTION_PRESENTATION, GPT_EVENT_RISK): '
        'Market Story; Expected Price Journey (Most Likely, Counterattack); Price Map; '
        'Campaign Management Action (conditional under the rules); New Recommended Actions (Structural, Non-Arrival, Scalping as applicable); '
        'ODME Commentary (options-enabled only, directional bias and expansion only); Event Risk. '
        'Be concise and natural; follow the Sheet for all eligibility, omissions, freshness, evidence and risk requirements. '
        'MANDATORY VERDICT AUDIT: On EVERY user-initiated scan commentary, including no-trade, blocked, incomplete and closed-session verdicts, '
        'and on each material reassessment, append an immutable thesis/verdict snapshot to SB_GPT_VERDICT_AUDIT in ODME_Angel_Memory '
        '(https://docs.google.com/spreadsheets/d/14kiqCPXDI_K33HZV8b1-wYvoStqNx9JvXGHibNY77SA/edit#gid=173624115) '
        'under the current locked PRICE_JOURNEY audit protocol AUDIT_PROTOCOL_20261209_R1. '
        'Save the exact final user-visible Most Likely and Counterattack (alternate route) paragraphs and complete My trader\'s view (independent trader call), '
        'including the separate campaign trader view when applicable, verbatim in the existing most_likely, counterattack and trader_view fields. '
        'Include the required provenance, exact receipt/market scan ID, current rulebook version, verified EDGE bar/TF/price, expiry, '
        'evidence status and actual UTC recording time; leave unavailable fields unverified, never invent them. '
        'Reuse an identical verified verdict rather than duplicate it; append a new row for a material change, never overwrite historical verdicts. '
        'Read back the saved row including all three verbatim text fields before reporting success. '
        'After Event Risk append the required audit saved or failure footer. This is explicit authorisation for commentary audit only, '
        'not permission to record trades or execute actions; no additional confirmation is required. Follow the current Sheet audit protocol. '
        'No invented data, no manual Major Trend or Renko input, no automatic orders, trade/action recordings, stop changes or monitoring. Record actual trade changes only on explicit user instruction. '
        'If evidence is missing or stale, state material limitations and withhold only affected authorisation as the rules require.'
    )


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
