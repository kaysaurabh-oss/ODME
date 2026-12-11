from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List

import pandas as pd

from angel_connector import AngelConnector, load_angel_credentials
from data_store import BaseStore
from scan_service import run_odme_scan
from superbrain_reasoner import analyze_market, REASONER_VERSION
from superbrain_edge_memory import read_edge_tape
from superbrain_intelligence_history import evolve_strategic_context

SUPERBRAIN_BRIDGE_VERSION = "SB_EDGE_ODME_OPTIONAL_CONTEXT_20261018"


def _norm(value: Any) -> str:
    return str(value or "").upper().strip()


def _as_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def _safe_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
    if df is None or df.empty:
        return []
    clean = df.copy().fillna("")
    return clean.to_dict(orient="records")


def _latest_tv_rows(df: pd.DataFrame) -> List[Dict[str, Any]]:
    """Return one decision-relevant current row per TradingView source.

    TV_TEST_CURRENT intentionally retains rows from old test timeframes. Persistent
    SuperBrain memory should not duplicate the whole 297-column sheet. We keep the
    freshest row for each source and only the fields needed to compare market state
    across scans. Detailed live truth remains in TV_TEST_CURRENT and is reread on
    every scan.
    """
    if df is None or df.empty:
        return []
    work = df.copy().fillna("")
    if "source" not in work.columns:
        return []
    # Only EDGE authorizes decisions. AURORA and LIQUIDITY may add fresh
    # interpretation; STRUCTURE is neither required nor consumed here.
    work = work[work["source"].astype(str).str.upper().str.strip().isin({"EDGE", "AURORA", "LIQUIDITY"})].copy()

    common = ["updated_at", "source", "tf", "bar_time", "close", "schema_version"]
    source_fields = {
        "AURORA": [
            "aurora_state", "aurora_prev", "aurora_change",
            "htf_box_active", "htf_box_low", "htf_box_high", "htf_box_state",
            "htf_box_breakout", "htf_box_break_confirmed",
            "htf_range_active", "htf_range_low", "htf_range_high",
            "eta_up_level",
            "eta_up_regime", "eta_up_locked_remaining_bars", "eta_down_level",
            "eta_down_regime", "eta_down_locked_remaining_bars", "eta_current_atr",
            "eta_up_model_bars", "eta_up_model_distance", "eta_up_model_atr",
            "eta_up_speed_price_per_bar", "eta_up_speed_atr_per_bar",
            "eta_down_model_bars", "eta_down_model_distance", "eta_down_model_atr",
            "eta_down_speed_price_per_bar", "eta_down_speed_atr_per_bar",
        ],
        "STRUCTURE": [
            "structure_trend", "struct_high", "struct_low", "last_clean_price",
            "last_clean_time", "fork_valid", "fork_slope", "fork_slope_flip",
            "fork_position", "fork_reclaimed_2sd", "fork_active_kind", "fork_median",
            "fork_upper_1sd", "fork_upper_2sd", "fork_lower_1sd", "fork_lower_2sd",
            "fork_reclaim_side",
        ],
        "LIQUIDITY": [
            "liq_buy_level", "liq_buy_count", "liq_buy_distance", "liq_sell_level",
            "liq_sell_count", "liq_sell_distance", "liq_pending_count",
            "liq_history_count", "liq_last_event", "liq_event_level",
            "liq_event_count", "liq_event_reclaimed", "liq_event1_type",
            "liq_event1_side", "liq_event1_level", "liq_event1_confirm_time",
            "liq_event2_type", "liq_event2_side", "liq_event2_level",
            "liq_event2_confirm_time", "liq_event3_type", "liq_event3_side",
            "liq_event3_level", "liq_event3_confirm_time",
            "liq_event4_type", "liq_event4_side", "liq_event4_level", "liq_event4_confirm_time",
            "liq_event5_type", "liq_event5_side", "liq_event5_level", "liq_event5_confirm_time",
        ],
        "EDGE": [
            "macro", "macro_tf", "macro_score", "battlefield_paired",
            "defender_tf", "defender_side", "defender_low", "defender_high",
            "defender_state", "challenger_tf", "challenger_side", "challenger_low",
            "challenger_high", "challenger_state", "exec_tf", "exec_of",
            "exec_of_score", "exec_move_quality", "fp_valid", "fp_side", "fp_low",
            "fp_high", "fp_strength", "fp_strength_score", "fp_status", "fp_hold",
            "fp_interacting", "fp_context_state", "fp_event_type", "fp_event_score",
            "fp_distance_atr", "edge_tracking_state", "edge_required_exec_tf",
            "edge_needs_alert_change", "edge_tracking_reason",
            "fp_d_valid", "fp_d_zone_id", "fp_d_low", "fp_d_high",
            "fp_d_strength_score", "fp_d_strength", "fp_d_hold", "fp_d_status",
            "fp_d_context_state", "fp_d_interacting", "fp_d_waiting_confirmation",
            "fp_d_breach_pending", "fp_d_event_type", "fp_d_event_score", "fp_d_distance_atr",
            "fp_s_valid", "fp_s_zone_id", "fp_s_low", "fp_s_high",
            "fp_s_strength_score", "fp_s_strength", "fp_s_hold", "fp_s_status",
            "fp_s_context_state", "fp_s_interacting", "fp_s_waiting_confirmation",
            "fp_s_breach_pending", "fp_s_event_type", "fp_s_event_score", "fp_s_distance_atr",
            "raw_json",
        ],
    }

    out: List[Dict[str, Any]] = []
    for source, group in work.groupby(work["source"].astype(str).str.upper().str.strip(), sort=True):
        group = group.copy()
        # Prefer ACTIVE EDGE authority when present, then the greatest bar_time.
        if source == "EDGE" and "edge_tracking_state" in group.columns:
            active = group[group["edge_tracking_state"].astype(str).str.upper().eq("ACTIVE")]
            if not active.empty:
                group = active
        if "bar_time" in group.columns:
            order = pd.to_numeric(group["bar_time"], errors="coerce").fillna(-1)
            row = group.loc[order.idxmax()]
        else:
            row = group.iloc[-1]

        keys = common + source_fields.get(source, [])
        compact: Dict[str, Any] = {}
        for key in keys:
            if key not in row.index:
                continue
            value = row.get(key, "")
            if value is None or str(value) == "":
                continue
            if key == "raw_json":
                try:
                    value = json.loads(str(value))
                except Exception:
                    # Keep a bounded raw fallback; malformed raw JSON should not
                    # make persistence fail.
                    value = str(value)[:12000]
            compact[key] = value
        if source == "AURORA":
            # Future AURORA HTF box fields may arrive only in the existing JSON
            # envelope. Do not infer a box when no explicit box fields exist.
            raw = _load_json_object(row.get("raw_json", ""))
            box = raw.get("htf_box") if isinstance(raw.get("htf_box"), dict) else {}
            for key in ("htf_box_active", "htf_box_low", "htf_box_high",
                        "htf_box_state", "htf_box_breakout", "htf_box_break_confirmed",
                        "htf_range_active", "htf_range_low", "htf_range_high"):
                if key not in compact and key in raw and raw[key] not in (None, ""):
                    compact[key] = raw[key]
            if box:
                for dst, aliases in {
                    "htf_box_active": ("active", "valid"),
                    "htf_box_low": ("low", "bottom"),
                    "htf_box_high": ("high", "top"),
                    "htf_box_state": ("state",),
                    "htf_box_breakout": ("breakout",),
                    "htf_box_break_confirmed": ("break_confirmed",),
                }.items():
                    if dst not in compact:
                        for alias in aliases:
                            if box.get(alias) not in (None, ""):
                                compact[dst] = box[alias]
                                break
        out.append(compact)
    return out


def _compact_odme(row: Dict[str, Any]) -> Dict[str, Any]:
    """Keep prior ODME anchors needed for change comparison, not the full chain blob."""
    if not row:
        return {}
    fields = [
        "snapshot_id", "ts", "instrument", "exchange", "expiry", "spot",
        "option_poc", "value_area_low", "value_area_high", "ce_wall", "pe_wall",
        "ce_wall_shift", "pe_wall_shift", "poc_shift", "range_shift",
        "bullish_score", "bearish_score", "range_score",
        "upside_expansion_band", "downside_expansion_band", "upside_expansion_score", "downside_expansion_score",
        "odme_tilt", "safer_sell_ce", "active_ce_wall", "safer_sell_pe",
        "active_pe_wall", "usable_oi_count", "source",
    ]
    return {k: row.get(k) for k in fields if row.get(k) not in (None, "")}


def _load_json_object(value: Any) -> Dict[str, Any]:
    try:
        parsed = json.loads(str(value or ""))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _open_trade_records(store: BaseStore, instrument: str) -> List[Dict[str, Any]]:
    try:
        trades = store.list_superbrain_trades(instrument=instrument, open_only=True)
    except Exception:
        return []
    return _safe_records(trades)


def build_instrument_map(store: BaseStore, market_overview: Dict[str, Any] | None = None) -> pd.DataFrame:
    """Build the existing exact-match map from one coherent live Sheet snapshot.

    No timeframe, ODME, or rule logic is changed. A LocalStore retains its
    historical separate reads; GoogleSheetStore uses one values.batchGet.
    """
    if market_overview is None and callable(getattr(store, 'load_market_overview', None)):
        market_overview = store.load_market_overview()
    tv = (market_overview.get('tv', pd.DataFrame()) if market_overview is not None
          else store.load_tv_current())
    if tv is None or tv.empty or "instrument" not in tv.columns:
        return pd.DataFrame(
            columns=[
                "instrument", "tv_sources", "tv_tfs", "odme_snapshot_match",
                "odme_scan_enabled", "selected_expiry", "mode_hint",
            ]
        )

    tv = tv.copy().astype(str).fillna("")
    tv = tv[tv["source"].str.upper().str.strip().eq("EDGE")].copy()
    tv["_instrument"] = tv["instrument"].map(_norm)
    tv = tv[tv["_instrument"].ne("")]

    odme_instruments = set()
    if market_overview is not None:
        odme_instruments = {_norm(v) for v in market_overview.get('odme_instruments', set())}
        settings = market_overview.get('settings', pd.DataFrame())
    else:
        try:
            odme = store.load_odme_history(limit=100000)
        except Exception:
            odme = pd.DataFrame()
        if odme is not None and not odme.empty and "instrument" in odme.columns:
            odme_instruments = set(odme["instrument"].astype(str).map(_norm))
        try:
            settings = store.list_instrument_settings(active_only=False)
        except Exception:
            settings = pd.DataFrame()
    settings_by_instrument: Dict[str, Dict[str, Any]] = {}
    if settings is not None and not settings.empty and "instrument" in settings.columns:
        for _, row in settings.iterrows():
            settings_by_instrument[_norm(row.get("instrument"))] = row.to_dict()

    rows: List[Dict[str, Any]] = []
    for instrument, group in tv.groupby("_instrument", sort=True):
        setting = settings_by_instrument.get(instrument, {})
        selected_expiry = str(setting.get("selected_expiry", "") or "").strip()
        scan_enabled = (
            _as_bool(setting.get("active", True))
            and _as_bool(setting.get("scan_enabled", False))
            and bool(selected_expiry)
        )
        sources = sorted({str(x).strip() for x in group.get("source", pd.Series(dtype=str)) if str(x).strip()})
        tfs = sorted({str(x).strip() for x in group.get("tf", pd.Series(dtype=str)) if str(x).strip()})
        odme_match = instrument in odme_instruments
        rows.append(
            {
                "instrument": instrument,
                "tv_sources": ", ".join(sources),
                "tv_tfs": ", ".join(tfs),
                "odme_snapshot_match": odme_match,
                "odme_scan_enabled": scan_enabled,
                "selected_expiry": selected_expiry,
                "mode_hint": "TV + ODME" if scan_enabled else "TV only",
            }
        )
    return pd.DataFrame(rows).sort_values("instrument").reset_index(drop=True)


def _persist_scan_memory(
    store: BaseStore,
    instrument: str,
    mode: str,
    mapping: Dict[str, Any],
    tv_rows: pd.DataFrame,
    latest_odme: Dict[str, Any],
    odme_live: bool,
    odme_error: str,
    open_trades: List[Dict[str, Any]],
    edge_tape: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """Persist current SuperBrain evidence without creating any trade opinion.

    One STATE row exists per instrument. The row carries the current exact input
    snapshot plus the immediately previous input snapshot so the future reasoning
    engine can compare what changed across scans. TRADE rows are maintained
    independently by SuperBrain itself; broker positions are never consulted.
    """
    previous = store.load_superbrain_state(instrument) or {}
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    scan_id = f"SBSCAN-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    # Persistent memory stores a compact comparison state only. Detailed live
    # truth remains in TV_TEST_CURRENT / odme_snapshots and is reread each scan.
    tv_compact = _latest_tv_rows(tv_rows)
    odme_compact = _compact_odme(latest_odme or {})
    mapping_compact = {
        "instrument": mapping.get("instrument", instrument),
        "odme_scan_enabled": bool(mapping.get("odme_scan_enabled")),
        "selected_expiry": mapping.get("selected_expiry", ""),
        "mode_hint": mapping.get("mode_hint", ""),
    }

    evidence = {
        "scan_id": scan_id,
        "scanned_at": now,
        "instrument": instrument,
        "mode": mode,
        "mapping": mapping_compact,
        "tv": tv_compact,
        "odme": odme_compact,
        "odme_live": bool(odme_live),
        "odme_error": odme_error or "",
        "open_trade_ids": [str(x.get("trade_id", "")) for x in open_trades if str(x.get("trade_id", "")).strip()],
    }

    previous_compact = _load_json_object(previous.get("market_state_json", ""))
    # The higher-TF origin persists across execution-TF handoffs. This field
    # is descriptive only and never enters the locked rule or trade engine.
    edge_candidates = [r for r in tv_compact if str(r.get('source') or '').upper() == 'EDGE'
                       and str(r.get('edge_tracking_state') or '').upper() == 'ACTIVE'
                       and str(r.get('tf') or '') == str(r.get('edge_required_exec_tf') or r.get('exec_tf') or r.get('tf') or '')]
    if edge_candidates:
        edge_candidates.sort(key=lambda r: float(r.get('bar_time') or 0), reverse=True)
        # The compact memory intentionally holds only the latest EDGE row. For
        # strategic HISTORY ONLY, inspect older timestamped EDGE rows still
        # present in TV_TEST_CURRENT (e.g. a 60m snapshot with a daily demand
        # origin). Never treat them as current execution authority.
        historical_edge_rows = []
        for historic_row in _safe_records(tv_rows):
            if str(historic_row.get('source') or '').upper() != 'EDGE':
                continue
            if str(historic_row.get('instrument') or instrument).upper() != instrument:
                continue
            historical_edge_rows.append({k:historic_row.get(k) for k in (
                'source','instrument','bar_time','tf','close',
                'defender_tf','defender_side','defender_low','defender_high','defender_state',
                'challenger_tf','challenger_side','challenger_low','challenger_high','challenger_state'
            )})
        evidence['strategic_context'] = evolve_strategic_context(
            dict(edge_candidates[0], instrument=instrument), edge_tape or [],
            previous_compact.get('strategic_context') or {},
            historical_edge_rows=historical_edge_rows)
    else:
        evidence['strategic_context'] = {}
    analysis = analyze_market(evidence, previous_compact, open_trades=open_trades)
    evidence["analysis"] = analysis

    # Fingerprint the exact inputs in memory, but do not write that huge payload
    # into a Sheet cell. This preserves accurate change detection without storage
    # bloat.
    fingerprint_payload = {
        "instrument": instrument,
        "mode": mode,
        "tv_rows": _safe_records(tv_rows),
        "latest_odme": latest_odme or {},
    }
    fingerprint = hashlib.sha256(_json_dumps(fingerprint_payload).encode("utf-8")).hexdigest()

    state_row = {
        "status": "ACTIVE",
        "scan_id": scan_id,
        "previous_scan_id": str(previous.get("scan_id", "") or ""),
        "input_fingerprint": fingerprint,
        "mode": mode,
        "action": str(analysis.get("posture", "") or ""),
        "thesis": " ".join(analysis.get("lines", [])[:3]),
        "market_state_json": _json_dumps(evidence),
        "previous_state_json": _json_dumps(previous_compact) if previous_compact else "",
        "metadata_json": _json_dumps({
            "open_trade_count": len(open_trades),
            "memory_schema": "SBMEM2_COMPACT",
            "bridge_version": SUPERBRAIN_BRIDGE_VERSION,
            "reasoner_version": REASONER_VERSION,
            "tv_source_count": len(tv_compact),
        }),
        "updated_at": now,
    }
    prior_row = store.upsert_superbrain_state(instrument, state_row)

    return {
        "scan_id": scan_id,
        "previous_scan_id": str(previous.get("scan_id", "") or ""),
        "had_previous_state": bool(previous),
        "prior_state": prior_row or previous,
        "input_fingerprint": fingerprint,
        "analysis": analysis,
        "strategic_context": evidence.get("strategic_context") or {},
    }


def prepare_superbrain_scan(store: BaseStore, instrument: str) -> Dict[str, Any]:
    """Phase-2 orchestration packet for Ask SuperBrain with explicit stage diagnostics.

    No trade decisions are invented here. BTCUSD and any other instrument without
    ODME remain on the TV-only path. Each failure reports the exact orchestration
    stage so Sheet write issues cannot be misdiagnosed as ODME problems.
    """
    instrument = _norm(instrument)
    stage = "START"
    try:
        stage = "BUILD_INSTRUMENT_MAP"
        # Fresh at every Scan now. Reuse this SAME observation for mapping and
        # TV evidence; never replace it with a cached screen-view snapshot.
        market_overview = (store.load_market_overview()
                           if callable(getattr(store, 'load_market_overview', None)) else None)
        mapping = build_instrument_map(store, market_overview=market_overview)
        matched = mapping[mapping["instrument"].eq(instrument)] if not mapping.empty else pd.DataFrame()
        if matched.empty:
            raise ValueError(f"{instrument} is not present in TV_TEST_CURRENT.")
        map_row = matched.iloc[0].to_dict()

        stage = "LOAD_OPEN_SUPERBRAIN_TRADES"
        open_trades = _open_trade_records(store, instrument)

        stage = "LOAD_TV_CURRENT"
        if market_overview is not None:
            tv_rows = market_overview['tv'].copy()
            if 'instrument' in tv_rows.columns:
                tv_rows = tv_rows[tv_rows['instrument'].astype(str).str.upper().str.strip().eq(instrument)].reset_index(drop=True)
        else:
            tv_rows = store.load_tv_current(instrument)
        if tv_rows is not None and not tv_rows.empty and "source" in tv_rows.columns:
            # EDGE is mandatory for decisions. Other source rows are optional
            # context only: stale or missing ones are silently ignored.
            tv_rows = tv_rows[tv_rows["source"].astype(str).str.upper().str.strip().isin(
                {"EDGE", "AURORA", "LIQUIDITY"})].copy()
        odme_outcome: Dict[str, Any] = {}
        odme_error = ""
        odme_live = False

        # Exact-match ODME is optional. TV-only instruments never call Angel/ODME.
        if bool(map_row.get("odme_scan_enabled")):
            stage = "OPTIONAL_ODME_REFRESH"
            expiry = str(map_row.get("selected_expiry", "") or "").strip()
            try:
                angel = AngelConnector(load_angel_credentials())
                angel.login_automatic()
                master = angel.load_instrument_master()
                odme_outcome = run_odme_scan(
                    store,
                    angel,
                    master,
                    instrument,
                    expiry,
                    save_only_if_changed=True,
                )
                odme_live = True
            except Exception as exc:
                odme_error = f"{type(exc).__name__}: {exc}"

        # Reuse the same historical EDGE read for the market outlook. A tape
        # outage must never block current state, campaign protection or entries.
        try:
            edge_tape = read_edge_tape(store, instrument)
        except Exception:
            edge_tape = []

        stage = "LOAD_MATCHED_ODME_HISTORY"
        # In EDGE-only mode, do not read ANY ODME snapshots (even stale ones).
        latest_odme = (store.load_latest_odme_for_instrument(instrument)
                       if bool(map_row.get("odme_scan_enabled")) else {})
        sources = []
        if tv_rows is not None and not tv_rows.empty and "source" in tv_rows.columns:
            sources = sorted({str(x).strip() for x in tv_rows["source"] if str(x).strip()})

        mode = "TV + ODME" if odme_live else "TV only"
        stage = "WRITE_SUPERBRAIN_MEMORY"
        memory = _persist_scan_memory(
            store=store,
            instrument=instrument,
            mode=mode,
            mapping=map_row,
            tv_rows=tv_rows,
            latest_odme=latest_odme,
            odme_live=odme_live,
            odme_error=odme_error,
            open_trades=open_trades,
            edge_tape=edge_tape,
        )

        stage = "READ_SCAN_SETUP_SNAPSHOT"
        setup_rows = None
        setup_error = ""
        try:
            setup_df = store.list_superbrain_setups(instrument=instrument)
            setup_rows = setup_df.to_dict('records') if setup_df is not None else []
        except Exception as setup_exc:
            # Existing exposure can still be reviewed. New entries fail closed.
            setup_error = f'{type(setup_exc).__name__}: {setup_exc}'

        return {
            "setup_rows": setup_rows,
            "setup_error": setup_error,
            "instrument": instrument,
            "mode": mode,
            "tv_rows": tv_rows,
            "tv_sources": sources,
            "mapping": map_row,
            "odme_live": odme_live,
            "odme_outcome": odme_outcome,
            "latest_odme": latest_odme,
            "odme_error": odme_error,
            "open_trades": open_trades,
            "memory": memory,
            "_sb_bias_tape": edge_tape,
            "analysis": memory.get("analysis", {}),
            "superbrain_build": SUPERBRAIN_BRIDGE_VERSION,
        }
    except Exception as exc:
        raise RuntimeError(
            f"{SUPERBRAIN_BRIDGE_VERSION} [{stage}] {type(exc).__name__}: {exc}"
        ) from exc

