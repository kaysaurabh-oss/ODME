from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import uuid
import threading
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional, List

import pandas as pd
import superbrain_campaign_plan as _cp
import superbrain_journey_policy as _sj
from odme_expansion import expansion_view, expansion_known, expansion_text, adverse_expansion as _edge_adverse_expansion
import streamlit as st

from angel_connector import AngelConnector, AngelDataError, AngelSessionError, load_angel_credentials
from data_store import get_store, make_key, make_snapshot_id, parse_previous_summary, utc_now_iso
from odme_config import APP_NAME, REFRESH_INTERVAL_SECONDS, SUPPORTED_INSTRUMENTS
from odme_engine import analyze_odme, reconstruct_saved_result
from scan_service import run_odme_scan
from superbrain_edge_policy import (
    direction as _edge_direction,
    entry_matrix as _edge_entry_matrix, protection_broken as _edge_protection_broken,
    campaign_decision as _edge_campaign_decision, option_direction as _edge_option_direction,
    cash_entry_signal as _edge_cash_entry_signal, RULEBOOK_VERSION as _edge_policy_version,
)
from superbrain_sb2 import (
    build_instrument_map,
    prepare_superbrain_scan,
    BUILD as _sb8_build,
)
from superbrain_edge_memory import read_edge_tape, intelligent_bias
from superbrain_zone_forecast import read_level2_history
from superbrain_journey_monitor import JourneyJournal, enhance_outlook
from superbrain_gpt_handoff import build_row as _gpt_build_row, publish as _gpt_publish, chatgpt_url as _gpt_url, recent_receipt as _gpt_recent, extract_major_trend as _gpt_extract_major_trend, MAJOR_TREND_REVISION as _gpt_mt_revision, POLICY as _gpt_policy_version, PROMPT_REVISION as _gpt_prompt_revision, LEGACY_JOURNEY as _gpt_legacy_journey
from superbrain_intelligence_history import _mj_verified_live_odme
from superbrain_market_sessions import session_status, last_session_snapshot
from superbrain_intelligence_history import (
    read_optional_history,
    read_odme_snapshot_history, interpret_historical_context, formulate_market_outlook,
)

# The older journey and EDGE constants are transport/legacy compatibility only.
# The authoritative policy is the current SUPERBRAIN_RULES Sheet, verified below.
CORE_RULEBOOK_VERSION = _sj.CORE_VERSION
LEGACY_JOURNEY_VERSION = _sj.VERSION
RULEBOOK_VERSION = _gpt_policy_version


def _sb_rulebook_gate(store: Any) -> Dict[str, Any]:
    """Verify the current single-tab locked rulebook; never use a legacy policy as current V8."""
    if _edge_policy_version != CORE_RULEBOOK_VERSION or LEGACY_JOURNEY_VERSION != _gpt_legacy_journey:
        return {'ok':False,'reason':'Existing app evidence transport compatibility differs.'}
    try:
        rows=store.sheet.values_get("'SUPERBRAIN_RULES'!A1:Z201").get('values') or []
        if not rows:
            return {'ok':False,'reason':'Current rulebook is empty.'}
        header=rows[0]
        required=('Rule ID','Rule / Action','Status','RULEBOOK_VERSION','Priority','Applies To',
                  'Stage','Rule Type','Required Data','On Fail')
        if any(header.count(k)!=1 for k in required):
            return {'ok':False,'reason':'Current rulebook metadata columns are missing or ambiguous.'}
        idx={k:header.index(k) for k in required}
        def cell(row,k):
            i=idx[k];return str(row[i]).strip() if i<len(row) else ''
        rules=[r for r in rows[1:] if any(str(v).strip() for v in r)]
        ids=[cell(r,'Rule ID') for r in rules]
        versions={cell(r,'RULEBOOK_VERSION') for r in rules}
        mandatory={'VERSION_GATE','DATA_AUTHORITY','CAMPAIGN_RECORD','CAMPAIGN_RISK','GPT_PROTOCOL',
                   'MARKET_STORY','PRICE_JOURNEY','PRICE_MAP','ACTION_PRESENTATION','GPT_EVENT_RISK','ST_09'}
        # Preserve the verified 98-rule locked layout. Future versions require revalidation.
        ok=(len(rules)==98 and len(set(ids))==98 and mandatory.issubset(ids)
            and versions=={RULEBOOK_VERSION} and all(cell(r,'Status')=='LOCKED' for r in rules)
            and all(all(cell(r,k) for k in required) for r in rules))
        version=next(iter(versions)) if len(versions)==1 else 'UNVERIFIED'
        return {'ok':ok,'version':version,'state':'LOCKED' if ok else 'PAUSE',
                'reason':'' if ok else 'Current locked rulebook version, rule count or metadata does not match this handoff release.'}
    except Exception as exc:
        return {'ok':False,'reason':'Cannot verify current locked rulebook: '+type(exc).__name__}


st.set_page_config(page_title="ODME Angel", layout="wide")


@st.cache_data(ttl=12, show_spinner=False)
def _sb_screen_instrument_map() -> pd.DataFrame:
    """Display selector only; pressing Scan obtains fresh Sheet evidence."""
    return build_instrument_map(get_store())


@st.cache_data(ttl=12, show_spinner=False)
def _sb_screen_rulebook_gate() -> Dict[str, Any]:
    """Short-lived display cache; Scan always independently checks the live rulebook."""
    return _sb_rulebook_gate(get_store())


_SB_EXPIRY_CLEANUP_LOCK = threading.Lock()


@st.cache_resource(show_spinner=False)
def _angel_session_cache() -> Dict[str, Any]:
    """Process-level cache to survive Streamlit websocket/session resets while app process is alive.

    This does not survive Streamlit Cloud sleep/restart, but it reduces repeated TOTP prompts
    during normal reruns or temporary browser reconnects.
    """
    return {}


# =============================================================================
# Session / login
# =============================================================================


def init_session() -> None:
    defaults = {
        "logged_in": False,
        "angel": None,
        "master": None,
        "last_refresh_by_key": {},
        "last_result_by_key": {},
        "login_error": "",
        "angel_login_at": "",
        "public_superbrain_last": None,
    }
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)

    # Restore cached Angel session after a Streamlit websocket reset, if the
    # Python process is still alive. If Streamlit Cloud slept/restarted, cache
    # will be empty and a fresh TOTP login is unavoidable.
    if not st.session_state.get("logged_in"):
        cache = _angel_session_cache()
        if cache.get("angel") is not None and cache.get("master") is not None:
            st.session_state.logged_in = True
            st.session_state.angel = cache.get("angel")
            st.session_state.master = cache.get("master")
            st.session_state.angel_login_at = cache.get("angel_login_at", "")


def login_page() -> None:
    inject_css()
    st.title(APP_NAME)
    st.caption("ODME — Angel option-chain data and scan controls")
    render_public_odme()

    st.markdown("---")
    st.subheader("Angel login")
    st.info("Login is needed only to manage instruments, change expiries and scan settings, or manage history.")

    with st.form("login_form"):
        totp = st.text_input("Current Angel TOTP", type="password", max_chars=8)
        submitted = st.form_submit_button("Login")

    if submitted:
        try:
            creds = load_angel_credentials()
            angel = AngelConnector(creds)
            angel.login(totp)
            master = angel.load_instrument_master()
            st.session_state.logged_in = True
            st.session_state.angel = angel
            st.session_state.master = master
            st.session_state.angel_login_at = angel.login_time_utc or ""
            cache = _angel_session_cache()
            cache["angel"] = angel
            cache["master"] = master
            cache["angel_login_at"] = angel.login_time_utc or ""
            st.success("Angel login successful. Instrument master loaded. Login will be reused while the Streamlit process remains active.")
            st.rerun()
        except Exception as exc:
            st.session_state.login_error = str(exc)
            st.error(str(exc))


def _sb_json(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        x = json.loads(str(value or ""))
        return x if isinstance(x, dict) else {}
    except Exception:
        return {}


def _sb_list_json(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    try:
        x = json.loads(str(value or ""))
        return [y for y in x if isinstance(y, dict)] if isinstance(x, list) else []
    except Exception:
        return []


def _sb_fmt_time(value: Any) -> str:
    if value in (None, ""):
        return "—"
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            n = float(value)
            if n > 1e12:
                dt = datetime.fromtimestamp(n / 1000.0, tz=timezone.utc)
            elif n > 1e9:
                dt = datetime.fromtimestamp(n, tz=timezone.utc)
            else:
                return str(value)
        else:
            txt = str(value).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(txt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo("Asia/Singapore")).strftime("%d %b %H:%M")
    except Exception:
        return str(value)


def _sb_fmt_level(value: Any) -> str:
    try:
        n = float(value)
        if abs(n) >= 1000:
            return f"{n:,.0f}" if n.is_integer() else f"{n:,.2f}"
        return f"{n:.2f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value or "—")


def _sb_tv_close_dt(source: str, row: Dict[str, Any]) -> Optional[datetime]:
    """Normalize the four TradingView feeds to the confirmed candle-close time.

    EDGE/AURORA carry the confirmed close timestamp. STRUCTURE/LIQUIDITY carry
    Pine `time` (bar open), so add the source timeframe before comparing/displaying.
    """
    raw = row.get("bar_time") or row.get("updated_at") or ""
    if raw in (None, ""):
        return None
    try:
        if isinstance(raw, (int, float)) or str(raw).strip().isdigit():
            n = float(raw)
            dt = datetime.fromtimestamp(n / 1000.0 if n > 1e12 else n, tz=timezone.utc)
        else:
            txt = str(raw).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(txt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        if str(source or "").upper() in {"STRUCTURE", "LIQUIDITY"} and row.get("bar_time") not in (None, ""):
            try:
                mins = int(float(row.get("tf")))
            except Exception:
                mins = 0
            if mins > 0:
                dt = dt + timedelta(minutes=mins)
        return dt
    except Exception:
        return None


def _sb_tv_freshness(packet: Dict[str, Any]) -> List[str]:
    tv = packet.get("tv_rows")
    if tv is None or not isinstance(tv, pd.DataFrame) or tv.empty or "source" not in tv.columns:
        return []

    feeds = []
    for source in ["EDGE"]:
        g = tv[tv["source"].astype(str).str.upper().eq(source)]
        if g.empty:
            continue
        r = g.iloc[-1].to_dict()
        dt = _sb_tv_close_dt(source, r)
        tf = str(r.get("tf", "") or "")
        feeds.append((source, dt, tf))

    if not feeds:
        return []

    # There is now only one TV authority (EDGE), not four synchronized feeds.
    if len(feeds) == 1:
        source, dt, tf = feeds[0]
        stamp = dt.astimezone(ZoneInfo("Asia/Singapore")).strftime("%d %b %H:%M") if dt else "—"
        return [f"{source} {stamp}" + (f" · {tf}m" if tf else "")]

    # When the synchronized sources refer to the same confirmed candle, show one
    # authoritative TV timestamp instead of four visually different raw times.
    # Only expose per-feed timestamps when a real normalized mismatch exists.
    complete = len(feeds) == 4 and all(x[1] is not None for x in feeds)
    same_tf = len({x[2] for x in feeds if x[2]}) <= 1
    if complete and same_tf:
        dts = [x[1] for x in feeds if x[1] is not None]
        spread = (max(dts) - min(dts)).total_seconds()
        if spread <= 60:
            dt = max(dts)
            tf = next((x[2] for x in feeds if x[2]), "")
            stamp = dt.astimezone(ZoneInfo("Asia/Singapore")).strftime("%d %b %H:%M")
            return [f"TV data {stamp}" + (f" · {tf}m" if tf else "")]

    rows = []
    for source, dt, tf in feeds:
        stamp = dt.astimezone(ZoneInfo("Asia/Singapore")).strftime("%d %b %H:%M") if dt else "—"
        rows.append(f"{source} {stamp}" + (f" · {tf}m" if tf else ""))
    return ["TV mismatch — " + " | ".join(rows)]


def _sb_has_value(value: Any) -> bool:
    """True only for display-safe, non-empty ODME values.

    Live ODME results can include pandas Series/DataFrames (for example strike
    tables). Comparing those objects to []/{} asks pandas for a boolean truth
    value and raises the ambiguous-truth ValueError. The clean terminal only
    needs scalar/JSON-like summary values, so pandas table objects are skipped.
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (pd.Series, pd.DataFrame)):
        return False
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) > 0
    try:
        missing = pd.isna(value)
        if isinstance(missing, bool):
            return not missing
    except Exception:
        pass
    return True


def _sb_odme_data(packet: Dict[str, Any]) -> Dict[str, Any]:
    live = ((packet.get("odme_outcome") or {}).get("result") or {}) if packet.get("odme_live") else {}
    latest = packet.get("latest_odme") or {}
    evidence_odme = packet.get("memory", {}).get("analysis", {}).get("odme") if isinstance(packet.get("memory"), dict) else {}
    data = dict(latest)
    if isinstance(evidence_odme, dict):
        data.update({k: v for k, v in evidence_odme.items() if _sb_has_value(v)})
    if isinstance(live, dict):
        # Live ODME result contains raw tables as well as summary values.
        # Keep only display-safe values in the compact Level-3 terminal.
        for k, v in live.items():
            if _sb_has_value(v):
                data[k] = v
    return data


def _sb_first(data: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        v = data.get(key)
        if _sb_has_value(v):
            return v
    return ""


def _sb_comment_section(text: str, heading: str) -> str:
    if not text:
        return ""
    target = heading.lower() + ":"
    known = ["odme verdict:", "what changed:", "positioning:", "walls:", "ce action:", "pe action:", "final action:", "risk note:"]
    active = False
    out = []
    for raw in str(text).splitlines():
        line = raw.strip()
        low = line.lower()
        if low.startswith(target):
            active = True
            out.append(line.split(":", 1)[1].strip())
            continue
        if active and any(low.startswith(k) for k in known):
            break
        if active and line:
            out.append(line)
    return " ".join(x for x in out if x).strip()


def _sb_render_freshness(packet: Dict[str, Any]) -> None:
    odme = _sb_odme_data(packet)
    parts = _sb_tv_freshness(packet)
    odme_ts = _sb_first(odme, "ts", "generated_at")
    if odme_ts:
        expiry = str(_sb_first(odme, "expiry") or (packet.get("mapping") or {}).get("selected_expiry") or "")
        parts.append(f"ODME {_sb_fmt_time(odme_ts)}" + (f" · {expiry}" if expiry else ""))
    elif (packet.get("mapping") or {}).get("selected_expiry"):
        parts.append("ODME not refreshed")
    if parts:
        st.caption("  |  ".join(parts))


def _sb_render_odme(packet: Dict[str, Any]) -> None:
    odme = _sb_odme_data(packet)
    st.markdown("### Options / ODME")
    if not odme:
        st.write("No ODME snapshot is available for this instrument.")
        return
    tilt = str(_sb_first(odme, "odme_tilt", "tilt") or "—")
    poc = _sb_first(odme, "option_poc", "poc")
    ce_wall = _sb_first(odme, "active_ce_wall", "ce_wall")
    pe_wall = _sb_first(odme, "active_pe_wall", "pe_wall")
    safe_ce = _sb_first(odme, "safer_sell_ce", "safe_ce")
    safe_pe = _sb_first(odme, "safer_sell_pe", "safe_pe")
    va_low = _sb_first(odme, "value_area_low")
    va_high = _sb_first(odme, "value_area_high")
    st.write(f"**{tilt}**")
    assessment = _sb_odme_assessment(packet)
    direction = assessment.get("direction", "UNKNOWN")
    strength = assessment.get("strength", "NONE")
    control = assessment.get("control_quality", "UNKNOWN")
    expression = assessment.get("preferred_expression", "NONE")
    if direction in {"BULLISH", "BEARISH"}:
        support_text = f"{strength} SUPPORT" if strength in {"STRONG", "WEAK"} else "NO SUPPORT"
        directional_bits = [f"{direction} · {support_text}", f"{control} CONTROL"]
        if expression != "NONE":
            directional_bits.append(f"Preferred: {expression}")
        st.markdown("**Directional read:** " + " · ".join(directional_bits))
    elif direction == "NEUTRAL":
        st.markdown("**Directional read:** NEUTRAL · NO DIRECTIONAL SUPPORT")
    st.caption(expansion_text(assessment))
    level_bits = [f"POC {_sb_fmt_level(poc)}", f"CE wall {_sb_fmt_level(ce_wall)}", f"PE wall {_sb_fmt_level(pe_wall)}", f"Safer CE {_sb_fmt_level(safe_ce)}", f"Safer PE {_sb_fmt_level(safe_pe)}"]
    if va_low not in (None, "") and va_high not in (None, ""):
        level_bits.append(f"Value area {_sb_fmt_level(va_low)}–{_sb_fmt_level(va_high)}")
    st.caption("  |  ".join(level_bits))
    commentary = str(_sb_first(odme, "commentary") or "")
    final_action = str(_sb_first(odme, "final_action") or _sb_comment_section(commentary, "Final Action") or "").strip()
    ce_action = str(_sb_first(odme, "ce_action") or _sb_comment_section(commentary, "CE Action") or "").strip()
    pe_action = str(_sb_first(odme, "pe_action") or _sb_comment_section(commentary, "PE Action") or "").strip()
    if final_action:
        st.write(final_action)
    elif commentary:
        verdict = _sb_comment_section(commentary, "ODME Verdict")
        if verdict:
            st.write(verdict)
    small = []
    if ce_action:
        small.append(f"CE: {ce_action}")
    if pe_action:
        small.append(f"PE: {pe_action}")
    if small:
        st.caption("  |  ".join(small))


def _sb_setup_md(row: Dict[str, Any]) -> Dict[str, Any]:
    return _sb_json((row or {}).get("metadata_json", ""))


def _sb_superbrain_setup_df(store: Any, instrument: str = "") -> pd.DataFrame:
    """Read SETUP rows robustly without requiring a data_store.py upgrade.

    Some deployed storage baselines expose list_superbrain_trades() but not
    list_superbrain_setups(). The previous app swallowed that AttributeError and
    therefore displayed "No immediate setup" even while superbrain_memory held a
    live PENDING_ENTRY/BREAK_WATCH row. Prefer the public method when available,
    then fall back to the store's durable superbrain_memory dataframe loader.
    """
    df = None
    method = getattr(store, "list_superbrain_setups", None)
    if callable(method):
        try:
            df = method(instrument=instrument)
        except TypeError:
            try:
                df = method()
            except Exception:
                df = None
        except Exception:
            df = None

    if df is None:
        loader = getattr(store, "_load_superbrain_df", None)
        if callable(loader):
            try:
                df = loader()
            except Exception:
                df = None

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "record_type" in out.columns:
        out = out[out["record_type"].astype(str).str.upper().eq("SETUP")].copy()
    if instrument and "instrument" in out.columns:
        key = str(instrument).upper().strip()
        out = out[out["instrument"].astype(str).str.upper().str.strip().eq(key)].copy()
    return out.reset_index(drop=True)


def _sb_setup_for_trade(store: Any, trade: Dict[str, Any],
                        packet: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    md = _sb_json((trade or {}).get("metadata_json", ""))
    rid = str(md.get("parent_setup_id") or md.get("origin_setup_record_id") or "").strip()
    if not rid:
        return {}
    if packet is not None and 'setup_rows' in packet:
        df = pd.DataFrame(packet.get('setup_rows') or [])
    else:
        df = _sb_superbrain_setup_df(store, str(trade.get("instrument", "") or ""))
    if df.empty or "record_id" not in df.columns:
        return {}
    hit = df[df["record_id"].astype(str).eq(rid)]
    return hit.iloc[-1].to_dict() if not hit.empty else {}


def _sb_exposure_text(trade: Dict[str, Any]) -> str:
    legs = _sb_list_json(trade.get("legs_json", ""))
    labels = []
    for leg in legs:
        status = str(leg.get("status", "ACTIVE") or "ACTIVE").upper()
        if status not in {"ACTIVE", "OPEN", ""}:
            continue
        side = str(leg.get("side", "") or "").upper()
        opt = str(leg.get("option_type") or leg.get("option") or "").upper()
        strike = leg.get("strike")
        expiry = str(leg.get("expiry", "") or "")
        bits = [x for x in [side, _sb_fmt_level(strike) if strike not in (None, "") else "", opt, expiry] if x]
        if bits:
            labels.append(" ".join(bits))
    return " + ".join(labels) if labels else str(trade.get("strategy_type", "campaign") or "campaign")



def _sb_management_value(value: Any) -> Any:
    """Preserve user-entered contract fields while normalizing simple numerics."""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    try:
        n = float(s.replace(",", ""))
        return int(n) if n.is_integer() else n
    except Exception:
        return s


def _sb_leg_identifier(trade_id: str, leg: Dict[str, Any], index: int) -> str:
    existing = str((leg or {}).get("leg_id") or "").strip()
    if existing:
        return existing
    return f"{trade_id or 'TRADE'}-L{index + 1}"


def _sb_active_leg_rows(trade: Dict[str, Any]) -> List[Dict[str, Any]]:
    trade_id = str((trade or {}).get("trade_id") or (trade or {}).get("record_id") or "TRADE").strip()
    rows = []
    for idx, raw in enumerate(_sb_list_json((trade or {}).get("legs_json", ""))):
        leg = dict(raw)
        status = str(leg.get("status", "ACTIVE") or "ACTIVE").upper()
        if status not in {"ACTIVE", "OPEN", ""}:
            continue
        leg_id = _sb_leg_identifier(trade_id, leg, idx)
        side = str(leg.get("side", "") or "").upper()
        opt = str(leg.get("option_type") or leg.get("option") or leg.get("instrument_type") or "").upper()
        strike = leg.get("strike")
        expiry = str(leg.get("expiry", "") or "")
        qty = leg.get("quantity", leg.get("qty", leg.get("lots", leg.get("size", ""))))
        bits = [x for x in [
            side,
            _sb_fmt_level(strike) if strike not in (None, "") else "",
            opt,
            expiry,
            f"Qty {qty}" if qty not in (None, "") else "",
        ] if x]
        rows.append({
            "index": idx,
            "leg": leg,
            "leg_id": leg_id,
            "label": " ".join(bits) if bits else f"Leg {idx + 1}",
        })
    return rows


def _sb_management_recommendation(trade: Dict[str, Any], setup: Dict[str, Any], analysis: Dict[str, Any]) -> str:
    """Use a structured current-plan management instruction when the deployed reasoner exposes one."""
    plan = (analysis or {}).get("trade_plan") or {}
    same_trade = str(plan.get("trade_id", "") or "").strip() == str((trade or {}).get("trade_id", "") or "").strip()
    if same_trade:
        for key in (
            "management_action", "recommended_adjustment", "recommendation",
            "next_action", "management", "action"
        ):
            value = plan.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return _sb_campaign_management(trade, setup)


def _sb_record_management_adjustment(
    store: Any,
    packet: Dict[str, Any],
    trade: Dict[str, Any],
    action_code: str,
    selected_leg_index: Optional[int] = None,
    side: str = "",
    contract_type: str = "",
    strike: Any = "",
    expiry: str = "",
    quantity: Any = "",
    note: str = "",
    old_exit_premium: Any = "",
    new_entry_premium: Any = "",
    old_quote: Optional[Dict[str, Any]] = None,
    new_quote: Optional[Dict[str, Any]] = None,
    roll_direction: str = "",
    manual_price: Any = "",
) -> Dict[str, Any]:
    """Update the SAME active campaign after a user-confirmed management action.

    Old legs are retained with terminal leg statuses, while only current exposure
    remains ACTIVE/OPEN. This preserves campaign lineage and gives SuperBrain and
    the Level-2 monitor one authoritative current position.
    """
    if not trade:
        raise ValueError("Active campaign is missing.")

    trade_id = str(trade.get("trade_id") or "").strip()
    instrument = str(trade.get("instrument") or "").strip()
    if not trade_id or not instrument:
        raise ValueError("Active campaign is missing trade_id or instrument.")

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    legs = [dict(x) for x in _sb_list_json(trade.get("legs_json", ""))]

    # Stabilize leg identifiers without changing existing identifiers.
    for idx, leg in enumerate(legs):
        leg.setdefault("leg_id", _sb_leg_identifier(trade_id, leg, idx))

    active_indexes = [
        i for i, leg in enumerate(legs)
        if str(leg.get("status", "ACTIVE") or "ACTIVE").upper() in {"ACTIVE", "OPEN", ""}
    ]

    action = str(action_code or "").upper().strip()
    needs_existing = action in {"ROLL", "CLOSE", "RESIZE"}
    if needs_existing:
        if selected_leg_index is None or selected_leg_index not in active_indexes:
            raise ValueError("Select the active leg that you adjusted.")

    tmd = _sb_json(trade.get("metadata_json", ""))
    try:
        revision = int(float(tmd.get("management_revision") or 0)) + 1
    except Exception:
        revision = 1
    event_id = f"MGMT-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{revision}"
    event: Dict[str, Any] = {
        "event_id": event_id,
        "recorded_at": now,
        "trade_id": trade_id,
        "action": action,
        "note": str(note or "").strip(),
        "management_revision": revision,
        "price": ((packet or {}).get("analysis") or {}).get("price"),
        "scan_id": ((packet or {}).get("memory") or {}).get("scan_id")
                   or ((packet or {}).get("analysis") or {}).get("scan_id")
                   or "",
        "source": "USER_CONFIRMED_SUPERBRAIN",
    }

    for field, raw in [('Old exit premium', old_exit_premium), ('New entry premium', new_entry_premium),
                       ('Underlying price', manual_price)]:
        if raw not in ('', None) and (_sb_num(raw) is None or _sb_num(raw) <= 0):
            raise ValueError(f'{field} must be positive or blank.')
    if manual_price not in ('', None):
        event['price'] = float(_sb_num(manual_price))
        event['price_source'] = 'USER_EDITABLE_REFERENCE'

    if action == "ROLL":
        old_type=str((legs[selected_leg_index] or {}).get("option_type") or "").upper()
        new_type=str(contract_type or old_type).upper()
        if old_type not in ('CE','PE') or new_type!=old_type or str(legs[selected_leg_index].get('side') or '').upper()!='SELL':
            raise ValueError('Roll recording is limited to same-side sold option legs; record other executions separately.')
        if not _cp.positive(strike) or not _cp.positive(quantity) or not str(expiry or '').strip() or not _cp.positive(old_exit_premium) or not _cp.positive(new_entry_premium):
            raise ValueError('Actual replacement strike, expiry, quantity, closing and opening premium are required.')
        if str(side or legs[selected_leg_index].get('side') or '').upper() != str(legs[selected_leg_index].get('side') or '').upper():
            raise ValueError('A roll must retain the same BUY/SELL direction. Record a different position as a separate campaign.')
        if old_type in {"PE","CE"} and new_type != old_type:
            raise ValueError("Rolls must retain the original CE/PE side. Opposite-side positions require a new independent campaign.")
        old = legs[selected_leg_index]
        old_id = str(old.get("leg_id") or _sb_leg_identifier(trade_id, old, selected_leg_index))
        old_snapshot = {
            "leg_id": old_id,
            "side": old.get("side", ""),
            "option_type": old.get("option_type") or old.get("option") or old.get("instrument_type") or "",
            "strike": old.get("strike", ""),
            "expiry": old.get("expiry", ""),
            "quantity": old.get("quantity", old.get("qty", old.get("lots", old.get("size", "")))),
        }

        old["status"] = "ROLLED"
        old["closed_at"] = now
        old["management_event_id"] = event_id

        new_id = f"{trade_id}-M{revision}"
        # Previous fill belongs only to the previous leg; never inherit its premium.
        if _sb_num(old_exit_premium) is not None:
            old['exit_premium'] = float(_sb_num(old_exit_premium))
            old['exit_premium_source'] = 'USER_EDITABLE_MARKET_REFERENCE'
        new_leg = dict(old)
        for key in ('entry_premium','entry_premium_source','exit_premium','exit_premium_source',
                    'entry_price','entry_price_source','closed_at','close_reason',
                    'replaced_by_leg_id','rolled_to_leg_id'):
            new_leg.pop(key, None)
        for key in ("closed_at", "close_reason", "replaced_by_leg_id", "rolled_to_leg_id"):
            new_leg.pop(key, None)
        new_leg["leg_id"] = new_id
        new_leg["status"] = "ACTIVE"
        new_leg["opened_at"] = now
        new_leg['underlying_at_open'] = _sb_num(manual_price) if manual_price not in ('', None) else _sb_num(event.get('price'))
        new_leg['underlying_at_open_source'] = event.get('price_source') or 'EDGE_REFERENCE_AT_ROLL'
        new_leg["management_event_id"] = event_id
        new_leg["rolled_from_leg_id"] = old_id
        new_leg["side"] = str(side or old_snapshot["side"] or "").upper()
        new_leg["option_type"] = str(contract_type or old_snapshot["option_type"] or "").upper()
        if str(strike).strip():
            new_leg["strike"] = _sb_management_value(strike)
        if str(expiry or "").strip():
            new_leg["expiry"] = str(expiry).strip()
        if str(quantity).strip():
            new_leg["quantity"] = _sb_management_value(quantity)
        if _sb_num(new_entry_premium) is not None:
            new_leg['entry_premium'] = float(_sb_num(new_entry_premium))
            new_leg['entry_premium_source'] = 'USER_EDITABLE_MARKET_REFERENCE'
        old['rolled_to_leg_id'] = new_id
        legs.append(new_leg)
        event['roll_direction'] = roll_direction or ''
        event['old_exit_premium'] = old.get('exit_premium')
        event['new_entry_premium'] = new_leg.get('entry_premium')
        event['old_quote_reference'] = old_quote or {}
        event['new_quote_reference'] = new_quote or {}
        event['manual_override_review'] = 'PRICE_IS_REFERENCE_NOT_BROKER_EXECUTION'
        event['from_leg'] = old_snapshot
        # Classified campaigns keep their underlying plan unchanged through a roll.
        # Legacy protection remains historical; never synthesize a replacement map.
        check_leg = dict(old_snapshot)
        check_leg['expiry'] = new_leg.get('expiry')
        selection_check = _sb_roll_target_check(packet, check_leg, new_leg.get('strike'), roll_direction, trade=trade)
        event['roll_direction'] = selection_check.get('direction') or event.get('roll_direction') or ''
        event['recommendation_eligibility'] = {'eligible': selection_check.get('eligible'),
                                              'reason': selection_check.get('reason')}
        if not _cp.read_plan(trade):
            tmd['protection_state']='LEGACY_ROLL_RECONCILIATION_REQUIRED'
        if not selection_check.get('eligible'):
            tmd['manual_override_review']='EXECUTED_ROLL_NOT_RULE_APPROVED'
        tmd['active_option_entry_premium'] = new_leg.get('entry_premium')
        tmd['active_option_entry_premium_source'] = new_leg.get('entry_premium_source', 'NOT_AVAILABLE')
        event["to_leg"] = {
            "leg_id": new_id,
            "side": new_leg.get("side", ""),
            "option_type": new_leg.get("option_type", ""),
            "strike": new_leg.get("strike", ""),
            "expiry": new_leg.get("expiry", ""),
            "quantity": new_leg.get("quantity", new_leg.get("qty", new_leg.get("lots", new_leg.get("size", "")))),
        }

    elif action == "ADD":
        new_id = f"{trade_id}-M{revision}"
        new_leg = {
            "leg_id": new_id,
            "status": "ACTIVE",
            "opened_at": now,
            "management_event_id": event_id,
            "side": str(side or "").upper(),
            "option_type": str(contract_type or "").upper(),
            "strike": _sb_management_value(strike),
            "expiry": str(expiry or "").strip(),
            "quantity": _sb_management_value(quantity),
        }
        legs.append(new_leg)
        event["added_leg"] = dict(new_leg)

    elif action == "CLOSE":
        old = legs[selected_leg_index]
        old["status"] = "CLOSED"
        if _sb_num(old_exit_premium) is not None:
            old['exit_premium'] = float(_sb_num(old_exit_premium))
            old['exit_premium_source'] = 'USER_EDITABLE_MARKET_REFERENCE'
            event['old_exit_premium'] = old['exit_premium']
            event['old_quote_reference'] = old_quote or {}
        old["closed_at"] = now
        old["close_reason"] = str(note or "User-confirmed management close").strip()
        old["management_event_id"] = event_id
        event["closed_leg"] = {
            "leg_id": old.get("leg_id", ""),
            "side": old.get("side", ""),
            "option_type": old.get("option_type") or old.get("option") or "",
            "strike": old.get("strike", ""),
            "expiry": old.get("expiry", ""),
            "quantity": old.get("quantity", old.get("qty", old.get("lots", old.get("size", "")))),
        }

    elif action == "RESIZE":
        if not _cp.positive(quantity):
            raise ValueError("Enter the positive actual new size/quantity.")
        old = legs[selected_leg_index]
        previous_qty = old.get("quantity", old.get("qty", old.get("lots", old.get("size", ""))))
        old["quantity"] = _sb_management_value(quantity)
        old["management_event_id"] = event_id
        old["resized_at"] = now
        event["resized_leg"] = {
            "leg_id": old.get("leg_id", ""),
            "previous_quantity": previous_qty,
            "new_quantity": old.get("quantity", ""),
        }

    else:
        raise ValueError("Unknown management adjustment.")

    history = tmd.get("management_history")
    if not isinstance(history, list):
        history = []
    history.append(event)
    # Keep compact durable history; detailed prior legs remain in legs_json.
    history = history[-40:]

    tmd["management_revision"] = revision
    tmd["last_management_at"] = now
    tmd["last_management_action"] = action
    tmd["last_management_event_id"] = event_id
    tmd["management_history"] = history
    tmd["current_exposure_source"] = "USER_CONFIRMED"

    updated = dict(trade)
    remaining_active = [
        leg for leg in legs
        if str(leg.get("status", "ACTIVE") or "ACTIVE").upper() in {"ACTIVE", "OPEN", ""}
    ]
    if action == "CLOSE" and not remaining_active:
        updated["status"] = "CLOSED"
        updated["closed_at"] = now
        updated["close_reason"] = str(note or "All active legs closed by user-confirmed management action").strip()
    else:
        updated["status"] = "ACTIVE"
        updated["closed_at"] = ""
        updated["close_reason"] = ""
    updated["legs_json"] = json.dumps(legs, separators=(",", ":"), default=str)
    updated["metadata_json"] = json.dumps(tmd, separators=(",", ":"), default=str)

    return _sb_save_campaign_verified(store, updated, prior=trade)


def _sb_render_management_confirmation(
    store: Any,
    packet: Dict[str, Any],
    trade: Dict[str, Any],
    setup: Dict[str, Any],
    analysis: Dict[str, Any],
    final_decisions: Optional[List[Dict[str, Any]]] = None,
    companion_action: Optional[Dict[str, Any]] = None,
) -> None:
    """User confirmation layer for rolls/adds/closes/resizes on an active campaign."""
    trade_id = str(trade.get("trade_id") or trade.get("record_id") or "campaign").strip()
    active_legs = _sb_active_leg_rows(trade)
    # Every repeated campaign panel owns a stable, independent widget namespace.
    # JSON tuples avoid ambiguous concatenation of IDs and action/leg components.
    def widget_key(field, *parts):
        return "sb_mgmt:" + json.dumps([trade_id, field, *parts], separators=(",", ":"))
    decision_lines = [_sb_campaign_decision_line(x) for x in (final_decisions or [])]
    if companion_action:
        c_action = str(companion_action.get("action") or "WATCH").upper()
        c_opt = str(companion_action.get("option_type") or "").upper()
        c_rank = companion_action.get("rank")
        c_strike = companion_action.get("strike")
        if c_action == "ADD" and c_strike is not None:
            decision_lines.append(f"ADD / SELL {_sb_fmt_level(c_strike)} {c_opt} at L{c_rank}.")
        else:
            decision_lines.append(f"{c_action} {c_opt} at L{c_rank}.")
    recommendation = " ".join(decision_lines) if decision_lines else "No independently verified roll is recommended on this scan."

    with st.container():
        st.caption(
            "Record only an adjustment you actually executed. This updates the same campaign; "
            "it does not create a new trade."
        )
        if recommendation:
            st.write(f"**Current management context:** {recommendation}")
        st.caption(f"Current exposure: {_sb_exposure_text(trade)}")

        if not active_legs:
            st.info("No active management leg remains.")
            return
        # The existing campaign is same-direction only; separate opposite-side
        # opportunities must be confirmed as new setup-linked campaigns.
        action_labels = ['Close an active leg (actual execution only)']
        if any(str(x['leg'].get('option_type') or '').upper() in ('CE','PE') and str(x['leg'].get('side') or '').upper()=='SELL' for x in active_legs):
            action_labels.insert(0,'Roll / replace an active leg')
        action_labels.append('Resize an active leg (actual execution only)')
        action_label = st.selectbox("What did you do?", action_labels, key=widget_key("action"))
        action_map = {
            "Roll / replace an active leg": "ROLL",
            "Close an active leg (actual execution only)": "CLOSE",
            "Resize an active leg (actual execution only)": "RESIZE",
        }
        action_code = action_map[action_label]

        selected_leg = None
        selected_idx = None
        if action_code in {"ROLL", "CLOSE", "RESIZE"}:
            # The displayed contract description is not an identity: two lots
            # can have identical strike, expiry, side and size. Select by index.
            legs_by_index = {int(x["index"]): x for x in active_legs}
            labels = [x["label"] for x in active_legs]
            def leg_label(index):
                item = legs_by_index[index]
                return (f"{item['label']} · {item['leg_id']} (leg {index + 1})"
                        if labels.count(item['label']) > 1 else item['label'])
            selected_idx = st.selectbox(
                "Which active leg did you adjust?",
                list(legs_by_index),
                format_func=leg_label,
                key=widget_key("leg", action_code),
            )
            selected_leg = legs_by_index[selected_idx]

        base_leg = selected_leg["leg"] if selected_leg else {}
        leg_scope = (action_code, str(selected_leg['leg_id']), selected_idx) if selected_leg else (action_code,)
        def field_key(field):
            return widget_key(field, *leg_scope)
        suggestion = next((d for d in (final_decisions or [])
                           if str(d.get('leg_id')) == str(selected_leg.get('leg_id'))
                           and str(d.get('action') or '').upper() in {'ROLL IN','ROLL OUT'}
                           and d.get('target') is not None), {}) if selected_leg else {}
        suggested_direction = str(suggestion.get('action') or '').replace('ROLL ', '')
        suggested_target = suggestion.get('target')
        base_side = str(base_leg.get("side", "") or "SELL").upper()
        base_type = str(
            base_leg.get("option_type") or base_leg.get("option")
            or base_leg.get("instrument_type") or "CE"
        ).upper()
        side_options = list(dict.fromkeys([base_side, "SELL", "BUY"]))
        type_options = list(dict.fromkeys([base_type, "CE", "PE", "FUT", "CASH", "OTHER"]))

        with st.container():
            side = base_side
            contract_type = base_type
            strike = str(base_leg.get("strike", "") or "")
            expiry = str(base_leg.get("expiry", "") or "")
            quantity = str(
                base_leg.get("quantity", base_leg.get("qty", base_leg.get("lots", base_leg.get("size", ""))))
                or ""
            )

            if action_code == "ROLL":
                st.caption(f"Same-side {base_type} only. Suggested {suggested_direction or 'roll'}: {suggested_target if suggested_target is not None else 'none'}; all fields editable.")
                strike_key = field_key("strike")
                suggested_identity = (str(selected_leg['leg_id']), suggested_direction, str(suggested_target))
                if strike_key not in st.session_state or st.session_state.get(strike_key + '_suggestion') != suggested_identity:
                    st.session_state[strike_key + '_suggestion'] = suggested_identity
                    st.session_state[strike_key] = str(suggested_target) if suggested_target is not None else strike
                strike = st.text_input('Replacement strike (editable)', key=strike_key)
                expiry = st.text_input(
                    "Expiry",
                    value=expiry,
                    key=field_key("expiry"),
                )
                quantity = st.text_input(
                    "Size / quantity / lots",
                    value=quantity,
                    key=field_key("qty"),
                )
            elif action_code == "RESIZE":
                quantity = st.text_input(
                    "New size / quantity / lots",
                    value=quantity,
                    key=field_key("qty"),
                )

            old_quote = _sb_entry_quote(packet, base_type, base_leg.get('strike'), base_leg.get('expiry')) if action_code in {'ROLL','CLOSE'} else {}
            new_quote = _sb_entry_quote(packet, base_type, strike, expiry) if action_code == 'ROLL' else {}
            old_exit = ''
            new_entry = ''
            if action_code in {'ROLL', 'CLOSE'}:
                st.caption('Old leg close and replacement entry quotes are indicative ODME prices, not broker fills.')
                old_key = field_key("exit_premium")
                old_identity = (str(selected_leg['leg_id']),str(base_leg.get('expiry')),
                                str(old_quote.get('ask') or old_quote.get('premium') or ''))
                if old_key not in st.session_state or st.session_state.get(old_key + '_quote_identity') != old_identity:
                    st.session_state[old_key + '_quote_identity'] = old_identity
                    st.session_state[old_key] = str(old_quote.get('ask') or old_quote.get('premium') or '')
                old_exit = st.text_input('Old leg closing premium (editable)', key=old_key)
            if action_code == 'ROLL':
                new_key = field_key("entry_premium")
                new_identity = (str(strike), str(expiry), str(new_quote.get('bid') or new_quote.get('premium') or ''))
                if new_key not in st.session_state or st.session_state.get(new_key + '_quote_identity') != new_identity:
                    st.session_state[new_key + '_quote_identity'] = new_identity
                    st.session_state[new_key] = str(new_quote.get('bid') or new_quote.get('premium') or '')
                new_entry = st.text_input('Replacement entry premium (editable)', key=new_key)
                edited_leg = dict(base_leg)
                edited_leg['expiry'] = expiry
                selection = _sb_roll_target_check(packet, edited_leg, strike, trade=trade)
                if not selection.get('eligible'):
                    st.warning('Not rule-eligible: ' + str(selection.get('reason')) +
                               ' Recording an ACTUALLY EXECUTED override is permitted for audit, not approved as a proposed trade.')
                else:
                    st.caption('Replacement passes current listed strike and structure checks; verify the full directional plan, costs and fill before execution.')
            ref = _sb_reference_price(packet)
            actual_underlying = st.text_input('Underlying price at adjustment (editable)',
                value=str(ref.get('price') or ''), key=field_key("underlying"))
            note = st.text_input(
                "Adjustment note (optional)",
                value="",
                key=field_key("note"),
            )

            submitted = st.button(
                "I did this adjustment — update campaign",
                key=field_key("confirm"),
                type="primary",
                use_container_width=True,
            )

        if submitted:
            try:
                if action_code in {"ROLL", "ADD"} and str(contract_type).upper() in {"CE", "PE"} and not str(strike).strip():
                    raise ValueError("Enter the executed option strike.")

                updated_trade = _sb_record_management_adjustment(
                    store=store,
                    packet=packet,
                    trade=trade,
                    action_code=action_code,
                    selected_leg_index=selected_idx,
                    side=side,
                    contract_type=contract_type,
                    strike=strike,
                    expiry=expiry,
                    quantity=quantity,
                    note=note,
                    old_exit_premium=old_exit,
                    new_entry_premium=new_entry,
                    old_quote=old_quote,
                    new_quote=new_quote,
                    roll_direction=suggested_direction if suggestion and
                        str(strike).strip() == str(suggested_target) else '',
                    manual_price=actual_underlying,
                )

                # Refresh the visible packet immediately so the terminal shows the
                # new exposure without waiting for another scan.
                open_trades = []
                for item in (packet.get("open_trades") or []):
                    if str(item.get("trade_id", "") or "") == str(updated_trade.get("trade_id", "") or ""):
                        open_trades.append(updated_trade)
                    else:
                        open_trades.append(item)
                packet["open_trades"] = open_trades
                # A previously published receipt contains pre-adjustment exposure.
                packet['_gpt_campaign_changed'] = True
                st.session_state.public_superbrain_last = packet
                st.session_state["superbrain_notice"] = (
                    f"Management adjustment recorded for {updated_trade.get('trade_id', trade_id)}. "
                    "The campaign now uses the updated exposure; run the next SuperBrain scan for fresh management intelligence."
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Adjustment could not be recorded: {type(exc).__name__}: {exc}")


def _sb_current_market_line(analysis: Dict[str, Any], packet: Optional[Dict[str, Any]] = None) -> str:
    price = analysis.get("price")
    macro = str(analysis.get("macro", "") or "NEUTRAL")
    of = str(analysis.get("exec_of", "") or "NEUTRAL")
    aur = analysis.get("aurora") or {}
    aura = str(aur.get("state", "") or "—")
    fork = analysis.get("fork") or {}
    pf = "—"
    if fork.get("valid"):
        pf = f"{str(fork.get('slope','')).upper()} / {str(fork.get('position','')).replace('_',' ')}"

    # Battlefield label must come from the same authoritative EDGE row used by
    # the final level ladder. The old analysis.battlefield_half field can say
    # UNAVAILABLE even when a valid one-sided Defender is currently present.
    half = str(analysis.get("battlefield_half", "") or "—").replace("_", " ")
    if packet:
        try:
            edge = _sb_authoritative_edge_context(packet)
            if edge.get("paired") is True:
                pct=_cp.number((edge.get('raw') or {}).get('battlefield_range_position_pct'))
                half=(f"{pct:.1f}% — {'LOWER HALF' if pct<50 else 'UPPER HALF' if pct>50 else 'MIDPOINT'}" if pct is not None and 0<=pct<=100 else 'LOCATION UNVERIFIED')
            elif edge.get("one_sided_side") in {"DEMAND", "SUPPLY"}:
                half = f"ONE-SIDED {edge.get('one_sided_side')}"
            elif edge.get("available"):
                half = "UNAVAILABLE"
        except Exception:
            pass
    return f"Price {_sb_fmt_level(price)} | Macro {macro} | OF {of} | AURORA {aura} | Pitchfork {pf} | Battlefield {half}"


def _sb_location_line(analysis: Dict[str, Any], packet: Optional[Dict[str, Any]] = None) -> str:
    # Prefer the same authoritative all-source ladder used for L1/L2/L3 decisions.
    if packet:
        try:
            level_map = _sb_combined_level_ladder(packet, analysis)
            if level_map.get("level_rank_reliable"):
                above = level_map.get("above") or []
                below = level_map.get("below") or []
                a1 = above[0] if above else None
                b1 = below[0] if below else None
                return (
                    "Nearest ranked levels — Above L1 " + _sb_level_group_text(a1, with_rank=False)
                    + " | Below L1 " + _sb_level_group_text(b1, with_rank=False)
                )
        except Exception:
            pass

    price = analysis.get("price")
    hurdles = analysis.get("hurdles") or []
    ranked = []
    for h in hurdles:
        try:
            p, lo, hi = float(price), float(h.get("low")), float(h.get("high"))
            dist = 0 if lo <= p <= hi else min(abs(p-lo), abs(p-hi))
            ranked.append((dist, h))
        except Exception:
            continue
    if ranked:
        h = sorted(ranked, key=lambda x: x[0])[0][1]
        side = str(h.get("side", "") or "").title()
        strength = str(h.get("strength", "") or "")
        status = str(h.get("status", "") or "").replace("_", " ").title()
        return f"Nearest {side.lower()} {_sb_fmt_level(h.get('low'))}–{_sb_fmt_level(h.get('high'))}" + (f" · {strength}" if strength else "") + (f" · {status}" if status else "")
    defender = analysis.get("defender") or {}
    challenger = analysis.get("challenger") or {}
    bits=[]
    if defender.get("low") not in (None, "") and defender.get("high") not in (None, ""):
        bits.append(f"Defender {_sb_fmt_level(defender.get('low'))}–{_sb_fmt_level(defender.get('high'))}")
    if challenger.get("low") not in (None, "") and challenger.get("high") not in (None, ""):
        bits.append(f"Challenger {_sb_fmt_level(challenger.get('low'))}–{_sb_fmt_level(challenger.get('high'))}")
    return " | ".join(bits) or "No nearby qualified FP zone."

def _sb_hidden_line(analysis: Dict[str, Any]) -> str:
    bits = []
    liq = analysis.get("liquidity") or {}
    if liq.get("meaning"):
        bits.append(str(liq.get("meaning")))
    elif liq.get("directional_read"):
        bits.append(f"liquidity read {str(liq.get('directional_read')).lower()}")
    of = str(analysis.get("exec_of", "") or "")
    if of:
        bits.append(f"OF {of.lower()}")
    aur = analysis.get("aurora") or {}
    if aur.get("state"):
        bits.append(f"AURORA {aur.get('state')}")
    fork = analysis.get("fork") or {}
    if fork.get("valid"):
        bits.append(f"Pitchfork {str(fork.get('slope','')).lower()} / {str(fork.get('position','')).replace('_',' ').lower()}")
    return "; ".join(bits[:4]) or "No material hidden-intelligence change is visible on this scan."


def _sb_campaign_expected(trade: Dict[str, Any], setup: Dict[str, Any]) -> str:
    tmd = _sb_json(trade.get("metadata_json", ""))
    if tmd.get("expected_behavior"):
        return str(tmd.get("expected_behavior"))
    if tmd.get("expected_behaviour"):
        return str(tmd.get("expected_behaviour"))
    smd = _sb_setup_md(setup)
    name = str(smd.get("setup_name") or trade.get("strategy_type") or "").upper()
    if name == "SHORT_CE_AFTER_DEMAND_BREAK":
        return "Broken demand should stay unreclaimed and downside travel should remain effective while the sold CE stays protected."
    if name == "SHORT_PE_AFTER_SUPPLY_BREAK":
        return "Broken supply should stay accepted above and upside travel should remain effective while the sold PE stays protected."
    direction = str(smd.get("direction") or trade.get("direction") or "").upper()
    if "LONG" in direction or direction == "BULLISH":
        return "Price should separate upward from the entry demand/location without persistent adverse pressure."
    if "SHORT" in direction or direction == "BEARISH":
        return "Price should separate downward from the entry supply/location without persistent adverse pressure."
    return str(trade.get("thesis", "") or "Campaign thesis should continue to hold.")


def _sb_campaign_management(trade: Dict[str, Any], setup: Dict[str, Any]) -> str:
    tmd = _sb_json(trade.get("metadata_json", ""))
    smd = _sb_setup_md(setup)
    family = str(tmd.get("management_family") or "").upper()
    setup_name = str(smd.get("setup_name") or tmd.get("origin_setup_name") or trade.get("strategy_type") or "").upper()
    if family == "FP_BREAK_OPTION_CAMPAIGN_MANAGEMENT" or setup_name in {"SHORT_CE_AFTER_DEMAND_BREAK", "SHORT_PE_AFTER_SUPPLY_BREAK"}:
        return "Adverse move: roll outward to the applicable 3rd-level short option and size only enough to recover accumulated loss. Recovery: roll inward again as the valid level improves."
    direction = str(smd.get("direction") or tmd.get("origin_setup_direction") or trade.get("direction") or "").upper()
    if "LONG" in direction or direction == "BULLISH":
        return "Watch for accepted loss of the locked demand/Defender/location. Location failure activates same-direction roll-out/recovery; active demand break activates the opposite-side CE at the 2nd level."
    if "SHORT" in direction or direction == "BEARISH":
        return "Watch for accepted loss of the locked supply/Challenger/location. Location failure activates same-direction roll-out/recovery; active supply break activates the opposite-side PE at the 2nd level."
    return "Watch the campaign's locked invalidation/location event; use current ODME before any roll or new leg."


def _sb_campaign_option_question(trade: Dict[str, Any], setup: Dict[str, Any]) -> str:
    tmd = _sb_json(trade.get("metadata_json", ""))
    smd = _sb_setup_md(setup)
    name = str(smd.get("setup_name") or tmd.get("origin_setup_name") or "").upper()
    original = str(smd.get("odme_requirement") or tmd.get("origin_setup_odme_requirement") or "").strip()
    if name == "SHORT_CE_AFTER_DEMAND_BREAK":
        return "Check bearish ODME support, CE writer defence, CE wall/POC migration, safer CE and whether 2nd/3rd-level protection still holds."
    if name == "SHORT_PE_AFTER_SUPPLY_BREAK":
        return "Check bullish ODME support, PE writer defence, PE wall/POC migration, safer PE and whether 2nd/3rd-level protection still holds."
    direction = str(smd.get("direction") or tmd.get("origin_setup_direction") or trade.get("direction") or "").upper()
    if "LONG" in direction or direction == "BULLISH":
        return ("Check that bullish option positioning has not materially deteriorated; PE writer defence, PE wall/POC migration and safer PE"
                + (f". Original requirement: {original}" if original else "."))
    if "SHORT" in direction or direction == "BEARISH":
        return ("Check that bearish option positioning has not materially deteriorated; CE writer defence, CE wall/POC migration and safer CE"
                + (f". Original requirement: {original}" if original else "."))
    return "Check current ODME positioning against the recorded campaign thesis."


def _sb_pending_setups(store: Any, instrument: str,
                       packet: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    if packet is not None and 'setup_rows' in packet:
        cached = packet.get('setup_rows')
        if cached is None:
            return []  # Missing current setup read: never manufacture READY.
        df = pd.DataFrame(cached)
    else:
        df = _sb_superbrain_setup_df(store, instrument)
    if df.empty:
        return []
    if "status" in df.columns:
        wanted = {"PENDING_ENTRY", "BREAK_WATCH"}
        df = df[df["status"].astype(str).str.upper().isin(wanted)].copy()
    if df.empty:
        return []
    rows = df.to_dict("records")
    rows.sort(
        key=lambda x: (
            1 if str(x.get("status", "")).upper() == "PENDING_ENTRY" else 0,
            str(x.get("updated_at", "") or x.get("created_at", "")),
        ),
        reverse=True,
    )
    return rows


def _sb_odme_score(odme: Dict[str, Any], nested_key: str, flat_key: str) -> float:
    scores = odme.get("scores") if isinstance(odme.get("scores"), dict) else {}
    value = scores.get(nested_key, odme.get(flat_key, 0))
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _sb_odme_assessment(packet: Dict[str, Any]) -> Dict[str, Any]:
    """Interpret ODME regime separately from directional support.

    A MIXED/RANGE headline must not erase a strong asymmetric options read.
    Direction is established from the directional score imbalance (with the
    explicit tilt retained as an override). Support strength is then upgraded
    when same-direction expansion risk is high. Control quality remains MIXED
    when ODME itself says there is no clean edge/control.
    """
    odme = _sb_odme_data(packet)
    tilt = str(_sb_first(odme, "odme_tilt", "tilt") or "").upper().strip()
    if not odme and not tilt:
        return {
            "regime": "UNKNOWN", "direction": "UNKNOWN", "strength": "NONE",
            "control_quality": "UNKNOWN", **expansion_view({}), "preferred_expression": "NONE",
            "bullish_score": 0.0, "bearish_score": 0.0, "range_score": 0.0,
        }

    bull = _sb_odme_score(odme, "Bullish", "bullish_score")
    bear = _sb_odme_score(odme, "Bearish", "bearish_score")
    range_score = _sb_odme_score(odme, "Range", "range_score")
    source = ((packet.get("odme_outcome") or {}).get("result") or {}).get("assessment", {}) if packet.get("odme_live") else {}
    expansion_fields = expansion_view(source)

    commentary = " ".join(str(x or "") for x in [
        _sb_first(odme, "commentary"),
        _sb_first(odme, "final_action", "hero_action"),
        _sb_first(odme, "ce_action"),
        _sb_first(odme, "pe_action"),
        _sb_first(odme, "premium_alert"),
    ]).lower()

    if "RANGE" in tilt:
        regime = "RANGE"
    elif "MIXED" in tilt or "NO CLEAN EDGE" in tilt:
        regime = "MIXED"
    elif "BULLISH" in tilt or "BEARISH" in tilt:
        regime = "DIRECTIONAL"
    else:
        regime = "UNKNOWN"

    explicit_bull = "BULLISH" in tilt and "BEARISH" not in tilt
    explicit_bear = "BEARISH" in tilt and "BULLISH" not in tilt
    if explicit_bull:
        direction = "BULLISH"
    elif explicit_bear:
        direction = "BEARISH"
    elif bear >= 55 and bear >= bull + 20:
        direction = "BEARISH"
    elif bull >= 55 and bull >= bear + 20:
        direction = "BULLISH"
    else:
        bearish_text = any(x in commentary for x in (
            "cleaner bearish condition", "downside expansion", "downside stress",
            "overhead pressure", "pe side is not clean support", "put writers covering",
        ))
        bullish_text = any(x in commentary for x in (
            "cleaner bullish condition", "upside expansion", "upside stress",
            "underlying support", "ce side is not clean resistance", "call writers covering",
        ))
        if bearish_text and not bullish_text:
            direction = "BEARISH"
        elif bullish_text and not bearish_text:
            direction = "BULLISH"
        else:
            direction = "NEUTRAL"

    if direction == "BEARISH":
        directional_score, opposing_score = bear, bull
        preferred_expression = "SELL CE"
        confirming_text = any(x in commentary for x in (
            "cleaner bearish condition", "ce pressure is valid", "ce selling is acceptable",
            "downside stress", "put writers covering", "pe side is not clean support",
        ))
    elif direction == "BULLISH":
        directional_score, opposing_score = bull, bear
        preferred_expression = "SELL PE"
        confirming_text = any(x in commentary for x in (
            "cleaner bullish condition", "pe pressure is valid", "pe selling is acceptable",
            "upside stress", "call writers covering", "ce side is not clean resistance",
        ))
    else:
        directional_score = opposing_score = 0.0
        preferred_expression = "NONE"
        confirming_text = False

    strength = "NONE"
    if direction in {"BULLISH", "BEARISH"}:
        # High same-direction expansion is STRONG support even when the headline
        # regime remains MIXED / NO CLEAN EDGE. Direction must already be clear.
        if (
            expansion_fields["upside_expansion_band" if direction == "BULLISH" else "downside_expansion_band"] == "HIGH"
            and directional_score >= 70
            and directional_score >= opposing_score + 25
        ) or (
            directional_score >= 85
            and directional_score >= opposing_score + 30
            and confirming_text
        ):
            strength = "STRONG"
        else:
            strength = "WEAK"

    mixed_control_terms = (
        "no clean edge", "not clean bearish control", "not clean bullish control",
        "not clean control", "mixed",
    )
    control_quality = "MIXED" if regime in {"MIXED", "RANGE"} or any(x in commentary for x in mixed_control_terms) else "CLEAN"

    return {
        "regime": regime,
        "direction": direction,
        "strength": strength,
        "control_quality": control_quality,
        **expansion_fields,
        "preferred_expression": preferred_expression,
        "bullish_score": bull,
        "bearish_score": bear,
        "range_score": range_score,
    }



def _sb_num(value: Any) -> Optional[float]:
    try:
        if value in (None, ""):
            return None
        n = float(value)
        return n if n == n else None
    except Exception:
        return None


def _sb_level_zone(label: str, low: Any, high: Any = None, source: str = "", strength: str = "") -> Optional[Dict[str, Any]]:
    lo = _sb_num(low)
    hi = _sb_num(high if high is not None else low)
    if lo is None or hi is None:
        return None
    if lo > hi:
        lo, hi = hi, lo
    return {
        "low": lo,
        "high": hi,
        "labels": [str(label or source or "Level").strip()],
        "sources": [str(source or label or "LEVEL").strip()],
        "strengths": [str(strength or "").strip()] if str(strength or "").strip() else [],
    }


def _sb_merge_level_groups(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge only truly overlapping hurdles so confluence is not double-counted."""
    groups: List[Dict[str, Any]] = []
    for item in sorted(items, key=lambda x: (float(x["low"]), float(x["high"]))):
        current = {
            "low": float(item["low"]),
            "high": float(item["high"]),
            "labels": list(item.get("labels") or []),
            "sources": list(item.get("sources") or []),
            "strengths": list(item.get("strengths") or []),
        }
        if groups and current["low"] <= float(groups[-1]["high"]):
            hit = groups[-1]
            hit["low"] = min(float(hit["low"]), current["low"])
            hit["high"] = max(float(hit["high"]), current["high"])
            for key in ("labels", "sources", "strengths"):
                for value in current.get(key) or []:
                    if value and value not in hit[key]:
                        hit[key].append(value)
        else:
            groups.append(current)
    return groups


def _sb_tf_key(value: Any) -> str:
    s = str(value or "").strip().upper()
    if s.endswith("M") and s[:-1].replace(".", "", 1).isdigit():
        s = s[:-1]
    try:
        n = float(s)
        return str(int(n)) if n.is_integer() else str(n)
    except Exception:
        return s


def _sb_boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().upper() in {"TRUE", "YES", "Y", "1", "ACTIVE"}

def _sb_authoritative_edge_context(packet: Dict[str, Any]) -> Dict[str, Any]:
    """Return the authoritative current EDGE row plus exact structural context.

    Prefer the ACTIVE EDGE row whose chart TF equals the required execution TF.
    Defender/Challenger and the one-sided FP book are read from that same row so
    an old handoff row cannot contaminate the final level map.
    """
    tv_rows = (packet or {}).get("tv_rows")
    if tv_rows is None:
        return {
            "available": False, "row": {}, "raw": {}, "price": None, "exec_tf": "",
            "paired": None, "defender": {}, "challenger": {}, "hurdles": [],
            "book_available": False, "one_sided_side": "", "eligibility": "",
            "warning": "", "context_note": "",
        }

    try:
        if hasattr(tv_rows, "to_dict"):
            rows = tv_rows.to_dict("records")
        elif isinstance(tv_rows, list):
            rows = [x for x in tv_rows if isinstance(x, dict)]
        else:
            rows = []
    except Exception:
        rows = []

    edge_rows = [r for r in rows if str((r or {}).get("source") or "").strip().upper() == "EDGE"]
    if not edge_rows:
        return {
            "available": False, "row": {}, "raw": {}, "price": None, "exec_tf": "",
            "paired": None, "defender": {}, "challenger": {}, "hurdles": [],
            "book_available": False, "one_sided_side": "", "eligibility": "",
            "warning": "", "context_note": "",
        }

    def row_score(row: Dict[str, Any]) -> tuple:
        tf = _sb_tf_key(row.get("tf"))
        req = _sb_tf_key(row.get("edge_required_exec_tf") or row.get("exec_tf"))
        tracking = str(row.get("edge_tracking_state") or "").strip().upper()
        raw = _sb_json(row.get("raw_json"))
        has_book = isinstance(raw.get("fp_hurdle_book"), dict)
        close_ms = _sb_num(row.get("bar_time")) or 0.0
        return (
            1 if tf and req and tf == req else 0,
            1 if tracking == "ACTIVE" else 0,
            1 if has_book else 0,
            close_ms,
        )

    row = sorted(edge_rows, key=row_score, reverse=True)[0]
    raw = _sb_json(row.get("raw_json"))
    book = raw.get("fp_hurdle_book") if isinstance(raw.get("fp_hurdle_book"), dict) else None
    exec_tf = _sb_tf_key(row.get("edge_required_exec_tf") or row.get("exec_tf") or row.get("tf"))
    price = _sb_num(row.get("close"))

    def role_zone(role: str) -> Dict[str, Any]:
        side = str(row.get(f"{role}_side") or "").strip().upper()
        state = str(row.get(f"{role}_state") or "").strip().upper()
        low = _sb_num(row.get(f"{role}_low"))
        high = _sb_num(row.get(f"{role}_high"))
        if side not in {"DEMAND", "SUPPLY"} or state == "NONE" or low is None or high is None:
            return {}
        if low > high:
            low, high = high, low
        # For hurdle ranking the strategic role contributes ONE exact distal
        # level. The whole EMA zone must not swallow FP/ODME levels inside it.
        distal = low if side == "DEMAND" else high
        proximal = high if side == "DEMAND" else low
        return {
            "role": role.upper(), "side": side, "state": state or "ACTIVE",
            "low": low, "high": high, "distal": distal, "proximal": proximal,
            "tf": row.get(f"{role}_tf"),
        }

    defender = role_zone("defender")
    challenger = role_zone("challenger")

    paired_raw = row.get("battlefield_paired")
    if paired_raw not in (None, ""):
        paired = _sb_boolish(paired_raw)
    else:
        # The typed sheet schema may not expose battlefield_paired. Infer only
        # from the actual current strategic roles; never invent the missing side.
        paired = bool(defender and challenger)

    hurdles = [x for x in ((book or {}).get("hurdles") or []) if isinstance(x, dict)]
    eligibility = str((book or {}).get("eligibility") or "")
    one_sided_capable = paired is True or "ONE_SIDED" in eligibility.upper() or (raw.get("schema_version")=="SB2" and eligibility=="MODERATE_PLUS_NON_RUN_BATTLEFIELD_CONTEXT")
    one_sided_side = ""
    if paired is False and defender.get("side") in {"DEMAND", "SUPPLY"}:
        one_sided_side = str(defender.get("side"))

    warning = ""
    if book is None:
        warning = "EDGE raw FP hurdle book is unavailable on the authoritative execution row."
    elif paired is False and not one_sided_capable:
        warning = (
            "EDGE terminal feed has not yet delivered the one-sided battlefield FP export — "
            "recreate/update the EDGE terminal alert before relying on FP ranking."
        )

    context_note = ""
    if one_sided_side and one_sided_capable:
        context_note = (
            f"One-sided battlefield: {one_sided_side} DEFENDER retained; opposite strategic side is missing. "
            "No synthetic opposite boundary is used."
        )

    return {
        "available": True,
        "row": row,
        "raw": raw,
        "price": price,
        "exec_tf": exec_tf,
        "paired": paired,
        "defender": defender,
        "challenger": challenger,
        "hurdles": hurdles,
        "book_available": book is not None,
        "one_sided_side": one_sided_side,
        "one_sided_capable": one_sided_capable,
        "eligibility": eligibility,
        "demand_total": int(_sb_num((book or {}).get("demand_total")) or 0),
        "supply_total": int(_sb_num((book or {}).get("supply_total")) or 0),
        "warning": warning,
        "context_note": context_note,
    }


def _sb_authoritative_edge_hurdle_book(packet: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility wrapper used by the final level ladder."""
    ctx = _sb_authoritative_edge_context(packet)
    if not ctx.get("available"):
        return {
            "available": False, "hurdles": [], "exec_tf": "", "lowest_tf": False,
            "paired": None, "one_sided_side": "", "one_sided_capable": False,
            "demand_total": 0, "supply_total": 0, "warning": "", "context_note": "",
            "eligibility": "",
        }
    try:
        tf_num = float(ctx.get("exec_tf") or "")
    except Exception:
        tf_num = None
    return {
        "available": bool(ctx.get("book_available")),
        "hurdles": list(ctx.get("hurdles") or []),
        "exec_tf": ctx.get("exec_tf", ""),
        "lowest_tf": tf_num is not None and tf_num <= 3,
        "paired": ctx.get("paired"),
        "one_sided_side": ctx.get("one_sided_side", ""),
        "one_sided_capable": bool(ctx.get("one_sided_capable")),
        "demand_total": ctx.get("demand_total", 0),
        "supply_total": ctx.get("supply_total", 0),
        "warning": ctx.get("warning", ""),
        "context_note": ctx.get("context_note", ""),
        "eligibility": ctx.get("eligibility", ""),
    }


def _sb_directional_level_item(item: Dict[str, Any], price: float, direction: str) -> Optional[Dict[str, Any]]:
    """Project one source hurdle into the correct forward ladder.

    Side-specific market structure is never allowed to switch meaning merely
    because spot crossed it. DEMAND/PE levels belong only to the BELOW/support
    ladder; SUPPLY/CE levels belong only to the ABOVE/resistance ladder. If such
    a level has already been crossed to the wrong side of spot, it is historical
    context, not a future hurdle, and is excluded from both forward ladders.

    Neutral levels such as POC are ranked geometrically. If price is currently
    inside an FP zone, its semantic side keeps it visible as the current L1.
    """
    lo, hi = float(item["low"]), float(item["high"])
    semantic = str(item.get("semantic_side") or "").upper()
    d = str(direction or "").upper()

    if semantic == "DEMAND":
        if d != "BELOW" or lo > price:
            return None
        actual = "BELOW"
    elif semantic == "SUPPLY":
        if d != "ABOVE" or hi < price:
            return None
        actual = "ABOVE"
    else:
        if lo > price:
            actual = "ABOVE"
        elif hi < price:
            actual = "BELOW"
        else:
            actual = d

    if actual != d:
        return None

    out = {
        "low": lo,
        "high": hi,
        "labels": list(item.get("labels") or []),
        "sources": list(item.get("sources") or []),
        "strengths": list(item.get("strengths") or []),
        "semantic_side": semantic,
        "kind": str(item.get("kind") or ("POINT" if abs(hi - lo) < 1e-12 else "ZONE")),
    }
    if d == "ABOVE":
        out["approach"] = price if lo <= price <= hi else lo
        out["far"] = hi
    else:
        out["approach"] = price if lo <= price <= hi else hi
        out["far"] = lo
    out["side"] = d
    return out

def _sb_directional_levels_confluent(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Merge true confluence without letting a broad zone swallow interior levels."""
    alo, ahi = float(a["low"]), float(a["high"])
    blo, bhi = float(b["low"]), float(b["high"])
    aa, ba = float(a["approach"]), float(b["approach"])
    aw, bw = max(0.0, ahi - alo), max(0.0, bhi - blo)
    eps = max(1e-9, max(abs(aa), abs(ba), 1.0) * 1e-10)

    if abs(aa - ba) <= eps:
        return True

    a_point = aw <= eps
    b_point = bw <= eps
    if a_point and b_point:
        return False

    # A point deep inside a broad zone is a later level, not the same first-contact
    # hurdle. Merge only when the point is near the zone's approach edge.
    if a_point != b_point:
        point = aa if a_point else ba
        zone = b if a_point else a
        zlo, zhi = float(zone["low"]), float(zone["high"])
        zw = max(zhi - zlo, eps)
        if zlo - eps <= point <= zhi + eps:
            return abs(point - float(zone["approach"])) <= max(eps, zw * 0.10)
        return False

    overlap = max(0.0, min(ahi, bhi) - max(alo, blo))
    if overlap <= eps:
        return False
    return abs(aa - ba) <= max(eps, min(aw, bw) * 0.50)


def _sb_merge_directional_levels(items: List[Dict[str, Any]], direction: str) -> List[Dict[str, Any]]:
    d = str(direction or "").upper()
    if d == "ABOVE":
        ordered = sorted(items, key=lambda x: (float(x["approach"]), float(x["far"])))
    else:
        ordered = sorted(items, key=lambda x: (-float(x["approach"]), -float(x["far"])))

    groups: List[Dict[str, Any]] = []
    for item in ordered:
        merged = False
        for g in reversed(groups[-2:]):
            if not _sb_directional_levels_confluent(g, item):
                continue
            g["low"] = min(float(g["low"]), float(item["low"]))
            g["high"] = max(float(g["high"]), float(item["high"]))
            if d == "ABOVE":
                g["approach"] = min(float(g["approach"]), float(item["approach"]))
                g["far"] = max(float(g["far"]), float(item["far"]))
            else:
                g["approach"] = max(float(g["approach"]), float(item["approach"]))
                g["far"] = min(float(g["far"]), float(item["far"]))
            for key in ("labels", "sources", "strengths"):
                for value in item.get(key) or []:
                    if value and value not in g[key]:
                        g[key].append(value)
            merged = True
            break
        if not merged:
            groups.append(dict(item))

    if d == "ABOVE":
        groups.sort(key=lambda x: (float(x["approach"]), float(x["far"])))
    else:
        groups.sort(key=lambda x: (-float(x["approach"]), -float(x["far"])))
    for idx, g in enumerate(groups, start=1):
        g["rank"] = idx
    return groups


def _sb_combined_level_ladder(packet: Dict[str, Any], analysis: Dict[str, Any]) -> Dict[str, Any]:
    """Build one authoritative L1/L2/L3 ladder above and below current price.

    Every current FP hurdle, Defender, Challenger, ODME POC, walls and safer
    strikes is considered. Ranking itself is purely geometric; TV/ODME decide
    which rank a setup or campaign needs, not what L1/L2/L3 mean.
    """
    edge_ctx = _sb_authoritative_edge_context(packet)
    price = _sb_num(edge_ctx.get("price"))
    if price is None:
        price = _sb_num((analysis or {}).get("price"))
    if price is None:
        return {
            "price": None, "above": [], "below": [], "at_price": [],
            "fp_rank_reliable": False, "level_rank_reliable": False,
        }

    raw_items: List[Dict[str, Any]] = []

    fp_hurdles = list(edge_ctx.get("hurdles") or [])
    if not fp_hurdles and not edge_ctx.get("book_available"):
        fp_hurdles = list((analysis or {}).get("hurdles") or [])

    for h in fp_hurdles:
        if str(h.get('status') or '').upper() in ('RUN','BROKEN','INVALID','INACTIVE','NONE','CONSUMED','FAILED') or str(h.get('event_type') or '').upper()=='RUN_CONFIRMED' or _sb_boolish(h.get('breach_pending')) or h.get('valid') is False:
            continue
        side = str((h or {}).get("side") or "FP").upper()
        strength = str((h or {}).get("strength") or "").strip()
        z = _sb_level_zone(
            f"FP {side.title()}", (h or {}).get("low"), (h or {}).get("high"),
            source="FP", strength=strength,
        )
        if z:
            z["semantic_side"] = side
            z["kind"] = "ZONE"
            z["zone_id"] = (h or {}).get("zone_id")
            raw_items.append(z)

    # Defender/Challenger are exact distal hurdle levels, not their whole EMA zones.
    for role in ("defender", "challenger"):
        rz = edge_ctx.get(role) or {}
        side = str(rz.get("side") or "").upper()
        distal = _sb_num(rz.get("distal"))
        if distal is None or str(rz.get('state') or '').upper() in ('RUN','BROKEN','INVALID','INACTIVE','NONE','CONSUMED','FAILED'):
            continue
        z = _sb_level_zone(
            role.title() + (f" {side.title()}" if side else ""),
            distal, source=role.upper(),
        )
        if z:
            z["semantic_side"] = side
            z["kind"] = "POINT"
            raw_items.append(z)

    odme = _sb_odme_data(packet)
    odme_points = [
        ("ODME POC", _sb_first(odme, "option_poc", "poc"), "POC", ""),
        ("CE Wall", _sb_first(odme, "active_ce_wall", "ce_wall"), "CE_WALL", "SUPPLY"),
        ("PE Wall", _sb_first(odme, "active_pe_wall", "pe_wall"), "PE_WALL", "DEMAND"),
        ("Safer CE", _sb_first(odme, "safer_sell_ce", "safe_ce"), "SAFER_CE", "SUPPLY"),
        ("Safer PE", _sb_first(odme, "safer_sell_pe", "safe_pe"), "SAFER_PE", "DEMAND"),
    ]
    for label, value, source, semantic in odme_points:
        z = _sb_level_zone(label, value, source=source)
        if z:
            z["semantic_side"] = semantic
            z["kind"] = "POINT"
            raw_items.append(z)

    above_items: List[Dict[str, Any]] = []
    below_items: List[Dict[str, Any]] = []
    at_price: List[Dict[str, Any]] = []
    for item in raw_items:
        lo, hi = float(item["low"]), float(item["high"])
        if lo <= price <= hi:
            at_price.append(dict(item))
        a = _sb_directional_level_item(item, price, "ABOVE")
        b = _sb_directional_level_item(item, price, "BELOW")
        if a:
            above_items.append(a)
        if b:
            below_items.append(b)

    above = _sb_merge_directional_levels(above_items, "ABOVE")
    below = _sb_merge_directional_levels(below_items, "BELOW")

    book_ok = bool(edge_ctx.get("book_available"))
    one_sided_ok = bool(edge_ctx.get("paired") is True or edge_ctx.get("one_sided_capable"))
    level_rank_reliable = bool(edge_ctx.get("available")) and book_ok and one_sided_ok
    if not edge_ctx.get("available"):
        level_rank_reliable = bool(raw_items)

    return {
        "price": price,
        "above": above,
        "below": below,
        "at_price": at_price,
        "raw_levels": raw_items,
        "fp_hurdles_considered": bool(edge_ctx.get("book_available")),
        "fp_rank_reliable": level_rank_reliable,
        "level_rank_reliable": level_rank_reliable,
        "fp_hurdle_source": "EDGE_RAW" if edge_ctx.get("book_available") else "ANALYSIS_FALLBACK",
        "exec_tf": edge_ctx.get("exec_tf", ""),
        "one_sided_side": edge_ctx.get("one_sided_side", ""),
        "paired": edge_ctx.get("paired"),
        "defender": edge_ctx.get("defender") or {},
        "challenger": edge_ctx.get("challenger") or {},
        "level_warning": edge_ctx.get("warning", ""),
        "context_note": edge_ctx.get("context_note", ""),
    }

def _sb_level_group_text(group: Optional[Dict[str, Any]], with_rank: bool = True) -> str:
    if not group:
        return "not available"
    lo = float(group.get("low"))
    hi = float(group.get("high"))
    rng = _sb_fmt_level(lo) if abs(hi - lo) < 1e-12 else f"{_sb_fmt_level(lo)}–{_sb_fmt_level(hi)}"
    labels = " + ".join(group.get("labels") or [])
    rank = f"L{group.get('rank')} " if with_rank and group.get("rank") else ""
    return f"{rank}{rng}" + (f" ({labels})" if labels else "")


def _sb_level_map_summary(level_map: Dict[str, Any]) -> str:
    """Compact factual map: list only levels that actually exist.

    In particular, never print an unavailable rank or an L3 placeholder.
    """
    parts=[]
    for side,levels in (("Above",level_map.get("above") or []),("Below",level_map.get("below") or [])):
        available=[f"L{i} {_sb_fmt_level(g.get('far'))}" for i,g in enumerate(levels[:3],start=1)
                   if _sb_num(g.get('far')) is not None]
        if available: parts.append(f"{side}: "+" · ".join(available))
    return "  |  ".join(parts)


def _sb_compact_manual_choices(matrix: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Group only actual executable options by rank and strike.

    A missing map rank/strike must disappear from the presentation. We never
    render a 'missing L3' choice as an entry instruction or explanatory warning.
    """
    if str(matrix.get('status') or '').upper() != 'ENTRY READY':
        return []
    grouped: Dict[tuple, Dict[str, Any]]={}
    for aur,choice in (matrix.get('choices') or {}).items():
        if choice.get('status')!='ENTRY READY':continue
        rank=choice.get('rank');strike=_sb_num(choice.get('strike'))
        if not isinstance(rank,int) or not 1<=rank<=3 or strike is None:continue
        group=grouped.setdefault((rank,strike),{'auroras':[], 'rank':rank,'strike':strike})
        group['auroras'].append(aur.title())
    return sorted(grouped.values(),key=lambda g:g['rank'])


def _sb_short_fp_context(ctx: Dict[str, Any]) -> str:
    """At most one current EDGE footprint observation; Telegram carries history."""
    row=ctx.get('row') or {}
    active=[]
    for code,side in (("d","Demand"),("s","Supply")):
        pre=f'fp_{code}_'
        event=str(row.get(pre+'event_type') or '').strip()
        state=str(row.get(pre+'context_state') or row.get(pre+'status') or '').strip()
        interacting=str(row.get(pre+'interacting') or '').lower() in {'1','true'}
        if not (event or interacting):continue
        if not event and not state:continue
        delta=_sb_num(row.get(pre+'session_delta'))
        parts=[f"{side} FP",event.replace('_',' ').title() if event else state.replace('_',' ').title()]
        if delta is not None:parts.append(f"Δ {delta:+,.0f}")
        active.append(' · '.join(parts))
    return active[0] if active else "Awaiting next FP event"


def _sb_lock_actual_protection(ladder: List[Dict[str, Any]], option_type: str,
                               strike: Any, recorded_at: str, exec_tf: Any) -> Optional[Dict[str, Any]]:
    """Lock only available L1/L2/L3 barriers ahead of an actually sold strike.

    A 2-level map is still useful and MUST NOT require a fabricated L3.
    Later management uses the deepest available barrier that still protects
    that particular executed option, not a fictitious third level.
    """
    opt=str(option_type or '').upper()
    value=_sb_num(str(strike).replace(',',''))
    if opt not in {'PE','CE'} or value is None:return None
    lock={'option_type':opt,'locked_at':recorded_at,'source_exec_tf':exec_tf}
    count=0
    for rank,group in enumerate((ladder or [])[:3],1):
        boundary=_sb_num(group.get('far'))
        if boundary is None:break
        lock[f'l{rank}']={'boundary':float(boundary),'labels':list(group.get('labels') or [])}
        if (boundary>value if opt=='PE' else boundary<value):count+=1
    if count==0:return None
    lock['protective_rank']=count
    return lock


def _sb_strike_relation(strike: float, ladder: List[Dict[str, Any]], option_type: str) -> Dict[str, Any]:
    """Locate a sold strike against the ordered structural hurdle ladder."""
    opt = str(option_type or "").upper()
    passed = 0
    inside_rank = None
    before_rank = None
    for g in ladder:
        lo, hi, rank = float(g["low"]), float(g["high"]), int(g.get("rank") or 0)
        if opt == "CE":
            if lo <= strike <= hi:
                inside_rank = rank
                break
            if strike > hi:
                passed = max(passed, rank)
                continue
            before_rank = rank
            break
        if opt == "PE":
            if lo <= strike <= hi:
                inside_rank = rank
                break
            if strike < lo:
                passed = max(passed, rank)
                continue
            before_rank = rank
            break
    if inside_rank:
        if inside_rank > 3:
            text = f"beyond L3 (within L{inside_rank})"
        else:
            text = f"within L{inside_rank}"
    elif passed >= 3:
        text = "beyond L3" + (f", before L{before_rank}" if before_rank and before_rank > 3 else "")
    elif passed:
        if before_rank:
            text = f"beyond L{passed}, before L{before_rank}"
        else:
            text = f"beyond L{passed}"
    elif before_rank:
        text = f"inside the path before L{before_rank}"
    else:
        text = "outside the mapped ladder"
    return {"passed": passed, "inside_rank": inside_rank, "before_rank": before_rank, "text": text}


def _sb_live_tv_required_rank(analysis: Dict[str, Any], option_type: str) -> Dict[str, Any]:
    """Dynamic protection tier from current TV conditions for a sold option campaign.

    L2 is allowed only when current execution OF supports the campaign direction and
    AURORA is not in the locked hard-danger colour. Otherwise TV requires L3.
    This does not create/validate an entry; it only sizes protection distance.
    """
    opt = str(option_type or "").upper()
    exec_of = str((analysis or {}).get("exec_of") or "NEUTRAL").upper()
    aura = str(((analysis or {}).get("aurora") or {}).get("state") or "UNKNOWN").upper()
    if opt == "CE":
        supports = "BEARISH" in exec_of
        hard_danger = aura == "GREEN"
        direction = "SHORT"
    elif opt == "PE":
        supports = "BULLISH" in exec_of
        hard_danger = aura == "RED"
        direction = "LONG"
    else:
        return {"rank": 3, "direction": "UNKNOWN", "supports": False, "hard_danger": False,
                "reason": "Unknown sold-option side requires conservative L3 protection."}
    rank = 2 if supports and not hard_danger else 3
    why = (
        f"TV allows L2 because execution OF supports the {direction} campaign and AURORA is not in hard danger."
        if rank == 2 else
        f"TV requires L3 because execution OF is not cleanly supportive for the {direction} campaign or AURORA is in hard danger."
    )
    return {"rank": rank, "direction": direction, "supports": supports, "hard_danger": hard_danger, "reason": why}


def _sb_setup_tv_required_rank(row: Dict[str, Any], option_type: str) -> Dict[str, Any]:
    """Protection tier encoded by the persisted Level-2 setup."""
    md = _sb_setup_md(row)
    explicit = str(md.get("option_level") or "").upper()
    decision = str(md.get("decision") or "").upper()
    of_rel = str(md.get("of_relationship") or "").upper()
    if "3RD_LEVEL" in explicit or "3RD_LEVEL" in decision:
        return {"rank": 3, "reason": "TV setup explicitly requires 3rd-level protection."}
    if "2ND_LEVEL" in explicit or "2ND_LEVEL" in decision:
        return {"rank": 2, "reason": "TV setup explicitly allows 2nd-level protection."}
    if of_rel == "SUPPORTS":
        return {"rank": 2, "reason": "TV setup has aligned execution OF, so L2 is acceptable if ODME also supports it."}
    return {"rank": 3, "reason": "TV setup is neutral/reversal/non-aligned, so use L3 protection."}


def _sb_odme_required_rank(option_type: str, assessment: Dict[str, Any]) -> Dict[str, Any]:
    """ODME protection posture after the entry/management gate has already been decided.

    Important: OPPOSING ODME is NOT an L3 entry permission. For a fresh campaign it
    blocks entry under the locked rulebook. For an ACTIVE campaign it is context
    used to choose a safer target only after a TV/level management trigger exists.
    """
    opt = str(option_type or "").upper()
    direction = str((assessment or {}).get("direction") or "NEUTRAL").upper()
    strength = str((assessment or {}).get("strength") or "NONE").upper()
    expected = "BEARISH" if opt == "CE" else "BULLISH" if opt == "PE" else "UNKNOWN"
    if direction == expected and strength == "STRONG":
        return {"rank": 2, "state": "STRONG_SUPPORT", "entry_allowed": True,
                "reason": f"ODME gives STRONG {expected} support, so L2 may be used when the TV rule also permits it."}
    if direction == expected:
        return {"rank": 3, "state": "WEAK_SUPPORT", "entry_allowed": True,
                "reason": f"ODME supports {expected} but not strongly; use the safer L3 unless the locked setup explicitly specifies its tier."}
    if direction in {"BULLISH", "BEARISH"} and direction != expected:
        return {"rank": 3, "state": "OPPOSING", "entry_allowed": False,
                "reason": f"ODME is {direction}, opposing the sold {opt}. Fresh entry is NO TRADE / WAIT; for an active campaign this does not by itself trigger a roll."}
    return {"rank": 3, "state": "NEUTRAL", "entry_allowed": True,
            "reason": "ODME is neutral/unclear; where neutral is allowed by the stored setup, use conservative L3 protection."}


def _sb_live_option_strikes(packet: Dict[str, Any]) -> List[float]:
    """Exact listed strikes from the fresh ODME chain; never synthesize/round strikes."""
    try:
        result = ((packet.get("odme_outcome") or {}).get("result") or {})
        table = result.get("strike_table")
        if table is not None and hasattr(table, "columns") and "strike" in table.columns:
            vals = pd.to_numeric(table["strike"], errors="coerce").dropna().tolist()
            return sorted({float(x) for x in vals})
    except Exception:
        pass
    return []


def _sb_exact_tradable_strike(packet: Dict[str, Any], option_type: str, boundary: Optional[float]) -> Optional[float]:
    """First actual listed strike beyond the exact structural boundary."""
    if boundary is None:
        return None
    strikes = _sb_live_option_strikes(packet)
    opt = str(option_type or "").upper()
    if opt == "CE":
        for x in strikes:
            if x >= float(boundary) - 1e-9:
                return x
    elif opt == "PE":
        for x in reversed(strikes):
            if x <= float(boundary) + 1e-9:
                return x
    return None


def _sb_new_campaign_decision(row: Dict[str, Any], packet: Dict[str, Any]) -> Dict[str, Any]:
    """Decisive pre-entry verdict: ODME gate first, then L2/L3 and exact strike.

    Locked rulebook order:
      1) TV setup must be ready.
      2) ODME must satisfy the setup gate. Material opposition is NO ENTRY / WAIT.
      3) Only after the gate passes do we choose L2/L3.
         - Explicit BRK-D*/BRK-S* 2ND/3RD tier from Level 2 is authoritative.
         - Otherwise combine the TV tier with ODME strength conservatively.
    """
    evaluation = _sb_evaluate_pending_setup(row, packet)
    analysis = packet.get("analysis") or {}
    md = _sb_setup_md(row)
    name = str(md.get("setup_name") or row.get("strategy_type") or "").upper()
    direction = str(md.get("direction") or row.get("direction") or "").upper()
    if "SHORT_CE" in name or "SHORT_CE" in direction:
        opt = "CE"
    elif "SHORT_PE" in name or "SHORT_PE" in direction:
        opt = "PE"
    elif "LONG" in direction or direction == "BULLISH" or name.startswith("LONG"):
        opt = "PE"
    elif "SHORT" in direction or direction == "BEARISH" or name.startswith("SHORT"):
        opt = "CE"
    else:
        opt = ""

    if evaluation.get("status") != "ENTRY READY" or opt not in {"CE", "PE"}:
        return {"status": evaluation.get("status", "WAIT"), "option_type": opt, "evaluation": evaluation}

    assessment = _sb_odme_assessment(packet)
    odme_req = _sb_odme_required_rank(opt, assessment)
    expected_odme = "BEARISH" if opt == "CE" else "BULLISH"
    odme_dir = str(assessment.get("direction") or "NEUTRAL").upper()
    odme_strength = str(assessment.get("strength") or "NONE").upper()
    req_text = str(md.get("odme_requirement") or "").upper()
    requires_support = (
        "SUPPORTS" in req_text
        or "REVERSAL" in name
        or "AFTER_DEMAND_BREAK" in name
        or "AFTER_SUPPLY_BREAK" in name
    )

    # Hard safety backstop: even if a stale/legacy setup record has a permissive
    # requirement, materially opposing ODME can never be converted into an L3 entry.
    if odme_dir in {"BULLISH", "BEARISH"} and odme_dir != expected_odme:
        return {
            "status": "WAIT", "option_type": opt, "evaluation": evaluation,
            "odme_state": "OPPOSING",
            "reason": f"NO ENTRY / WAIT — ODME is {odme_dir}, opposing this {name or opt} campaign. Wait for ODME to become neutral/supportive as required by the locked setup rule.",
        }
    if requires_support and not (odme_dir == expected_odme and odme_strength in {"WEAK", "STRONG"}):
        return {
            "status": "WAIT", "option_type": opt, "evaluation": evaluation,
            "odme_state": "NOT_SUPPORTIVE",
            "reason": f"NO ENTRY / WAIT — this setup requires {expected_odme} ODME support before a new {opt} campaign can be opened.",
        }

    ladder_map = _sb_combined_level_ladder(packet, analysis)
    ladder = ladder_map.get("above", []) if opt == "CE" else ladder_map.get("below", [])
    if not ladder_map.get("fp_rank_reliable"):
        return {
            "status": "WAIT", "option_type": opt, "evaluation": evaluation,
            "reason": "Entry gates are ready, but a reliable FP hurdle rank is not available; do not invent an L2/L3 strike.",
            "level_warning": ladder_map.get("level_warning", ""),
        }

    tv_req = _sb_setup_tv_required_rank(row, opt)
    explicit = str(md.get("option_level") or "").upper()
    stored_decision = str(md.get("decision") or "").upper()
    explicit_tier = ("2ND_LEVEL" in explicit or "3RD_LEVEL" in explicit or
                     "2ND_LEVEL" in stored_decision or "3RD_LEVEL" in stored_decision)

    # Break-option rules already encode the exact L2/L3 decision from TV/OF.
    # ODME is a pass/fail gate for those rows, not a second mechanism that can
    # silently turn BRK-D1/BRK-S1 (L2) into L3 merely because support is WEAK.
    if explicit_tier:
        required_rank = int(tv_req["rank"])
        tier_reason = f"The locked Level-2 setup explicitly requires L{required_rank}; ODME support gate is satisfied."
    else:
        required_rank = max(int(tv_req["rank"]), int(odme_req["rank"]))
        tier_reason = f"Final tier is L{required_rank}: TV requires L{tv_req['rank']} and ODME protection posture requires L{odme_req['rank']}."

    if len(ladder) < required_rank:
        return {
            "status": "WAIT", "option_type": opt, "evaluation": evaluation,
            "required_rank": required_rank, "tv_rank": tv_req["rank"], "odme_rank": odme_req["rank"],
            "reason": f"{tier_reason} That hurdle is not available in the current final map.",
        }

    group = ladder[required_rank - 1]
    boundary = float(group["far"])
    strike = _sb_exact_tradable_strike(packet, opt, boundary)
    odme = _sb_odme_data(packet)
    if strike is None:
        safer = _sb_num(_sb_first(odme, "safer_sell_ce", "safe_ce") if opt == "CE" else _sb_first(odme, "safer_sell_pe", "safe_pe"))
        if safer is not None and ((opt == "CE" and safer >= boundary - 1e-9) or (opt == "PE" and safer <= boundary + 1e-9)):
            strike = safer
    return {
        "status": "ENTRY READY",
        "option_type": opt,
        "required_rank": required_rank,
        "tv_rank": tv_req["rank"],
        "odme_rank": odme_req["rank"],
        "tv_reason": tv_req["reason"],
        "odme_reason": odme_req["reason"],
        "boundary": boundary,
        "strike": strike,
        "level": group,
        "evaluation": evaluation,
        "reason": tier_reason,
    }


def _sb_campaign_name(trade: Dict[str, Any], setup: Dict[str, Any]) -> str:
    tmd = _sb_json((trade or {}).get("metadata_json", ""))
    smd = _sb_setup_md(setup or {})
    return str(
        smd.get("setup_name")
        or tmd.get("origin_setup_name")
        or (trade or {}).get("strategy_type")
        or ""
    ).upper().strip()


def _sb_origin_fp_metadata(trade: Dict[str, Any], setup: Dict[str, Any]) -> Dict[str, Any]:
    tmd = _sb_json((trade or {}).get("metadata_json", ""))
    smd = _sb_setup_md(setup or {})
    fp = smd.get("fp") if isinstance(smd.get("fp"), dict) else None
    if not fp and isinstance(tmd.get("fp"), dict):
        fp = tmd.get("fp")
    return dict(fp or {})


def _sb_same_fp_identity(current: Dict[str, Any], origin: Dict[str, Any]) -> bool:
    if not current or not origin:
        return False
    cur_id = str(current.get("zone_id") or current.get("zoneId") or "").strip()
    org_id = str(origin.get("zone_id") or origin.get("zoneId") or "").strip()
    if cur_id and org_id and cur_id != org_id:
        return False
    cur_time = str(current.get("formation_time") or current.get("formationTime") or "").strip()
    org_time = str(origin.get("formation_time") or origin.get("formationTime") or "").strip()
    if cur_time and org_time and cur_time != org_time:
        return False
    return bool((cur_id and org_id) or (cur_time and org_time))


def _sb_origin_fp_live_state(
    packet: Dict[str, Any],
    trade: Dict[str, Any],
    setup: Dict[str, Any],
    analysis: Dict[str, Any],
) -> Dict[str, Any]:
    """Resolve the immutable origin FP without mistaking a TF handoff for failure.

    The live EDGE hurdle book contains only the CURRENT execution-TF FP book. An
    older campaign may have originated on a different execution TF, so absence of
    its zone ID from today's book is not a break signal. A primary demand/supply
    origin is failed only when current confirmed price has crossed its distal
    invalidation boundary (demand: below low; supply: above high).
    """
    origin = _sb_origin_fp_metadata(trade, setup)
    side = str(origin.get("side") or "").upper()
    lo = _sb_num(origin.get("low"))
    hi = _sb_num(origin.get("high"))
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo

    smd = _sb_setup_md(setup or {})
    tmd = _sb_json((trade or {}).get("metadata_json", ""))
    origin_tf = _sb_tf_key(smd.get("trigger_tf") or tmd.get("trigger_tf") or "")

    edge = _sb_authoritative_edge_context(packet)
    current_tf = _sb_tf_key(edge.get("exec_tf") or "")
    same_tf = bool(origin_tf and current_tf and origin_tf == current_tf)
    price = _sb_num(edge.get("price"))
    if price is None:
        price = _sb_num((analysis or {}).get("price"))

    matched = None
    # Zone IDs are local to an execution-TF book. Never match an old 60m zone ID
    # against a current 3m zone that happens to reuse the same numeric ID.
    if same_tf:
        for h in edge.get("hurdles") or []:
            if _sb_same_fp_identity(h, origin):
                matched = h
                break

    failed_by_price = False
    if side == "DEMAND" and price is not None and lo is not None:
        failed_by_price = price < lo
    elif side == "SUPPLY" and price is not None and hi is not None:
        failed_by_price = price > hi

    if matched:
        state = "PRESENT"
    elif not origin or side not in {"DEMAND", "SUPPLY"} or lo is None or hi is None:
        state = "UNKNOWN"
    elif failed_by_price:
        state = "FAILED_BY_PRICE"
    else:
        state = "NOT_IN_CURRENT_BOOK"

    return {
        "state": state, "present": matched is not None, "current": matched or {},
        "origin": origin, "side": side, "low": lo, "high": hi, "price": price,
        "origin_tf": origin_tf, "current_tf": current_tf, "same_tf": same_tf,
        "failed_by_price": failed_by_price, "geometry_intact": not failed_by_price,
        "edge": edge,
    }

def _sb_break_thesis_state(
    packet: Dict[str, Any], trade: Dict[str, Any], setup: Dict[str, Any], analysis: Dict[str, Any]
) -> Dict[str, Any]:
    """Is the original FP break still intact, retesting, or reclaimed?"""
    name = _sb_campaign_name(trade, setup)
    ctx = _sb_origin_fp_live_state(packet, trade, setup, analysis)
    price, lo, hi = ctx.get("price"), ctx.get("low"), ctx.get("high")

    if name == "SHORT_CE_AFTER_DEMAND_BREAK":
        if ctx.get("present"):
            state = "FAILED_RECLAIMED"
            reason = "the original broken demand FP is active again"
        elif price is not None and lo is not None and hi is not None:
            if price < lo:
                state = "INTACT"
                reason = "price remains accepted below the original broken demand"
            elif price > hi:
                state = "FAILED_RECLAIMED"
                reason = "price has reclaimed above the original demand zone"
            else:
                state = "RETEST"
                reason = "price is retesting the original broken demand zone"
        else:
            state = "UNKNOWN"
            reason = "the original demand-break geometry cannot be resolved"
        expected = "BEARISH"
        opt = "CE"
    elif name == "SHORT_PE_AFTER_SUPPLY_BREAK":
        if ctx.get("present"):
            state = "FAILED_RECLAIMED"
            reason = "the original broken supply FP is active again"
        elif price is not None and lo is not None and hi is not None:
            if price > hi:
                state = "INTACT"
                reason = "price remains accepted above the original broken supply"
            elif price < lo:
                state = "FAILED_RECLAIMED"
                reason = "price has fallen back below the original supply zone"
            else:
                state = "RETEST"
                reason = "price is retesting the original broken supply zone"
        else:
            state = "UNKNOWN"
            reason = "the original supply-break geometry cannot be resolved"
        expected = "BULLISH"
        opt = "PE"
    else:
        return {**ctx, "state": "NOT_BREAK_CAMPAIGN", "reason": "", "expected": "", "option_type": ""}

    return {**ctx, "state": state, "reason": reason, "expected": expected, "option_type": opt}


def _sb_rank_target(
    packet: Dict[str, Any], ladder: List[Dict[str, Any]], option_type: str, rank: int
) -> Dict[str, Any]:
    group = ladder[rank - 1] if len(ladder) >= rank else None
    boundary = float(group["far"]) if group else None
    strike = _sb_exact_tradable_strike(packet, option_type, boundary) if boundary is not None else None
    if strike is None:
        strike = boundary
    return {"rank": rank, "group": group, "boundary": boundary, "strike": strike}


def _sb_campaign_companion_action(
    packet: Dict[str, Any], trade: Dict[str, Any], setup: Dict[str, Any], analysis: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Locked opposite-side management action for a failed primary demand/supply setup."""
    name = _sb_campaign_name(trade, setup)
    if name in {"SHORT_CE_AFTER_DEMAND_BREAK", "SHORT_PE_AFTER_SUPPLY_BREAK"}:
        return None

    origin = _sb_origin_fp_live_state(packet, trade, setup, analysis)
    if origin.get("state") != "FAILED_BY_PRICE":
        return None

    ladder_map = _sb_combined_level_ladder(packet, analysis)
    if not ladder_map.get("level_rank_reliable"):
        return None

    direction = str(
        _sb_setup_md(setup).get("direction")
        or _sb_json((trade or {}).get("metadata_json", "")).get("origin_setup_direction")
        or (trade or {}).get("direction")
        or ""
    ).upper()
    side = str(origin.get("side") or "").upper()

    if side == "DEMAND" and ("LONG" in direction or direction == "BULLISH"):
        opt, ladder, event = "CE", ladder_map.get("above") or [], "ACTIVE_DEMAND_FAILED"
        rule = "Locked long-campaign demand failure: keep the campaign active and sell the opposite-side CE at the current L2 level."
    elif side == "SUPPLY" and ("SHORT" in direction or direction == "BEARISH"):
        opt, ladder, event = "PE", ladder_map.get("below") or [], "ACTIVE_SUPPLY_FAILED"
        rule = "Locked short-campaign supply failure: keep the campaign active and sell the opposite-side PE at the current L2 level."
    else:
        return None

    target = _sb_rank_target(packet, ladder, opt, 2)
    if not target.get("group"):
        return {
            "action": "WATCH", "option_type": opt, "rank": 2, "strike": None,
            "event": event, "reason": rule + " Current L2 is not available, so do not invent a strike.",
            "level": None,
        }
    return {
        "action": "ADD", "option_type": opt, "rank": 2, "strike": target.get("strike"),
        "boundary": target.get("boundary"), "event": event, "reason": rule,
        "level": target.get("group"),
    }


def _sb_campaign_final_decisions(packet: Dict[str, Any], trade: Dict[str, Any], setup: Dict[str, Any], analysis: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Decisive active-campaign management using the locked campaign event first.

    Critical ordering:
      1) Build the factual L1/L2/L3 map.
      2) Decide whether a LOCKED management event is actually active.
      3) Only then use L2/L3 and ODME to choose the target.

    A changed level map or opposing ODME never creates an outward roll by itself.
    """
    ladder_map = _sb_combined_level_ladder(packet, analysis)
    rank_reliable = bool(ladder_map.get("level_rank_reliable"))
    odme_a = _sb_odme_assessment(packet)
    odme_dir = str(odme_a.get("direction") or "NEUTRAL").upper()
    odme_strength = str(odme_a.get("strength") or "NONE").upper()
    odme_control = str(odme_a.get("control_quality") or "UNKNOWN").upper()
    odme = _sb_odme_data(packet)
    name = _sb_campaign_name(trade, setup)
    break_ctx = _sb_break_thesis_state(packet, trade, setup, analysis)
    origin_ctx = _sb_origin_fp_live_state(packet, trade, setup, analysis)
    exec_of = str((analysis or {}).get("exec_of") or "NEUTRAL").upper()
    aura = str(((analysis or {}).get("aurora") or {}).get("state") or "UNKNOWN").upper()
    decisions: List[Dict[str, Any]] = []

    for row in _sb_active_leg_rows(trade):
        leg = row.get("leg") or {}
        side = str(leg.get("side") or "").upper()
        opt = str(leg.get("option_type") or leg.get("option") or leg.get("instrument_type") or "").upper()
        strike = _sb_num(leg.get("strike"))
        if side != "SELL" or opt not in {"CE", "PE"} or strike is None:
            continue

        ladder = ladder_map.get("above", []) if opt == "CE" else ladder_map.get("below", [])
        relation = _sb_strike_relation(strike, ladder, opt) if ladder else {"text": "outside the mapped ladder", "passed": 0}
        l1 = ladder[0] if len(ladder) >= 1 else None
        l2 = ladder[1] if len(ladder) >= 2 else None
        l3 = ladder[2] if len(ladder) >= 3 else None
        expected_odme = "BEARISH" if opt == "CE" else "BULLISH"
        same_direction = odme_dir == expected_odme
        opposing = odme_dir in {"BULLISH", "BEARISH"} and odme_dir != expected_odme
        safer = _sb_num(
            _sb_first(odme, "safer_sell_ce", "safe_ce") if opt == "CE"
            else _sb_first(odme, "safer_sell_pe", "safe_pe")
        )
        odme_req = _sb_odme_required_rank(opt, odme_a)
        posture = str(odme_req.get("state") or "NEUTRAL")

        # ------------------------------------------------------------
        # FP BREAK OPTION CAMPAIGNS
        # ------------------------------------------------------------
        if name in {"SHORT_CE_AFTER_DEMAND_BREAK", "SHORT_PE_AFTER_SUPPLY_BREAK"}:
            expected = str(break_ctx.get("expected") or expected_odme)
            supports = ("BEARISH" in exec_of) if expected == "BEARISH" else ("BULLISH" in exec_of)
            hard_danger = aura == ("GREEN" if expected == "BEARISH" else "RED")
            break_state = str(break_ctx.get("state") or "UNKNOWN")

            # Only an actual break failure/reclaim, or a retest accompanied by a
            # full hard TV reversal, is an outward management trigger.
            adverse_trigger = break_state == "FAILED_RECLAIMED" or (
                break_state == "RETEST" and (not supports) and hard_danger
            )
            recovery_state = break_state == "INTACT" and supports and not hard_danger

            action = "HOLD"
            target = None
            target_label = ""
            management_trigger = "NONE"
            required_rank = 2 if recovery_state else 3 if adverse_trigger else None

            if adverse_trigger:
                management_trigger = "BREAK_FAILED_OR_HARD_REVERSAL"
                t = _sb_rank_target(packet, ladder, opt, 3) if rank_reliable else {"group": None, "strike": None}
                target = t.get("strike")
                target_label = "L3" if t.get("group") else ""

                # When the current L3 is unavailable, the ODME safer boundary is
                # the conservative fallback. Opposing ODME may also push a valid
                # L3 farther out, but only because the adverse trigger already exists.
                if safer is not None:
                    if target is None:
                        target, target_label = safer, f"ODME safer {opt}"
                    elif opposing and ((opt == "CE" and safer > target) or (opt == "PE" and safer < target)):
                        target, target_label = safer, f"ODME safer {opt} beyond L3"

                if target is not None:
                    underprotected = (opt == "CE" and strike < target - 1e-9) or (opt == "PE" and strike > target + 1e-9)
                    if underprotected:
                        action = "ROLL FARTHER"
                        reason = (
                            f"Adverse break-management event: {break_ctx.get('reason')}. "
                            f"Roll outward to {target_label or 'the safe outer level'}."
                        )
                    else:
                        reason = (
                            f"Adverse break-management event: {break_ctx.get('reason')}, but the current {opt} "
                            "already satisfies the outer protection target. Hold."
                        )
                else:
                    reason = (
                        f"Adverse break-management event: {break_ctx.get('reason')}, but no current L3/safer "
                        "strike is available. Hold rather than inventing a target."
                    )

            elif recovery_state:
                management_trigger = "RECOVERY_ON_PLAN"
                t = _sb_rank_target(packet, ladder, opt, 2) if rank_reliable else {"group": None, "strike": None}
                # Recovery permits an inward roll from >=L3 to L2 only when ODME
                # strongly supports the campaign. It never forces an outward roll
                # merely because today's L2 moved beyond the current strike.
                if same_direction and odme_strength == "STRONG" and relation.get("passed", 0) >= 3 and t.get("strike") is not None:
                    action = "ROLL IN"
                    target = t.get("strike")
                    target_label = "L2"
                    reason = (
                        f"Break thesis is on plan: {break_ctx.get('reason')}; OF and ODME support the campaign. "
                        "Recovery permits an inward roll from >=L3 to the current L2."
                    )
                else:
                    reason = (
                        f"Break thesis is on plan: {break_ctx.get('reason')}; current OF is supportive"
                        + (" and ODME is strongly supportive." if same_direction and odme_strength == "STRONG" else ".")
                        + " No adverse management trigger exists, so do not roll outward just because the level map changed."
                    )

            else:
                if break_state == "RETEST":
                    management_trigger = "BREAK_RETEST_WATCH"
                reason = (
                    f"No locked outward-management trigger is confirmed. {break_ctx.get('reason')}. "
                    "Hold and watch the original break/reclaim state; ODME alone does not create a roll."
                )

            decisions.append({
                "leg_id": row.get("leg_id"), "option_type": opt, "strike": strike,
                "action": action, "target": target, "target_label": target_label,
                "relation": relation.get("text"), "required_rank": required_rank,
                "tv_required_rank": required_rank, "odme_required_rank": odme_req.get("rank"),
                "management_trigger": management_trigger, "posture": posture, "reason": reason,
                "campaign_state": break_state, "campaign_state_reason": break_ctx.get("reason"),
                "odme_direction": odme_dir, "odme_strength": odme_strength, "odme_control": odme_control,
                "l1": l1, "l2": l2, "l3": l3, "ladder": ladder, "rank_reliable": rank_reliable,
                "level_warning": ladder_map.get("level_warning", ""),
            })
            continue

        # ------------------------------------------------------------
        # PRIMARY / OTHER CAMPAIGNS
        # ------------------------------------------------------------
        # Primary management is event-driven. A missing/broken origin demand or
        # supply activates the locked opposite-side L2 response; the existing sold
        # leg is not rolled merely because OF/AURORA or the numeric ladder changed.
        origin_failed = origin_ctx.get("state") == "FAILED_BY_PRICE" and origin_ctx.get("side") in {"DEMAND", "SUPPLY"}
        if origin_failed:
            reason = (
                f"The originating {str(origin_ctx.get('side')).lower()} FP is no longer active. "
                "This is a locked structural management event; manage it with the opposite-side L2 action shown below. "
                f"Hold the existing {opt} unless a separate same-leg recovery rule is explicitly triggered."
            )
            trigger = f"ORIGIN_{str(origin_ctx.get('side')).upper()}_FAILED"
        else:
            reason = (
                "No locked structural management event is active for this campaign. "
                "Hold the current leg; ODME/OF/AURORA context may warn, but does not independently manufacture a roll."
            )
            trigger = "NONE"

        decisions.append({
            "leg_id": row.get("leg_id"), "option_type": opt, "strike": strike,
            "action": "HOLD", "target": None, "target_label": "",
            "relation": relation.get("text"), "required_rank": None,
            "tv_required_rank": None, "odme_required_rank": odme_req.get("rank"),
            "management_trigger": trigger, "posture": posture, "reason": reason,
            "campaign_state": "ORIGIN_FP_FAILED" if origin_failed else "ON_WATCH",
            "campaign_state_reason": reason,
            "odme_direction": odme_dir, "odme_strength": odme_strength, "odme_control": odme_control,
            "l1": l1, "l2": l2, "l3": l3, "ladder": ladder, "rank_reliable": rank_reliable,
            "level_warning": ladder_map.get("level_warning", ""),
        })

    return decisions

def _sb_campaign_decision_line(decision: Dict[str, Any]) -> str:
    action = str(decision.get("action") or "HOLD").upper()
    strike = _sb_fmt_level(decision.get("strike"))
    opt = str(decision.get("option_type") or "").upper()
    target = decision.get("target")
    if action in {"ROLL IN", "ROLL FARTHER", "ROLL OUT"} and target is not None:
        return f"{action} — move {strike} {opt} to {_sb_fmt_level(target)}."
    return f"{action} {strike} {opt}."


def _sb_campaign_odme_phrase(decision: Dict[str, Any]) -> str:
    direction = str(decision.get("odme_direction") or "NEUTRAL").upper()
    strength = str(decision.get("odme_strength") or "NONE").upper()
    control = str(decision.get("odme_control") or "UNKNOWN").upper()
    posture = str(decision.get("posture") or "NEUTRAL").upper()
    if posture == "OPPOSING":
        relation = "OPPOSING this campaign"
    elif posture in {"STRONG_SUPPORT", "WEAK_SUPPORT"}:
        relation = "SUPPORTIVE of this campaign"
    else:
        relation = "NEUTRAL to this campaign"
    strength_txt = f"{strength} directional read" if strength in {"STRONG", "WEAK"} else "directional read"
    return f"ODME {direction} · {strength_txt} · {relation} · {control} control"


def _sb_campaign_behavior_text(
    packet: Dict[str, Any], trade: Dict[str, Any], setup: Dict[str, Any], analysis: Dict[str, Any], health: str = ""
) -> str:
    """Campaign-specific behavior; do not lead with generic liquidity chatter."""
    name = _sb_campaign_name(trade, setup)
    of_now = str((analysis or {}).get("exec_of") or "NEUTRAL").upper()
    aura = str(((analysis or {}).get("aurora") or {}).get("state") or "UNKNOWN").upper()
    odme = _sb_odme_assessment(packet)
    odme_dir = str(odme.get("direction") or "NEUTRAL").upper()

    if name in {"SHORT_CE_AFTER_DEMAND_BREAK", "SHORT_PE_AFTER_SUPPLY_BREAK"}:
        ctx = _sb_break_thesis_state(packet, trade, setup, analysis)
        state = str(ctx.get("state") or "UNKNOWN")
        if state == "INTACT":
            lead = "On Plan"
        elif state == "FAILED_RECLAIMED":
            lead = "Adverse"
        elif state == "RETEST":
            lead = "Retest Watch"
        else:
            lead = health or "Watch"
        expected = str(ctx.get("expected") or "")
        odme_rel = "supportive" if odme_dir == expected else "opposing" if odme_dir in {"BULLISH", "BEARISH"} else "neutral"
        return f"{lead}. {str(ctx.get('reason') or 'Break state unresolved').capitalize()}; OF {of_now}; AURORA {aura}; ODME {odme_dir} ({odme_rel})."

    origin = _sb_origin_fp_live_state(packet, trade, setup, analysis)
    side = str(origin.get("side") or "").upper()
    price, lo, hi = origin.get("price"), origin.get("low"), origin.get("high")
    if side in {"DEMAND", "SUPPLY"} and lo is not None and hi is not None and price is not None:
        if origin.get("state") == "FAILED_BY_PRICE":
            loc = f"origin {side.lower()} has failed by price"
            lead = "Adverse"
        elif lo <= price <= hi:
            loc = f"price remains inside the origin {side.lower()} zone {_sb_fmt_level(lo)}–{_sb_fmt_level(hi)}"
            lead = "Demand Test" if side == "DEMAND" else "Supply Test"
        elif side == "DEMAND" and price > hi:
            loc = f"price remains above the origin demand zone {_sb_fmt_level(lo)}–{_sb_fmt_level(hi)}"
            lead = health or "On Plan"
        elif side == "SUPPLY" and price < lo:
            loc = f"price remains below the origin supply zone {_sb_fmt_level(lo)}–{_sb_fmt_level(hi)}"
            lead = health or "On Plan"
        else:
            loc = f"origin {side.lower()} geometry is still under watch"
            lead = health or "Watch"
        return f"{lead}. {loc}; OF {of_now}; AURORA {aura}; ODME {odme_dir}."

    base = _sb_hidden_line(analysis)
    return (f"{health}. {base}" if health else base)


def _sb_odme_bias(packet: Dict[str, Any]) -> str:
    # Compatibility wrapper: callers that only need direction still receive it,
    # but the direction now comes from the full ODME assessment rather than the
    # headline tilt alone.
    return str(_sb_odme_assessment(packet).get("direction") or "UNKNOWN")


def _sb_odme_label(packet: Dict[str, Any]) -> str:
    odme = _sb_odme_data(packet)
    return str(_sb_first(odme, "odme_tilt", "tilt") or "NO ODME READ").upper()


def _sb_odme_support_label(packet: Dict[str, Any]) -> str:
    a = _sb_odme_assessment(packet)
    direction = a.get("direction", "UNKNOWN")
    strength = a.get("strength", "NONE")
    if direction in {"BULLISH", "BEARISH"} and strength in {"STRONG", "WEAK"}:
        return f"{strength} {direction} SUPPORT"
    if direction == "NEUTRAL":
        return "NEUTRAL / NO DIRECTIONAL SUPPORT"
    return "ODME DIRECTION UNKNOWN"


def _sb_is_legacy_pitchfork_gate(condition: str) -> bool:
    u = str(condition or "").upper()
    return any(k in u for k in ("PITCHFORK", "PF_", "UPSLOPE", "DOWNSLOPE"))


def _sb_pitchfork_location_text(analysis: Dict[str, Any], direction: str) -> str:
    fork = analysis.get("fork") or {}
    if not fork.get("valid"):
        return "Pitchfork is unavailable; it does not block entry and provides no location guidance on this scan."

    slope = str(fork.get("slope") or "").upper()
    pos = str(fork.get("position") or "").upper()
    d = str(direction or "").upper()
    bullish = d in {"LONG", "BULLISH"}

    if pos == "ABOVE_UPPER_2SD":
        return "Pitchfork: price is structurally stretched up above +2SD. If the other entry gates align, entry is allowed without waiting for Pitchfork; carry a stretched-up warning."
    if pos == "BELOW_LOWER_2SD":
        return "Pitchfork: price is structurally stretched down below -2SD. If the other entry gates align, entry is allowed without waiting for Pitchfork; carry a stretched-down warning."

    if bullish:
        if slope == "DOWN":
            return "Pitchfork location: downslope. Preferred LONG location is a bullish reclaim of any Pitchfork level; the downslope itself does not block entry."
        if slope == "UP":
            return "Pitchfork location: upslope. Preferred LONG location is a retracement to any Pitchfork level; the upslope itself does not block entry."
        return "Pitchfork location is neutral/unclear; it does not block an otherwise valid LONG."

    if slope == "DOWN":
        return "Pitchfork location: downslope. Preferred SHORT location is a retracement to any Pitchfork level; the downslope itself does not block entry."
    if slope == "UP":
        return "Pitchfork location: upslope. Preferred SHORT location is a bearish rejection/loss of any Pitchfork level; the upslope itself does not block entry."
    return "Pitchfork location is neutral/unclear; it does not block an otherwise valid SHORT."


def _sb_live_tv_condition_text(condition: str, analysis: Dict[str, Any]) -> str:
    raw = str(condition or "").strip()
    upper = raw.upper()
    aurora = str(((analysis.get("aurora") or {}).get("state")) or "UNKNOWN").upper()
    fork = analysis.get("fork") or {}
    if fork.get("valid"):
        fork_now = f"{str(fork.get('slope', '') or '').upper()} / {str(fork.get('position', '') or '').replace('_', ' ').upper()}".strip(" /")
    else:
        fork_now = "NOT VALID"
    of_now = str(analysis.get("exec_of", "") or "NEUTRAL").upper()

    if "AURORA MUST IMPROVE TO" in upper:
        target = raw[upper.find("AURORA MUST IMPROVE TO") + len("AURORA MUST IMPROVE TO"):].strip()
        return f"AURORA is {aurora}; wait for {target}."
    if "AURORA" in upper and "IMPROVE" in upper:
        return f"AURORA is {aurora}; {raw}."
    if _sb_is_legacy_pitchfork_gate(raw):
        return f"Pitchfork is {fork_now}; this is location guidance only and is not an entry blocker."
    if "OPPOSING OF MUST FAIL" in upper or "OF FAILURE" in upper:
        return f"OF is {of_now}; the required failure-to-progress condition is not yet confirmed."
    return raw.rstrip(".") + "."


def _sb_odme_gate_text(requirement: str, packet: Dict[str, Any], satisfied: bool) -> str:
    req = str(requirement or "").upper().strip()
    label = _sb_odme_label(packet)
    a = _sb_odme_assessment(packet)
    direction = str(a.get("direction") or "UNKNOWN")
    strength = str(a.get("strength") or "NONE")
    control = str(a.get("control_quality") or "UNKNOWN")
    expression = str(a.get("preferred_expression") or "NONE")

    if direction == "UNKNOWN":
        return f"ODME is {label}; the ODME gate cannot be confirmed on this scan."

    support_phrase = ""
    if direction in {"BULLISH", "BEARISH"}:
        support_phrase = f"{strength.lower()} {direction.lower()} support" if strength in {"STRONG", "WEAK"} else f"{direction.lower()} direction"
    else:
        support_phrase = "neutral / no directional support"

    extras = [expansion_text(a)]
    if expression != "NONE":
        extras.append(f"{expression} preferred")
    extras.append(f"{control.lower()} control")
    context = "; ".join(extras)

    if not req:
        return f"ODME: {support_phrase}; {context}. No additional ODME gate is required."
    if "LONG_NOT_OPPOSING" in req:
        return (f"ODME: {support_phrase}; {context}. LONG non-opposition gate is satisfied."
                if satisfied else f"ODME: {support_phrase}; {context}. LONG non-opposition gate is not satisfied because ODME is bearish.")
    if "SHORT_NOT_OPPOSING" in req:
        return (f"ODME: {support_phrase}; {context}. SHORT non-opposition gate is satisfied."
                if satisfied else f"ODME: {support_phrase}; {context}. SHORT non-opposition gate is not satisfied because ODME is bullish.")
    if "LONG_SUPPORTS" in req or "BULLISH ODME SUPPORT" in req:
        return (f"ODME: {support_phrase}; {context}. LONG_SUPPORTS is satisfied."
                if satisfied else f"ODME: {support_phrase}; {context}. LONG_SUPPORTS is not satisfied.")
    if "SHORT_SUPPORTS" in req or "BEARISH ODME SUPPORT" in req:
        return (f"ODME: {support_phrase}; {context}. SHORT_SUPPORTS is satisfied."
                if satisfied else f"ODME: {support_phrase}; {context}. SHORT_SUPPORTS is not satisfied.")
    return (f"ODME: {support_phrase}; {context}. The stored ODME requirement is satisfied."
            if satisfied else f"ODME: {support_phrase}; {context}. The stored ODME requirement ({requirement}) is not positively satisfied by this scan.")


def _sb_evaluate_pending_setup(row: Dict[str, Any], packet: Dict[str, Any]) -> Dict[str, Any]:
    md = _sb_setup_md(row)
    req_raw = str(md.get("odme_requirement") or "").strip()
    req = req_raw.upper()
    raw_remaining = [str(x) for x in (md.get("remaining_conditions") or []) if str(x).strip() and str(x).strip() != "ONLY ODME CHECK REMAINS"]
    # Legacy pending records may still carry old Pitchfork gate text. Pitchfork is
    # now location-only and must never keep ENTRY READY on WAIT by itself.
    remaining = [x for x in raw_remaining if not _sb_is_legacy_pitchfork_gate(x)]
    analysis = packet.get("analysis") or {}
    assessment = _sb_odme_assessment(packet)
    bias = str(assessment.get("direction") or "UNKNOWN")
    support_strength = str(assessment.get("strength") or "NONE")

    satisfied = False
    if "LONG_NOT_OPPOSING" in req:
        satisfied = bias in {"BULLISH", "NEUTRAL"}
    elif "SHORT_NOT_OPPOSING" in req:
        satisfied = bias in {"BEARISH", "NEUTRAL"}
    elif "LONG_SUPPORTS" in req or "BULLISH ODME SUPPORT" in req:
        # Both WEAK and STRONG same-direction support satisfy the support gate.
        satisfied = bias == "BULLISH" and support_strength in {"WEAK", "STRONG"}
    elif "SHORT_SUPPORTS" in req or "BEARISH ODME SUPPORT" in req:
        # High downside expansion can produce STRONG bearish support even when
        # the ODME regime remains MIXED / NO CLEAN EDGE.
        satisfied = bias == "BEARISH" and support_strength in {"WEAK", "STRONG"}
    elif not req:
        satisfied = True

    tv_details = [_sb_live_tv_condition_text(x, analysis) for x in remaining]
    odme_detail = _sb_odme_gate_text(req_raw, packet, satisfied)
    pf_detail = _sb_pitchfork_location_text(analysis, md.get("direction") or row.get("direction"))
    status = "ENTRY READY" if not remaining and satisfied else "WAIT"
    parts = []
    if tv_details:
        parts.extend(tv_details)
    else:
        parts.append("TV directional/timing conditions are satisfied on this scan.")
    parts.append(odme_detail)
    parts.append(pf_detail)
    reason = " ".join(x for x in parts if x).strip()
    return {
        "status": status,
        "reason": reason,
        "odme_bias": bias,
        "odme_strength": support_strength,
        "odme_assessment": assessment,
        "odme_label": _sb_odme_label(packet),
        "odme_satisfied": satisfied,
        "tv_satisfied": not remaining,
        "tv_details": tv_details,
        "odme_detail": odme_detail,
        "pitchfork_detail": pf_detail,
        "requirement": req_raw,
    }


def _sb_pending_event_text(row: Dict[str, Any]) -> Dict[str, str]:
    md = _sb_setup_md(row)
    name = str(md.get("setup_name") or row.get("strategy_type") or "Setup")
    remaining = md.get("remaining_conditions") if isinstance(md.get("remaining_conditions"), list) else []
    remaining = [x for x in remaining if str(x).strip() and str(x).strip() != "ONLY ODME CHECK REMAINS" and not _sb_is_legacy_pitchfork_gate(str(x))]
    odme = str(md.get("odme_requirement") or "").strip()
    status = str(row.get("status", "") or "").upper()
    if status == "BREAK_WATCH":
        return {
            "event": f"{name} break-watch",
            "look": "Wait for an accepted FP break; if it occurs, ODME must support the break direction before the opposite-side short-option campaign is eligible.",
            "odme": odme or "ODME confirmation is required only after the break."
        }
    look = " | ".join(str(x) for x in remaining if str(x).strip()) or "TV conditions are ready; check ODME now."
    return {"event": name, "look": look, "odme": odme or "Check ODME against the setup requirement."}


def _sb_next_market_event(analysis: Dict[str, Any], packet: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    price = analysis.get("price")
    hurdles = analysis.get("hurdles") or []
    edge_book = {}
    if not hurdles and packet:
        edge_book = _sb_authoritative_edge_hurdle_book(packet)
        hurdles = [
            h for h in (edge_book.get("hurdles") or [])
            if "STRONG" in str((h or {}).get("strength") or "").upper()
            and (_sb_num((h or {}).get("hold")) or 0) >= 70
        ]
    valid = []
    for h in hurdles:
        try:
            lo, hi = float(h.get("low")), float(h.get("high"))
            p = float(price)
            dist = 0 if lo <= p <= hi else min(abs(p-lo), abs(p-hi))
            valid.append((dist, h))
        except Exception:
            continue
    if valid:
        _, h = sorted(valid, key=lambda x: x[0])[0]
        side = str(h.get("side", "") or "").upper()
        strength = str(h.get("strength", "") or "Strong").strip()
        rng = f"{_sb_fmt_level(h.get('low'))}–{_sb_fmt_level(h.get('high'))}"
        # analysis.hurdles contains only EDGE entry-qualified FP zones. Therefore
        # strength + correct battlefield-side qualification are already known facts;
        # Level 3 should state them, not ask the user to re-check them manually.
        one_side = str(edge_book.get("one_sided_side") or "").upper() if edge_book else ""
        if side == "DEMAND":
            if one_side:
                if one_side == "DEMAND":
                    look = f"This {strength} demand zone is inside the surviving one-sided DEMAND battlefield and can follow the normal long HOLD path; accepted break below shifts to the CE break campaign."
                else:
                    look = f"This {strength} demand zone is retained as a one-sided battlefield hurdle, but the surviving DEFENDER is SUPPLY; treat it as BREAK-WATCH only. Accepted break below can still shift to the CE break campaign."
                return {"event": f"Demand interaction around {rng}", "look": look}
            return {
                "event": f"Demand interaction around {rng}",
                "look": f"This {strength} demand zone is already qualified in the lower battlefield half. On interaction, WAIT keeps the normal long path alive; accepted break below shifts to the CE break campaign. OF, AURORA and ODME are evaluated automatically; Pitchfork is location/stretch guidance only."
            }
        if side == "SUPPLY":
            if one_side:
                if one_side == "SUPPLY":
                    look = f"This {strength} supply zone is inside the surviving one-sided SUPPLY battlefield and can follow the normal short HOLD path; accepted break above shifts to the PE break campaign."
                else:
                    look = f"This {strength} supply zone is retained as a one-sided battlefield hurdle, but the surviving DEFENDER is DEMAND; treat it as BREAK-WATCH only. Accepted break above can still shift to the PE break campaign."
                return {"event": f"Supply interaction around {rng}", "look": look}
            return {
                "event": f"Supply interaction around {rng}",
                "look": f"This {strength} supply zone is already qualified in the upper battlefield half. On interaction, WAIT keeps the normal short path alive; accepted break above shifts to the PE break campaign. OF, AURORA and ODME are evaluated automatically; Pitchfork is location/stretch guidance only."
            }
    waits = analysis.get("waiting_for") or []
    if waits:
        return {"event": "Next confirmation", "look": str(waits[0])}
    return {"event": "No immediate setup", "look": "Wait for a qualified strong FP interaction or an accepted break-watch event."}


def _sb_infer_entry_contract(row: Dict[str, Any]) -> Dict[str, str]:
    """Infer only the contract family/side from the persisted setup; never invent a strike."""
    md = _sb_setup_md(row)
    hay = " ".join(
        str(x or "").upper()
        for x in (
            md.get("setup_name"), row.get("strategy_type"), md.get("direction"), row.get("direction")
        )
    )
    if "SHORT_CE" in hay or "SELL_CE" in hay:
        return {"side": "SELL", "contract_type": "CE"}
    if "SHORT_PE" in hay or "SELL_PE" in hay:
        return {"side": "SELL", "contract_type": "PE"}
    if "LONG_CE" in hay or "BUY_CE" in hay:
        return {"side": "BUY", "contract_type": "CE"}
    if "LONG_PE" in hay or "BUY_PE" in hay:
        return {"side": "BUY", "contract_type": "PE"}
    # Directional setup with no explicit derivative family: do not guess a strike.
    if "LONG" in hay or "BULLISH" in hay:
        return {"side": "BUY", "contract_type": "OTHER"}
    if "SHORT" in hay or "BEARISH" in hay:
        return {"side": "SELL", "contract_type": "OTHER"}
    return {"side": "SELL", "contract_type": "OTHER"}


def _sb_first_plan_leg(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Best-effort prefill from a fresh structured plan, without making it authoritative."""
    if not isinstance(plan, dict):
        return {}
    for key in ("legs", "trade_legs", "option_legs"):
        value = plan.get(key)
        if isinstance(value, list) and value and isinstance(value[0], dict):
            return dict(value[0])
        if isinstance(value, dict):
            return dict(value)
    raw = plan.get("legs_json")
    legs = _sb_list_json(raw)
    if legs:
        return dict(legs[0])
    for key in ("leg", "option_leg", "entry_leg"):
        value = plan.get(key)
        if isinstance(value, dict):
            return dict(value)
    direct = {}
    for key in ("side", "option_type", "option", "instrument_type", "strike", "expiry", "quantity", "qty", "lots", "size"):
        if plan.get(key) not in (None, ""):
            direct[key] = plan.get(key)
    return direct


def _sb_record_selected_pending_entry(*args, **kwargs):
    raise ValueError('Use the current executed campaign form: trade type, exact SL, target and confirmed actual execution are required.')


def _sb_entry_quote(packet: Dict[str, Any], contract_type: str, strike: Any, expiry: str) -> Dict[str, Any]:
    """Read only an exact strike quote from the fresh, matching ODME scan.

    Quotes are indicative, not broker executions. Never fall back to a nearby
    strike, a wall level, or a stale ODME snapshot.
    """
    if not packet.get('odme_live') or contract_type not in {'CE', 'PE'}:
        return {}
    selected = str((packet.get('mapping') or {}).get('selected_expiry') or '').upper().replace(' ', '')
    requested = str(expiry or '').upper().replace(' ', '')
    if not selected or selected != requested:
        return {}
    target = _sb_num(str(strike).replace(',', ''))
    result = ((packet.get('odme_outcome') or {}).get('result') or {})
    table = result.get('strike_table') if isinstance(result, dict) else None
    if target is None or not isinstance(table, pd.DataFrame) or table.empty or 'strike' not in table.columns:
        return {}
    values = pd.to_numeric(table['strike'], errors='coerce')
    matched = table.loc[(values-target).abs() < 1e-7]
    if len(matched) != 1:
        return {}
    col = 'ce_ltp' if contract_type == 'CE' else 'pe_ltp'
    if col not in matched.columns:
        return {}
    quote = _sb_num(matched.iloc[0][col])
    if quote is None or quote <= 0:
        return {}
    out = {'premium': float(quote), 'source': 'FRESH_ODME_OPTION_QUOTE',
           'quote_recorded_at': datetime.now(timezone.utc).isoformat(),
           'contract_type': contract_type, 'strike': float(target), 'expiry': requested}
    # Preserve executable bid/ask only if the scan actually supplies them.
    row = matched.iloc[0]
    for side in ('bid', 'ask'):
        value = next((_sb_num(row[col]) for col in
            (f'{contract_type.lower()}_{side}', f'{contract_type.lower()}_{side}_price',
             f'{contract_type.lower()}_best_{side}')
            if col in matched.columns and _sb_num(row[col]) is not None), None)
        if value is not None and value > 0:
            out[side] = float(value)
    for greek in ('delta','gamma','theta','vega','iv'):
        key=f'{contract_type.lower()}_{greek}'
        value=_sb_num(row.get(key)) if key in matched.columns else None
        if value is not None: out[greek]=float(value)
    if out.get('bid') is not None and out.get('ask') is not None and out['ask'] < out['bid']:
        out.pop('bid', None); out.pop('ask', None)
    return out


def _sb_reference_price(packet: Dict[str, Any]) -> Dict[str, Any]:
    """Automatic underlying reference from authoritative EDGE, not a fabricated broker fill."""
    ctx = _sb_authoritative_edge_context(packet)
    row = ctx.get('row') or {}
    spot = _sb_num(row.get('close'))
    return {'price': spot, 'source': 'LIVE_EDGE_CLOSE' if _edge_live_ok(packet) else 'LAST_EDGE_REFERENCE',
            'bar_time': row.get('bar_time'), 'live': _edge_live_ok(packet)}


def _sb_roll_target_check(packet: Dict[str, Any], leg: Dict[str, Any], target: Any,
                          roll_direction: str = '', trade: Optional[Dict[str, Any]]=None) -> Dict[str, Any]:
    """Check current sold-side rank and real protection, not the retired safer-strike veto.
    A new quote/rank cannot resurrect a triggered or unverified underlying plan.
    """
    fail=lambda reason:{'eligible':False,'reason':reason}
    opt=str(leg.get('option_type') or '').upper(); old=_cp.positive(leg.get('strike')); new=_cp.positive(target)
    expiry=str(leg.get('expiry') or '').strip().upper().replace(' ','')
    if opt not in ('PE','CE') or str(leg.get('side') or '').upper()!='SELL' or old is None or new is None or new==old:return fail('Not a different same-side sold option strike.')
    if not _edge_live_ok(packet) or not packet.get('odme_live'):return fail('Current EDGE/ODME unavailable.')
    if not _sb_entry_quote(packet,opt,new,expiry):return fail('Exact listed matching-expiry replacement quote unavailable.')
    plan=_cp.read_plan(trade or {})
    if not plan:return fail('Reconcile exact underlying campaign SL and target first.')
    check=_sb_plan_decision(packet,trade)
    if check['action']!='HOLD':return fail('Underlying plan requires risk/target review; do not roll to evade invalidation.')
    observed='OUT' if (new<old if opt=='PE' else new>old) else 'IN'
    if roll_direction and observed!=roll_direction.upper():return fail('Replacement does not match requested roll direction.')
    # Manual Renko is a current input; historical entry Renko is not a live vote.
    aur=str(packet.get('_sb_live_manual_renko') or '').upper()
    required='BUY' if opt=='PE' else 'SELL'
    if aur!=required:return fail('Current same-direction manual Renko is required for replacement rank validation.')
    assessed=_sb_odme_assessment(packet)
    if _edge_adverse_expansion(assessed,opt):return fail('Current adverse expansion requires independent exit/roll review in Ask GPT; no automatic replacement.')
    if not expansion_known(assessed):return fail('Directional expansion unavailable; no replacement.')
    lm=_sb_combined_level_ladder(packet,packet.get('analysis') or {})
    ladder=(lm.get('below') if opt=='PE' else lm.get('above')) or []
    from superbrain_edge_policy import rank_for_aurora
    rank=rank_for_aurora(opt,(_sb_authoritative_edge_context(packet).get('row') or {}).get('exec_of'),assessed.get('direction'),'BULLISH' if aur=='BUY' else 'BEARISH')
    if not lm.get('level_rank_reliable') or not rank or len(ladder)<rank:return fail('Current applicable protection rank unavailable.')
    boundary=_cp.positive(ladder[rank-1].get('far'))
    if boundary is None or not (new<boundary if opt=='PE' else new>boundary):return fail('Replacement not strictly beyond current applicable rank.')
    if not _sb_genuine_intervening_barrier(ladder,new,opt):return fail('No independent genuine intervening structure.')
    if observed=='IN':
        a=_sb_entry_quote(packet,opt,old,expiry).get('ask'); b=_sb_entry_quote(packet,opt,new,expiry).get('bid')
        if not a or not b or b<=a:return fail('No verified positive incremental executable gross credit.')
    return {'eligible':True,'direction':observed,'reason':'Listed same-side quote, current rank and independent intervening structure verified; confirm costs and thesis.','rank':rank}


def _sb_roll_in_opportunity(packet: Dict[str, Any], leg: Dict[str, Any], trade: Dict[str, Any],
                            of: str, locked: Dict[str, Any]) -> Dict[str, Any]:
    """Optional inward roll only after favorable progress and quoted incremental credit.

    Bid/ask net credit is gross of fees; without fees it is an opportunity to
    evaluate, not an unconditional executable recommendation.
    """
    opt = str(leg.get('option_type') or '').upper()
    old = _sb_num(leg.get('strike'))
    # After ROLL OUT the replacement leg's own opening spot is the recovery baseline.
    entry = _sb_num(leg.get('underlying_at_open'))
    if entry is None:
        entry = _sb_num(trade.get('entry_reference'))
    spot = _sb_reference_price(packet).get('price')
    if opt not in {'CE','PE'} or old is None or spot is None or entry is None:
        return {}
    if _edge_direction(of) != _edge_option_direction(opt):
        return {}
    if not (spot > entry if opt == 'PE' else spot < entry):
        return {}
    expiry = str(leg.get('expiry') or '').strip()
    old_quote = _sb_entry_quote(packet, opt, old, expiry)
    if not old_quote or not old_quote.get('ask'):
        return {}
    candidates = sorted(_sb_live_option_strikes(packet), reverse=(opt == 'CE'))
    for strike in candidates:
        if not (strike > old if opt == 'PE' else strike < old):
            continue
        check = _sb_roll_target_check(packet, leg, strike, 'IN', trade=trade)
        if not check.get('eligible'):
            continue
        new_quote = _sb_entry_quote(packet, opt, strike, expiry)
        new_bid = _sb_num(new_quote.get('bid'))
        old_ask = _sb_num(old_quote.get('ask'))
        if new_bid is None or old_ask is None or new_bid <= old_ask:
            continue
        return {'action': 'ROLL IN', 'target': strike, 'reason':
            'Favorable underlying progress, supportive EDGE OF, verified closer rank-protected strike and positive quoted bid/ask credit. '
            'Check transaction costs and actual fills before executing; this is not guaranteed net profit.',
            'quoted_gross_credit': round(new_bid - old_ask, 8),
            'requires_cost_verification': True, 'target_check': check}
    return {}


def _sb_auto_entry_protection(*args, **kwargs):
    """Retired for new campaign writes. Rank geometry is transient entry evidence."""
    return None


def _sb_save_campaign_verified(store, trade, prior=None):
    """Use existing single-row write; refuse stale revisions/oversize records and verify readback."""
    if type(store).__name__=='LocalStore':raise RuntimeError('Persistent Google Sheet storage is required.')
    tid=str(trade.get('trade_id') or ''); instrument=str(trade.get('instrument') or '')
    if not tid or not instrument:raise ValueError('Missing campaign identity.')
    for field in ('metadata_json','legs_json','market_state_json','previous_state_json'):
        if len(str(trade.get(field) or ''))>20000:raise ValueError(f'{field} would exceed the store safe cell limit; reconcile/archive explicitly before writing.')
    if prior:
        df=store.list_superbrain_trades(instrument=instrument,open_only=False)
        rows=df[df['trade_id'].astype(str)==tid].to_dict('records')
        if len(rows)!=1:raise RuntimeError('Campaign identity is missing or ambiguous; rescan.')
        live=rows[0]
        for field in ('status','updated_at','metadata_json','legs_json','target','invalidation'):
            if str(live.get(field) or '')!=str(prior.get(field) or ''):raise RuntimeError('Campaign changed since the scan; rescan before updating.')
    result=store.upsert_superbrain_trade(trade)
    df=store.list_superbrain_trades(instrument=instrument,open_only=False)
    rows=df[df['trade_id'].astype(str)==tid].to_dict('records')
    if len(rows)!=1:raise RuntimeError('Campaign write/readback could not be verified; inspect the Sheet before retrying.')
    saved=rows[0]
    for field in ('metadata_json','legs_json'):
        if json.loads(str(saved.get(field) or 'null'))!=json.loads(str(trade.get(field) or 'null')):
            raise RuntimeError('Saved campaign payload differs from requested payload; inspect Sheet, do not blindly retry.')
    for field in ('target','invalidation'):
        if _cp.number(saved.get(field))!=_cp.number(trade.get(field)):raise RuntimeError('Saved numeric levels do not match.')
    if str(saved.get('status')).upper()!=str(trade.get('status')).upper():raise RuntimeError('Saved campaign status does not match.')
    if _cp.read_plan(trade) and _cp.read_plan(saved)!=_cp.read_plan(trade):raise RuntimeError('Alert plan readback failed.')
    return saved


def _sb_valid_fp_zones(packet):
    ctx=_sb_authoritative_edge_context(packet)
    out=[]; seen=set()
    for z in ctx.get('hurdles') or []:
        if not isinstance(z,dict) or str(z.get('status') or '').upper() in ('RUN','BROKEN','INVALID','INACTIVE','NONE','CONSUMED','FAILED'):continue
        if str(z.get('event_type') or '').upper()=='RUN_CONFIRMED' or z.get('valid') is False or _sb_boolish(z.get('breach_pending')):continue
        try:f=_cp.fp_identity(z,ctx.get('exec_tf'))
        except ValueError:continue
        key=tuple(f.values())
        if key not in seen:out.append(f);seen.add(key)
    return out


def _sb_fp_fields(packet, label, prefix, side, default=None):
    options=[x for x in _sb_valid_fp_zones(packet) if x['side']==side]
    if default:
        try:
            default=_cp.fp_identity(default)
            if default not in options:options.insert(0,default)
        except ValueError:default=None
    items=['Manual exact FP details']+options
    chosen=st.selectbox(label,items,index=(items.index(default) if default in items else 0),
        format_func=lambda z:z if isinstance(z,str) else f"{z['side']} {z['low']:g}–{z['high']:g} · {z['tf']:g}m · {z['zone_id']}",key=prefix+':select')
    if isinstance(chosen,dict):return chosen
    st.caption('Use exact FP details verified on the relevant EDGE chart or recorded event. No inferred role reversal.')
    return {'zone_id':st.text_input('Exact FP zone ID',key=prefix+':id'), 'side':side,
            'tf':st.text_input('FP timeframe in minutes',key=prefix+':tf'),
            'low':st.text_input('FP lower boundary',key=prefix+':low'),
            'high':st.text_input('FP upper boundary',key=prefix+':high')}


def _sb_plan_fields(packet,direct,prefix,old=None):
    kind=old['trade_type'] if old else st.selectbox('Trade type',['SELECT','STRUCTURAL','TACTICAL'],key=prefix+':type')
    if old:st.caption(f"Trade type locked: {kind} {direct}")
    result={'kind':kind}
    if kind=='STRUCTURAL':
        f=_sb_fp_fields(packet,'Protective FP (structural SL)',prefix+':fp','DEMAND' if direct=='LONG' else 'SUPPLY',(old or {}).get('protective_fp'))
        t=_sb_fp_fields(packet,'Opposing execution-TF FP target',prefix+':tgtfp','SUPPLY' if direct=='LONG' else 'DEMAND',(old or {}).get('target_fp'))
        sl=f.get('low' if direct=='LONG' else 'high');target=t.get('low' if direct=='LONG' else 'high')
        st.caption(f'Underlying SL: {sl or "required"} · Target: {target or "required"}')
        result.update(sl=sl,target=target,protective_fp=f,target_fp=t,
            event_source=st.text_input('Verified FP event / structural continuation evidence (source, time, correct event half)',value=str((old or {}).get('event_source') or ''),key=prefix+':event'),
            target_source=st.text_input('Target source / why this nearest execution-TF FP',value=str((old or {}).get('target_source') or ''),key=prefix+':targetreason'))
    elif kind=='TACTICAL':
        result.update(sl=st.text_input('Confirmed underlying Renko SL',value=str((old or {}).get('sl') or ''),key=prefix+':sl'),
            target=st.text_input('Confirmed underlying target',value=str((old or {}).get('target') or ''),key=prefix+':target'),
            target_source=st.text_input('Next meaningful verified target reference / reason',value=str((old or {}).get('target_source') or ''),key=prefix+':targetreason'),
            renko_state=st.selectbox('Manual Renko at entry / confirmed trail',['CHECK','BUY','SELL'],index=0,key=prefix+':renko'))
    else:result.update(sl='',target='')
    return result


def _sb_plan_alert_history(store,packet):
    """Durable alerts latch previously reached levels; read only once per current scan."""
    if '_sb_plan_alert_keys' not in packet:
        try:
            ws=store.sheet.worksheet('SB_L2_ALERT_LOG')
            keys=ws.col_values(1)
            if not keys or keys[0]!='alert_key':raise ValueError('Alert log schema mismatch')
            packet['_sb_plan_alert_keys']=[k for k in keys[1:] if str(k).startswith('CAMPAIGN_PLAN_V1|')]
        except Exception:packet['_sb_plan_alert_keys']=None
    return packet.get('_sb_plan_alert_keys')


def _sb_plan_logged(packet,trade,plan,kind):
    keys=packet.get('_sb_plan_alert_keys')
    if keys is None:return False
    level='target' if kind=='TARGET_REACHED' else 'sl'
    # Javascript numbers are not always textually identical to Python floats;
    # compare each component numerically, including lock time.
    for key in keys:
        bits=str(key).split('|')
        if len(bits)!=6 or bits[:3]!=['CAMPAIGN_PLAN_V1',str(trade.get('trade_id') or trade.get('record_id')),kind]:continue
        if _cp.number(bits[3])==_cp.number(plan[level+'_revision']) and _cp.number(bits[4])==plan[level] and _cp.number(bits[5])==_cp.ms(plan[level+'_locked_at']):return True
    return False


def _sb_plan_decision(packet,trade):
    q=_cp.read_plan(trade)
    if not q:return {'action':'REVIEW','reason':'No valid confirmed trade type / SL / target. Reconcile before classified management.'}
    ctx=_sb_authoritative_edge_context(packet)
    row=ctx.get('row') or {}
    live=_edge_live_ok(packet)
    bar_ms=_cp.ms(row.get('bar_time')); tf=_cp.positive(row.get('tf')); now=_cp.ms(_cp.now_iso())
    if not live or not bar_ms or not tf or not 0<=now-bar_ms<=tf*60000+90000:return {'action':'REVIEW','reason':'PAUSED — no fresh verified EDGE close for the expected timeframe.'}
    if any(_sb_plan_logged(packet,trade,q,k) for k in ('TACTICAL_SL_TRIGGERED','STRUCTURAL_SL_CONFIRMED')):
        return {'action':'EXIT','reason':'A locked underlying SL alert already triggered for this revision. Confirm actual closure; recovery does not cancel the trigger.'}
    tape=packet.get('_confirmed_edge_tape') or packet.get('_sb_bias_tape') or []
    zones=list(ctx.get('hurdles') or [])
    for prefix,side in (('fp_d_','DEMAND'),('fp_s_','SUPPLY'),('fp_','')):
        if row.get(prefix+'zone_id'):
            zones.append(dict(zone_id=row.get(prefix+'zone_id'),side=side or row.get(prefix+'side'),tf=tf,
                low=row.get(prefix+'low'),high=row.get(prefix+'high'),status=row.get(prefix+'status'),
                event_type=row.get(prefix+'event_type'),event_time=row.get(prefix+'event_time'),
                context=row.get(prefix+'context_state'),breach_pending=row.get(prefix+'breach_pending')))
    result=_cp.evaluate_plan(q,row,zones,tape,live=live)
    if result['action']=='HOLD' and _sb_plan_logged(packet,trade,q,'TARGET_REACHED'):
        result={'action':'REVIEW','reason':'Locked target was reached earlier. Assess actual continuation or profit booking; no automatic extension.'}
    if result['action']=='HOLD' and packet.get('_sb_plan_alert_keys') is None:
        result={'action':'REVIEW','reason':'Current close inside locked plan, but prior SL/target alert history is unverified; review before further exposure.'}
    return result


def _edge_manage_trade(packet,trade):
    q=_cp.read_plan(trade); md=_sb_json(trade.get('metadata_json'))
    if not q:
        if md.get('campaign_plan') or str(md.get('protection_state') or '')=='LEGACY_ROLL_RECONCILIATION_REQUIRED':
            return [{'action':'REVIEW','reason':'Incomplete or inconsistent campaign plan; reconcile exact actual SL and target. No fallback rank exit.'}]
        old=_edge_manage_legacy_trade(packet,trade)
        return old or [{'action':'REVIEW','reason':'Legacy unclassified exposure — reconcile actual SL/target. Existing recorded historical protection is not changed.'}]
    base=_sb_plan_decision(packet,trade)
    legs=_sb_active_leg_rows(trade); out=[]
    for item in legs or [{'leg':{},'leg_id':''}]:
        leg=item['leg']; opt=str(leg.get('option_type') or '').upper();side=str(leg.get('side') or '').upper()
        dec=dict(base,option_type=opt,strike=_sb_num(leg.get('strike')),leg_id=item['leg_id'],trade_type=q['trade_type'],
                 underlying_sl=q['sl'],underlying_target=q['target'])
        # An earlier hard exit is never rescued by a roll. Sold option adverse expansion is independent.
        if dec['action'] not in ('EXIT','EXIT REVIEW') and not base['reason'].startswith('PAUSED') and opt in ('CE','PE') and side=='SELL':
            matching=str(leg.get('expiry') or '').upper().replace(' ','')==str((packet.get('mapping') or {}).get('selected_expiry') or '').upper().replace(' ','') and bool(leg.get('expiry'))
            if not packet.get('odme_live') or not matching:
                dec.update(action='REVIEW',reason=base['reason']+' Fresh matching ODME unavailable; recheck sold-option risk.')
            elif _edge_adverse_expansion(_sb_odme_assessment(packet),opt):
                dec.update(action='EXIT REVIEW',reason='Fresh adverse ODME HIGH/ELEVATED expansion — urgent close/independent outward roll review. Underlying stop remains controlling; no automatic replacement.')
            elif dec['action']=='HOLD':
                candidate=_sb_roll_in_opportunity(packet,leg,trade,(_sb_authoritative_edge_context(packet).get('row') or {}).get('exec_of'),{})
                if candidate:dec.update(candidate)
        out.append(dec)
    return out


def _sb_render_campaign_plan(store,packet,trade):
    q=_cp.read_plan(trade); tid=str(trade.get('trade_id') or trade.get('record_id'))
    _sb_plan_alert_history(store,packet)
    if q:st.caption(f"{q['trade_type']} {q['direction']} · underlying SL {q['sl']:g} · target {q['target']:g} · revisions {q['sl_revision']}/{q['target_revision']} · confirmed-close alerts")
    else:st.warning('SL/target alerts not ready — reconcile this existing campaign. Historical rank protection retained, not replaced automatically.')
    with st.expander('Confirm / revise underlying SL and target',expanded=False):
        direct=_cp.direction(trade.get('direction'))
        if not direct:st.error('Campaign direction is unverified. Reconcile actual exposure in the Sheet first.');return
        st.caption('Structural trail requires meaningful continuation FP. Tactical trail requires a tighter current manual Renko SL. No widening, automatic extension or reset on unchanged levels.')
        values=_sb_plan_fields(packet,direct,'campaign_plan:'+tid,old=q)
        confirm=st.checkbox('I confirm these exact levels and the verified underlying evidence',key='campaign_plan_confirm:'+tid)
        if st.button('Save confirmed SL / target',key='campaign_plan_save:'+tid,type='primary',disabled=not confirm):
            try:
                if q and not _edge_live_ok(packet):raise ValueError('Fresh live EDGE is required to revise a running plan.')
                if q and _sb_plan_decision(packet,trade)['action'] in ('EXIT','EXIT REVIEW'):raise ValueError('Risk exit/review takes precedence; do not revise levels to evade invalidation.')
                kind=values.pop('kind');sl=values.pop('sl');target=values.pop('target')
                if q and kind=='TACTICAL' and _cp.positive(sl)!=q['sl'] and values.get('renko_state')!=('BUY' if direct=='LONG' else 'SELL'):
                    raise ValueError('Confirm same-direction current manual Renko for a tactical trail.')
                px=_sb_reference_price(packet).get('price') if q and _edge_live_ok(packet) else None
                new=_cp.build_plan(kind,direct,sl,target,old=q,price=px,confirmed=confirm,allow_reconcile=True,**values)
                if q and new['sl']==q['sl'] and new['target']==q['target']:raise ValueError('No confirmed level change; alert revisions stay unchanged.')
                if q and new['target']!=q['target'] and (_sb_plan_logged(packet,trade,q,'TARGET_REACHED') or (px is not None and (px>=q['target'] if direct=='LONG' else px<=q['target']))) and new['sl']==q['sl']:
                    raise ValueError('Target arrival requires confirmed tighter continuation protection before extending the target.')
                if q and kind=='STRUCTURAL':
                    if new['sl']!=q['sl']:
                        f=new['protective_fp']
                        if f not in _sb_valid_fp_zones(packet) or px is None or not (px>f['high'] if direct=='LONG' else px<f['low']):
                            raise ValueError('Structural trailing requires a current exact continuation FP with actual price departure. Verify the journey in Ask GPT first.')
                    if new['target']!=q['target'] and new.get('target_fp')!=_sb_nearest_target(packet,direct):
                        raise ValueError('Revised structural target must be the nearest verified opposing execution-TF FP.')
                md=_sb_json(trade.get('metadata_json')); hist=md.get('campaign_plan_history') or []
                if not isinstance(hist,list):raise ValueError('Existing campaign plan history is malformed.')
                if q:hist=hist+[q]
                md.update(campaign_plan=new,campaign_plan_history=hist,policy_revision=_cp.POLICY)
                updated=dict(trade,direction=direct,target=new['target'],invalidation=new['sl'],metadata_json=json.dumps(md,separators=(',',':'),default=str))
                saved=_sb_save_campaign_verified(store,updated,prior=trade)
                packet['open_trades']=[saved if str(t.get('trade_id'))==str(saved.get('trade_id')) else t for t in packet.get('open_trades') or []]
                packet['_gpt_campaign_changed']=True;st.session_state.public_superbrain_last=packet
                st.session_state['superbrain_notice']='Campaign levels saved and read back. Scan again for fresh management.';st.rerun()
            except Exception as exc:st.error(f'Campaign level update not confirmed: {exc}')


def _sb_genuine_intervening_barrier(ladder,strike,opt):
    # A group composed exclusively of ODME walls/POC/safer strikes is not independent structural protection.
    return any(set(g.get('sources') or []) & {'FP','DEFENDER','CHALLENGER'} and _cp.positive(g.get('far')) is not None
               and (strike<float(g['far']) if opt=='PE' else strike>float(g['far'])) for g in ladder)


def _sb_event_half(packet,event_ms,tf):
    ctx=_sb_authoritative_edge_context(packet);row=ctx.get('row') or {};raw=ctx.get('raw') or {}
    at=_cp.ms(event_ms);t=_cp.positive(tf)
    if not at or not t:return None
    if at==_cp.ms(row.get('bar_time')) and t==_cp.number(row.get('tf')) and ctx.get('paired') is True:
        val=_cp.number(raw.get('battlefield_range_position_pct'))
        return val if val is not None and 0<=val<=100 else None
    for bar in packet.get('_sb_bias_tape') or []:
        if _cp.ms(bar.get('bar_ms'))==at and _cp.number(bar.get('tf'))==t and not bar.get('synthetic'):
            # A real paired observation has both strategic sides and a Pine-exported percentage.
            if {str(bar.get('defender_side') or '').upper(),str(bar.get('challenger_side') or '').upper()}!={'DEMAND','SUPPLY'}:continue
            val=_cp.number(bar.get('battlefield_pct'))
            if val is not None and 0<=val<=100:return val
    return None


def _sb_nearest_target(packet,direct):
    ctx=_sb_authoritative_edge_context(packet);px=_cp.positive(ctx.get('price'));tf=_cp.positive(ctx.get('exec_tf'))
    if px is None or tf is None:return None
    if direct=='LONG':
        zones=[z for z in _sb_valid_fp_zones(packet) if z['side']=='SUPPLY' and z['tf']==tf and z['low']>px]
        return min(zones,key=lambda z:z['low'],default=None)
    zones=[z for z in _sb_valid_fp_zones(packet) if z['side']=='DEMAND' and z['tf']==tf and z['high']<px]
    return max(zones,key=lambda z:z['high'],default=None)


def _sb_structural_candidate(packet,setup,opt):
    """Current candidate geometry only. A prior alert is not an execution or a proven still-actionable journey."""
    md=_sb_setup_md(setup);fp=md.get('fp') or {};direct='LONG' if opt=='PE' else 'SHORT';ctx=_sb_authoritative_edge_context(packet)
    tf=md.get('trigger_tf');event=fp.get('eventTime') or fp.get('event_time')
    zid=str(fp.get('zoneId') or fp.get('zone_id') or '')
    # Match actual confirmed L2 event (not setup trigger timestamp, which can be a touch).
    typ='RUN_CONFIRMED' if 'BREAK' in str(md.get('setup_name') or setup.get('strategy_type') or '').upper() else 'DEFENCE_CONFIRMED'
    candidates=[e for e in packet.get('_sb_l2_journey') or [] if e.get('kind')=='FP' and str(e.get('zone_id'))==zid and _cp.number(e.get('tf'))==_cp.number(tf) and e.get('type')==typ]
    if candidates:event=max(candidates,key=lambda e:e['at'])['at']
    pct=_sb_event_half(packet,event,tf)
    out={'direction':direct,'event_at':event,'event_pct':pct,'status':'REVIEW','reason':'Verify event-time battlefield half, structural protection and current journey.'}
    if pct is None:return out
    if not (pct<50 if direct=='LONG' else pct>50):
        out.update(status='TACTICAL_ONLY',reason='FP event did not occur in the required structural battlefield half; tactical eligibility remains independent.');return out
    if typ=='RUN_CONFIRMED':
        out['reason']='Correct-side break context; require separately verified protective FP and actual continuation/retest evidence. Do not infer role reversal.';return out
    if not candidates:return out
    try:origin=_cp.fp_identity(fp,tf)
    except ValueError:return out
    if origin not in _sb_valid_fp_zones(packet):return out
    px=_cp.positive(ctx.get('price'));target=_sb_nearest_target(packet,direct)
    if px is None or not target:return out
    sl=origin['low'] if direct=='LONG' else origin['high'];tgt=target['low'] if direct=='LONG' else target['high']
    risk=px-sl if direct=='LONG' else sl-px;reward=tgt-px if direct=='LONG' else px-tgt
    if risk<=0 or reward<=0:return out
    # Historical observations crossing the original distal must be reconciled, not silently ignored.
    for bar in packet.get('_sb_bias_tape') or []:
        at=_cp.ms(bar.get('bar_ms'));price=_cp.positive(bar.get('close'))
        if at and _cp.ms(event) and at>_cp.ms(event) and price is not None and (price<sl if direct=='LONG' else price>sl):
            out['reason']='Earlier adverse crossing requires structural chronology reconciliation.';return out
    out.update(status='STRUCTURAL_CANDIDATE',sl=sl,target=tgt,rr=reward/risk,protective_fp=origin,target_fp=target,
               reason='Verified correct-side defence and present FP geometry. Confirm continued journey, remaining risk/reward, no chase and all independent gates.')
    return out


def _sb_show_structural_candidate(c):
    if not c:return
    pct=c.get('event_pct');loc='' if pct is None else f' · event battlefield {pct:.1f}%'
    if c.get('status')=='STRUCTURAL_CANDIDATE':st.caption(f"Structural {c['direction']} candidate{loc} · SL {c['sl']:g} · target {c['target']:g} · {c['rr']:.2f}R underlying. {c['reason']}")
    else:st.caption(f"{c.get('status','REVIEW')}{loc} — {c.get('reason','')}")


def _sb_render_current_renko(packet):
    scan=str(packet.get('_gpt_scan_id') or '')
    if not scan:return
    prefix='sb_current_renko:'+scan
    packet.pop('_sb_live_manual_renko',None);packet.pop('_sb_live_manual_sl',None)
    with st.expander('Manual Renko AURORA (optional before Ask GPT)',expanded=False):
        state=st.selectbox('Current Renko',['CHECK','BUY','SELL','NEUTRAL'],key=prefix+':state')
        sl=st.text_input('Current underlying Renko SL',key=prefix+':sl')
        if st.button('Confirm current observation',key=prefix+':confirm'):
            p=_cp.positive((_sb_authoritative_edge_context(packet).get('row') or {}).get('close'));v=_cp.positive(sl)
            valid=state=='NEUTRAL' or (state in ('BUY','SELL') and p is not None and v is not None and (v<p if state=='BUY' else v>p))
            if valid:st.session_state[prefix+':confirmed']=(state,sl,_cp.now_iso())
            else:st.error('Enter a valid current Renko observation and protective-side underlying SL.')
        saved=st.session_state.get(prefix+':confirmed')
        if saved and saved[:2]==(state,sl) and _edge_live_ok(packet) and _gpt_recent(packet.get('_gpt_completed_at')):
            packet['_sb_live_manual_renko']=state;packet['_sb_live_manual_sl']=_cp.positive(sl);packet['_sb_live_manual_at']=saved[2]
            st.caption('Confirmed for this scan only; no historical Renko reused.')
        else:st.caption('Ask GPT will request the current manual Renko if not confirmed here.')


def _sb_active_thesis_state(packet,e,direct):
    """Conservative evidence check; unresolved chronology stays REVIEW, not a new trade."""
    if e.get('type')!='DEFENCE_CONFIRMED':return 'UNRESOLVED'
    try:f=_cp.fp_identity(e,e.get('tf'))
    except ValueError:return 'UNRESOLVED'
    if f not in _sb_valid_fp_zones(packet):return 'UNRESOLVED'
    ctx=_sb_authoritative_edge_context(packet);px=_cp.positive(ctx.get('price'));at=_cp.ms(e.get('at'))
    if px is None or at is None:return 'UNRESOLVED'
    bars=packet.get('_sb_bias_tape') or []
    anchor=next((x for x in bars if _cp.ms(x.get('bar_ms'))==at and _cp.number(x.get('tf'))==f['tf']),None)
    if not anchor:return 'UNRESOLVED'
    try:book=json.loads(anchor.get('fp_hurdles_json') or '[]')
    except (TypeError,ValueError):return 'UNRESOLVED'
    if not isinstance(book,list):return 'UNRESOLVED'
    levels=[];ep=_cp.positive(anchor.get('close'))
    if ep is None:return 'UNRESOLVED'
    for z in book:
        if not isinstance(z,dict) or str(z.get('status') or '').upper() in ('RUN','BROKEN','INVALID','INACTIVE','NONE','CONSUMED','FAILED') or str(z.get('event_type') or '').upper()=='RUN_CONFIRMED' or _sb_boolish(z.get('breach_pending')):continue
        try:t=_cp.fp_identity(z,f['tf'])
        except ValueError:continue
        if t['tf']!=f['tf']:continue
        if direct=='LONG' and t['side']=='SUPPLY' and t['low']>ep:levels.append(t['low'])
        if direct=='SHORT' and t['side']=='DEMAND' and t['high']<ep:levels.append(t['high'])
    if not levels:return 'UNRESOLVED'
    target=min(levels) if direct=='LONG' else max(levels);stop=f['low'] if direct=='LONG' else f['high']
    # Require observed, contiguous recorded-TF history to call the old thesis alive.
    close_at=_cp.ms((ctx.get('row') or {}).get('bar_time'))
    if close_at is None or _cp.number(ctx.get('exec_tf'))!=f['tf']:return 'UNRESOLVED'
    step=int(f['tf']*60000)
    observed={_cp.ms(x.get('bar_ms')):_cp.positive(x.get('close')) for x in bars if _cp.number(x.get('tf'))==f['tf'] and not x.get('synthetic')}
    observed[close_at]=px
    if close_at<=at or close_at-at>step*2000 or (close_at-at)%step:return 'UNRESOLVED'
    path=[observed.get(t) for t in range(at+step,close_at+1,step)]
    if not path or any(x is None for x in path):return 'UNRESOLVED'
    if any((x<stop or x>=target) if direct=='LONG' else (x>stop or x<=target) for x in path):return 'UNRESOLVED'
    return 'ALIVE' if (px>f['high'] if direct=='LONG' else px<f['low']) else 'UNRESOLVED'


def _sb_show_directional_review(packet):
    state=packet.get('_sb_live_manual_renko'); direct='LONG' if state=='BUY' else 'SHORT' if state=='SELL' else ''
    if not direct:return
    for trade in packet.get('open_trades') or []:
        q=_cp.read_plan(trade)
        if q and q['trade_type']=='STRUCTURAL' and q['direction']!=direct and str(trade.get('status') or '').upper() in ('ACTIVE','OPEN'):
            st.error(f"AVOID opposing tactical {direct}: structural {q['direction']} campaign {trade.get('trade_id')} remains open. Manage locked FP SL first.");return
    for e in reversed(packet.get('_sb_l2_journey') or []):
        if e.get('kind')!='FP' or e.get('type') not in ('DEFENCE_CONFIRMED','RUN_CONFIRMED') or e.get('side') not in ('DEMAND','SUPPLY'):continue
        d=('LONG' if e.get('side')=='DEMAND' else 'SHORT') if e['type']=='DEFENCE_CONFIRMED' else ('SHORT' if e.get('side')=='DEMAND' else 'LONG')
        pct=_sb_event_half(packet,e.get('at'),e.get('tf'))
        if pct is None or not (pct<50 if d=='LONG' else pct>50):continue
        thesis=_sb_active_thesis_state(packet,e,d)
        if d!=direct:
            if thesis=='ALIVE':st.error(f'AVOID opposing tactical {direct}: verified earlier structural {d} journey remains intact. No execution is assumed.')
            else:st.warning(f'Opposing historical structural {d} event found. WAIT on tactical {direct} until current thesis invalidation/completion is verified in Ask GPT.')
            return
        st.caption(f'Prior correct-side structural {d} event found ({thesis}). Prefer Structural if still actionable; same-side tactical only if independently eligible without duplicate exposure.');break
    st.caption(f'Tactical {direct}: verify actual journey, independent target/R:R and no duplication. Ask GPT reconstructs the full structural thesis and applies the current locked gates before authorisation.')


def _sb_record_user_confirmed_trade(
    store: Any, packet: Dict[str, Any], side: str, contract_type: str,
    strike: Any, expiry: str, quantity: Any, thesis: str = '',
    entry_price: Any = '', invalidation: Any = '',
    option_premium: Any = '', premium_quote: Optional[Dict[str, Any]] = None,
    *, campaign_plan: Optional[Dict[str,Any]]=None, actual_fill: Any='',
) -> Dict[str, Any]:
    """Record actual user-confirmed execution. No recommendation or order implied."""
    instrument=str(packet.get('instrument') or '').strip().upper()
    side=str(side or '').upper(); contract_type=str(contract_type or '').upper()
    direct=_cp.exposure_direction(side,contract_type)
    qty=_cp.positive(quantity); fill=_cp.positive(actual_fill if contract_type not in ('CE','PE') else option_premium)
    if not instrument or not direct or qty is None or fill is None:raise ValueError('Actual instrument, side, contract, fill/premium and positive quantity required.')
    if contract_type in ('CE','PE') and not _cp.positive(strike):raise ValueError('Actual option strike required.')
    if contract_type in ('CE','PE','FUT') and not str(expiry or '').strip():raise ValueError('Actual contract expiry required.')
    if not campaign_plan or campaign_plan.get('direction')!=direct:raise ValueError('Confirmed trade type, exact underlying SL/target and direction required.')
    now=_cp.now_iso(); tid=f'SB-{uuid.uuid4().hex[:12].upper()}'
    leg={'leg_id':tid+'-E1','status':'ACTIVE','opened_at':now,'source':'USER_CONFIRMED_ANYTIME','side':side,
         'option_type':contract_type,'strike':_cp.positive(strike) if contract_type in ('CE','PE') else '',
         'expiry':str(expiry or '').strip(),'quantity':qty}
    if contract_type in ('CE','PE'):leg.update(entry_premium=fill,entry_premium_source='USER_CONFIRMED_ACTUAL_FILL')
    else:leg.update(entry_price=fill,entry_price_source='USER_CONFIRMED_ACTUAL_FILL')
    ref=_cp.positive(entry_price)
    if contract_type in ('CASH','FUT') and ref is None:ref=fill
    row=(_sb_authoritative_edge_context(packet).get('row') or {})
    md={'memory_schema':'SB_TRADE_USER_CONFIRMED_4','manual_anytime_entry':True,'entry_recorded_by_user':True,
        'entry_readiness_at_recording':'USER_EXECUTED_NOT_RULE_APPROVED_BY_RECORDING','origin_setup_name':'USER_RECORDED_TRADE',
        'origin_setup_direction':direct,'manual_entry_note':str(thesis or '').strip(),'management_family':'PRIMARY_CAMPAIGN_MANAGEMENT',
        'management_revision':0,'current_exposure_source':'USER_CONFIRMED_ANYTIME','recorded_at':now,
        'rulebook_version_at_recording':LEGACY_JOURNEY_VERSION,'policy_revision':_cp.POLICY,'campaign_plan':campaign_plan,
        'actual_entry_price':fill,'actual_entry_quantity':qty,'manual_entry_price_source':'USER_CONFIRMED_REFERENCE' if ref is not None else 'NOT_AVAILABLE'}
    if contract_type in ('CE','PE'):
        md.update(option_entry_premium=fill,option_entry_premium_source='USER_CONFIRMED_ACTUAL_FILL',active_option_entry_premium=fill,active_option_entry_premium_source='USER_CONFIRMED_ACTUAL_FILL')
    if premium_quote:md['option_quote_reference']=premium_quote
    market={'price':_sb_num(row.get('close')),'recorded_underlying_price':ref,'snapshot_at_recording':True,
            'edge_bar_time_ms':row.get('bar_time'),'exec_of':row.get('exec_of'),'actual_entry_timestamp_unknown':True}
    trade={'instrument':instrument,'trade_id':tid,'status':'ACTIVE','strategy_type':campaign_plan['trade_type'],
        'direction':direct,'created_at':now,'updated_at':now,'closed_at':'','scan_id':(packet.get('memory') or {}).get('scan_id') or '',
        'mode':'USER_RECORDED','action':'TRADE_TAKEN','thesis':str(thesis or '').strip() or 'Actual executed trade; recording is not approval.',
        'entry_reference':ref if ref is not None else '','target':campaign_plan['target'],'invalidation':campaign_plan['sl'],
        'legs_json':json.dumps([leg],separators=(',',':'),default=str),'market_state_json':json.dumps(market,separators=(',',':'),default=str),
        'metadata_json':json.dumps(md,separators=(',',':'),default=str)}
    if not _cp.read_plan(trade):raise ValueError('Campaign plan failed canonical alert validation.')
    return _sb_save_campaign_verified(store,trade)


def _sb_render_anytime_entry(store: Any, instrument: str, packet: Dict[str,Any]) -> None:
    key=f'anytime_recorded_{instrument}'
    if st.session_state.get(key):
        st.success(f"Trade saved and verified: {st.session_state[key]}.")
        if st.button('Record another executed trade',key=f'anytime_again_{instrument}'):
            st.session_state.pop(key,None);st.rerun()
        return
    st.caption('Record only actual executed exposure. A saved plan enables confirmed-close alerts; recording is not trade approval.')
    opt_enabled=bool((packet.get('mapping') or {}).get('odme_scan_enabled'))
    types=['CE','PE','FUT','CASH','OTHER'] if opt_enabled else ['FUT','CASH','OTHER']
    k=lambda field:f'campaign_entry:{instrument}:{field}'
    opt=st.selectbox('Executed contract type',types,key=k('contract'))
    side=st.selectbox('Executed side',['BUY','SELL'],key=k('side'))
    direct=_cp.exposure_direction(side,opt)
    st.caption(f'Underlying direction: {direct}')
    strike=st.text_input('Actual strike',key=k('strike')) if opt in ('CE','PE') else ''
    expiry=st.text_input('Actual expiry',key=k('expiry:'+opt)) if opt in ('CE','PE','FUT') else ''
    qty=st.text_input('Actual lots / quantity',key=k('qty'))
    quote=_sb_entry_quote(packet,opt,strike,expiry) if opt in ('CE','PE') else {}
    if quote:st.caption(f"Current indicative option premium: {quote['premium']:g} (not actual fill).")
    fill=st.text_input('Actual executed premium' if opt in ('CE','PE') else 'Actual execution price',key=k('fill:'+opt))
    ref=_sb_reference_price(packet)
    if ref.get('price') is not None:st.caption(f"Observed underlying reference: {ref['price']:g} ({ref['source']}).")
    underlying=st.text_input('Underlying entry reference (if known)',key=k('underlying'))
    thesis=st.text_input('Actual trade thesis / reason',key=k('thesis'))
    values=_sb_plan_fields(packet,direct,k('plan'))
    confirm=st.checkbox('I confirm actual execution and these exact underlying SL / target levels',key=k('confirm'))
    if st.button('I executed this trade — record campaign',type='primary',use_container_width=True,key=k('save'),disabled=not confirm):
        try:
            if not str(thesis or '').strip():raise ValueError('Enter the actual trade thesis.')
            if underlying.strip() and not _cp.positive(underlying):raise ValueError('Underlying reference must be positive or blank.')
            initial=_cp.positive(underlying) or (_cp.positive(fill) if opt not in ('CE','PE') else None)
            q=_cp.build_plan(values.pop('kind'),direct,values.pop('sl'),values.pop('target'),entry=initial,confirmed=confirm,**values)
            trade=_sb_record_user_confirmed_trade(store,packet,side,opt,strike,expiry,qty,thesis,underlying,q['sl'],fill if opt in ('CE','PE') else '',quote,campaign_plan=q,actual_fill=fill)
            tid=trade['trade_id'];packet['open_trades']=[t for t in packet.get('open_trades') or [] if str(t.get('trade_id'))!=tid]+[trade]
            packet['_gpt_campaign_changed']=True;st.session_state.public_superbrain_last=packet
            st.session_state[key]=tid;st.session_state['superbrain_notice']='Campaign plan recorded and read back. Scan again for fresh management.';st.rerun()
        except Exception as exc:st.error(f'Campaign not confirmed saved: {exc}')


def _sb_render_trade_confirmation(store: Any, instrument: str, packet: Dict[str, Any]) -> None:
    """Single recording path; dead legacy form removed (no redundant Sheet reads)."""
    _sb_render_anytime_entry(store, instrument, packet)


def _edge_live_ok(packet: Dict[str, Any]) -> bool:
    # A failed fresh Scan cannot leave a prior successful scan looking live.
    if packet.get('_scan_failed'):
        return False
    ctx = _sb_authoritative_edge_context(packet)
    row = ctx.get("row") or {}
    if not ctx.get("available") or not ctx.get("book_available"):
        return False
    tf = _sb_tf_key(row.get("tf"))
    required = _sb_tf_key(row.get("edge_required_exec_tf") or row.get("exec_tf"))
    if not (tf and required and tf == required and str(row.get("edge_tracking_state") or "").upper() == "ACTIVE"):
        return False
    dt=_sb_tv_close_dt("EDGE",row)
    if dt is None:return False
    mins=_sb_num(row.get("tf")) or 15.0
    # Exchange calendar is a safety restriction, never authorization to act.
    # Closed NSE/MCX sessions can be ANALYSED historically, not traded live.
    if packet.get('superbrain_build')==_sb8_build:
        if not packet.get('sb2_state') or row.get('schema_version')!='SB2':return False
        try:
            completed=datetime.fromisoformat(str(packet.get('_gpt_completed_at')).replace('Z','+00:00'))
        except (TypeError,ValueError):return False
        if session_status(str(packet.get('instrument') or ''),completed).get('is_open') is not True:return False
        age=(completed-dt.astimezone(timezone.utc)).total_seconds()
        return 0 <= age <= mins*60+90
    # Other private legacy functions retain their existing behaviour; not used by public V8 scan.
    if session_status(str(packet.get('instrument') or row.get('instrument') or ''))['state']=='CLOSED':
        return False
    age=(datetime.now(timezone.utc)-dt.astimezone(timezone.utc)).total_seconds()/60.0
    return -5.0 <= age <= max(3.0*mins,45.0)


def _edge_option_for_setup(row: Dict[str, Any]) -> str:
    md = _sb_setup_md(row)
    name = str(md.get("setup_name") or row.get("strategy_type") or "").upper()
    direction = str(md.get("direction") or row.get("direction") or "").upper()
    if "SHORT_CE" in name or "SHORT_CE" in direction:
        return "CE"
    if "SHORT_PE" in name or "SHORT_PE" in direction:
        return "PE"
    if "LONG" in direction or "BULLISH" in direction or name.startswith("LONG"):
        return "PE"
    if "SHORT" in direction or "BEARISH" in direction or name.startswith("SHORT"):
        return "CE"
    return ""


def _sb_live_break_entry_gate(setup: Dict[str, Any], packet: Dict[str, Any],
                              ctx: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Mandatory independent revalidation of a stored FP break *for new entries*.

    A stored PENDING_ENTRY is not current EDGE truth. The exact FP zone must
    now have RUN/RUN_CONFIRMED and price accepted beyond it. This does not
    rewrite campaign protections, stored setup records or user-recorded trades.
    """
    md = _sb_setup_md(setup)
    name = str(md.get("setup_name") or setup.get("strategy_type") or "").upper()
    if name not in {"SHORT_CE_AFTER_DEMAND_BREAK", "SHORT_PE_AFTER_SUPPLY_BREAK"}:
        return {"status": "PASS", "reason": ""}
    ctx = ctx if ctx is not None else _sb_authoritative_edge_context(packet)
    edge = ctx.get("row") or {}
    raw = ctx.get("raw") or {}
    fp = md.get("fp") if isinstance(md.get("fp"), dict) else {}
    side = "DEMAND" if name == "SHORT_CE_AFTER_DEMAND_BREAK" else "SUPPLY"
    zid = str(fp.get("zoneId") or fp.get("zone_id") or "").strip()
    lo, hi = _sb_num(fp.get("low")), _sb_num(fp.get("high"))
    if not zid or lo is None or hi is None or hi < lo:
        return {"status": "STALE", "reason": "Stored FP zone cannot be verified; wait for a fresh EDGE-confirmed break."}
    book = raw.get("fp_hurdle_book") if isinstance(raw.get("fp_hurdle_book"), dict) else {}
    candidates = [x for x in (book.get("hurdles") or []) if isinstance(x, dict)]
    # Typed fields provide a fallback when this FP is the currently selected FP.
    for suffix, zone_side in (("", str(edge.get("fp_side") or "").upper()),
                              ("d", "DEMAND"), ("s", "SUPPLY")):
        prefix = f"fp_{suffix}_" if suffix else "fp_"
        zone_id = edge.get(prefix + "zone_id")
        if zone_id not in (None, ""):
            candidates.append({
                "zone_id": zone_id, "side": zone_side,
                "low": edge.get(prefix + "low"), "high": edge.get(prefix + "high"),
                "status": edge.get(prefix + "status"),
                "event_type": edge.get(prefix + "event_type"),
                "context": edge.get(prefix + "context_state"),
                "breach_pending": edge.get(prefix + "breach_pending"),
                "bars_since_event": edge.get(prefix + "bars_since_event"),
                "event_time": edge.get(prefix + "event_time"),
            })
    matched = [z for z in candidates
               if str(z.get("zone_id") or "").strip() == zid
               and str(z.get("side") or "").upper() == side
               and _sb_num(z.get("low")) is not None
               and _sb_num(z.get("high")) is not None
               and abs(float(z.get("low")) - lo) < 1e-7
               and abs(float(z.get("high")) - hi) < 1e-7]
    if not matched:
        return {"status": "STALE", "reason": "Stored FP zone is not confirmed in the current EDGE map; await a fresh setup."}
    spot, bar_ms = _sb_num(edge.get("close")), _sb_num(edge.get("bar_time"))
    tf = _sb_num(edge.get("tf"))
    for z in matched:
        status = str(z.get("status") or "").upper()
        event = str(z.get("event_type") or "").upper()
        context = str(z.get("context") or z.get("context_state") or "").upper()
        if status != "RUN" or event != "RUN_CONFIRMED":
            continue
        if _sb_boolish(z.get("breach_pending")) or context in {"BREACH_PENDING", "WAITING_CONFIRM"}:
            continue
        age = _sb_num(z.get("bars_since_event"))
        if age is None or not 0 <= age <= 3:
            continue
        event_ms = _sb_num(z.get("event_time"))
        if bar_ms is None or tf is None or tf <= 0 or event_ms is None:
            continue
        if not 0 <= bar_ms - event_ms <= (age + 1.5) * tf * 60000:
            continue
        if spot is None or (side == "DEMAND" and spot >= lo) or (side == "SUPPLY" and spot <= hi):
            continue
        return {"status": "PASS", "reason": "Same-zone FP RUN confirmed by current EDGE."}
    # A stale confirmed RUN is historical context. Only a presently developing
    # BREACH_TEST remains a WAIT; neither state authorizes new entry.
    developing = any(
        str(z.get('event_type') or '').upper() in {'BREACH_TEST', 'BREACH_PENDING'}
        or str(z.get('context') or z.get('context_state') or '').upper() == 'BREACH_PENDING'
        for z in matched
    )
    if not developing:
        return {"status": "STALE", "reason": "FP break was previously confirmed or has expired; await a new EDGE event."}
    return {"status": "WAIT", "reason": (
        "Demand break is still pending; wait for EDGE to confirm FP RUN before SELL CE."
        if side == "DEMAND" else
        "Supply break is still pending; wait for EDGE to confirm FP RUN before SELL PE."
    )}


def _sb_defence_progress_after_event(side: str, lo: float, hi: float,
                                     spot: float, event_ms: float, edge: Dict[str, Any],
                                     raw: Dict[str, Any], packet: Dict[str, Any],
                                     zone: Optional[Dict[str, Any]]=None) -> Dict[str, str]:
    """Prevent a *played-out reaction* being sold as a fresh FP entry.

    Uses actual current TradingView ATR or real, continuous same-TF EDGE
    closes; and/or a subsequent observed opposite FP RUN. This is strictly
    a new-entry relevance filter. Original zones remain strategic context.
    Missing evidence does NOT manufacture a price-progress verdict; the
    separate exact-zone + recent-event gate still applies.
    """
    favourable = spot - hi if side == 'DEMAND' else lo - spot
    if favourable <= 0:
        return {'status': 'PASS', 'reason': 'Price remains near the reacting zone.'}

    # EDGE's own FP hurdle export provides volatility-normalized distance.
    # Trust the Pine-computed measure when it agrees with the current price
    # distance; never calculate a substitute for an existing TV field.
    observed_distance = _sb_num((zone or {}).get('distance_price'))
    distance_atr = _sb_num((zone or {}).get('distance_atr'))
    agrees = (observed_distance is not None and observed_distance > 0 and
              abs(observed_distance-favourable) <= max(0.25*favourable, 0.1*(hi-lo), 1e-6))
    if agrees and distance_atr is not None and distance_atr >= 1.5:
        return {'status': 'PLAYED_OUT', 'reason': (
            'The current EDGE FP book places price at least 1.5 ATR beyond the original '
            'defence; its earlier reaction is not a fresh entry opportunity.')}

    # This is an independently confirmed structural advance after the defence.
    # It is NOT a prediction that the opposite zone would have stopped price.
    book = raw.get('fp_hurdle_book') if isinstance(raw.get('fp_hurdle_book'), dict) else {}
    for z in (book.get('hurdles') or []):
        if not isinstance(z, dict) or str(z.get('side') or '').upper() != (
                'SUPPLY' if side == 'DEMAND' else 'DEMAND'):
            continue
        zl, zh = _sb_num(z.get('low')), _sb_num(z.get('high'))
        if zl is None or zh is None:
            continue
        ztime = _sb_num(z.get('event_time') or z.get('eventTime'))
        now_ms = _sb_num(edge.get('bar_time'))
        if not ztime or not now_ms or not event_ms <= ztime <= now_ms:
            continue
        if str(z.get('status') or '').upper() != 'RUN' or (
                str(z.get('event_type') or z.get('eventType') or '').upper() != 'RUN_CONFIRMED'):
            continue
        crossed = (side == 'DEMAND' and zl > hi and spot >= zh) or (
            side == 'SUPPLY' and zh < lo and spot <= zl)
        if crossed:
            return {'status': 'PLAYED_OUT', 'reason': (
                'Price already advanced through a subsequently confirmed opposing FP hurdle; '
                'the earlier defence remains market-history context, not a new entry trigger.')}

    # TradingView/Pine ATR is authoritative. Do not recompute Pine logic.
    atr = next((v for v in (_sb_num(raw.get(k)) for k in ('exec_atr', 'fp_atr'))
                if v is not None and v > 0), None)
    if atr is not None and favourable >= 1.5 * atr:
        return {'status': 'PLAYED_OUT', 'reason': (
            'Price has already moved at least 1.5 current EDGE ATR beyond the original defence; '
            'a fresh retest/event is required for a new entry.')}

    # If the Pine ATR is absent, real saved same-TF closes can establish
    # a conservative volatility-relative move-away. No synthetic bars,
    # interpolation, mixed-timeframe bars or future observations.
    if atr is None:
        tf = _sb_num(edge.get('tf'))
        now = _sb_num(edge.get('bar_time'))
        if tf and now and tf > 0:
            rows = []
            for item in (packet.get('_sb_bias_tape') or []):
                if not isinstance(item, dict) or item.get('synthetic_price_only'):
                    continue
                if _sb_num(item.get('tf')) != tf:
                    continue
                t, px = _sb_num(item.get('bar_ms')), _sb_num(item.get('close'))
                if t and px is not None and 0 <= now-t <= 20*tf*60000:
                    rows.append((t,px))
            rows.append((now,spot))
            rows = sorted({t:(t,p) for t,p in rows}.values())[-18:]
            changes = [abs(b[1]-a[1]) for a,b in zip(rows,rows[1:])
                       if 0 < b[0]-a[0] <= 1.5*tf*60000]
            if len(changes) >= 8:
                changes.sort()
                median = changes[len(changes)//2]
                if median > 0 and favourable >= 4 * median:
                    return {'status': 'PLAYED_OUT', 'reason': (
                        'Price has moved substantially beyond the original defence relative '
                        'to recent observed same-TF price changes; await a fresh interaction.')}

    return {'status': 'PASS', 'reason': 'The observed move-away threshold has not been reached.'}


def _sb_live_defence_entry_gate(setup: Dict[str, Any], packet: Dict[str, Any],
                                ctx: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Verify that a stored FP DEFENCE is *still* an actionable EDGE event.

    Level-2 SETUP rows are a historical event journal: PENDING_ENTRY can persist
    after the market has moved many zones away. A fresh ODME scan/strike cannot
    reactivate an obsolete defence. This is a display/new-entry freshness check,
    never a mutation of historical setup or existing-campaign management rules.
    """
    md = _sb_setup_md(setup)
    name = str(md.get('setup_name') or setup.get('strategy_type') or '').upper()
    if name in {'SHORT_CE_AFTER_DEMAND_BREAK', 'SHORT_PE_AFTER_SUPPLY_BREAK'}:
        return {'status': 'PASS', 'reason': ''}  # independent RUN gate below
    fp = md.get('fp') if isinstance(md.get('fp'), dict) else {}
    side = str(fp.get('side') or '').upper()
    if not ((side == 'DEMAND' and name.startswith('LONG_')) or
            (side == 'SUPPLY' and name.startswith('SHORT_'))):
        return {'status': 'STALE', 'reason': 'Historical setup direction/FP identity is not a current defence.'}

    zid = str(fp.get('zoneId') or fp.get('zone_id') or '').strip()
    lo, hi = _sb_num(fp.get('low')), _sb_num(fp.get('high'))
    if not zid or lo is None or hi is None or hi < lo:
        return {'status': 'STALE', 'reason': 'Stored FP identity or bounds are incomplete.'}

    ctx = ctx if ctx is not None else _sb_authoritative_edge_context(packet)
    edge, raw = ctx.get('row') or {}, ctx.get('raw') or {}
    spot, bar_ms, tf = (_sb_num(edge.get('close')),
                        _sb_num(edge.get('bar_time')), _sb_num(edge.get('tf')))
    if spot is None or bar_ms is None or tf is None or tf <= 0:
        return {'status': 'STALE', 'reason': 'No timestamped current EDGE observation.'}

    book = raw.get('fp_hurdle_book') if isinstance(raw.get('fp_hurdle_book'), dict) else {}
    zones = [z for z in (book.get('hurdles') or []) if isinstance(z, dict)]
    # Use the actual current EDGE book, never the historical setup's fp snapshot.
    # Typed fields cover the selected FP when its book row is not exported.
    for suffix, candidate_side in (('', str(edge.get('fp_side') or '').upper()),
                                    ('d', 'DEMAND'), ('s', 'SUPPLY')):
        prefix = f'fp_{suffix}_' if suffix else 'fp_'
        current_id = edge.get(prefix + 'zone_id')
        if current_id not in (None, ''):
            zones.append({
                'zone_id': current_id, 'side': candidate_side,
                'low': edge.get(prefix + 'low'), 'high': edge.get(prefix + 'high'),
                'valid': edge.get(prefix + 'valid'),
                'status': edge.get(prefix + 'status'),
                'context': edge.get(prefix + 'context_state'),
                'breach_pending': edge.get(prefix + 'breach_pending'),
                'event_type': edge.get(prefix + 'event_type'),
                'event_time': edge.get(prefix + 'event_time'),
                'bars_since_event': edge.get(prefix + 'bars_since_event'),
            })

    matching = [z for z in zones if
        str(z.get('zone_id') or z.get('zoneId') or '').strip() == zid and
        str(z.get('side') or '').upper() == side and
        _sb_num(z.get('low')) is not None and _sb_num(z.get('high')) is not None and
        abs(_sb_num(z.get('low'))-lo) <= 1e-7 and
        abs(_sb_num(z.get('high'))-hi) <= 1e-7]
    # Fail closed on contradictory RUN/breach versus defence snapshots for the
    # same exact FP in a single current EDGE row, rather than choosing the
    # more convenient event and presenting a false entry suggestion.
    if any(str(z.get('status') or '').upper() == 'RUN' or
           str(z.get('event_type') or z.get('eventType') or '').upper() in
               {'RUN','RUN_CONFIRMED','BREACH_TEST'} or
           _sb_boolish(z.get('breach_pending')) or
           str(z.get('context') or z.get('context_state') or '').upper() in
               {'BREACH_PENDING','RUN'} for z in matching):
        return {'status': 'STALE', 'reason': 'Current EDGE reports a RUN or breach for this FP; old defence is not live.'}

    for z in matching:
        if str(z.get('zone_id') or z.get('zoneId') or '').strip() != zid:
            continue
        if str(z.get('side') or '').upper() != side:
            continue
        zl, zh = _sb_num(z.get('low')), _sb_num(z.get('high'))
        if zl is None or zh is None or abs(zl - lo) > 1e-7 or abs(zh - hi) > 1e-7:
            continue
        if z.get('valid') not in (None, '') and not _sb_boolish(z.get('valid')):
            continue
        status = str(z.get('status') or '').upper()
        event = str(z.get('event_type') or z.get('eventType') or '').upper()
        context = str(z.get('context') or z.get('context_state') or '').upper()
        if status == 'RUN' or event in {'RUN', 'RUN_CONFIRMED', 'BREACH_TEST'}:
            continue
        if _sb_boolish(z.get('breach_pending')) or context in {'BREACH_PENDING', 'RUN'}:
            continue
        if not any(word in event for word in ('DEFENCE', 'DEFENSE', 'REJECT', 'HOLD')):
            continue
        age = _sb_num(z.get('bars_since_event', z.get('barsSinceEvent')))
        event_ms = _sb_num(z.get('event_time', z.get('eventTime')))
        # Both bar count and actual event timestamp must agree; an Apps Script
        # rewrite of a PENDING record must not renew its historic event.
        if age is None or not 0 <= age <= 3 or event_ms is None:
            continue
        elapsed = bar_ms - event_ms
        if not 0 <= elapsed <= (age + 1.5) * tf * 60000:
            continue
        # Defence only remains valid on the unbroken side of the actual zone.
        # For a demand defence, price may have bounced above its high; its
        # bounded event age (not an arbitrary price-distance rule) limits chase.
        if side == 'DEMAND' and spot < lo:
            continue
        if side == 'SUPPLY' and spot > hi:
            continue
        stage = _sb_defence_progress_after_event(side, lo, hi, spot, event_ms, edge, raw, packet, z)
        if stage['status'] != 'PASS':
            return stage
        return {'status': 'PASS', 'reason': 'Same-zone, current EDGE defence and price response verified.'}

    return {'status': 'STALE', 'reason': (
        'Stored FP defence is broken, no longer in the current EDGE book, '
        'or its defence event has already played out.'
    )}


def _edge_entry_matrix_for(row: Dict[str,Any],packet: Dict[str,Any])->Dict[str,Any]:
    opt=_edge_option_for_setup(row)
    if not opt or not _edge_live_ok(packet):return {'status':'WAIT','reason':'Current required EDGE or option direction unavailable.','choices':{}}
    ctx=_sb_authoritative_edge_context(packet)
    for gate in (_sb_live_break_entry_gate,_sb_live_defence_entry_gate):
        res=gate(row,packet,ctx)
        if res['status']!='PASS':return {'status':res['status'],'reason':res['reason'],'choices':{},'option_type':opt}
    if str(row.get('status') or '').upper()!='PENDING_ENTRY':return {'status':'WAIT','reason':'No pending FP event.','choices':{},'option_type':opt}
    lm=_sb_combined_level_ladder(packet,packet.get('analysis') or {})
    ladder=(lm.get('below') if opt=='PE' else lm.get('above')) or []
    assessment=_sb_odme_assessment(packet)
    if _edge_adverse_expansion(assessment,opt):
        return {'status':'AVOID','reason':'Adverse HIGH/ELEVATED expansion against sold '+opt+'.','choices':{},'option_type':opt}
    if str(assessment.get('regime') or '')=='UNKNOWN' or not expansion_known(assessment):
        return {'status':'WAIT','reason':'Directional expansion assessment unverified.','choices':{},'option_type':opt}
    expiry=str((packet.get('mapping') or {}).get('selected_expiry') or '')
    def listed(ot,boundary):
        values=list(reversed(_sb_live_option_strikes(packet))) if ot=='PE' else _sb_live_option_strikes(packet)
        return next((v for v in values if (v<boundary if ot=='PE' else v>boundary)
                     and _sb_genuine_intervening_barrier(ladder,v,ot) and _sb_entry_quote(packet,ot,v,expiry)),None)
    r=_edge_entry_matrix(opt,ctx.get('row',{}).get('exec_of'),assessment,ladder,bool(packet.get('odme_live')),
                         bool(lm.get('level_rank_reliable')),listed,None)
    # Structural and tactical trades require same-direction Renko; no neutral or opposite matrix entry.
    required='BULLISH' if opt=='PE' else 'BEARISH'
    r['choices']={k:v for k,v in (r.get('choices') or {}).items() if k==required}
    if r.get('status')=='ENTRY READY' and not any(x.get('status')=='ENTRY READY' for x in r['choices'].values()):r['status']='WAIT'
    r['level_map']=lm;r['trade_authorisation']='RANK_EVIDENCE_ONLY_REQUIRES_CURRENT_STRUCTURAL_OR_TACTICAL_GATES'
    r['structural_context']=_sb_structural_candidate(packet,row,opt)
    return r


def _sb_evaluate_pending_setup(row: Dict[str, Any], packet: Dict[str, Any]) -> Dict[str, Any]:
    """Overwrites legacy non-EDGE gates for the manual new-entry recording flow."""
    matrix = _edge_entry_matrix_for(row,packet)
    return {"status":matrix.get("status","WAIT"),"reason":matrix.get("reason", ""),
            "conditional_choices":matrix.get("choices",{}),"odme_satisfied":bool(packet.get("odme_live"))}


def _sb_new_campaign_decision(row: Dict[str, Any], packet: Dict[str, Any]) -> Dict[str, Any]:
    matrix = _edge_entry_matrix_for(row,packet)
    aurora = str(st.session_state.get(f"manual_aurora_{row.get('record_id')}") or "CHECK AURORA").upper()
    if matrix.get("status") != "ENTRY READY":
        return {"status":matrix.get("status","WAIT"),"reason":matrix.get("reason", ""),"option_type":_edge_option_for_setup(row)}
    choice = (matrix.get("choices") or {}).get(aurora)
    if not choice:
        return {"status":"WAIT","reason":"Check Renko AURORA and choose its bias before recording an entry.","option_type":matrix.get("option_type")}
    return {"status":choice.get("status","WAIT"),"reason":choice.get("reason", ""),
        "option_type":matrix.get("option_type"),"required_rank":choice.get("rank"),
        "strike":choice.get("strike"),"boundary":choice.get("boundary"),"level":choice.get("group"),
        "manual_aurora":aurora}


def _edge_previous_confirmed_row(packet:Dict[str,Any]) -> Dict[str,Any]:
    mem=packet.get("memory") or {}
    old=mem.get("prior_state") or {}
    prior=_sb_json(old.get("market_state_json", ""))
    rows=prior.get("tv") or []
    candidates=[r for r in rows if isinstance(r,dict) and str(r.get("source") or "").upper()=="EDGE"]
    return candidates[0] if candidates else {}


def _edge_locked_breaks(packet:Dict[str,Any],locked:Dict[str,Any],opt:str) -> Dict[str,Any]:
    ctx=_sb_authoritative_edge_context(packet)
    now=ctx.get("row") or {}
    previous=_edge_previous_confirmed_row(packet)
    tape = packet.get('_confirmed_edge_tape') or []
    # Use only actual recorded EDGE tape bars. No interpolation, session-gap
    # assumption or TF handoff can confirm a protection breach.
    now_ms = _sb_num(now.get('bar_time'))
    now_tf = _sb_tf_key(now.get('tf'))
    if now_ms is not None and now_tf:
        observed = {}
        for candle in tape:
            t = _sb_num(candle.get('bar_ms'))
            if t is not None and t < now_ms and _sb_tf_key(candle.get('tf')) == now_tf and _sb_num(candle.get('close')) is not None:
                observed[t] = candle
        if observed:
            closest = observed[max(observed)]
            previous = {'close':closest.get('close'),'tf':closest.get('tf'),
                        'bar_time':closest.get('bar_ms')}
    current_px=_sb_num(now.get("close"))
    prior_px=_sb_num(previous.get("close"))
    same_tf=bool(_sb_tf_key(now.get("tf")) == _sb_tf_key(previous.get("tf")))
    now_time=_sb_num(now.get("bar_time"))
    old_time=_sb_num(previous.get("bar_time"))
    tf_mins=_sb_num(now.get("tf"))
    consecutive=bool(tf_mins and old_time is not None and now_time is not None and
        0 < now_time-old_time <= tf_mins*60000*1.1)
    distinct_bars=bool(same_tf and consecutive)
    ret={}
    for rank in (1,2,3):
        data=locked.get(f"l{rank}") or {}
        value=_sb_num(data.get("boundary"))
        # Explicit EDGE RUN on an FP coincident with this *locked* barrier is
        # authoritative even if the user's manual ODME scans skipped intervening bars.
        labels=' '.join(data.get('labels') or []).upper()
        fp_match=False
        if 'FP' in labels and value is not None:
            for h in (ctx.get('hurdles') or []):
                if str(h.get('status') or h.get('event_type') or '').upper() != 'RUN': continue
                side=str(h.get('side') or '').upper()
                if side != ('DEMAND' if opt=='PE' else 'SUPPLY'): continue
                lo=_sb_num(h.get('low'));hi=_sb_num(h.get('high'))
                if lo is None or hi is None: continue
                if lo-1e-9 <= value <= hi+1e-9: fp_match=True;break
        ret[f"l{rank}"]=_edge_protection_broken(opt,current_px,value,confirmed_fp_run=fp_match,
            accepted_two_bars=bool(distinct_bars and prior_px is not None and value is not None and
                (prior_px<value if opt=="PE" else prior_px>value)))
    ret["has_previous_bar"]=distinct_bars
    return ret


def _edge_manage_legacy_trade(packet:Dict[str,Any], trade:Dict[str,Any]) -> List[Dict[str,Any]]:
    """Locked L2/L3 break management, without AURORA or additional opposing legs."""
    ctx=_sb_authoritative_edge_context(packet)
    of=str((ctx.get("row") or {}).get("exec_of") or "NEUTRAL")
    odme=_sb_odme_data(packet)
    assessed=_sb_odme_assessment(packet)
    tmd=_sb_json(trade.get("metadata_json",""))
    locked=tmd.get("locked_protection") or {}
    results=[]
    for item in _sb_active_leg_rows(trade):
        leg=item["leg"]
        opt=str(leg.get("option_type") or "").upper()
        if str(leg.get("side") or "").upper()!="SELL" or opt not in {"CE","PE"}:
            continue
        strike=_sb_num(leg.get("strike"))
        if strike is None:
            continue
        if not _edge_live_ok(packet) or not locked or locked.get("option_type")!=opt:
            results.append({"action":"REVIEW","option_type":opt,"strike":strike,
                "reason":"No verified current EDGE/locked protective levels. Reconfirm protection; no inferred break or invented roll.","leg_id":item["leg_id"]})
            continue
        protected_rank=int(locked.get("protective_rank") or 0)
        if protected_rank<=0:
            results.append({"action":"REVIEW","option_type":opt,"strike":strike,
                "reason":"There is no verified mapped protection ahead of the sold strike. Do not wait for a level behind the strike.","leg_id":item["leg_id"]})
            continue
        broken=_edge_locked_breaks(packet,locked,opt)
        risk_rank=protected_rank if _edge_direction(of)==_edge_option_direction(opt) else max(1,protected_rank-1)
        level=_sb_num((locked.get(f"l{risk_rank}") or {}).get('boundary'))
        spot=_sb_num(ctx.get('price'))
        crossed=spot is not None and level is not None and (spot < level if opt=='PE' else spot > level)
        confirmed=any(broken.get(f"l{i}") for i in range(risk_rank,protected_rank+1))
        if crossed and not confirmed:
            results.append({"action":"EXIT REVIEW","option_type":opt,"strike":strike,
                "leg_id":item['leg_id'],"required_rank":risk_rank,
                "locked_l2":(locked.get('l2') or {}).get('boundary'),
                "locked_l3":(locked.get('l3') or {}).get('boundary'),"of_control":of,
                "reason":f"Price has crossed locked L{risk_rank}, but this scan has not verified a confirmed FP RUN or consecutive EDGE closes. Check the chart and risk urgently; do not treat protection as intact."})
            continue
        odme_adverse=_edge_adverse_expansion(assessed,opt) if packet.get("odme_live") else False
        safer=_sb_num(_sb_first(odme,"safer_sell_pe","safe_pe") if opt=="PE" else _sb_first(odme,"safer_sell_ce","safe_ce"))
        if not packet.get("odme_live") or (not expansion_known(assessed) and not odme_adverse):
            # A confirmed EDGE break remains a risk warning even when ODME scan failed.
            risk_rank=protected_rank if _edge_direction(of)==_edge_option_direction(opt) else max(1,protected_rank-1)
            if any(broken.get(f"l{i}") for i in range(risk_rank,protected_rank+1)):
                action={"action":"EXIT REVIEW","reason":"Protection broke but fresh ODME failed. Review/close risk; don't assume saved safer strike is live.","required_rank":risk_rank}
            else:
                action={"action":"HOLD / RECHECK ODME","reason":"No locked structural break confirmed; fresh ODME required for a live option decision.","required_rank":risk_rank}
        else:
            action=_edge_campaign_decision(opt,of,bool(broken.get('l2')),bool(broken.get('l3')),
                odme_adverse,safer,strike,protective_rank=protected_rank,
                broken_l1=bool(broken.get('l1')))
            if action['action']=='HOLD':
                action['reason']+=" ROLL IN is optional only when a fresh scan verifies sufficient premium benefit and maintained protection."
        if action.get('action') == 'ROLL OUT' and action.get('target') is not None:
            check = _sb_roll_target_check(packet, leg, action['target'], 'OUT', trade=trade)
            if not check.get('eligible'):
                action = {'action': 'EXIT REVIEW', 'reason':
                          'Outward target NOT verified: ' + str(check.get('reason')) +
                          ' Existing risk trigger still requires urgent review.',
                          'required_rank': risk_rank}
            else:
                action['target_check'] = check
        # Only explore inward rolls after the higher-priority risk branch clears.
        if action.get('action') == 'HOLD' and not crossed and not odme_adverse:
            candidate = _sb_roll_in_opportunity(packet, leg, trade, of, locked)
            if candidate:
                action = candidate
        action.update({"option_type":opt,"strike":strike,"leg_id":item['leg_id'],
            "locked_l2":(locked.get("l2") or {}).get("boundary"),
            "locked_l3":(locked.get("l3") or {}).get("boundary"),
            "of_control":of})
        results.append(action)
    return results


def _sb_render_cash_confirmed_campaigns(store: Any,instrument: str,packet: Dict[str,Any],bias: Dict[str,Any],healthy: bool)->None:
    trades=[t for t in packet.get('open_trades') or [] if str(t.get('status') or '').upper() in ('ACTIVE','OPEN')]
    if not trades:return
    st.markdown('### Active campaigns')
    for trade in trades:
        st.write(f"**{trade.get('trade_id')} · {_sb_exposure_text(trade)}**")
        _sb_render_campaign_plan(store,packet,trade)
        decisions=_edge_manage_trade(packet,trade) if healthy else [{'action':'REVIEW','reason':'PAUSED — no verified live EDGE.'}]
        for d in decisions:
            readout=_sb_campaign_plain_language(trade,d,bias,packet)
            packet.setdefault('_gpt_campaign_reference',[]).append({'trade_id':trade.get('trade_id'),'decision':d,'display':readout})
            st.markdown(f"**Plan:** {readout['status']}")
            st.write(f"**Behaviour:** {readout['behavior']}")
            st.info(f"**{readout['action']}** — {readout['reason']}")
        with st.expander('Record executed management adjustment',expanded=False):
            _sb_render_management_confirmation(store,packet,trade,{},packet.get('analysis') or {},final_decisions=decisions)


def _sb_render_edge_cash_terminal(store: Any, instrument: str, packet: Dict[str, Any]) -> None:
    """Public EDGE-only mode: saved ODME history can explain bias, never authorize entries."""
    ctx = _sb_authoritative_edge_context(packet)
    row = ctx.get("row") or {}
    healthy = _edge_live_ok(packet)
    _sb_render_freshness(packet)
    cash_bias = _sb_show_market_bias(packet, ctx, healthy) or {}
    _sb_render_cash_confirmed_campaigns(store,instrument,packet,cash_bias,healthy)
    if healthy:_sb_show_directional_review(packet)
    with st.expander('Record trade taken (anytime — including WAIT)', expanded=False):
        _sb_render_anytime_entry(store,instrument,packet)
    if not healthy:
        market=session_status(instrument)
        if market['state']=='CLOSED':
            st.info('**NO LIVE ENTRY — MARKET CLOSED.** Previous-session EDGE context is available above; wait for a fresh session before acting.')
        else:
            st.error('**WAIT** — EDGE feed is not live or not on its required execution timeframe.')
        return
    pending = [s for s in _sb_pending_setups(store, instrument, packet) if
               str(s.get('status') or '').upper() == 'PENDING_ENTRY']
    if not pending:
        st.info("No fresh FP entry setup. An earlier still-actionable structural event or independent tactical journey may qualify; use Ask GPT. FP touch alone is not an entry.")
        return
    st.markdown('### Renko AURORA')
    emitted=0
    for setup in pending:
        md=_sb_setup_md(setup)
        fp=md.get('fp') if isinstance(md.get('fp'),dict) else {}
        name=str(md.get('setup_name') or setup.get('strategy_type') or '')
        # A previously saved READY setup is not by itself a fresh FP signal.
        # Match it with the current EDGE FP book by zone ID and side.
        same=[]
        zone_id=str(fp.get('zoneId') or fp.get('zone_id') or '').strip()
        zone_side=str(fp.get('side') or '').upper()
        for z in ctx.get('hurdles') or []:
            zid=str(z.get('zone_id') or z.get('zoneId') or '').strip()
            zside=str(z.get('side') or '').upper()
            if zid and zone_id and zid==zone_id and zside==zone_side:
                same.append(z)
        for suffix,side in (('d','DEMAND'),('s','SUPPLY'),('','')):
            zid=str(row.get(f'fp_{suffix}_zone_id' if suffix else 'fp_zone_id') or '').strip()
            if zid and zone_id and zid==zone_id:
                if suffix=='' and str(row.get('fp_side') or '').upper()!=zone_side:continue
                pfx=f'fp_{suffix}_' if suffix else 'fp_'
                same.append({'side':zone_side,'zone_id':zid,
                    'event_type':row.get(pfx+'event_type'),'status':row.get(pfx+'status'),
                    'context_state':row.get(pfx+'context_state'),
                    'bars_since_event':row.get(pfx+'bars_since_event'),
                    'low':row.get(pfx+'low'),'high':row.get(pfx+'high')})
        if not same and 'AFTER_' not in name.upper():
            continue  # Previous FP is no longer in current EDGE: no stale recommendations.
        is_break='AFTER_' in name.upper() and 'BREAK' in name.upper()
        if same:
            # Prefer the typed current FP event over an older hurdle snapshot.
            now_fp=next((z for z in same if z.get('event_type')), same[0])
            values=dict(fp)
            for dst,keys in {'eventType':('event_type','eventType'),
                             'status':('status',),'contextState':('context_state','context','contextState'),
                             'barsSinceEvent':('bars_since_event','barsSinceEvent')}.items():
                new_val=next((now_fp.get(k) for k in keys if now_fp.get(k) not in (None,'')),None)
                if new_val is not None:values[dst]=new_val
        else:
            values=dict(fp)
        # For stored accepted-break alerts, do not require the failed FP still in
        # the current book. However, require a recent trigger and continued
        # acceptance beyond the original boundary.
        if is_break:
            ms=_sb_num(md.get('trigger_ref_close_ms'))
            now_ms=_sb_num(row.get('bar_time'))
            tf=_sb_num(row.get('tf')) or 15.0
            if ms is None or now_ms is None or not (0<=now_ms-ms<=tf*60000*3):
                continue
        key=str(setup.get('record_id') or name)
        aur={'BUY':'BULLISH','SELL':'BEARISH','NEUTRAL':'NEUTRAL'}.get(packet.get('_sb_live_manual_renko'),'CHECK')
        dec=_edge_cash_entry_signal(name,values,ctx.get('price'),healthy,aur)
        packet.setdefault('_gpt_entry_reference',[]).append({'setup':setup,'current_fp':values,'manual_renko':aur,'decision':dec})
        if dec.get('status')=='WAIT':
            st.warning(f"**WAIT** — {dec['reason']}")
        elif dec.get('status')=='ENTRY READY':
            st.info(f"**{dec['direction']} — FP candidate only** · {dec['reason']} Confirm correct event half, actual protection, target/RR and current campaign priority via Ask GPT.")
        else:
            st.info(f"**{dec.get('direction') or 'WAIT'} if AURORA {dec.get('required_aurora') or 'agrees'}** · {dec['reason']}")
        if dec.get('direction'):
            emitted += 1
    if not emitted:
        st.warning('**WAIT** — No current, verified FP defence or accepted break qualifies as a cash entry. Await a fresh EDGE Level 2 event.')
    # Option campaign recording and ODME panels are deliberately not called here.


def _sb_show_market_bias(packet: Dict[str, Any], ctx: Dict[str, Any], healthy: bool) -> None:
    """One preferred, conditional market forecast — DISPLAY ONLY.

    Keep the original intelligent_bias result for all legacy campaign commentary;
    only the visible Bias panel uses the new forecast. Neither history nor
    forecast is passed into any entry, strike, management or order decision.
    """
    rows = packet.get("tv_rows")
    if hasattr(rows, "to_dict"):
        tv_rows = rows.to_dict("records")
    elif isinstance(rows, list):
        tv_rows = [r for r in rows if isinstance(r, dict)]
    else:
        tv_rows = []
    odme = _sb_odme_assessment(packet) if packet.get("odme_live") else None
    edge_row = ctx.get("row") or {}
    symbol = str(packet.get('instrument') or edge_row.get('instrument') or '')
    market = session_status(symbol)
    historic = (market['state'] == 'CLOSED' and
                last_session_snapshot(symbol, edge_row.get('bar_time')) and
                str(edge_row.get('edge_tracking_state') or '').upper() == 'ACTIVE' and
                _sb_tf_key(edge_row.get('tf')) == _sb_tf_key(edge_row.get('edge_required_exec_tf') or edge_row.get('exec_tf')))
    if (healthy or historic) and '_sb_bias_tape' not in packet:
        packet['_sb_bias_tape'] = read_edge_tape(get_store(), symbol, include_fp_journey=True)
    tape = packet.get('_sb_bias_tape') or [] if (healthy or historic) else []
    # Legacy result is preserved for the rest of SuperBrain, especially existing
    # cash campaign descriptions. The new outlook must not rewrite it.
    result = intelligent_bias(
        edge=edge_row,
        history=tape,
        tv_rows=tv_rows,
        odme=odme,
        edge_fresh=bool(healthy or historic),
        now_ms=_sb_num(edge_row.get('bar_time')) if historic else None,
    )
    outlook = None
    if (healthy or historic) and edge_row:
        try:
            sb_store = get_store()
            if '_sb_outlook_histories' not in packet:
                packet['_sb_outlook_histories'] = (
                    read_optional_history(sb_store, symbol, edge_row),
                    # Historical snapshots are display-only context even if
                    # fresh ODME scanning is disabled for this instrument.
                    read_odme_snapshot_history(sb_store, symbol, edge_row, enabled=True),
                )
            opt_history, odme_history = packet['_sb_outlook_histories']
            if '_sb_l2_journey' not in packet:
                # All retained Level 2 FP events across actual TF handoffs;
                # alert/watcher behaviour is untouched. No new sheet writes.
                packet['_sb_l2_journey'] = read_level2_history(sb_store, symbol, edge_row)
            # Only the display-only outlook receives current options levels.
            # All existing bias, strikes and campaign decisions retain the
            # original ODME assessment and locked trading authority.
            outlook_odme = None
            if odme:
                outlook_odme = dict(odme)
                live_odme = ((packet.get('odme_outcome') or {}).get('result') or {})
                snapshot = _sb_odme_data(packet)
                if isinstance(live_odme, dict) and isinstance(snapshot, dict):
                    for field in ('ts','expiry','odme_tilt','option_poc',
                                  'active_ce_wall','active_pe_wall','ce_wall',
                                  'pe_wall','bullish_score','bearish_score',
                                  'upside_expansion_band','downside_expansion_band','usable_oi_count'):
                        if _sb_has_value(snapshot.get(field)):
                            outlook_odme[field] = snapshot[field]
            outlook = formulate_market_outlook(
                edge_row, tape, opt_history, odme_history, current_odme=outlook_odme,
                strategic_context=(packet.get('memory') or {}).get('strategic_context') or {},
                selected_expiry=str((packet.get('mapping') or {}).get('selected_expiry') or ''),
                l2_history=packet.get('_sb_l2_journey') or [],
            )
            # Display-only monitor; journal genuine live forecasts only. Fail back to
            # the original narrative if Sheet ledger or optional memory is unavailable.
            try:
                journal = None
                if healthy and not historic:
                    try: journal = JourneyJournal(sb_store)
                    except Exception: pass  # commentary can still use retained Sheet history
                fresh = _mj_verified_live_odme(edge_row, outlook_odme, str((packet.get('mapping') or {}).get('selected_expiry') or ''))
                outlook = enhance_outlook(outlook, edge_row, tape, opt_history, odme_history,
                    packet.get('_sb_l2_journey') or [], fresh, journal=journal,
                    asof=int(datetime.now(timezone.utc).timestamp()*1000) if healthy and not historic else None)
            except Exception:
                pass

        except Exception:
            outlook = None  # Never affect existing trade decisions.
    if historic:
        latest = _sb_tv_close_dt('EDGE', edge_row)
        last_at = latest.astimezone(ZoneInfo('Asia/Singapore')).strftime('%d %b %H:%M SGT') if latest else 'last recorded close'
        st.info(f"**MARKET CLOSED — LAST RECORDED SESSION** · {last_at}. "
                "Bias is historical; no new entry or automatic campaign action until fresh EDGE data arrives after reopening.")
    # Reference only: independent ChatGPT reasoning can compare the actual app outlook.
    packet['_gpt_outlook_reference'] = outlook or {}
    if outlook and outlook.get('label') != 'UNAVAILABLE':
        # Exact existing headline layout; append the price of this confirmed
        # EDGE observation, never a previous saved scan or live option quote.
        edge_price = _sb_num(edge_row.get('close'))
        price_text = (f" · {symbol} {_fmt_num(edge_price, decimals=2)}" if edge_price is not None and symbol else "")
        st.markdown(f"**SuperBrain Bias: {outlook['label']}{price_text}** · "
                    f"{str(outlook.get('evidence_quality') or 'LOW').title()} evidence agreement")
        st.markdown(str(outlook.get('commentary') or ''))
        # Independent short explanation: the four existing narrative sections
        # remain byte-for-byte owned by the outlook module.
        if outlook.get('why_commentary'):
            st.markdown('**Why this view?**')
            st.markdown(str(outlook['why_commentary']))
    else:
        # Fallback when optional history is missing, market data is stale or an
        # independent intelligence reader fails: do not manufacture a forecast.
        st.markdown(f"**SuperBrain Bias: {result.get('label') or 'UNAVAILABLE'}**")
        st.write(result.get('basis') or 'Insufficient verified history for a directional forecast.')
    return result


def _sb_campaign_plain_language(trade: Dict[str,Any], decision: Dict[str,Any],
                                bias: Dict[str,Any], packet: Dict[str,Any]) -> Dict[str,str]:
    """Explain the *unchanged* locked-rule management action, never change it.

    The user's explicitly supplied underlying-price invalidation overrides the
    display call if crossed, without mutating trade records or sending orders.
    """
    raw_action=str(decision.get('action') or 'REVIEW').upper()
    display={'CLOSE':'EXIT','ROLL FARTHER':'ROLL OUT','EXIT REVIEW':'EXIT — VERIFY BREAK',
             'HOLD / RECHECK ODME':'HOLD — RECHECK ODME'}.get(raw_action,raw_action)
    reason=str(decision.get('reason') or '').strip()
    md=_sb_json(trade.get('metadata_json') or '')
    option=str(decision.get('option_type') or '').upper()
    plan=_cp.read_plan(trade)
    expected=('BULLISH' if plan['direction']=='LONG' else 'BEARISH') if plan else ('BEARISH' if option=='CE' else 'BULLISH' if option=='PE' else str(trade.get('direction') or '').upper())
    bias_name=str(bias.get('label') or '').upper()
    # A label such as BEARISH PRESSURE / DOWNSIDE FAILURE describes bearish
    # *control* failing to move price. It is not a bearish price verdict.
    pressure_failure=('DOWNSIDE FAILURE' in bias_name or 'UPSIDE FAILURE' in bias_name)
    market_side=('' if pressure_failure else
                 'BULLISH' if bias_name.startswith(('BULLISH','STRONG BULLISH')) else
                 'BEARISH' if bias_name.startswith(('BEARISH','STRONG BEARISH')) else '')

    # Compare the live underlying with the actual stored underlying reference,
    # when available, BEFORE describing the market as helping/hurting the leg.
    # This comparison is for explanation ONLY: no inferred option P&L, fresh
    # entry permission, or alteration of HOLD/ROLL/EXIT protection rules.
    edge_row=(_sb_authoritative_edge_context(packet).get('row') or {})
    spot=_sb_num(edge_row.get('close'))
    recorded=_sb_json(trade.get('market_state_json') or '')
    record_price=_sb_num(recorded.get('recorded_underlying_price'))
    # Some legacy user-recorded campaigns stored only `price` at recording.
    if record_price is None and recorded.get('snapshot_at_recording') is True:
        record_price=_sb_num(recorded.get('price'))
    # A rolled campaign may have a different entry anchor: do not compare it
    # against a superseded initial trade-recording price.
    if _sb_num(md.get('management_revision')) not in (None, 0):
        record_price=None
    price_effect='UNKNOWN'
    if (not plan and option in {'PE','CE'} and spot is not None and record_price is not None
            and record_price>0 and _edge_live_ok(packet)):
        difference=(spot-record_price)/record_price
        if abs(difference)>=0.001:  # Ignore small changes (0.10%) around recording.
            favourable=(difference>0) if option=='PE' else (difference<0)
            price_effect='FAVOURABLE' if favourable else 'ADVERSE'
        else:
            price_effect='FLAT'

    # Explain observed price progress distinctly from TradingView OF pressure.
    # The existing EDGE intelligence narrative below supplies the OF/MTF detail.
    if price_effect=='FAVOURABLE':
        trade_read=(f'Underlying moved from {_sb_fmt_level(record_price)} to '
                    f'{_sb_fmt_level(spot)}, favouring the sold {option} on price. '
                    'This is not an option-premium P&L assessment.')
    elif price_effect=='ADVERSE':
        trade_read=(f'Underlying moved from {_sb_fmt_level(record_price)} to '
                    f'{_sb_fmt_level(spot)}, against the sold {option} on price. '
                    'Review protection even if no locked break is confirmed.')
    elif price_effect=='FLAT':
        trade_read='Underlying is near its recorded reference; OF alone does not establish price direction.'
    elif pressure_failure:
        trade_read='The earlier buying/selling pressure has failed to retain its price progress; its OF label alone is not a directional price verdict.'
    else:
        trade_read='Market pressure is contextual; price impact on this exposure is not verified against a recorded underlying reference.'
    natural=str(bias.get('commentary') or '').strip()
    paragraphs=[part.strip() for part in natural.split('\n\n') if part.strip()]
    # The first paragraph explains execution control, cross-timeframe agreement
    # and its actual price effectiveness. Include the second only when it
    # contains material zone/delta or liquidity intelligence.
    if paragraphs:
        narrative=paragraphs[0]
        if len(paragraphs)>1:
            nextpart=paragraphs[1]
            if any(word in nextpart.lower() for word in
                   ('delta', 'defence', 'defense', 'liquidity', 'sweep', 'break', 'rejection')):
                narrative+=' '+nextpart.split('. ')[0].rstrip('.')+'.'
        commentary=trade_read+' '+narrative
    else:
        commentary=trade_read+' EDGE has not yet confirmed the market direction or zone response.'
    if raw_action=='REVIEW':
        status='PROTECTION NOT VERIFIED'
    elif raw_action=='EXIT REVIEW':
        status='POSSIBLE PROTECTION FAILURE — CONFIRM URGENTLY'
    elif raw_action in {'ROLL OUT','ROLL FARTHER','CLOSE'}:
        status='PLAN REQUIRES ACTION — RISK MANAGEMENT TRIGGERED'
    elif raw_action=='ROLL IN':
        status='ON PLAN — INWARD ROLL OPPORTUNITY VERIFIED BY LOCKED RULES'
    elif raw_action=='HOLD / RECHECK ODME':
        status='STRUCTURE NOT CONFIRMED BROKEN — ODME UNAVAILABLE'
    elif price_effect=='ADVERSE':
        status='ON WATCH — UNDERLYING MOVE AGAINST THIS EXPOSURE'
    elif price_effect=='FAVOURABLE':
        # A recovery can favour a sold PE even while bearish OF persists.
        # Preserve caution without claiming that the market moved against it.
        flow=str(edge_row.get('exec_of') or '').upper()
        of_opposes=(expected=='BULLISH' and 'BEARISH' in flow) or (expected=='BEARISH' and 'BULLISH' in flow)
        if 'REVERSAL RISK' in bias_name:
            status=f'ON WATCH — REVERSAL RISK; PRICE FAVOURS SOLD {option}'
        elif of_opposes:
            pressure='BEARISH' if expected=='BULLISH' else 'BULLISH'
            status=f'ON WATCH — PRICE FAVOURS SOLD {option}; {pressure} OF PERSISTS'
        else:
            status=f'ON PLAN — UNDERLYING MOVE FAVOURS SOLD {option}'
    elif market_side and expected and market_side!=expected:
        status='ON WATCH — OPPOSING PRESSURE; PRICE IMPACT UNVERIFIED'
    elif 'REVERSAL RISK' in bias_name:
        status='ON WATCH — REVERSAL RISK AGAINST THE PLAN'
    elif ('UPSIDE FAILURE' in bias_name and expected=='BULLISH') or (          'DOWNSIDE FAILURE' in bias_name and expected=='BEARISH'):
        status='ON WATCH — THE MARKET IS NOT REWARDING THE ORIGINAL PRESSURE'
    elif ('REBOUND DEVELOPING' in bias_name and expected=='BEARISH') or ('PULLBACK' in bias_name and expected=='BULLISH'):
        status='ON PLAN, BUT COUNTER-PRESSURE DEVELOPING'
    else:
        status='ON PLAN — NO CONFIRMED LOCKED BREAK' if raw_action=='HOLD' else 'PLAN REQUIRES ACTION'
    # A manual entry note is historical, not today's objective market verdict.
    entry_thesis=(str(md.get('manual_entry_note') or '').strip()
                  if md.get('manual_anytime_entry') else '')
    # An explicit underlying-price stop from the user has priority even when
    # FP/ODME management is otherwise HOLD. Never infer a stop from market bias.
    invalidation=_sb_num(trade.get('invalidation'))
    spot=_sb_num((_sb_authoritative_edge_context(packet).get('row') or {}).get('close'))
    if not _cp.read_plan(trade) and invalidation is not None and spot is not None and _edge_live_ok(packet) and expected in {'BULLISH','BEARISH'}:
        violated=spot<=invalidation if expected=='BULLISH' else spot>=invalidation
        if violated:
            display='EXIT — USER INVALIDATION'
            status='USER-LOCKED PLAN INVALIDATED'
            reason='Current underlying price has crossed the invalidation level you recorded; do not treat the existing HOLD/roll map as permission to ignore your stop.'
    if plan:
        status=f"{plan['trade_type']} {plan['direction']} · SL {_sb_fmt_level(plan['sl'])} · Target {_sb_fmt_level(plan['target'])}"
        commentary=(paragraphs[0] if paragraphs else 'Current EDGE journey reviewed against the locked underlying plan.')
        if spot is not None:commentary=f'Observed EDGE close {_sb_fmt_level(spot)}. '+commentary
        display=raw_action if raw_action!='EXIT REVIEW' or 'ODME' in reason else 'EXIT — VERIFY BREAK'
    if not commentary:
        commentary='EDGE price journey is not independently verified on this scan.'
    return {'status':status,'behavior':commentary,'action':display,
            'reason':reason,'entry_thesis':entry_thesis}


def _sb_render_ask_gpt(slot: Any, store: Any, packet: Dict[str, Any]) -> None:
    """Optional GPT handoff; never modifies trading policy, alerts or campaign records."""
    from html import escape
    with slot.container():
        if packet.get('_scan_failed') or not packet.get('_gpt_scan_id'):
            st.caption('Ask GPT: scan again to prepare a verified handoff.')
            return
        if packet.get('_gpt_scan_policy_version')!=RULEBOOK_VERSION or packet.get('superbrain_build')!=_sb8_build:
            st.caption('Ask GPT: scan again under the current verified rulebook.')
            return
        if packet.get('_gpt_campaign_changed'):
            st.caption('Ask GPT: scan again; recorded campaign exposure or protection changed after this scan.')
            return
        if not _gpt_recent(packet.get('_gpt_completed_at')):
            st.caption('Ask GPT: scan again; the five-minute handoff window has elapsed.')
            return
        if not packet.get('_gpt_prompt'):
            try:
                ctx=_sb_authoritative_edge_context(packet)
                # Raw book is already inside the selected EDGE row. Remove its
                # duplicate parsed representation to stay within Sheet limits.
                edge={k:v for k,v in ctx.items() if k not in ('raw','hurdles')}
                # Preserve full raw source once; do not duplicate large arrays in a Sheet cell.
                edge['row']={k:v for k,v in (edge.get('row') or {}).items() if v not in ('',None)}
                live=((packet.get('odme_outcome') or {}).get('result') or {}) if packet.get('odme_live') else {}
                fields=('ts','tilt','spot','poc','value_area_low','value_area_high','ce_wall','pe_wall',
                        'safer_sell_ce','safer_sell_pe','scores','poc_move','ce_wall_move','pe_wall_move',
                        'range_move','hvn','lvn','key_strikes','commentary','final_action','hero_action',
                        'premium_alert','itm_caution','path_risk','ce_action','pe_action','future_ltp',
                        'future_symbol','future_expiry','future_feed_time','future_trade_time',
                        'future_mapping_reason','option_expiry_used_for_mapping','anchor_snapshot_ts',
                        'directional_bias','upside_expansion_band','downside_expansion_band','upside_expansion_score','downside_expansion_score')
                summary={k:live[k] for k in fields if k in live}
                option_enabled=bool((packet.get('mapping') or {}).get('odme_scan_enabled'))
                active=[t for t in packet.get('open_trades') or [] if str(t.get('status','ACTIVE')).upper() not in {'CLOSED','EXIT','TARGET','INVALIDATED','EXPIRED','CANCELLED'}]
                outlook_ref={}  # No app forecast or commentary in V3.
                # Only export real quotes needed by app choices and existing campaigns.
                expiry=str((packet.get('mapping') or {}).get('selected_expiry') or '')
                pairs=set()
                for entry in packet.get('_gpt_entry_reference') or []:
                    opt=(entry.get('matrix') or {}).get('option_type')
                    for choice in entry.get('display_choices') or []:
                        pairs.add((opt,choice.get('strike')))
                for trade in active:
                    for item in _sb_active_leg_rows(trade):
                        leg=item['leg']
                        if str(leg.get('expiry') or '').upper()==expiry.upper():
                            pairs.add((str(leg.get('option_type') or '').upper(),_sb_num(leg.get('strike'))))
                for rec in packet.get('_gpt_campaign_reference') or []:
                    d=rec.get('decision') or {}
                    if d.get('target') is not None:pairs.add((d.get('option_type'),d.get('target')))
                for entry in packet.get('_gpt_entry_reference') or []:
                    candidate=entry.get('hedge_candidate') or {}
                    if candidate.get('status')=='CANDIDATE':pairs.add((candidate.get('option_type'),candidate.get('strike')))
                for leg in (packet.get('_sj_ledger') or {}).get('legs') or []:
                    if leg.get('quantity') and str(leg.get('expiry') or '').upper()==expiry.upper():
                        pairs.add((str(leg.get('contract_type') or '').upper(),_sb_num(leg.get('strike'))))
                summary['verified_quotes']=[q for opt,strike in sorted(pairs,key=str)
                    if opt in {'CE','PE'} and strike is not None
                    for q in [_sb_entry_quote(packet,opt,strike,expiry)] if q]
                if option_enabled and packet.get('odme_live'):
                    all_quotes=[]
                    for strike in _sb_live_option_strikes(packet):
                        for opt in ('CE','PE'):
                            q=_sb_entry_quote(packet,opt,strike,expiry)
                            if q:all_quotes.append({k:v for k,v in q.items() if k not in ('quote_recorded_at','source','expiry')})
                    summary['current_option_quotes_source']='SAME_SCAN_ANGEL_CHAIN'
                    summary['current_option_quotes_expiry']=expiry
                    if len(json.dumps(all_quotes,separators=(',',':')))<18000:
                        summary['current_option_quotes']=all_quotes
                        summary['hedge_quote_status']='SAME_SCAN_QUOTES_VERIFY_EXACT_CONTRACT'
                    else:summary['hedge_quote_status']='CHAIN_EVIDENCE_TOO_LARGE_USE_EXACT_VERIFIED_QUOTES_ONLY'
                row=_gpt_build_row(packet,rulebook_version=RULEBOOK_VERSION,edge=edge,
                    edge_live=_edge_live_ok(packet),odme_summary=summary,
                    # Transport only the same-scan assessment supplied by ODME.
                    # build_row applies its existing matching-expiry/completeness gate.
                    assessment=live.get('assessment', {}) if isinstance(live.get('assessment'), dict) else {},
                    level_map={},  # No legacy ranking or grade calculation in V8 handoff.
                    entries=packet.get('_gpt_entry_reference') or [],
                    campaigns={'trades':active,'verified':packet.get('exposure_verified') is True,'error':packet.get('exposure_error',''),'app_management':[]},
                    context={'session':session_status(str(packet.get('instrument') or ''),datetime.fromisoformat(packet['_gpt_completed_at'])),
                             'outlook_reference':outlook_ref,'journey_reference':{},
                             'trend':packet.get('_sb_trend'),'trend_tf':packet.get('_sb_trend_tf'),
                             'trend_observed_at':packet.get('_sb_trend_at'),'market_scan_id':packet.get('_sj_market_scan_id'),
                             'core_compatibility_version':CORE_RULEBOOK_VERSION,'effective_rulebook_version':RULEBOOK_VERSION,
                             'legacy_journey_compatibility_version':LEGACY_JOURNEY_VERSION,
                             'app_level_map_is_reference_only':True,
                             'sb2_state':packet.get('sb2_state') or {},
                             'central_hold':packet.get('hold_context') or {},
                             'sb2_event_index':packet.get('event_index') or [],
                             'event_index_bounded':True,
                             'event_ledger_read_verified':packet.get('event_ledger_read_verified') is True,
                             'edge_error':packet.get('edge_error',''),
                             'exposure_verified':packet.get('exposure_verified') is True,
                             'exposure_error':packet.get('exposure_error',''),
                             'execution_ledger':packet.get('_sj_ledger') or {}},
                    strikes=_sb_live_option_strikes(packet) if option_enabled else [])
                packet['_gpt_prompt']=_gpt_publish(store,row)
                packet['_gpt_receipt_status']=row[9]
                packet['_gpt_prompt_revision']=_gpt_prompt_revision
            except Exception as exc:
                st.caption('Ask GPT handoff unavailable ('+type(exc).__name__+'). Scan again to retry.')
                return
        prompt=packet['_gpt_prompt']
        url=escape(_gpt_url(prompt),quote=True)
        st.markdown(f'<a href="{url}" target="_blank" rel="noopener noreferrer" '
                    'style="display:block;text-align:center;background:#1677e8;color:white;'
                    'padding:.65rem;border-radius:.5rem;font-weight:600;text-decoration:none;">Ask GPT</a>',
                    unsafe_allow_html=True)
        if packet.get('_gpt_receipt_status')!='READY':
            st.caption('Review only: verify live EDGE, ODME where applicable, and exposure. GPT will apply the current rules.')
        with st.expander('Copy prompt if ChatGPT does not prefill',expanded=False):
            st.code(prompt,language=None)


def _sj_verified_odme(packet):
    """Same completeness checks as immutable SB_GPT_SCAN handoff."""
    import re
    try:
        mapping=packet.get('mapping') or {};out=packet.get('odme_outcome') or {};meta=out.get('meta') or {};live=out.get('result') or {}
        unfetched=re.search(r'\bunfetched=(\d+)\b',str(meta.get('notes') or ''))
        return bool(mapping.get('odme_scan_enabled') and packet.get('odme_live') and meta.get('ts') and mapping.get('selected_expiry')
                    and str(meta.get('expiry') or '')==str(mapping.get('selected_expiry') or '')
                    and str(meta.get('instrument') or '').upper()==str(packet.get('instrument') or '').upper()
                    and int(out.get('usable') or 0)>=10 and int(out.get('contracts') or 0)>0 and float(out.get('future_ltp') or 0)>0
                    and unfetched and int(unfetched.group(1))==0 and not live.get('error') and _sb_live_option_strikes(packet))
    except Exception:return False


def _sj_exact_odme_packet(packet):
    """Same scan only, with no historical ODME display fallback."""
    clean=dict(packet)
    clean['latest_odme']={}
    clean['memory']={}
    return clean


def _sj_current_assessment(packet):
    return _sb_odme_assessment(_sj_exact_odme_packet(packet))


def _sj_render_odme_section(packet,view,verified,enabled):
    st.markdown('### ODME')
    if not enabled:
        st.caption('EDGE-only — ODME not applicable.')
        return
    if not verified:
        st.warning('Fresh matching ODME not verified — no hedge, roll or ODME-enabled scalp suggestion.')
        return
    exact=_sj_exact_odme_packet(packet)
    odme=_sb_odme_data(exact);a=_sj_current_assessment(packet)
    st.write(f"**{a.get('direction','UNKNOWN')} · {a.get('strength','NONE')} support · {a.get('control_quality','UNKNOWN')} control**")
    st.write(f"Expansion: **{expansion_text(a)}**")
    bits=[]
    for label,keys in [('POC',('option_poc','poc')),('CE wall',('active_ce_wall','ce_wall')),('PE wall',('active_pe_wall','pe_wall'))]:
        v=_sb_first(odme,*keys)
        if _sb_num(v) is not None:bits.append(f'{label} {_sb_fmt_level(v)}')
    lo=_sb_first(odme,'value_area_low');hi=_sb_first(odme,'value_area_high')
    if _sb_num(lo) is not None and _sb_num(hi) is not None:bits.append(f'Value area {_sb_fmt_level(lo)}–{_sb_fmt_level(hi)}')
    if bits:st.caption('  |  '.join(bits))
    d=view['primary'].get('direction');op=_sj.direction(a.get('direction'))
    if d and op:st.write('Positioning supports the primary FP route.' if op==d else 'Positioning opposes the primary FP route and supports the alternate direction.')
    elif d:st.write('Positioning gives no verified directional support to either route.')
    for side, route, opt in [('Upside','LONG','CE'),('Downside','SHORT','PE')]:
        if _edge_adverse_expansion(a,opt):
            st.caption(side+' expansion: '+('supports' if route==d else 'challenges')+' the primary route; adverse to sold '+opt+'.')
    commentary=str(_sb_first(odme,'commentary') or '')
    for name in ('ODME Verdict','What Changed','Positioning','Walls','Risk Note'):
        line=_sb_comment_section(commentary,name)
        if line:st.write(f'**{name}:** {line}')
    # The previous ODME standalone expression/CE/PE action text is deliberately
    # not rendered: hedge permission is determined separately from this read.
    with st.expander('L1/L2 level reference',expanded=False):
        lm=_sb_combined_level_ladder(exact,packet.get('analysis') or {})
        for side,k in [('Above','above'),('Below','below')]:
            parts=[f"L{i} {_sb_fmt_level(g.get('far'))}" for i,g in enumerate((lm.get(k) or [])[:2],1)]
            st.caption(side+': '+(' · '.join(parts) if parts else 'unavailable'))
        if not lm.get('level_rank_reliable'):st.caption('Rank map unverified; no hedge candidate.')


def _sj_render_trend(packet,ctx):
    """Automatic same-scan Pine Major Trend; no user input, fallback or recalculation."""
    if not packet.get('_sj_market_scan_id'):packet['_sj_market_scan_id']=str(packet.get('_gpt_scan_id') or '')
    mt=_gpt_extract_major_trend(packet,ctx,edge_live=(_edge_live_ok(packet) and
        session_status(str(packet.get('instrument') or '')).get('is_open') is True and
        _gpt_recent(packet.get('_gpt_completed_at'))))
    packet['_sb_trend']=mt['trend'];packet['_sb_trend_tf']=mt['tf'];packet['_sb_trend_at']=mt['observed_at']
    # Never expose an old manually selected receipt surviving an app hot reload.
    if packet.get('_gpt_prompt') and (packet.get('_sj_auto_trend_revision')!=_gpt_mt_revision
                                      or packet.get('_gpt_prompt_revision')!=_gpt_prompt_revision):
        packet['_scan_failed']=True
        packet.pop('_gpt_prompt',None);packet.pop('_gpt_receipt_status',None)
    packet['_sj_auto_trend_revision']=_gpt_mt_revision
    if mt['verified']:
        st.caption(f"Major Trend ({mt['tf']}m): {mt['trend']} · {'Pine confirmed' if mt['live'] else 'historical / review only'}")
    else:
        st.caption('Major Trend unavailable — '+mt['reason']+' Review only; no manual input.')
    return mt['trend']


def _sj_execution_ledger(store,packet):
    if '_sj_ledger' not in packet:
        try:
            values=store.sheet.values_get("'SB_EXECUTION_LEDGER'!A1:W").get('values') or []
            packet['_sj_ledger']=_sj.ledger_summary(values,packet.get('instrument'))
        except Exception as exc:
            packet['_sj_ledger']={'ok':False,'error':'Execution ledger unavailable: '+type(exc).__name__,'legs':[],'totals':[]}
    return packet['_sj_ledger']


def _sj_render_route(title,route):
    st.markdown('**'+title+'**')
    z=route.get('destination')
    if not z:
        st.write('Destination not verified · LOW conviction. No invented FP.')
        return
    st.write(_sj.fmt_zone(z))
    st.caption(f"Arrival: {route['conviction']} · Travel: {route['travel']} · On arrival: {route['reaction']} ({route['reaction_conviction']})")


def _sj_management(packet,ctx,view,ledger,legacy,healthy,odme_verified):
    """Risk first, never treat an unlinked sold option as covered; no automatic trade/roll."""
    records=[];notes=[];action=view['action'];scalp=view.get('scalp');primary=view['primary'];ev=view.get('latest_event') or {};event_direction=_sj.event_direction(ev) if ev else ''
    open_legs=[l for l in ledger.get('legs',[]) if l.get('quantity')]
    structural=[l for l in open_legs if l['category']=='STRUCTURAL'];hedges=[l for l in open_legs if l['category']=='HEDGE'];scalps=[l for l in open_legs if l['category']=='SCALP']
    if not ledger.get('ok'):
        action='REVIEW — reconcile actual execution ledger before new exposure or hedge.';scalp=None;notes.append(ledger.get('error','Ledger not verified.'))
    if legacy:
        scalp=None
        for trade in legacy:
            # Preserve old plan protection; never propose a new legacy L3/standalone option.
            reason='Legacy campaign — recorded protections retained; reconcile actual exposure before any new hedge or reclassification.'
            dec={'action':'REVIEW','reason':reason}
            if healthy and _cp.read_plan(trade):
                try:
                    old=_sb_plan_decision(packet,trade)
                    if str(old.get('action','')).upper()!='HOLD':dec=old
                except Exception:pass
            if healthy and odme_verified:
                for item in _sb_active_leg_rows(trade):
                    leg=item['leg'];opt=str(leg.get('option_type') or '').upper()
                    same=str(leg.get('expiry') or '').upper().replace(' ','')==str((packet.get('mapping') or {}).get('selected_expiry') or '').upper().replace(' ','')
                    if opt in {'CE','PE'} and str(leg.get('side') or '').upper()=='SELL' and same and _edge_adverse_expansion(_sj_current_assessment(packet),opt):
                        dec={'action':'EXIT REVIEW','reason':'Current adverse expansion against legacy sold option; review actual exposure urgently. No new standalone roll.'}
            records.append({'trade_id':trade.get('trade_id'),'decision':dec})
            notes.append(f"Legacy {trade.get('trade_id')} · {_sb_exposure_text(trade)} — {dec.get('action')}: {dec.get('reason')}")
        action='REVIEW EXISTING CAMPAIGNS FIRST — no automatic new exposure or legacy roll.'
    if not healthy:return 'WAIT — no verified live EDGE/receipt; manage actual stops with broker.',notes,None,records
    if not ledger.get('ok'):return action,notes,None,records
    # Keep scalps separate; open scalps are user-managed with their own strict SL.
    if scalps:
        notes.append('Existing scalp exposure: user manages strict SL and actual close; no duplicate scalp suggestion.')
        scalp=None
    for h in hedges:
        if not any(l['campaign_id']==h['campaign_id'] for l in structural):
            notes.append(f"Hedge {h['leg_id']} has no recorded retained underlying — urgent coverage reconciliation/close.")
            action='REVIEW / CLOSE UNCOVERED HEDGE';scalp=None
    if structural:
        by_campaign={}
        for l in structural:by_campaign.setdefault(l['campaign_id'],[]).append(l)
        if len(by_campaign)>1:notes.append('Multiple campaigns: assess each; no opposing new structural exposure.')
        for cid,ls in by_campaign.items():
            if len(ls)!=1:
                notes.append(f'{cid}: multiple underlying legs/contract bases; exact coverage and average require reconciliation.')
                action='REVIEW — reconcile underlying legs';scalp=None;continue
            l=ls[0];direct='LONG' if l['quantity']>0 else 'SHORT';expected='CE' if direct=='LONG' else 'PE';related=[h for h in hedges if h['campaign_id']==cid]
            q=abs(l['quantity'])*l['multiplier'];hedged=sum(abs(h['quantity'])*h['multiplier'] for h in related if h['contract_type']==expected and h['quantity']<0)
            if any(h['contract_type']!=expected or h['quantity']>=0 or h['currency']!=l['currency'] for h in related) or hedged>q+1e-9:
                action='REVIEW / REDUCE HEDGE — coverage conflict';scalp=None;notes.append(f'{cid}: recorded hedge exceeds or conflicts with underlying. Close/resize before underlying reduction.');continue
            if view.get('trend') in {'BULLISH','BEARISH'} and _sj.direction(view['trend'])!=direct:
                action='REVIEW / REDUCE — structural control reversed; user manages Renko SL';scalp=None
            elif primary.get('direction')!=direct and ev and event_direction!=direct:
                opposing_defence=ev.get('event_type')=='DEFENCE_CONFIRMED' and ev.get('side')==('SUPPLY' if direct=='LONG' else 'DEMAND')
                supporting_break=ev.get('event_type')=='RUN_CONFIRMED' and ev.get('side')==('DEMAND' if direct=='LONG' else 'SUPPLY')
                if opposing_defence or supporting_break or related:
                    action=('REDUCE / REVIEW HEDGE — opposing FP defended' if opposing_defence else 'PAUSE / REVIEW HEDGE — supporting FP broke' if supporting_break else 'HOLD / REVIEW EXISTING HEDGE — adverse travel');scalp=None
                    if not odme_verified:
                        notes.append(f'{cid}: no verified fresh matching ODME; no new hedge or roll.')
                    else:
                        assessment=_sj_current_assessment(packet);ladder=_sb_combined_level_ladder(_sj_exact_odme_packet(packet),packet.get('analysis') or {});expiry=str((packet.get('mapping') or {}).get('selected_expiry') or '')
                        candidate=_sj.hedge_candidate(expected,l['average'],(ctx.get('row') or {}).get('exec_of'),assessment,ladder,_sb_live_option_strikes(packet),lambda opt,k:_sb_entry_quote(packet,opt,k,expiry))
                        if candidate['status']=='CANDIDATE':
                            text=f"{cid}: L{candidate['rank']} SELL {candidate['strike']:g} {expected} · {expiry} · quote {candidate['quote']['premium']:g} · underlying avg {l['average']:g}."
                            if related:
                                for h in related:
                                    k=h['strike'];new=candidate['strike']
                                    if k==new:notes.append(text+' Existing strike matches current candidate; no automatic roll.');continue
                                    outward=new>k if expected=='CE' else new<k
                                    old_quote=_sb_entry_quote(packet,expected,k,h['expiry'])
                                    same=str(h['expiry']).upper().replace(' ','')==expiry.upper().replace(' ','')
                                    bid=candidate['quote'].get('bid');ask=old_quote.get('ask') if old_quote else None
                                    credit=(float(bid)-float(ask)) if bid is not None and ask is not None and same else None
                                    if outward and same:notes.append(text+' ROLL OUT candidate — verify actual risk, compatible contract and cost; no automatic roll.')
                                    elif not outward and credit is not None and credit>0:notes.append(text+f' ROLL IN review only: gross executable credit {credit:g}; positive net after costs must be verified.')
                                    else:notes.append(text+' No eligible inward roll: same-expiry executable positive net credit not verified.')
                            elif hedged<q:notes.append(text+' Conditional candidate only against remaining compatible quantity; verify contract multiplier/expiry, settlement, margin and coverage after user reduction.')
                            packet['_gpt_entry_reference'].append({'campaign_id':cid,'hedge_candidate':candidate})
                        else:notes.append(f'{cid}: {candidate["status"]} hedge — {candidate["reason"]}')
                else:action='HOLD / PAUSE — adverse route; user manages Renko SL';scalp=None
            elif related and ev and event_direction==direct and ev.get('event_type') in {'DEFENCE_CONFIRMED','RECLAIM_CONFIRMED','RUN_CONFIRMED'}:
                action='REVIEW HEDGE CLOSE / RESUME — favourable FP reaction; user checks Renko';scalp=None
            elif primary.get('direction')==direct:
                if not action.startswith('BUILD'):action='HOLD — user trails Renko protection; no forced addition'
            else:action='HOLD / PAUSE — route unresolved; no forced accumulation';scalp=None
            if scalp and scalp!=direct:scalp=None
            # Adverse expansion / ITM of average / wrong expiry always reviewed, even absent new FP event.
            for h in related:
                avg=l['average'];strike=h['strike'];opt=h['contract_type'];same=str(h['expiry']).upper().replace(' ','')==str((packet.get('mapping') or {}).get('selected_expiry') or '').upper().replace(' ','')
                if strike is None or avg is None or (strike<avg if opt=='CE' else strike>avg):
                    notes.append(f'{h["leg_id"]}: strike ITM versus recorded underlying average — review close/outward replacement only if all new gates qualify.');action='REVIEW HEDGE RISK';scalp=None
                if not odme_verified or not same:notes.append(f'{h["leg_id"]}: current matching ODME not verified; no new or replacement sold leg.');scalp=None
                elif not expansion_known(_sj_current_assessment(packet)) and not _edge_adverse_expansion(_sj_current_assessment(packet),opt):
                    notes.append(f'{h["leg_id"]}: current expansion severity is unverified; review existing hedge risk, no new/roll.');action='REVIEW HEDGE RISK';scalp=None
                elif _edge_adverse_expansion(_sj_current_assessment(packet),opt):
                    notes.append(f'{h["leg_id"]}: adverse HIGH/ELEVATED expansion — close/reduce review; no replacement while gate fails.');action='REVIEW / CLOSE ADVERSE HEDGE';scalp=None
        if legacy:action='REVIEW EXISTING CAMPAIGNS FIRST — preserve legacy protections and resolve current exposure.';scalp=None
    if any(not any(l['campaign_id']==h['campaign_id'] for l in structural) for h in hedges):
        action='REVIEW / CLOSE UNCOVERED HEDGE';scalp=None
    if len({1 if l['quantity']>0 else -1 for l in structural})>1:
        action='REVIEW — opposing recorded structural exposure; reconcile before new additions';scalp=None
    if any('coverage conflict' in x or 'exceeds or conflicts' in x or 'multiple underlying legs' in x for x in notes):
        action='REVIEW — reconcile hedge coverage and underlying legs';scalp=None
    if any('adverse HIGH/ELEVATED expansion' in x for x in notes):
        action='REVIEW / CLOSE ADVERSE HEDGE';scalp=None
    return action,notes,scalp,records


def _sb_render_native_odme_commentary(packet):
    """Display the same-scan native ODME read only; never an EDGE/GPT verdict."""
    mapping=packet.get('mapping') or {}
    if not mapping.get('odme_scan_enabled'):
        return
    st.markdown('### ODME Commentary')
    if packet.get('_scan_failed') or not _gpt_recent(packet.get('_gpt_completed_at')):
        st.caption('Scan again to view current ODME commentary.')
        return
    if not _sj_verified_odme(packet):
        st.caption('ODME commentary unavailable: complete matching-expiry same-scan data not verified.')
        return
    outcome=packet['odme_outcome']
    result=outcome['result']
    st.caption('Native ODME read · not SuperBrain trade approval.')
    st.text(_batch_instrument_summary(str(packet.get('instrument') or ''),str(mapping.get('selected_expiry') or ''),outcome))
    commentary=str(result.get('commentary') or '')
    for name in ('ODME Verdict','What Changed','Positioning','Walls','Risk Note'):
        line=_sb_comment_section(commentary,name)
        if line:st.write(f'**{name}:** {line}')


def _sb_render_journey_terminal(store,instrument,packet,gpt_slot):
    """Scan evidence and immutable handoff only; all judgement belongs to GPT."""
    ctx=_sb_authoritative_edge_context(packet)
    _sb_render_freshness(_sj_exact_odme_packet(packet))
    if packet.get('_scan_failed'):
        st.warning('Previous scan is historical: refresh failed.')
    _sj_render_trend(packet,ctx)
    grade=packet.get('hold_context') or {}
    if grade.get('grade_status')=='ONE_CANDLE_LAG':
        st.caption('Central Hold Grade: verified previous completed candle; current EDGE revalidation required.')
    elif grade.get('grade_status')=='UNRESOLVED':
        st.caption('Central Hold Grade unavailable for current zones; affected decisions remain unresolved.')
    # Keep actual ledger evidence even if Major Trend is unavailable (review only).
    if not packet.get('_gpt_prompt') and _gpt_recent(packet.get('_gpt_completed_at')) and not packet.get('_scan_failed'):
        _sj_execution_ledger(store,packet)
    packet['_sj_forecast']={}
    packet['_gpt_outlook_reference']={}
    packet['_gpt_campaign_reference']=[]
    packet['_gpt_entry_reference']=[]
    _sb_render_ask_gpt(gpt_slot,store,packet)
    # Optional native display only: receipt publication must remain independent.
    try:
        _sb_render_native_odme_commentary(packet)
    except Exception:
        st.caption('ODME commentary display unavailable; scan and GPT handoff are unchanged.')
    if packet.get('_gpt_prompt'):packet['_sj_published_once']=True
    st.caption(f"Policy {RULEBOOK_VERSION} · scan {packet.get('_sj_market_scan_id')} · completed {packet.get('_gpt_completed_at')} UTC")


def render_public_superbrain() -> None:
    """One-screen EDGE + ODME terminal. Existing recording functions remain in place."""
    st.subheader("SuperBrain")
    msg=str(st.session_state.pop("superbrain_notice", "") or "")
    if msg: st.success(msg)
    err=str(st.session_state.pop("superbrain_error_notice", "") or "")
    if err: st.error(err)
    try:
        store=get_store()
        # Noncritical expiry housekeeping must not disable the market screen.
        # The Scan itself still independently verifies current rulebook/data.
        try:
            _run_expired_cleanup_once(store,show_notice=False)
        except Exception as housekeeping_error:
            st.caption('Expiry housekeeping could not complete; market data will still be verified independently.')
        instruments=_sb_screen_instrument_map()
    except Exception as exc:
        if '429' in str(exc) or 'Quota exceeded' in str(exc):
            st.error('Google Sheets read quota temporarily exhausted. SuperBrain cannot verify current data; '
                     'retry after the quota resets.')
        else:
            st.error(f"Market data connection unavailable: {exc}")
        return
    rule_gate = _sb_screen_rulebook_gate()
    if not rule_gate.get('ok'):
        st.error('SuperBrain rules are unavailable or stale. Scan handoff paused until the current locked rulebook is verified. ' +
                 str(rule_gate.get('reason') or f"Sheet version {rule_gate.get('version')}, status {rule_gate.get('state')}; app needs {RULEBOOK_VERSION}."))
        return
    if instruments is None or instruments.empty:
        st.info("No active EDGE instruments in SB2_CURRENT. Enable the V8 TradingView alert first.")
        return
    instrument=st.selectbox("Instrument",instruments["instrument"].astype(str).tolist(),key="public_superbrain_instrument")
    chosen=instruments[instruments['instrument'].astype(str).eq(instrument)].iloc[0]
    option_enabled=bool(chosen.get('odme_scan_enabled'))
    st.caption('EDGE + ODME' if option_enabled else 'EDGE-only')
    if st.button("Scan now" if option_enabled else "Scan EDGE",type="primary",use_container_width=True,key="scan_superbrain_public"):
        with st.spinner("Reading EDGE and scanning ODME..." if option_enabled else "Reading EDGE — no ODME scan..."):
            try:
                # HARD GATE: current authoritative rulebook, NOT UI's 12s cache.
                current_gate = _sb_rulebook_gate(store)
                if not current_gate.get('ok'):
                    prior = st.session_state.get('public_superbrain_last')
                    if isinstance(prior, dict):
                        prior['_scan_failed'] = True
                    st.error('Scan paused: current locked rulebook could not be verified. ' +
                             str(current_gate.get('reason') or f"Version {current_gate.get('version')}, status {current_gate.get('state')}."))
                    return
                fresh_packet=prepare_superbrain_scan(store,instrument)
                fresh_packet['_gpt_scan_id']=uuid.uuid4().hex
                fresh_packet['_gpt_completed_at']=datetime.now(timezone.utc).isoformat()
                fresh_packet['_gpt_scan_policy_version']=current_gate['version']
                st.session_state.public_superbrain_last=fresh_packet
            except Exception as exc:
                prior = st.session_state.get('public_superbrain_last')
                if isinstance(prior, dict):
                    prior['_scan_failed'] = True
                if '429' in str(exc) or 'Quota exceeded' in str(exc):
                    st.error('Scan paused: Google Sheets quota exceeded. The earlier scan is NOT a live verdict; '
                             'a fresh scan is required.')
                else:
                    st.error(f"Scan failed: {exc}")
                return
    gpt_slot=st.empty()  # Ask GPT directly below Scan; populated automatically from the same-scan EDGE feed.
    packet=st.session_state.get("public_superbrain_last")
    if not packet or str(packet.get("instrument"))!=instrument:return
    packet['_gpt_entry_reference']=[]
    packet['_gpt_campaign_reference']=[]
    _sb_render_journey_terminal(store,instrument,packet,gpt_slot)


def _run_expired_cleanup_once(store: Any, show_notice: bool = True) -> None:
    """Automatically remove finished-expiry ODME snapshots once per India date."""
    india_date = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    if st.session_state.get("last_expiry_cleanup_date") == india_date:
        return
    with _SB_EXPIRY_CLEANUP_LOCK:
        if getattr(store, '_last_expiry_cleanup_date', None) == india_date:
            st.session_state["last_expiry_cleanup_date"] = india_date
            return
        cleanup = store.cleanup_expired_data(tz_name="Asia/Kolkata")
        store._last_expiry_cleanup_date = india_date
        st.session_state["last_expiry_cleanup_date"] = india_date
    if show_notice and (cleanup.get("deleted_snapshots", 0) or cleanup.get("cleared_scan_settings", 0)):
        st.toast(
            f"Expired ODME cleanup: {cleanup.get('deleted_snapshots', 0)} snapshot(s) deleted; "
            f"{cleanup.get('cleared_scan_settings', 0)} scan setting(s) cleared."
        )


# =============================================================================
# UI helpers
# =============================================================================


def inject_css() -> None:
    st.markdown(
        """
        <style>
        .block-container {padding-top: 1rem; padding-bottom: 2rem; max-width: 1500px;}
        h1 {font-size: 1.42rem !important; margin-bottom: 0.10rem !important;}
        h2 {font-size: 1.12rem !important;}
        h3 {font-size: 0.98rem !important; margin-top: 0.6rem !important;}
        .small-note {font-size: 0.76rem; color: rgba(90,90,90,0.95);}
        .data-line {font-size: 0.86rem; font-weight: 850; margin: 0.25rem 0 0.55rem 0; color: rgba(25,25,25,0.95);}
        .data-sub {font-size: 0.72rem; font-weight: 650; color: rgba(105,105,105,0.95); margin-top: -0.35rem; margin-bottom: 0.55rem;}
        .fetch-failed {font-size: 0.86rem; font-weight: 900; color: #c73535; margin: 0.25rem 0 0.55rem 0;}
        .premium-alert {font-size: 0.86rem; font-weight: 900; color: #c73535; margin: 0.55rem 0 0.75rem 0;}
        .odme-card {
            border: 1px solid rgba(100,100,100,0.20);
            border-radius: 13px;
            padding: 0.55rem 0.62rem;
            min-height: 58px;
            box-shadow: 0 1px 4px rgba(0,0,0,0.035);
            background: rgba(250,250,250,0.70);
        }
        .odme-card .label {
            font-size: 0.62rem;
            letter-spacing: 0.025rem;
            color: rgba(85,85,85,0.95);
            margin-bottom: 0.12rem;
            text-transform: uppercase;
            font-weight: 800;
        }
        .odme-card .value {
            font-size: 0.92rem;
            font-weight: 850;
            line-height: 1.13;
            color: rgba(18,18,18,0.95);
        }
        .odme-card .sub {
            font-size: 0.66rem;
            color: rgba(95,95,95,0.95);
            margin-top: 0.18rem;
            line-height: 1.18;
        }
        .hero-card {
            border-radius: 16px;
            padding: 0.90rem 1.00rem;
            border: 1px solid rgba(70,70,70,0.18);
            background: linear-gradient(135deg, rgba(246,248,252,1), rgba(255,255,255,0.95));
            box-shadow: 0 2px 10px rgba(0,0,0,0.055);
            margin-top: 0.20rem;
            margin-bottom: 0.70rem;
        }
        .hero-card .label {
            font-size: 0.70rem;
            font-weight: 850;
            color: rgba(75,75,75,0.94);
            text-transform: uppercase;
            letter-spacing: 0.045rem;
        }
        .hero-card .value {
            font-size: 1.02rem;
            font-weight: 760;
            margin-top: 0.20rem;
            line-height: 1.42;
        }
        .action-card {
            border-radius: 15px;
            padding: 0.76rem 0.86rem;
            min-height: 124px;
            border: 1px solid rgba(70,70,70,0.16);
            box-shadow: 0 1px 6px rgba(0,0,0,0.045);
        }
        .action-card .title {font-size: 0.72rem; font-weight: 900; letter-spacing: 0.04rem; text-transform: uppercase; color: rgba(70,70,70,0.96);}
        .action-card .level {font-size: 0.96rem; font-weight: 850; margin-top: 0.20rem;}
        .action-card .body {font-size: 0.82rem; line-height: 1.36; margin-top: 0.45rem; color: rgba(35,35,35,0.94);}
        .tint-green {background: linear-gradient(135deg, rgba(31,181,90,0.15), rgba(255,255,255,0.78)); border-color: rgba(31,181,90,0.32);}
        .tint-red {background: linear-gradient(135deg, rgba(221,65,65,0.15), rgba(255,255,255,0.78)); border-color: rgba(221,65,65,0.32);}
        .tint-amber {background: linear-gradient(135deg, rgba(232,159,34,0.20), rgba(255,255,255,0.78)); border-color: rgba(232,159,34,0.38);}
        .tint-blue {background: linear-gradient(135deg, rgba(65,125,220,0.14), rgba(255,255,255,0.78)); border-color: rgba(65,125,220,0.30);}
        .tint-grey {background: linear-gradient(135deg, rgba(120,120,120,0.12), rgba(255,255,255,0.78)); border-color: rgba(120,120,120,0.25);}
        div[data-testid="stMetric"] {background: rgba(250,250,250,0.45); border: 1px solid rgba(120,120,120,0.16); border-radius: 12px; padding: 0.50rem 0.58rem;}
        div[data-testid="stMetricLabel"] {font-size: 0.70rem !important;}
        div[data-testid="stMetricValue"] {font-size: 0.94rem !important;}
        div[data-testid="stMetricDelta"] {font-size: 0.68rem !important;}
        .stDataFrame {font-size: 0.76rem;}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _html_escape(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fmt_num(value: Any, decimals: int = 0) -> str:
    try:
        if value is None or value == "":
            return "NA"
        x = float(value)
        if abs(x) < 1e-12:
            return "NA" if decimals == 0 else f"{x:,.{decimals}f}"
        if decimals == 0:
            return f"{x:,.0f}"
        return f"{x:,.{decimals}f}"
    except Exception:
        return "NA"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except Exception:
        return default


def _movement_label_for_display(previous: Any, current: Any) -> str:
    """Return a compact movement marker for comparison rows."""
    try:
        if previous is None or previous == "" or current is None or current == "":
            return ""
        prev = float(previous)
        cur = float(current)
        if abs(cur - prev) < 1e-9:
            return ""
        return "↑" if cur > prev else "↓"
    except Exception:
        return ""


def _tint_for_tilt(tilt: str) -> str:
    tilt = str(tilt).upper()
    if "BULLISH" in tilt:
        return "tint-green"
    if "BEARISH" in tilt:
        return "tint-red"
    if "RANGE" in tilt:
        return "tint-blue"
    if "EXPANSION" in tilt or "TRAP" in tilt:
        return "tint-amber"
    return "tint-grey"


def _tint_for_action(text: str, default: str = "tint-grey") -> str:
    t = str(text).lower()
    if any(x in t for x in ["failure", "failing", "do not sell", "avoid", "reduce", "exit"]):
        return "tint-red"
    if any(x in t for x in ["under pressure", "safer", "wait", "not clean", "monitor", "only after"]):
        return "tint-amber"
    if any(x in t for x in ["working", "control", "acceptable", "valid", "usable"]):
        return "tint-green"
    return default


def _tint_for_change_pct(value: Any) -> str:
    pct = _safe_float(value)
    if pct > 0.01:
        return "tint-green"
    if pct < -0.01:
        return "tint-red"
    return "tint-grey"


def render_card(label: str, value: Any, sub: str = "", tint: str = "tint-grey") -> None:
    st.markdown(
        f"""
        <div class="odme-card {tint}">
            <div class="label">{_html_escape(label)}</div>
            <div class="value">{_html_escape(value).replace("&lt;br&gt;", "<br>")}</div>
            <div class="sub">{_html_escape(sub)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_hero(label: str, value: str, tint: str = "") -> None:
    cls = f"hero-card {tint}" if tint else "hero-card"
    st.markdown(
        f"""
        <div class="{cls}">
            <div class="label">{_html_escape(label)}</div>
            <div class="value">{_html_escape(value).replace("&lt;br&gt;", "<br>")}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_action_card(title: str, level_line: str, body: str, tint: str) -> None:
    st.markdown(
        f"""
        <div class="action-card {tint}">
            <div class="title">{_html_escape(title)}</div>
            <div class="level">{_html_escape(level_line)}</div>
            <div class="body">{_html_escape(body)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def split_commentary(commentary: str) -> Dict[str, str]:
    sections: Dict[str, str] = {}
    current_key = None
    current_lines: List[str] = []
    for raw in str(commentary or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if ":" in line:
            possible_key, rest = line.split(":", 1)
            if len(possible_key) <= 35 and possible_key.replace("/", "").replace("-", "").replace(" ", "").isalpha():
                if current_key:
                    sections[current_key] = " ".join(current_lines).strip()
                current_key = possible_key.strip()
                current_lines = [rest.strip()]
                continue
        if current_key:
            current_lines.append(line)
    if current_key:
        sections[current_key] = " ".join(current_lines).strip()
    return sections


def get_section(sections: Dict[str, str], *names: str, default: str = "") -> str:
    for name in names:
        if sections.get(name):
            return sections[name]
    return default


def render_score_bars_from_values(scores: Dict[str, Any]) -> None:
    st.markdown("### 5. Scores")
    cols = st.columns(3)
    items = [
        ("Bullish", "Bullish", "tint-green"),
        ("Bearish", "Bearish", "tint-red"),
        ("Range", "Range", "tint-blue"),
    ]
    for col, (key, label, tint) in zip(cols, items):
        val = int(_safe_float(scores.get(key, 0)))
        with col:
            render_card(label, f"{val}/100", "", tint)
            st.progress(max(0, min(100, val)) / 100)


def result_to_display(result: Dict[str, Any]) -> Dict[str, Any]:
    sections = split_commentary(result.get("commentary", ""))
    prev = result.get("_previous_summary") or {}
    prev_spot = _safe_float(prev.get("spot"))
    spot_now = _safe_float(result.get("spot"))
    day_change = spot_now - prev_spot if prev_spot else 0.0
    day_change_pct = (day_change / prev_spot * 100.0) if prev_spot else 0.0
    return {
        "kind": "live",
        "ts": result.get("ts", ""),
        "tilt": result.get("tilt", "MIXED / NO CLEAN EDGE"),
        "spot": result.get("spot"),
        "previous_spot": prev_spot,
        "day_change": day_change,
        "day_change_pct": day_change_pct,
        "poc": result.get("poc"),
        "value_area_low": result.get("value_area_low"),
        "value_area_high": result.get("value_area_high"),
        "ce_wall": result.get("ce_wall"),
        "pe_wall": result.get("pe_wall"),
        "ce_wall_move": result.get("ce_wall_move", ""),
        "pe_wall_move": result.get("pe_wall_move", ""),
        "poc_move": result.get("poc_move", ""),
        "range_move": result.get("range_move", ""),
        "scores": result.get("scores", {}),
        "assessment": result.get("assessment", {}),
        "safer_sell_ce": result.get("safer_sell_ce"),
        "safer_sell_pe": result.get("safer_sell_pe"),
        "commentary": result.get("commentary", ""),
        "sections": sections,
        "final_action": result.get("final_action") or get_section(sections, "Final Action", default="No final action generated."),
        "ce_action": result.get("ce_action") or get_section(sections, "CE Action", default="CE side has no strong confirmation yet."),
        "pe_action": result.get("pe_action") or get_section(sections, "PE Action", default="PE side has no strong confirmation yet."),
        "risk_note": get_section(sections, "Risk Note", default="No risk note generated."),
        "verdict_text": get_section(sections, "ODME Verdict", default=result.get("tilt", "")),
        "session_read": get_section(sections, "Session Read", default=""),
        "cards": result.get("cards", {}),
        "premium_alert": result.get("premium_alert", ""),
        "hero_action": result.get("hero_action") or result.get("final_action") or get_section(sections, "Final Action", default="No final action generated."),
        "anchor_snapshot_ts": result.get("anchor_snapshot_ts", ""),
        "path_risk": result.get("path_risk", {}),
    }


def saved_row_to_display(row: Dict[str, Any], previous_row: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Display the last saved snapshot with the same card logic as the last fetch.

    This prevents the app from reopening into grey "Fetch live" cards. The saved
    Google Sheet summary contains compact key-strike data, so we can rebuild the
    last anchored card colours, arrows, premium alert, hero text and path assist
    without a fresh Angel fetch.
    """
    current_summary = parse_previous_summary(row or {})
    previous_summary = parse_previous_summary(previous_row or {}) if previous_row else {}
    rebuilt = reconstruct_saved_result(current_summary, previous_summary)
    sections = split_commentary(row.get("commentary", ""))
    prev_spot = _safe_float(previous_summary.get("spot"))
    spot_now = _safe_float(rebuilt.get("spot"))
    day_change = spot_now - prev_spot if prev_spot else 0.0
    day_change_pct = (day_change / prev_spot * 100.0) if prev_spot else 0.0
    return {
        "kind": "saved",
        "ts": row.get("ts", ""),
        "tilt": rebuilt.get("tilt") or row.get("odme_tilt", "MIXED / NO CLEAN EDGE"),
        "spot": rebuilt.get("spot"),
        "previous_spot": prev_spot,
        "day_change": day_change,
        "day_change_pct": day_change_pct,
        "poc": rebuilt.get("poc"),
        "value_area_low": rebuilt.get("value_area_low"),
        "value_area_high": rebuilt.get("value_area_high"),
        "ce_wall": rebuilt.get("ce_wall"),
        "pe_wall": rebuilt.get("pe_wall"),
        "ce_wall_move": rebuilt.get("ce_wall_move", ""),
        "pe_wall_move": rebuilt.get("pe_wall_move", ""),
        "poc_move": rebuilt.get("poc_move", ""),
        "range_move": row.get("range_shift", ""),
        "scores": rebuilt.get("scores", {}),
        "assessment": rebuilt.get("assessment", {}),
        "safer_sell_ce": rebuilt.get("safer_sell_ce"),
        "safer_sell_pe": rebuilt.get("safer_sell_pe"),
        "commentary": row.get("commentary", ""),
        "sections": sections,
        "final_action": rebuilt.get("final_action") or get_section(sections, "Final Action", default="Last saved ODME action unavailable."),
        "ce_action": get_section(sections, "CE Action", default=""),
        "pe_action": get_section(sections, "PE Action", default=""),
        "risk_note": get_section(sections, "Risk Note", default=""),
        "verdict_text": get_section(sections, "ODME Verdict", default=row.get("odme_tilt", "")),
        "session_read": get_section(sections, "Session Read", default=""),
        "cards": rebuilt.get("cards", {}),
        "premium_alert": rebuilt.get("premium_alert", ""),
        "hero_action": rebuilt.get("hero_action") or rebuilt.get("final_action") or get_section(sections, "Final Action", default="Last saved ODME action unavailable."),
        "anchor_snapshot_ts": previous_row.get("ts", "") if previous_row else "",
        "path_risk": rebuilt.get("path_risk", {}),
    }

def build_comparison_table(result: Dict[str, Any]) -> pd.DataFrame:
    prev = result.get("_previous_summary") or {}
    if not prev:
        return pd.DataFrame()
    rows = [
        {"Metric": "Future/Spot", "Previous": _fmt_num(prev.get("spot"), 2), "Current": _fmt_num(result.get("spot"), 2), "Change": _fmt_num(_safe_float(result.get("spot")) - _safe_float(prev.get("spot")), 2)},
        {"Metric": "POC", "Previous": _fmt_num(prev.get("poc") or prev.get("option_poc")), "Current": _fmt_num(result.get("poc")), "Change": result.get("poc_move", "")},
        {"Metric": "CE Wall", "Previous": _fmt_num(prev.get("ce_wall")), "Current": _fmt_num(result.get("ce_wall")), "Change": result.get("ce_wall_move", "")},
        {"Metric": "PE Wall", "Previous": _fmt_num(prev.get("pe_wall")), "Current": _fmt_num(result.get("pe_wall")), "Change": result.get("pe_wall_move", "")},
        {"Metric": "Safer CE Sell", "Previous": _fmt_num(prev.get("safer_sell_ce")), "Current": _fmt_num(result.get("safer_sell_ce")), "Change": _movement_label_for_display(prev.get("safer_sell_ce"), result.get("safer_sell_ce"))},
        {"Metric": "Safer PE Sell", "Previous": _fmt_num(prev.get("safer_sell_pe")), "Current": _fmt_num(result.get("safer_sell_pe")), "Change": _movement_label_for_display(prev.get("safer_sell_pe"), result.get("safer_sell_pe"))},
    ]
    return pd.DataFrame(rows)


def build_saved_comparison_table(history: pd.DataFrame) -> pd.DataFrame:
    if history is None or history.empty or len(history) < 2:
        return pd.DataFrame()
    h = history.sort_values("ts").tail(2).copy()
    prev = h.iloc[0].to_dict()
    cur = h.iloc[1].to_dict()
    rows = [
        {"Metric": "Future/Spot", "Previous": _fmt_num(prev.get("spot"), 2), "Current": _fmt_num(cur.get("spot"), 2), "Change": _fmt_num(_safe_float(cur.get("spot")) - _safe_float(prev.get("spot")), 2)},
        {"Metric": "POC", "Previous": _fmt_num(prev.get("option_poc")), "Current": _fmt_num(cur.get("option_poc")), "Change": cur.get("poc_shift", "")},
        {"Metric": "CE Wall", "Previous": _fmt_num(prev.get("ce_wall")), "Current": _fmt_num(cur.get("ce_wall")), "Change": cur.get("ce_wall_shift", "")},
        {"Metric": "PE Wall", "Previous": _fmt_num(prev.get("pe_wall")), "Current": _fmt_num(cur.get("pe_wall")), "Change": cur.get("pe_wall_shift", "")},
        {"Metric": "Safer CE Sell", "Previous": _fmt_num(prev.get("safer_sell_ce")), "Current": _fmt_num(cur.get("safer_sell_ce")), "Change": _movement_label_for_display(prev.get("safer_sell_ce"), cur.get("safer_sell_ce"))},
        {"Metric": "Safer PE Sell", "Previous": _fmt_num(prev.get("safer_sell_pe")), "Current": _fmt_num(cur.get("safer_sell_pe")), "Change": _movement_label_for_display(prev.get("safer_sell_pe"), cur.get("safer_sell_pe"))},
    ]
    return pd.DataFrame(rows)


def build_chain_view(result: Dict[str, Any], radius: int = 10) -> pd.DataFrame:
    """Plain ATM ± radius option-chain view.

    Reads are intentionally shown only on the OTM side:
    - strikes above spot: CE read only
    - strikes below spot: PE read only
    - nearest ATM row: reference row, no directional read
    """
    table = result.get("strike_table", pd.DataFrame())
    if table is None or table.empty:
        return pd.DataFrame()
    df = table.copy()
    spot = _safe_float(result.get("spot"))
    atm = None
    if spot and "strike" in df.columns:
        df["_dist"] = (pd.to_numeric(df["strike"], errors="coerce") - spot).abs()
        atm = _safe_float(df.sort_values("_dist").iloc[0]["strike"])
        strikes_sorted = sorted(pd.to_numeric(df["strike"], errors="coerce").dropna().unique().tolist())
        if atm in strikes_sorted:
            idx = strikes_sorted.index(atm)
            keep = set(strikes_sorted[max(0, idx - radius): idx + radius + 1])
            df = df[df["strike"].isin(keep)].copy()
    matrix = result.get("matrix", pd.DataFrame())
    ce_delta = pd.DataFrame()
    pe_delta = pd.DataFrame()
    if matrix is not None and not matrix.empty:
        m = matrix.copy()
        m["strike"] = pd.to_numeric(m["strike"], errors="coerce")
        ce_delta = m[m["side"].eq("CE")][["strike", "spot_adjusted_read"]].rename(columns={"spot_adjusted_read": "CE Read"})
        pe_delta = m[m["side"].eq("PE")][["strike", "spot_adjusted_read"]].rename(columns={"spot_adjusted_read": "PE Read"})
    out = df.merge(ce_delta, on="strike", how="left").merge(pe_delta, on="strike", how="left")
    out["Strike"] = pd.to_numeric(out["strike"], errors="coerce")
    out["Zone"] = ""
    if spot:
        out.loc[out["Strike"] > spot, "Zone"] = "Upside / OTM CE"
        out.loc[out["Strike"] < spot, "Zone"] = "Downside / OTM PE"
    if atm:
        out.loc[out["Strike"].round(6).eq(round(float(atm), 6)), "Zone"] = "ATM reference"
    # Show one clean OTM buildup column only:
    # - strikes above spot use CE read
    # - strikes below spot use PE read
    # - nearest ATM row is kept as reference with blank buildup
    out["Buildup"] = ""
    if spot:
        out.loc[out["Strike"] > spot, "Buildup"] = out.loc[out["Strike"] > spot, "CE Read"].fillna("")
        out.loc[out["Strike"] < spot, "Buildup"] = out.loc[out["Strike"] < spot, "PE Read"].fillna("")
    if atm:
        out.loc[out["Strike"].round(6).eq(round(float(atm), 6)), "Buildup"] = ""
    rename = {"ce_ltp": "CE LTP", "pe_ltp": "PE LTP"}
    keep = ["Strike", "Buildup", "ce_ltp", "pe_ltp"]
    out = out[[c for c in keep if c in out.columns]].rename(columns=rename).sort_values("Strike")
    return out

def style_chain_table(df: pd.DataFrame, result: Dict[str, Any]):
    if df.empty:
        return df
    poc = _safe_float(result.get("poc"))
    ce_wall = _safe_float(result.get("ce_wall"))
    pe_wall = _safe_float(result.get("pe_wall"))
    spot = _safe_float(result.get("spot"))
    max_ce_oi = max(float(pd.to_numeric(df.get("CE OI", pd.Series(dtype=float)), errors="coerce").max() or 0), 1)
    max_pe_oi = max(float(pd.to_numeric(df.get("PE OI", pd.Series(dtype=float)), errors="coerce").max() or 0), 1)
    max_combined = max(float(pd.to_numeric(df.get("Combined OI", pd.Series(dtype=float)), errors="coerce").max() or 0), 1)

    def row_style(row: pd.Series) -> List[str]:
        strike = _safe_float(row.get("Strike"))
        styles = ["" for _ in row.index]
        if strike == poc:
            styles = ["background-color: rgba(65,125,220,0.18); font-weight: 700;" for _ in row.index]
        if strike == ce_wall:
            styles = ["background-color: rgba(221,65,65,0.16); font-weight: 700;" for _ in row.index]
        if strike == pe_wall:
            styles = ["background-color: rgba(31,181,90,0.16); font-weight: 700;" for _ in row.index]
        if spot and abs(strike - spot) == min(abs(pd.to_numeric(df["Strike"], errors="coerce") - spot)):
            styles = [s + " border-top: 2px solid rgba(232,159,34,0.85); border-bottom: 2px solid rgba(232,159,34,0.85);" for s in styles]
        return styles

    def oi_tint(value: Any, side: str) -> str:
        x = _safe_float(value)
        denom = max_ce_oi if side == "CE" else max_pe_oi
        alpha = min(0.34, 0.06 + 0.28 * (x / denom))
        if side == "CE":
            return f"background-color: rgba(221,65,65,{alpha});"
        return f"background-color: rgba(31,181,90,{alpha});"

    def combined_tint(value: Any) -> str:
        x = _safe_float(value)
        alpha = min(0.30, 0.05 + 0.25 * (x / max_combined))
        return f"background-color: rgba(65,125,220,{alpha});"

    def delta_tint(value: Any) -> str:
        x = _safe_float(value)
        if x > 0:
            return "color: #14843b; font-weight: 700;"
        if x < 0:
            return "color: #c73535; font-weight: 700;"
        return "color: #777777;"

    styler = df.style.apply(row_style, axis=1)

    def apply_element_style(styler_obj, func, subset):
        # pandas 2.1+ uses Styler.map; older versions use Styler.applymap.
        # Streamlit Cloud may install a pandas version where applymap is removed.
        if hasattr(styler_obj, "map"):
            return styler_obj.map(func, subset=subset)
        return styler_obj.applymap(func, subset=subset)

    if "CE OI" in df.columns:
        styler = apply_element_style(styler, lambda v: oi_tint(v, "CE"), subset=["CE OI"])
    if "PE OI" in df.columns:
        styler = apply_element_style(styler, lambda v: oi_tint(v, "PE"), subset=["PE OI"])
    if "Combined OI" in df.columns:
        styler = apply_element_style(styler, combined_tint, subset=["Combined OI"])
    for col in ["CE ΔOI", "CE ΔPrem", "PE ΔOI", "PE ΔPrem"]:
        if col in df.columns:
            styler = apply_element_style(styler, delta_tint, subset=[col])
    numeric_cols = [c for c in df.columns if c not in ["CE Read", "PE Read"]]
    fmt0 = {c: "{:,.0f}" for c in numeric_cols if c not in ["CE LTP", "PE LTP", "CE ΔPrem", "PE ΔPrem"]}
    fmt2 = {c: "{:,.2f}" for c in ["CE LTP", "PE LTP", "CE ΔPrem", "PE ΔPrem"] if c in df.columns}
    return styler.format(fmt0).format(fmt2)


# =============================================================================
# App logic
# =============================================================================


def app_header(store) -> None:
    left, right = st.columns([3, 1])
    with left:
        st.title(APP_NAME)
        st.caption("Live Angel option-chain read → compact ODME summary saved to Google Sheets.")
    with right:
        if st.button("Logout"):
            for k in ["logged_in", "angel", "master", "angel_login_at"]:
                st.session_state[k] = False if k == "logged_in" else None
            _angel_session_cache().clear()
            st.rerun()
    angel = st.session_state.get("angel")
    session_text = angel.session_label() if angel is not None and hasattr(angel, "session_label") else "Angel session active"
    st.caption(session_text)


def fetch_analyze_save(store, angel: AngelConnector, master: pd.DataFrame, instrument: str, expiry: str, force: bool = True) -> Optional[Dict[str, Any]]:
    """Fetch verified Angel futures LTP + option chain, analyze, and save compact ODME summary.

    No manual spot fallback is allowed. If Angel futures LTP cannot be verified against the
    selected option-chain strike range, analysis is blocked and the user sees the reason.
    """
    key = make_key(instrument, expiry)
    now = datetime.now(timezone.utc)
    last_map = st.session_state.get("last_refresh_by_key", {})
    last = last_map.get(key)
    if (not force) and last:
        age = (now - last).total_seconds()
        if age < REFRESH_INTERVAL_SECONDS:
            return None

    angel.ensure_session_ready()
    previous_raw = store.load_anchor_odme_snapshot(key)
    previous = parse_previous_summary(previous_raw)
    if isinstance(previous_raw, dict) and previous_raw.get("ts"):
        anchor_note = f"anchor=latest saved snapshot before today ({previous_raw.get('ts')})"
    else:
        anchor_note = "anchor=no saved snapshot before today; current snapshot saved, anchored comparison will begin from the next trading session"

    chain, info = angel.fetch_option_chain_snapshot(master, instrument, expiry)
    future_ltp = float(info.get("future_ltp") or 0)
    if future_ltp <= 0:
        raise AngelDataError("Angel future LTP was not available. ODME analysis blocked; no spot assumption used.")

    usable = int((pd.to_numeric(chain.get("oi", pd.Series(dtype=float)), errors="coerce").fillna(0) > 0).sum())
    result = analyze_odme(chain, instrument, future_ltp, previous_summary=previous)
    result["_previous_summary"] = previous
    result["anchor_snapshot_ts"] = previous_raw.get("ts", "") if isinstance(previous_raw, dict) else ""
    result["future_ltp"] = future_ltp
    result["future_symbol"] = info.get("future_symbol", "")
    result["future_token"] = info.get("future_token", "")
    result["future_expiry"] = info.get("future_expiry", "")
    result["future_feed_time"] = info.get("future_feed_time", "")
    result["future_mapping_reason"] = info.get("future_mapping_reason", "")
    result["option_expiry_used_for_mapping"] = info.get("option_expiry_used_for_mapping", "")

    snapshot_id = make_snapshot_id(key)
    ts = utc_now_iso()
    result["ts"] = ts
    status_note = "OK" if usable > 0 else "Selected expiry has no usable OI. Choose another active expiry."
    future_note = (
        f"future={info.get('future_symbol', '')}; future_ltp={future_ltp:,.2f}; "
        f"future_expiry={info.get('future_expiry', '')}; future_token={info.get('future_token', '')}"
    )
    meta = {
        "snapshot_id": snapshot_id,
        "key": key,
        "ts": ts,
        "instrument": instrument,
        "exchange": info.get("exchange", ""),
        "expiry": expiry,
        "source": "Angel SmartAPI FULL options + verified Angel futures LTP → ODME compact summary",
        "usable_oi_count": usable,
        "notes": f"{status_note}; {anchor_note}; {future_note}; contracts={len(chain)}; unfetched={info.get('unfetched_count', 0)}",
    }
    store.append_odme_snapshot(result, meta)
    last_map[key] = now
    st.session_state.last_refresh_by_key = last_map
    st.session_state.last_result_by_key[key] = result
    return {"result": result, "meta": meta, "usable": usable, "contracts": len(chain), "future_ltp": future_ltp}




def _tint_from_card_color(color: str) -> str:
    color = str(color or "").lower()
    if color == "green":
        return "tint-green"
    if color == "red":
        return "tint-red"
    if color in ["orange", "amber"]:
        return "tint-amber"
    return "tint-grey"


def render_data_line(display: Dict[str, Any], live_result: Optional[Dict[str, Any]]) -> None:
    if live_result and live_result.get("error"):
        st.markdown(f'<div class="fetch-failed">Fetch failed — Reason: {_html_escape(live_result.get("error"))}</div>', unsafe_allow_html=True)
        return
    st.markdown('<div class="data-line">Live data</div>' if display.get("kind") == "live" else '<div class="data-line">Last saved data</div>', unsafe_allow_html=True)
    if display.get("kind") == "live" and live_result is not None and not live_result.get("anchor_snapshot_ts"):
        st.markdown('<div class="data-sub">No prior anchor — observation mode</div>', unsafe_allow_html=True)


def render_spot_futures_card(display: Dict[str, Any]) -> None:
    spot = _safe_float(display.get("spot"))
    pct = _safe_float(display.get("day_change_pct"))
    change = _safe_float(display.get("day_change"))
    if not spot:
        return
    if display.get("previous_spot"):
        sign = "+" if change > 0 else ""
        sub = f"Day change: {sign}{_fmt_num(change, 2)} ({sign}{pct:.2f}%) vs anchor"
    else:
        sub = "Day change unavailable — no prior anchor"
    render_card("Spot / Futures", _fmt_num(spot, 2), sub, _tint_for_change_pct(pct))


def render_trade_card(card: Dict[str, Any]) -> None:
    title = card.get("title", "")
    level = str(card.get("level", ""))
    arrow = str(card.get("arrow", ""))
    state = card.get("state", "")
    message = card.get("message", "")
    tint = _tint_from_card_color(card.get("color", "grey"))
    level_line = f"{level} {arrow}".strip()
    body = f"{state}<br><span style='font-size:0.74rem;color:rgba(80,80,80,0.95);'>{_html_escape(message)}</span>"
    st.markdown(
        f"""
        <div class="odme-card {tint}">
            <div class="label">{_html_escape(title)}</div>
            <div class="value">{_html_escape(level_line)}</div>
            <div class="sub"><b>{_html_escape(state)}</b><br>{_html_escape(message)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _fallback_cards(display: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        "poc": {"title": "POC", "level": _fmt_num(display.get("poc")), "arrow": "", "color": "grey", "state": "Saved view", "message": "Fetch live data for current POC read."},
        "ce_wall": {"title": "CE Wall", "level": f"{_fmt_num(display.get('ce_wall'))} CE", "arrow": "", "color": "grey", "state": "Saved view", "message": "Fetch live data for wall quality."},
        "pe_wall": {"title": "PE Wall", "level": f"{_fmt_num(display.get('pe_wall'))} PE", "arrow": "", "color": "grey", "state": "Saved view", "message": "Fetch live data for wall quality."},
        "safer_ce": {"title": "Safer CE Sell", "level": f"{_fmt_num(display.get('safer_sell_ce'))} CE", "arrow": "", "color": "grey", "state": "Saved view", "message": "Fetch live data for safer strike quality."},
        "safer_pe": {"title": "Safer PE Sell", "level": f"{_fmt_num(display.get('safer_sell_pe'))} PE", "arrow": "", "color": "grey", "state": "Saved view", "message": "Fetch live data for safer strike quality."},
    }


def render_level_cards(display: Dict[str, Any]) -> None:
    cards = display.get("cards") or _fallback_cards(display)
    cols = st.columns(5)
    keys = ["poc", "ce_wall", "pe_wall", "safer_ce", "safer_pe"]
    for col, key in zip(cols, keys):
        with col:
            render_trade_card(cards.get(key, {}))
    alert = str(display.get("premium_alert") or "").strip()
    if alert:
        st.markdown(f'<div class="premium-alert">{_html_escape(alert)}</div>', unsafe_allow_html=True)


def render_final_hero(display: Dict[str, Any]) -> None:
    text = display.get("hero_action") or display.get("final_action") or "No ODME action generated."
    render_hero("ODME Action", str(text).replace("\n", "<br>"), _tint_for_action(text, ""))


def render_anchor_comparison(display: Dict[str, Any], comparison: pd.DataFrame) -> None:
    with st.expander("Verify anchor comparison", expanded=False):
        anchor_ts = str(display.get("anchor_snapshot_ts") or "").strip()
        if anchor_ts:
            st.caption(f"Anchor used: latest saved snapshot before today — {anchor_ts}")
        if comparison is None or comparison.empty:
            st.info("No prior anchor available for this instrument+expiry yet. Current values will become the next trading-session anchor after saving.")
            return
        st.dataframe(comparison, use_container_width=True, hide_index=True, height=210)


def render_path_risk(display: Dict[str, Any]) -> None:
    path_risk = display.get("path_risk") or {}
    if not path_risk:
        return
    rows = []
    for key, label in [("upside", "Upside to CE wall"), ("downside", "Downside to PE wall")]:
        item = path_risk.get(key) or {}
        if not item:
            continue
        rows.append({
            "Path": label,
            "Speed": item.get("path", "No clear read"),
            "Wall": _fmt_num(item.get("wall")),
            "Read": item.get("read", ""),
        })
    if not rows:
        return
    st.markdown("### ODME path assist")
    st.caption("Option-buying context: Sharp means fewer positioning clusters before the wall; Grind means price may have to work through clusters.")
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True, height=118)


def render_top_cards(display: Dict[str, Any]) -> None:
    tilt = display.get("tilt", "MIXED / NO CLEAN EDGE")
    top = st.columns(5)
    with top[0]:
        render_card("ODME Tilt", tilt, display.get("ts", "current"), _tint_for_tilt(tilt))
    with top[1]:
        render_card("Future LTP", _fmt_num(display.get("spot"), 2), "Verified Angel futures", "tint-grey")
    with top[2]:
        render_card("Option POC", _fmt_num(display.get("poc")), display.get("poc_move", ""), "tint-blue")
    with top[3]:
        render_card("CE Wall", _fmt_num(display.get("ce_wall")), display.get("ce_wall_move", ""), "tint-red")
    with top[4]:
        render_card("PE Wall", _fmt_num(display.get("pe_wall")), display.get("pe_wall_move", ""), "tint-green")


def render_action_sections(display: Dict[str, Any]) -> None:
    tilt = display.get("tilt", "MIXED / NO CLEAN EDGE")
    final_action = display.get("final_action") or "No final action generated."
    render_hero("2. Final Action", final_action, _tint_for_action(final_action, _tint_for_tilt(tilt)))

    ce_col, pe_col = st.columns(2)
    with ce_col:
        ce_line = f"Active CE: {_fmt_num(display.get('ce_wall'))}  |  Safer CE: {_fmt_num(display.get('safer_sell_ce'))}"
        ce_action = display.get("ce_action", "CE side has no strong confirmation yet.")
        render_action_card("3A. CE Action", ce_line, ce_action, _tint_for_action(ce_action, "tint-red"))
    with pe_col:
        pe_line = f"Active PE: {_fmt_num(display.get('pe_wall'))}  |  Safer PE: {_fmt_num(display.get('safer_sell_pe'))}"
        pe_action = display.get("pe_action", "PE side has no strong confirmation yet.")
        render_action_card("3B. PE Action", pe_line, pe_action, _tint_for_action(pe_action, "tint-green"))


def render_previous_and_scores(comparison: pd.DataFrame, display: Dict[str, Any]) -> None:
    left, right = st.columns([1.05, 1.0])
    with left:
        st.markdown("### 4. Previous vs Current")
        if comparison is None or comparison.empty:
            st.info("First usable snapshot for this expiry. The next fetch will show previous-vs-current comparison.")
        else:
            st.dataframe(comparison, use_container_width=True, hide_index=True, height=210)
    with right:
        render_score_bars_from_values(display.get("scores", {}))
        st.caption(expansion_text(display.get("assessment")))


def render_chain_heatmap(live_result: Optional[Dict[str, Any]]) -> None:
    # Full option-chain rows are intentionally not saved. Show this only for the
    # current live fetch result, as a compact read-only confirmation table.
    if not live_result:
        return
    st.markdown("### Live option-chain read — ATM ± 10 strikes")
    chain_view = build_chain_view(live_result, radius=10)
    if chain_view.empty:
        st.info("No strike table available from current live result.")
    else:
        st.caption("Clean OTM buildup only: upside strikes show CE read; downside strikes show PE read.")
        st.dataframe(
            chain_view,
            use_container_width=True,
            hide_index=True,
            height=460,
            column_config={
                "Strike": st.column_config.NumberColumn("Strike", format="%.0f", width="small"),
                "Buildup": st.column_config.TextColumn("Buildup", width="large"),
                "CE LTP": st.column_config.NumberColumn("CE LTP", format="%.2f", width="small"),
                "PE LTP": st.column_config.NumberColumn("PE LTP", format="%.2f", width="small"),
            },
        )


def render_expandable_commentary(display: Dict[str, Any]) -> None:
    sections = display.get("sections", {}) or {}
    st.markdown("### 7. Summary & detailed commentary")
    c1, c2 = st.columns(2)
    with c1:
        render_hero("ODME Verdict", display.get("verdict_text") or display.get("tilt", ""), _tint_for_tilt(display.get("tilt", "")))
    with c2:
        render_hero("Risk Note", display.get("risk_note", ""), _tint_for_action(display.get("risk_note", ""), _tint_for_tilt(display.get("tilt", ""))))

    with st.expander("Open full ODME commentary", expanded=False):
        ordered = ["Session Read", "What changed", "Positioning", "Walls", "CE Action", "PE Action", "Heads-up", "Final Action", "Risk Note"]
        shown = set()
        for k in ordered:
            if sections.get(k):
                st.markdown(f"**{k}:** {sections[k]}")
                shown.add(k)
        for k, v in sections.items():
            if k not in shown and v:
                st.markdown(f"**{k}:** {v}")
        if not sections and display.get("commentary"):
            st.write(display.get("commentary"))


def render_matrix(live_result: Optional[Dict[str, Any]]) -> None:
    with st.expander("Compact OI / premium matrix", expanded=False):
        if not live_result:
            st.info("Matrix is available only immediately after a live fetch. Saved summary keeps the final read, not strike-by-strike raw matrix.")
            return
        matrix = live_result.get("matrix", pd.DataFrame())
        if matrix is None or matrix.empty:
            st.info("Matrix becomes meaningful from the second saved snapshot.")
        else:
            show_cols = ["strike", "side", "current_oi", "current_ltp", "delta_oi_vs_previous", "delta_premium_vs_previous", "spot_adjusted_read", "action_tag"]
            st.dataframe(matrix[[c for c in show_cols if c in matrix.columns]].sort_values(["strike", "side"]), use_container_width=True, hide_index=True)


def render_odme_dashboard(display: Dict[str, Any], comparison: pd.DataFrame, live_result: Optional[Dict[str, Any]] = None) -> None:
    if live_result and live_result.get("error"):
        render_data_line(display, live_result)
        return
    render_data_line(display, live_result)
    render_spot_futures_card(display)
    render_level_cards(display)
    render_final_hero(display)
    render_path_risk(display)
    render_chain_heatmap(live_result)
    render_anchor_comparison(display, comparison)



def _previous_row_for_saved_view(history: pd.DataFrame, latest_row: Dict[str, Any]) -> Dict[str, Any]:
    """Return the row used to rebuild the last saved comparison.

    Prefer the latest snapshot strictly before the latest saved snapshot's local
    date, because the live engine uses prior-session anchor logic. If that is not
    available, fall back to the immediate previous saved row.
    """
    if history is None or history.empty or not latest_row:
        return {}
    df = history.copy()
    df["_ts"] = pd.to_datetime(df.get("ts"), errors="coerce", utc=True)
    df = df.dropna(subset=["_ts"]).sort_values("_ts")
    if df.empty:
        return {}
    latest_ts = pd.to_datetime(latest_row.get("ts"), errors="coerce", utc=True)
    if pd.isna(latest_ts):
        return df.iloc[-2].drop(labels=["_ts"], errors="ignore").to_dict() if len(df) >= 2 else {}
    # Use Asia/Kolkata session date to match the store's anchor convention.
    try:
        latest_date = latest_ts.tz_convert("Asia/Kolkata").date()
        df["_local_date"] = df["_ts"].dt.tz_convert("Asia/Kolkata").dt.date
        prior_session = df[df["_local_date"] < latest_date]
        if not prior_session.empty:
            return prior_session.iloc[-1].drop(labels=["_ts", "_local_date"], errors="ignore").to_dict()
    except Exception:
        pass
    before_latest = df[df["_ts"] < latest_ts]
    if before_latest.empty:
        return {}
    return before_latest.iloc[-1].drop(labels=["_ts", "_local_date"], errors="ignore").to_dict()


def render_history(history: pd.DataFrame) -> None:
    if history is None or history.empty:
        return
    with st.expander("8. Snapshot history for selected expiry", expanded=False):
        cols = ["ts", "odme_tilt", "spot", "option_poc", "ce_wall", "pe_wall", "poc_shift", "ce_wall_shift", "pe_wall_shift", "bullish_score", "bearish_score", "range_score", "upside_expansion_band", "downside_expansion_band"]
        show = history[[c for c in cols if c in history.columns]].sort_values("ts", ascending=False)
        st.dataframe(show, use_container_width=True, hide_index=True)
        chart_cols = [c for c in ["spot", "option_poc", "ce_wall", "pe_wall"] if c in history.columns]
        if chart_cols:
            chart_df = history.sort_values("ts").copy()
            chart_df["ts"] = pd.to_datetime(chart_df["ts"], errors="coerce")
            for c in chart_cols:
                chart_df[c] = pd.to_numeric(chart_df[c], errors="coerce")
            chart_df = chart_df.dropna(subset=["ts"]).set_index("ts")
            if not chart_df.empty:
                st.line_chart(chart_df[chart_cols])



def _active_expiries(option_rows: pd.DataFrame) -> List[str]:
    """Return non-expired option expiries in chronological order (India date)."""
    if option_rows is None or option_rows.empty or "expiry" not in option_rows.columns:
        return []
    temp = option_rows[["expiry", "expiry_dt"]].drop_duplicates().copy()
    today = pd.Timestamp(datetime.now(ZoneInfo("Asia/Kolkata")).date())
    if "expiry_dt" in temp.columns:
        temp = temp[temp["expiry_dt"].isna() | (temp["expiry_dt"] >= today)]
    temp = temp.sort_values(["expiry_dt", "expiry"], na_position="last")
    return temp["expiry"].dropna().astype(str).unique().tolist()


def _instrument_options(settings: pd.DataFrame) -> List[str]:
    if settings is None or settings.empty or "instrument" not in settings.columns:
        return []
    active = [str(x).upper().strip() for x in settings["instrument"].tolist() if str(x).strip()]
    active_set = set(active)
    defaults = [x for x in SUPPORTED_INSTRUMENTS if x in active_set]
    customs = sorted(x for x in active_set if x not in set(SUPPORTED_INSTRUMENTS))
    return defaults + customs


def _setting_for(settings: pd.DataFrame, instrument: str) -> Dict[str, Any]:
    if settings is None or settings.empty:
        return {}
    rows = settings[settings["instrument"].astype(str).str.upper().eq(str(instrument).upper())]
    return rows.iloc[-1].to_dict() if not rows.empty else {}


def _as_bool(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _first_line(text: Any, max_len: int = 220) -> str:
    line = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
    if len(line) > max_len:
        line = line[: max_len - 3].rstrip() + "..."
    return line


def _move_arrow(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "higher" in text or "up" in text:
        return "↑"
    if "lower" in text or "down" in text:
        return "↓"
    if "same" in text or "unchanged" in text or "stable" in text:
        return "="
    return ""


def _batch_instrument_summary(instrument: str, expiry: str, outcome: Dict[str, Any]) -> str:
    result = outcome.get("result", {}) or {}
    scores = result.get("scores", {}) or {}
    cards = result.get("cards", {}) or {}
    path = result.get("path_risk", {}) or {}

    expansion = expansion_text(result.get("assessment"))
    ce_wall = result.get("ce_wall")
    pe_wall = result.get("pe_wall")
    safer_ce = result.get("safer_sell_ce")
    safer_pe = result.get("safer_sell_pe")
    poc = result.get("poc")

    ce_arrow = _move_arrow(result.get("ce_wall_move"))
    pe_arrow = _move_arrow(result.get("pe_wall_move"))
    poc_arrow = _move_arrow(result.get("poc_move"))

    up_path = path.get("upside", {}) or {}
    dn_path = path.get("downside", {}) or {}
    premium_alert = _first_line(result.get("premium_alert"))
    action = _first_line(result.get("hero_action") or result.get("final_action"))
    poc_card = cards.get("poc", {}) or {}
    poc_state = _first_line(poc_card.get("state"))

    read_bits: List[str] = []
    if poc_state:
        read_bits.append(poc_state)
    if premium_alert:
        clean_premium = premium_alert.replace("Premium alert:", "").strip()
        if clean_premium:
            read_bits.append(clean_premium)
    read_text = " ".join(read_bits).strip()

    def level(value):
        n = _sb_num(value)
        return f"{n:,.8f}".rstrip("0").rstrip(".") if n is not None else "NA"

    lines = [
        f"{instrument} | {expiry} — {result.get('tilt', 'NA')}",
        "",
        (
            f"Market: {_fmt_num(outcome.get('future_ltp') or result.get('spot'), 2)}"
            f" | POC {level(poc)} {poc_arrow}"
            f" | Expansion: {expansion}"
        ),
        f"CE: Wall {level(ce_wall)} {ce_arrow} | Safer {level(safer_ce)}",
        f"PE: Wall {level(pe_wall)} {pe_arrow} | Safer {level(safer_pe)}",
        f"Path: Up {up_path.get('path', 'NA')} | Down {dn_path.get('path', 'NA')}",
    ]
    if read_text:
        lines.append(f"Read: {read_text}")
    if action:
        lines.append(f"ODME native read (not trade approval): {action}")
    return "\n".join(lines)



def _odme_summary_verified(instrument: str, expiry: str, outcome: Dict[str, Any]) -> bool:
    """The pre-existing batch-scan completeness gate, shared by all ODME summaries."""
    import re
    result = outcome.get("result") or {}
    meta = outcome.get("meta") or {}
    unfetched = re.search(r"\bunfetched=(\d+)\b", str(meta.get("notes") or ""))
    return bool(
        result and not result.get("error") and meta.get("ts")
        and str(meta.get("instrument") or "").upper() == instrument
        and str(meta.get("expiry") or "") == expiry
        and (_sb_num(outcome.get("usable")) or 0) >= 10
        and (_sb_num(outcome.get("contracts")) or 0) > 0
        and (_sb_num(outcome.get("future_ltp")) or 0) > 0
        and unfetched is not None and int(unfetched.group(1)) == 0
    )


def _render_odme_scan_summary(instrument: str, expiry: str, outcome: Dict[str, Any], *, quick_source: str = "public") -> None:
    """Show the native ODME read only for the exact verified scan; no EDGE or SB inputs."""
    meta = outcome.get("meta") or {}
    st.caption(f"{instrument} | {expiry} | Last scan: {meta.get('ts', 'unavailable')} UTC")
    if not _odme_summary_verified(instrument, expiry, outcome):
        st.warning("ODME summary unavailable: complete same-scan option and futures data not verified. Scan again when data is available.")
        return
    if outcome.get("on_demand"):
        st.caption("On-demand: no instrument setting or ODME snapshot written.")
        st.caption(f"Anchor: {meta.get('anchor_date')} ({meta.get('anchor_source','exchange')}) · {meta.get('anchor_price_basis','')} · Future: {meta.get('future_symbol')} · Feed: {meta.get('feed_time')}")
        st.caption(f"Contracts: {outcome.get('contracts')} · Usable OI: {outcome.get('usable')} · Unfetched: 0")
    elif outcome.get("saved") is False:
        st.caption("Market state unchanged; existing snapshot retained.")
    else:
        st.caption("ODME snapshot saved to Google Sheets.")
    try:
        st.text(_batch_instrument_summary(instrument, expiry, outcome))
        result = outcome["result"]
        commentary = str(result.get("commentary") or "").strip()
        if commentary:
            with st.expander("Full ODME commentary", expanded=False):
                st.write(commentary)
    except Exception as exc:
        st.warning("ODME scan completed, but summary formatting failed: " + type(exc).__name__)

    # Manual checklist reuses this exact verified scan. All checklist interaction
    # stays inside a browser-local iframe; no Streamlit widget reruns or data calls.
    try:
        _remember_odme_adverse(instrument, outcome)
        if not _quick_check_release_gate():
            return
        from quick_trade_check import render_quick_trade_check
        render_quick_trade_check(instrument, expiry, outcome, source=quick_source)
    except Exception:
        st.caption("Quick Trade Check unavailable; use the manual rulebook.")


def _quick_check_release_gate(require_no_scan=False):
    # Streamlit may rerun app.py before imported modules restart after deploy.
    # Fail closed with a precise reason rather than allowing a stale module.
    import quick_trade_check as quick
    expected="MANUAL_TRADING_20270101_V3_DRAFT"
    if getattr(quick,"CHECKLIST_RULEBOOK_VERSION",None)!=expected or not hasattr(quick,"manual_policy_gate"):
        st.caption("Quick Trade Check unavailable: app modules are not synchronized with V3. Restart the Streamlit app.")
        return False
    try:
        valid,reason=quick.manual_policy_gate(get_store(),require_no_scan=True) if require_no_scan else quick.manual_policy_gate(get_store())
    except Exception:
        valid,reason=False,"Current manual rulebook could not be read."
    if not valid:
        st.caption("Quick Trade Check unavailable: "+reason)
    return valid


def _remember_odme_adverse(instrument, outcome):
    """A recent verified adverse observation cannot be evaded by failing a rescan."""
    from datetime import datetime, timezone
    result = outcome.get("result") or {}
    bands = expansion_view(result.get("assessment"))
    if any(bands[k] in {"ELEVATED","HIGH"} for k in ("upside_expansion_band","downside_expansion_band")):
        state = st.session_state.setdefault("odme_recent_adverse", {})
        if not expansion_known(result.get("assessment")):
            prior=_on_demand_fallback(instrument.upper(),"ODME_UNAVAILABLE","")["result"]["assessment"]
            for key in bands:
                if bands[key]=="UNKNOWN" and prior[key] in {"HIGH","ELEVATED"}:
                    bands[key]=prior[key]
        state[instrument.upper()] = {"ts":(outcome.get("meta") or {}).get("ts"),"bands":bands}
    elif expansion_known(result.get("assessment")):
        st.session_state.setdefault("odme_recent_adverse", {}).pop(instrument.upper(),None)


def _on_demand_fallback(symbol, mode, reason):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    # Conservative: keep only material observations from the last hour. Never
    # portray historical LOW/WATCH as current clearance.
    bands = {"upside_expansion_band":"UNKNOWN","downside_expansion_band":"UNKNOWN"}
    prior = st.session_state.get("odme_recent_adverse",{}).get(symbol,{})
    try:
        age=(now-datetime.fromisoformat(prior["ts"].replace("Z","+00:00"))).total_seconds()
        if 0<=age<=REFRESH_INTERVAL_SECONDS:
            for k in bands:
                if prior["bands"][k] in {"HIGH","ELEVATED"}:
                    bands[k]=prior["bands"][k]
            if any(b in {"HIGH","ELEVATED"} for b in bands.values()):
                reason += " Recent adverse ODME observation retained as a veto pending fresh verification."
    except (KeyError,TypeError,ValueError):
        pass
    return {"result":{"assessment":bands},"meta":{"instrument":symbol,"expiry":"","ts":now.isoformat(),
            "snapshot_id":"fallback:"+now.isoformat()},"on_demand":True,"odme_status":mode,
            "odme_reason":reason,"saved":False}


def _render_on_demand():
    from odme_on_demand import (requested_instrument, scan_on_demand, NoOptions,
        DataUnavailable, resolve_monthly, inspect_nse_upload, download_bhavcopy,
        prior_weekday, IST, _archive_url)
    from quick_trade_check import render_quick_trade_check
    route = st.radio("ODME required?", ["Yes — NSE F&O", "No — directional only"],
                     index=None,horizontal=True,key="odme_on_demand_route",
                     on_change=lambda: st.session_state.pop("odme_directional_packet",None))
    if route is None:
        st.caption("MCX: use Saved instruments.")
        return
    raw = st.text_input("Instrument",placeholder="e.g. NIFTY, RELIANCE, BTCUSD",
                        key="odme_on_demand_symbol")
    exchange=symbol=""
    if raw.strip():
        try:
            exchange,symbol=requested_instrument(raw)
        except ValueError as exc:
            st.error(str(exc))
            return
    if exchange=="MCX":
        st.info("MCX uses Saved instruments.")
        return
    if route=="No — directional only":
        if not symbol:
            return
        # User-declared branch, not a verified absence of listed options.
        # It needs no exchange, Angel, master, or Bhavcopy calls.
        packet=st.session_state.get("odme_directional_packet")
        restart=st.button("Restart directional check",key="odme_directional_restart")
        if restart or not isinstance(packet,dict) or packet.get("input")!=raw.strip().upper():
            outcome=_on_demand_fallback(symbol,"ODME_NOT_REQUESTED","Non-ODME selected. Current chart and exposure must be checked manually.")
            packet={"input":raw.strip().upper(),"outcome":outcome}
            st.session_state["odme_directional_packet"]=packet
        if _quick_check_release_gate(require_no_scan=True):
            render_quick_trade_check(symbol,"",packet["outcome"],source="on_demand_directional")
        return

    day=prior_weekday(datetime.now(IST).date())
    # Date-specific public link, with a simple earlier date selection for
    # holidays/missing publication. No browser scraping or bulk historical requests.
    st.caption("NSE F&O only. MCX: use Saved instruments.")
    with st.expander("NSE Bhavcopy — optional daily upload",expanded=True):
        st.caption(f"Expected comparison report: {day:%d %b %Y}. Automatic NSE retrieval is tried if no current report is uploaded.")
        selected_day=st.date_input("Download date",value=day,max_value=day,key="odme_nse_download_date_"+day.isoformat())
        st.link_button(f"Download NSE Bhavcopy — {selected_day:%d %b %Y}",_archive_url("NFO",selected_day),use_container_width=True)
        upload=st.file_uploader("Select NSE Bhavcopy CSV or ZIP",type=["csv","zip"],key="odme_nse_bhavcopy")
        if st.button("Validate & use NSE Bhavcopy",key="odme_nse_apply",disabled=upload is None,use_container_width=True):
            try:
                actual,report=inspect_nse_upload(upload.getvalue(),day)
                previous=st.session_state.get("odme_nse_report")
                if not isinstance(previous,dict) or actual>=previous["date"]:
                    st.session_state["odme_nse_report"]={"date":actual,"report":report,"filename":upload.name}
                    st.session_state["odme_on_demand_packet"]=None
                    st.success(f"NSE Bhavcopy accepted: {actual:%d %b %Y} · {len(report):,} contracts. Reused for all NSE instruments in this browser session.")
                else:
                    st.info("A newer validated NSE file is already loaded; kept the newer report.")
            except DataUnavailable as exc:
                st.error("Upload rejected — "+str(exc))
            except Exception:
                st.error("Upload could not be read. Select the downloaded CSV or ZIP and retry.")
        cached=st.session_state.get("odme_nse_report")
        if isinstance(cached,dict):
            if cached["date"]==day:
                st.success(f"Ready: {cached['date']:%d %b %Y} · {cached['report'].attrs.get('anchor_source','NSE report')}")
            elif cached["date"]<day:
                st.warning(f"Loaded: {cached['date']:%d %b %Y} (older report). Directional only unless a current report is obtained automatically.")
            else:
                st.warning("Loaded report date is newer than the required session; it will not be used.")
        st.caption("Files are retained in this browser session only. Contract/expiry checks and Angel freshness still apply at Scan now.")

    if st.button("Scan now", key="odme_on_demand_scan",type="primary",use_container_width=True,disabled=not bool(symbol)):
        st.session_state["odme_on_demand_packet"]=None
        with st.spinner("Checking NSE monthly contract and live Angel data..."):
            try:
                master=AngelConnector.load_instrument_master()
                contracts=resolve_monthly(master,raw)
                if contracts.exchange!="NFO":
                    st.info("MCX uses Saved instruments.")
                    return
                angel=AngelConnector(load_angel_credentials())
                angel.login_automatic()
                def load_report(ex,required):
                    if ex!="NFO":raise DataUnavailable("MCX uses Saved instruments.")
                    saved=st.session_state.get("odme_nse_report")
                    if isinstance(saved,dict) and saved["date"]==required:
                        return saved["report"]
                    try:
                        return download_bhavcopy(ex,required)
                    except DataUnavailable:
                        if isinstance(saved,dict) and saved["date"]<required:
                            raise DataUnavailable(f"Loaded NSE report {saved['date']:%d %b %Y} is older than {required:%d %b %Y}; directional only.")
                        raise
                outcome=scan_on_demand(raw,angel,master,report_loader=load_report)
                if outcome["odme_status"]!="VERIFIED":
                    outcome["odme_reason"]="Independent expansion comparison unavailable. No option selling route."
            except NoOptions as exc:
                outcome=_on_demand_fallback(symbol,"NO_OPTIONS",str(exc))
            except DataUnavailable as exc:
                outcome=_on_demand_fallback(symbol,"ODME_UNAVAILABLE",str(exc))
            except (AngelDataError,AngelSessionError):
                outcome=_on_demand_fallback(symbol,"ODME_UNAVAILABLE","Angel quote/session integrity could not be verified.")
            except Exception as exc:
                outcome=_on_demand_fallback(symbol,"ODME_UNAVAILABLE","ODME data retrieval failed ("+type(exc).__name__+").")
            st.session_state["odme_on_demand_packet"]={"input":raw.strip().upper(),"outcome":outcome}
    packet=st.session_state.get("odme_on_demand_packet")
    if not isinstance(packet,dict) or packet.get("input")!=raw.strip().upper():
        return
    outcome=packet["outcome"]
    meta=outcome["meta"]
    symbol,expiry=meta["instrument"],meta.get("expiry","")
    if outcome.get("odme_status")=="VERIFIED":
        _render_odme_scan_summary(symbol,expiry,outcome,quick_source="on_demand")
    else:
        st.warning(outcome["odme_status"].replace("_"," ")+" — "+outcome.get("odme_reason",""))
        if outcome.get("contracts"):
            bands=expansion_view(outcome["result"].get("assessment"))
            prior=_on_demand_fallback(symbol,"ODME_UNAVAILABLE","")["result"]["assessment"]
            if any(bands[k]=="UNKNOWN" and prior[k] in {"HIGH","ELEVATED"} for k in bands):
                for k in bands:
                    if bands[k]=="UNKNOWN" and prior[k] in {"HIGH","ELEVATED"}:
                        assessment=outcome["result"].get("assessment")
                        if not isinstance(assessment,dict):
                            outcome["result"]["assessment"]={}
                        outcome["result"]["assessment"][k]=prior[k]
                st.caption("Recent adverse observation retained as a veto for an unknown current band.")
            _remember_odme_adverse(symbol,outcome)
            st.caption(f"Anchor {meta.get('anchor_date')} · Future {meta.get('future_symbol')} · Contracts {outcome['contracts']}")
        if not _quick_check_release_gate():
            return
        render_quick_trade_check(symbol,expiry,outcome,source="on_demand")


def render_public_odme() -> None:
    """Universal manual scan by default; established configured workflow remains available."""
    st.subheader("ODME")
    mode=st.radio("Scan method",["On-demand — any instrument","Saved instruments"],
                  horizontal=True,key="odme_scan_method",label_visibility="collapsed")
    if mode=="On-demand — any instrument":
        _render_on_demand()
    else:
        _render_saved_odme()


def _render_saved_odme() -> None:
    """Public read-only scan controls; automatic Angel login is NOT an admin login."""
    try:
        store = get_store()
        settings = store.list_instrument_settings(active_only=True)
        enabled = settings[settings["scan_enabled"].apply(_as_bool)].copy()
        instruments = _instrument_options(enabled)
    except Exception as exc:
        st.error("Cannot load ODME instrument settings. Retry when the data connection is available (" + type(exc).__name__ + ").")
        return
    if not instruments:
        st.info("No enabled instruments. Log in to configure Enable Scan and the saved expiry.")
        return

    instrument = st.selectbox("Instrument", instruments, key="odme_public_instrument")
    setting = _setting_for(enabled, instrument)
    expiry = str(setting.get("selected_expiry") or "").strip()
    st.caption(f"Saved expiry: {expiry or 'Not set'}")
    if not expiry:
        st.warning("Log in to save an expiry for this instrument before scanning.")

    if st.button("Scan now", key="odme_public_scan", type="primary", use_container_width=True, disabled=not bool(expiry)):
        # Do not retain a previous result after a failed fresh scan or show it for a different expiry.
        st.session_state["odme_public_outcome"] = None
        with st.spinner(f"Scanning {instrument} / {expiry} with Angel..."):
            try:
                # Reuse the original automatic Angel login workflow. Keep credentials and
                # the automatic session server-side; do not grant management access.
                angel = AngelConnector(load_angel_credentials())
                angel.login_automatic()
                master = angel.load_instrument_master()
                if expiry not in _active_expiries(angel.get_option_rows(master, instrument)):
                    st.error("Saved expiry is not active in the Angel instrument master. Log in and save a valid expiry; ODME will not auto-roll.")
                else:
                    outcome = run_odme_scan(store, angel, master, instrument, expiry, save_only_if_changed=True)
                    st.session_state["odme_public_outcome"] = {
                        "instrument": instrument, "expiry": expiry, "outcome": outcome
                    }
            except AngelSessionError:
                st.error("Automatic Angel login/session unavailable. Retry, or use the authenticated ODME controls.")
            except AngelDataError:
                st.error("Angel option-chain or futures data could not be verified. No current ODME summary is available.")
            except Exception as exc:
                st.error("ODME scan failed (" + type(exc).__name__ + "). Retry when the data connection is available.")

    packet = st.session_state.get("odme_public_outcome")
    if isinstance(packet, dict) and packet.get("instrument") == instrument and packet.get("expiry") == expiry:
        _render_odme_scan_summary(instrument, expiry, packet["outcome"])


def _run_enabled_batch_scan() -> Dict[str, Any]:
    """Immediately scan every active instrument marked Enable Scan."""
    store = get_store()
    settings = store.list_instrument_settings(active_only=True)
    if settings is None or settings.empty:
        raise RuntimeError("No active instruments are configured.")

    enabled = settings[settings["scan_enabled"].apply(_as_bool)].copy()
    if enabled.empty:
        raise RuntimeError("No instruments have Enable Scan turned on.")

    angel = AngelConnector(load_angel_credentials())
    angel.login_automatic()
    master = angel.load_instrument_master()

    blocks: List[str] = []
    details: List[str] = []
    ok_count = 0

    for _, row in enabled.iterrows():
        item = row.to_dict()
        instrument = str(item.get("instrument", "")).upper().strip()
        expiry = str(item.get("selected_expiry", "")).strip()
        if not instrument:
            continue
        if not expiry:
            blocks.append(f"{instrument} | Expiry not saved\nSCAN ERROR: Select and save an expiry in the dashboard first.")
            details.append(f"{instrument}: missing saved expiry")
            continue
        try:
            outcome = run_odme_scan(
                store,
                angel,
                master,
                instrument,
                expiry,
                save_only_if_changed=True,
            )
            # Restore the pre-existing compact native ODME commentary only here.
            # Do not rescan, change expiry, or fall back to a saved result.
            status_line=f"{instrument} | {expiry} | Scan completed | usable OI: {outcome.get('usable', 'unverified')} | saved: {outcome.get('saved')}"
            if _odme_summary_verified(instrument, expiry, outcome):
                try:
                    blocks.append(_batch_instrument_summary(instrument,expiry,outcome))
                except Exception as render_error:
                    # A formatting failure cannot turn a completed scan/save into a failed scan.
                    blocks.append(status_line+'\nODME commentary unavailable: '+type(render_error).__name__)
            else:
                blocks.append(status_line+'\nODME commentary unavailable: complete same-scan data not verified.')
            details.append(
                f"{instrument}: OK; changed={outcome.get('changed')} saved={outcome.get('saved')}"
            )
            ok_count += 1
        except Exception as exc:
            blocks.append(f"{instrument} | {expiry}\nSCAN ERROR: {type(exc).__name__}: {exc}")
            details.append(f"{instrument}: ERROR — {exc}")

    if not blocks:
        raise RuntimeError("No enabled instruments could be scanned.")

    return {
        "instrument_count": len(blocks),
        "ok_count": ok_count,
        "details": details,
        "blocks": blocks,
    }


def render_manual_batch_scan(key_suffix: str) -> None:
    st.subheader("Manual Scan All")
    st.caption("Scans every instrument with Enable Scan switched on, saves changed ODME state, and shows native ODME commentary for verified results only. Not SuperBrain trade authorisation.")
    if st.button("Scan All Enabled", type="primary", use_container_width=True, key=f"manual_scan_all_{key_suffix}"):
        with st.spinner("Automatic Angel login → scanning enabled instruments..."):
            try:
                report = _run_enabled_batch_scan()
                st.success(
                    f"Completed {report['ok_count']}/{report['instrument_count']} scan(s)."
                )
                for block in report.get("blocks", []):
                    st.text(block)
                failed = [x for x in report.get("details", []) if "ERROR" in x or "missing" in x]
                if failed:
                    st.warning("Some instruments need attention: " + " | ".join(failed))
            except Exception as exc:
                st.error(f"Manual batch scan failed: {exc}")


def render_history_management(store: Any, instrument: str) -> None:
    """Authenticated destructive history controls for the selected instrument."""
    with st.expander("History data management", expanded=False):
        st.caption(
            "Finished-expiry ODME snapshots are cleaned automatically."
        )
        history_instruments = {str(instrument).upper().strip()}
        try:
            odme_hist = store.load_odme_history(limit=100000)
            if odme_hist is not None and not odme_hist.empty and "instrument" in odme_hist.columns:
                history_instruments.update(
                    str(x).upper().strip() for x in odme_hist["instrument"] if str(x).strip()
                )
        except Exception:
            pass
        history_instruments = sorted(x for x in history_instruments if x)
        default_index = history_instruments.index(str(instrument).upper().strip()) if str(instrument).upper().strip() in history_instruments else 0
        history_instrument = st.selectbox(
            "Instrument history",
            history_instruments,
            index=default_index,
            key="history_management_instrument",
        )
        history_types = st.multiselect(
            "History to delete",
            ["ODME snapshots"],
            key="history_types_delete",
        )
        period = st.selectbox(
            "Period",
            ["Today", "Last 7 days", "Last 30 days", "Custom", "All history"],
            key="history_period_delete",
        )

        today = datetime.now(ZoneInfo("Asia/Singapore")).date()
        start_date = end_date = None
        if period == "Today":
            start_date = end_date = today
        elif period == "Last 7 days":
            start_date, end_date = today - timedelta(days=6), today
        elif period == "Last 30 days":
            start_date, end_date = today - timedelta(days=29), today
        elif period == "Custom":
            dates = st.date_input(
                "Date range",
                value=(today - timedelta(days=7), today),
                key="history_dates_delete",
            )
            if isinstance(dates, (list, tuple)) and len(dates) == 2:
                start_date, end_date = dates[0], dates[1]
            else:
                st.info("Select both start and end dates.")

        confirmed = st.checkbox(
            f"Confirm deletion for {history_instrument}",
            key="history_confirm_delete",
        )
        if st.button(
            "Delete selected history",
            key="history_delete_selected",
            use_container_width=True,
            disabled=not bool(history_types) or not confirmed or (period == "Custom" and (start_date is None or end_date is None)),
        ):
            deleted_odme = 0
            try:
                if "ODME snapshots" in history_types:
                    deleted_odme = store.delete_odme_history(history_instrument, start_date, end_date)
                st.success(
                    f"Deleted {deleted_odme} ODME snapshot(s) for {history_instrument}."
                )
            except Exception as exc:
                st.error(f"History deletion failed: {exc}")


def main_page() -> None:
    inject_css()
    store = get_store()
    app_header(store)
    render_public_odme()
    st.markdown("---")
    render_manual_batch_scan("main")
    st.markdown("---")
    angel: AngelConnector = st.session_state.angel
    master: pd.DataFrame = st.session_state.master

    # Expired option history is not comparable. Clean it once per India date.
    try:
        _run_expired_cleanup_once(store, show_notice=True)
    except Exception as exc:
        st.warning(f"Expired-history cleanup could not run: {exc}")

    with st.sidebar:
        st.header("Instrument")

        try:
            settings_df = store.list_instrument_settings(active_only=True)
        except Exception as exc:
            st.error(f"Could not load persistent instrument list: {exc}")
            st.stop()

        instrument_options = _instrument_options(settings_df)
        if not instrument_options:
            st.warning("No active instruments. Add one below.")

        with st.expander("Manage instruments", expanded=not bool(instrument_options)):
            new_instrument = st.text_input(
                "Add stock / instrument",
                placeholder="e.g. RELIANCE",
                key="new_instrument_input",
            ).upper().strip()
            if st.button("Add to dropdown", key="add_instrument_btn", use_container_width=True):
                if not new_instrument:
                    st.warning("Enter an instrument symbol first.")
                else:
                    try:
                        new_options = angel.get_option_rows(master, new_instrument)
                        new_futures = angel.get_future_rows(master, new_instrument)
                        new_expiries = _active_expiries(new_options)
                        if new_options.empty:
                            st.error(f"No Angel option contracts found for {new_instrument}.")
                        elif new_futures.empty:
                            st.error(f"No Angel futures contract found for {new_instrument}; ODME requires futures data.")
                        elif not new_expiries:
                            st.error(f"No active option expiry found for {new_instrument}.")
                        else:
                            store.upsert_instrument_setting(new_instrument, active=True)
                            st.success(f"{new_instrument} added to the persistent dropdown.")
                            st.rerun()
                    except Exception as exc:
                        st.error(f"Could not add {new_instrument}: {exc}")

        if not instrument_options:
            st.stop()

        instrument = st.selectbox("Select instrument", instrument_options, index=0)
        current_setting = _setting_for(settings_df, instrument)

        option_rows = angel.get_option_rows(master, instrument)
        expiries = _active_expiries(option_rows)
        if not expiries:
            st.error("No active expiries found in Angel master for this instrument.")
            st.stop()

        saved_expiry = str(current_setting.get("selected_expiry", "")).strip()
        expiry_index = expiries.index(saved_expiry) if saved_expiry in expiries else 0
        expiry = st.selectbox("Select expiry (manual)", expiries, index=expiry_index)
        key = make_key(instrument, expiry)

        st.caption(
            "This exact expiry is used for the dashboard and for Manual Scan All. It never auto-rolls to another expiry."
        )
        st.caption(f"Saved batch-scan expiry: {saved_expiry or 'Not set'}")

        with st.expander("Manual batch scan", expanded=True):
            scan_enabled = st.checkbox(
                "Enable Scan",
                value=_as_bool(current_setting.get("scan_enabled", False)),
                key=f"scan_enabled_{instrument}",
                help="When enabled, this instrument is included whenever Scan All Enabled is pressed and is eligible for scheduled/manual batch ODME scans.",
            )

            if st.button("Save expiry + scan setting", key=f"save_scan_{instrument}", use_container_width=True):
                store.upsert_instrument_setting(
                    instrument,
                    active=True,
                    selected_expiry=expiry,
                    scan_enabled=scan_enabled,
                    email_alert=False,
                    scan_times="",
                    last_run_slot="",
                )
                st.success(
                    f"Saved: {instrument} / {expiry} / "
                    + ("included in Manual Scan All" if scan_enabled else "not included in Manual Scan All")
                )
                st.rerun()

        with st.expander("Remove instrument", expanded=False):
            st.caption("Removes it from the dropdown and disables scans. Existing unexpired ODME snapshots are not deleted here.")
            if st.button(f"Remove {instrument} from dropdown", key=f"remove_{instrument}", use_container_width=True):
                store.deactivate_instrument(instrument)
                st.success(f"{instrument} removed from the dropdown.")
                st.rerun()

        render_history_management(store, instrument)

        st.caption("Spot/future is fetched from the related Angel futures contract only. If futures LTP or contract mapping cannot be verified, ODME stops instead of assuming data.")
        st.caption(f"Option contracts found: {len(option_rows[option_rows['expiry'].astype(str).eq(str(expiry))])}")
        fetch = st.button("Fetch Live + Save ODME Summary", type="primary")

    if fetch:
        st.session_state["odme_admin_outcome"] = None
        with st.spinner("Fetching live Angel chain and saving ODME summary..."):
            try:
                res = fetch_analyze_save(store, angel, master, instrument, expiry, force=True)
                if res and res["usable"] > 0:
                    st.success(f"ODME summary saved. Future LTP: {res.get('future_ltp', 0):,.2f}. Usable OI contracts: {res['usable']}. Comparison uses the latest saved snapshot before today as the fixed anchor. Full chain rows were not saved.")
                    st.session_state["odme_admin_outcome"] = {"instrument": instrument, "expiry": expiry, "outcome": res}
                elif res:
                    st.warning("Summary saved, but this expiry has no usable OI. Select another active expiry.")
            except AngelSessionError as exc:
                st.error(str(exc))
                st.info("This is an Angel session issue. Enter a fresh TOTP only if the app says the session is inactive/expired or Streamlit Cloud restarted.")
            except AngelDataError as exc:
                st.error(str(exc))
                st.info("ODME did not save a snapshot because the live data was not verified. Try another expiry/instrument or fetch again after Angel quotes update.")
            except Exception as exc:
                st.error(f"Unexpected fetch error: {exc}")

    # Keep the same verified scan visible on the explicit Record Trade component rerun.
    admin_packet = st.session_state.get("odme_admin_outcome")
    if isinstance(admin_packet, dict) and admin_packet.get("instrument") == instrument and admin_packet.get("expiry") == expiry:
        _render_odme_scan_summary(instrument, expiry, admin_packet["outcome"], quick_source="admin")

    # Native ODME summaries use verified results from the requested scan only.


def main() -> None:
    init_session()
    if not st.session_state.logged_in:
        login_page()
    else:
        main_page()


if __name__ == "__main__":
    main()
