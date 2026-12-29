"""Post-scan manual checklist and append-only, explicitly submitted trade journal."""
from __future__ import annotations

import hashlib
import math
import re
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path

from odme_config import REFRESH_INTERVAL_SECONDS
from odme_expansion import expansion_view

JOURNAL_TAB = "MANUAL_TRADE_JOURNAL"
CHECKLIST_RULEBOOK_VERSION = "MANUAL_TRADING_20261229_V2_DRAFT"
JOURNAL_COLUMNS = [
    "record_id", "recorded_at_utc", "instrument", "alert", "proposed_action",
    "trade_thesis", "odme_expiry", "scan_timestamp_utc", "alert_type", "hold_grade",
    "aurora_aligned", "fp_bias_aligned", "addition_confirmed", "protection_level",
    "safer_strike", "structural_sl", "entry", "target", "stop_loss", "rr",
    "upside_expansion", "downside_expansion", "future_ltp", "execution_status",
    "checklist_rulebook_version",
]
RULES = {
    "Demand Defence": ("EDGE", "PE", "defence", "Demand zone RUN"),
    "Supply Defence": ("EDGE", "CE", "defence", "Supply zone RUN"),
    "Demand RUN": ("EDGE", "CE", "run", "Demand zone reclaim"),
    "Supply RUN": ("EDGE", "PE", "run", "Supply zone reclaim"),
    "BUY": ("Trend", "PE", "trend", ""),
    "BUY+": ("Trend", "PE", "trend", ""),
    "SELL": ("Trend", "CE", "trend", ""),
    "SELL+": ("Trend", "CE", "trend", ""),
}
GRADES = {"VERY STRONG": 1, "STRONG": 1, "MODERATE": 3}
VALID_BANDS = {"LOW", "WATCH", "ELEVATED", "HIGH"}
_WRITE_LOCK = threading.Lock()


def _positive_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _payload(instrument, expiry, outcome, source="public"):
    """Called only after the app's existing same-scan completeness gate."""
    result = outcome.get("result") or {}
    meta = outcome.get("meta") or {}
    bands = expansion_view(result.get("assessment"))
    identity = "|".join(map(str, (source, instrument, expiry, meta.get("snapshot_id") or "", meta.get("ts") or "")))
    return {
        "instrument": str(instrument), "expiry": str(expiry),
        "scanTime": str(meta.get("ts") or ""),
        "scanKey": hashlib.sha256(identity.encode()).hexdigest(),
        "maxAgeSeconds": int(REFRESH_INTERVAL_SECONDS),
        "up": bands["upside_expansion_band"], "down": bands["downside_expansion_band"],
        "spot": _positive_number(outcome.get("future_ltp")),
        "saferPE": _positive_number(result.get("safer_sell_pe")),
        "saferCE": _positive_number(result.get("safer_sell_ce")),
    }


def _fresh(scan):
    try:
        stamp = datetime.fromisoformat(scan["scanTime"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        return -60 <= age <= scan["maxAgeSeconds"]
    except (TypeError, ValueError, KeyError):
        return False


def _price(value):
    if not isinstance(value, str) or len(value) > 30 or not re.fullmatch(r"\d+(?:\.\d+)?", value):
        raise ValueError("Enter three valid positive prices.")
    n = Decimal(value)
    if not n.is_finite() or n <= 0:
        raise ValueError("Prices must be positive.")
    return n


def _journal_row(scan, request):
    """Recompute eligibility from the server-owned scan and bounded user inputs."""
    if not isinstance(request, dict) or request.get("scanKey") != scan["scanKey"]:
        raise ValueError("The recorded trade does not match the current scan.")
    if not _fresh(scan):
        raise ValueError("Scan expired. Scan again before recording a new trade.")
    identifier = request.get("recordId")
    try:
        if str(uuid.UUID(identifier)) != identifier:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Invalid record identifier.") from None
    if type(request.get("attempt")) is not int or not 1 <= request["attempt"] <= 100:
        raise ValueError("Invalid record attempt.")
    thesis = request.get("thesis")
    if not isinstance(thesis, str) or not thesis.strip() or len(thesis) > 4000:
        raise ValueError("Enter a trade thesis (up to 4,000 characters).")
    event = request.get("event")
    if not isinstance(event, str) or event not in RULES:
        raise ValueError("Invalid alert.")
    alert_type, side, kind, structural = RULES[event]
    if not {scan["up"], scan["down"]} <= VALID_BANDS or (scan["down"] if side == "PE" else scan["up"]) not in {"LOW", "WATCH"}:
        raise ValueError("Current adverse expansion gate has not passed.")
    grade = aurora = fp = add = rank = safer = entry = target = stop = rr = ""
    is_option = True
    if kind == "defence":
        grade = request.get("grade")
        if not isinstance(grade, str) or grade not in GRADES:
            raise ValueError("Hold grade does not qualify.")
        rank = GRADES[grade]
    elif kind == "run":
        rank = 2
    else:
        if event.endswith("+"):
            if request.get("additionConfirmed") is not True:
                raise ValueError("Matching exposure and add risk not confirmed.")
            add = "YES"
        aurora = request.get("aurora")
        if aurora == "yes":
            aurora = "YES"
            is_option = False
            entry, target, stop = [_price(request.get(k)) for k in ("entry", "target", "sl")]
            with localcontext() as ctx:
                ctx.prec = 80
                if event.startswith("BUY"):
                    risk, reward = entry - stop, target - entry
                else:
                    risk, reward = stop - entry, entry - target
                if risk <= 0 or reward <= 0 or reward < risk:
                    raise ValueError("Directional R:R gate has not passed.")
                rr = float(reward / risk)
            entry, target, stop = map(float, (entry, target, stop))
            structural = "Execution-TF Renko AURORA SL"
        elif aurora == "no" and request.get("fpBias") == "yes":
            aurora, fp, rank = "NO", "YES", 2
            structural = "Manual protective exit plan"
        else:
            raise ValueError("AURORA/FP Bias route does not qualify.")
    if is_option:
        safer = scan["saferPE"] if side == "PE" else scan["saferCE"]
        spot = scan["spot"]
        if not safer or not spot or (side == "PE" and safer >= spot) or (side == "CE" and safer <= spot):
            raise ValueError("Valid ODME safer boundary missing.")
        action = f"SELL {side} — Level {rank}"
    else:
        action = "Cash / Futures LONG" if event.startswith("BUY") else "Cash / Futures SHORT"
    return [
        identifier, datetime.now(timezone.utc).isoformat(timespec="seconds"), scan["instrument"],
        event, action, thesis.strip(), scan["expiry"], scan["scanTime"], alert_type,
        grade, aurora, fp, add, rank, safer, structural, entry, target, stop, rr,
        scan["up"], scan["down"], scan["spot"], "MANUAL THESIS / FILL UNVERIFIED",
        CHECKLIST_RULEBOOK_VERSION,
    ]


def _append_trade(row, store):
    """Append RAW, verify schema, and reconcile an ambiguous retry by its unique ID."""
    if not hasattr(store, "sheet"):
        raise RuntimeError("Google Sheets storage is not configured.")
    with _WRITE_LOCK:
        ws = store.sheet.worksheet(JOURNAL_TAB)
        if ws.row_values(1) != JOURNAL_COLUMNS:
            raise RuntimeError("Trade journal header does not match the expected schema.")
        if row[0] in ws.col_values(1):
            return
        response = ws.append_row(row, value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A1:Y")
        updates = response.get("updates", {}) if isinstance(response, dict) else {}
        if updates.get("updatedRows") != 1:
            # Do not blindly append on an ambiguous outcome.
            if row[0] not in ws.col_values(1):
                raise RuntimeError("Google Sheets did not confirm the journal write.")


def render_quick_trade_check(instrument, expiry, outcome, source="public"):
    import streamlit as st
    from streamlit.components.v1 import declare_component
    from data_store import get_store

    scan = _payload(instrument, expiry, outcome, source)
    key = "quick_trade_check_" + scan["scanKey"]
    component = declare_component(
        "odme_quick_trade_check", path=str(Path(__file__).resolve().parent / "quick_trade_check_frontend")
    )
    receipts = st.session_state.setdefault("quick_trade_receipts", {})
    receipt = receipts.get(key)
    request = component(scan=scan, receipt=receipt, default=None, key=key)
    if not isinstance(request, dict):
        return
    rid, attempt = request.get("recordId"), request.get("attempt")
    if not isinstance(rid, str) or len(rid) > 36 or type(attempt) is not int:
        return  # Reject non-protocol values without creating a rerun loop.
    if receipt and receipt.get("recordId") == rid and receipt.get("attempt") == attempt:
        return  # A Streamlit rerun must never append the same submission again.
    try:
        row = _journal_row(scan, request)
        _append_trade(row, get_store())
        result = {"ok": True, "message": "Trade thesis recorded."}
    except ValueError as exc:
        result = {"ok": False, "message": str(exc)}
    except Exception:
        result = {"ok": False, "message": "Record not confirmed. Retry to reconcile the same record; no automatic retry."}
    # Echo bounded user inputs only to their own component, to restore after remount.
    bounded = {k: v for k, v in request.items() if k in {
        "recordId", "attempt", "scanKey", "event", "grade", "aurora", "fpBias",
        "additionConfirmed", "entry", "target", "sl", "thesis"
    } and (type(v) in (str, int, bool)) and len(str(v)) <= 4000}
    receipts[key] = {**result, "recordId": rid if isinstance(rid,str) else "",
                     "attempt": attempt if type(attempt) is int else 0, "request": bounded}
    # Keep only recent scan receipts. The Sheet record ID remains the retry authority.
    while len(receipts) > 30:
        receipts.pop(next(iter(receipts)))
    st.rerun()
