"""Post-scan manual checklist and append-only, explicitly submitted trade journal."""
from __future__ import annotations

import hashlib
import math
import re
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import logging

from odme_config import REFRESH_INTERVAL_SECONDS
from odme_expansion import expansion_view

JOURNAL_TAB = "MANUAL_TRADE_JOURNAL"
CHECKLIST_RULEBOOK_VERSION = "MANUAL_TRADING_20270101_V3_DRAFT"
NO_SCAN_RULE = "ODME_NOT_REQUESTED is an explicit user-selected non-ODME directional-only checklist without an ODME scan."
DIRECTIONAL_ONLY_MODES = {"NO_OPTIONS", "ODME_UNAVAILABLE", "ODME_NOT_REQUESTED"}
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
    no_scan = outcome.get("odme_status") == "ODME_NOT_REQUESTED"
    return {
        "instrument": str(instrument), "expiry": str(expiry),
        "scanTime": "" if no_scan else str(meta.get("ts") or ""),
        "checkTime": str(meta.get("ts") or ""),
        "mode": outcome.get("odme_status", "VERIFIED"),
        "reason": str(outcome.get("odme_reason") or ""),
        "scanKey": hashlib.sha256(identity.encode()).hexdigest(),
        "maxAgeSeconds": int(REFRESH_INTERVAL_SECONDS),
        "up": bands["upside_expansion_band"], "down": bands["downside_expansion_band"],
        "spot": _positive_number(outcome.get("future_ltp")),
        "saferPE": _positive_number(result.get("safer_sell_pe")),
        "saferCE": _positive_number(result.get("safer_sell_ce")),
    }


def _fresh(scan):
    try:
        stamp = datetime.fromisoformat((scan.get("checkTime") if scan.get("mode")=="ODME_NOT_REQUESTED" else scan["scanTime"]).replace("Z", "+00:00"))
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
        raise ValueError("Checklist expired. Start a fresh check before recording a new trade." if scan.get("mode")=="ODME_NOT_REQUESTED" else "Scan expired. Scan again before recording a new trade.")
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
    if not _gate(scan, event)[0]:
        raise ValueError("Current adverse expansion gate has not passed.")
    if request.get("battlefield") is not True:
        raise ValueError("Correct battlefield side not confirmed.")
    fallback = scan.get("mode") in DIRECTIONAL_ONLY_MODES
    grade = aurora = fp = add = rank = safer = entry = target = stop = rr = ""
    is_option = not fallback
    if kind == "defence":
        grade = request.get("grade")
        if not isinstance(grade, str) or grade not in GRADES:
            raise ValueError("Hold grade does not qualify.")
        if not fallback:
            rank = GRADES[grade]
    elif kind == "run":
        if not fallback:
            rank = 2
    if fallback:
        if kind != "defence":
            if request.get("aurora") != "yes":
                raise ValueError("Execution-TF AURORA alignment is required.")
            aurora = "YES"
        structural = "Structural zone SL" if kind == "defence" else "Execution-TF Renko AURORA SL"
    elif kind == "trend":
        if request.get("aurora") == "yes":
            aurora, is_option = "YES", False
            structural = "Execution-TF Renko AURORA SL"
        elif request.get("aurora") == "no" and request.get("fpBias") == "yes":
            aurora, fp, rank = "NO", "YES", 2
            structural = "Manual protective exit plan"
        else:
            raise ValueError("AURORA/FP Bias route does not qualify.")
    if not is_option:
        entry, target, stop = [_price(request.get(k)) for k in ("entry", "target", "sl")]
        with localcontext() as ctx:
            ctx.prec = 80
            risk, reward = (entry-stop, target-entry) if side == "PE" else (stop-entry, entry-target)
            if risk <= 0 or reward <= 0 or reward < risk:
                raise ValueError("Directional R:R gate has not passed.")
            rr = float(reward / risk)
        entry, target, stop = map(float, (entry, target, stop))
    if is_option:
        safer = scan["saferPE"] if side == "PE" else scan["saferCE"]
        spot = scan["spot"]
        if not safer or not spot or (side == "PE" and safer >= spot) or (side == "CE" and safer <= spot):
            raise ValueError("Valid ODME safer boundary missing.")
        action = f"SELL {side} — Level {rank}"
    else:
        action = "Cash / Futures LONG" if side == "PE" else "Cash / Futures SHORT"
    return [
        identifier, datetime.now(timezone.utc).isoformat(timespec="seconds"), scan["instrument"],
        event, action, thesis.strip(), scan["expiry"], scan["scanTime"], alert_type,
        grade, aurora, fp, add, rank, safer, structural, entry, target, stop, rr,
        scan["up"], scan["down"], scan["spot"] if scan["spot"] is not None else "", ("MANUAL THESIS / FILL UNVERIFIED / "+scan["mode"] if fallback else "MANUAL THESIS / FILL UNVERIFIED"),
        CHECKLIST_RULEBOOK_VERSION,
    ]


def manual_policy_gate(store, require_no_scan=False):
    """Read the active version from the configured workbook, never a staged tab."""
    if not hasattr(store,"sheet"):
        return False,"Google Sheets storage is not configured."
    try:
        policy=store.sheet.worksheet("MANUAL_TRADING_RULES")
        rows=policy.get("A1:L2")
        if len(rows)!=2 or len(rows[0])<11 or len(rows[1])<11:
            return False,"Active manual rulebook header or version row is missing."
        if str(rows[0][0]).strip()!="Rule ID" or str(rows[0][10]).strip()!="RULEBOOK_VERSION" or str(rows[1][0]).strip()!="M_VERSION":
            return False,"Active manual rulebook schema or version row does not match."
        actual=str(rows[1][10]).strip()
        if actual!=CHECKLIST_RULEBOOK_VERSION:
            display=actual if re.fullmatch(r"MANUAL_TRADING_[A-Za-z0-9_]{1,80}",actual) else "missing/invalid"
            return False,f"Version mismatch: app expects {CHECKLIST_RULEBOOK_VERSION}; active Sheet returned {display}."
        if require_no_scan:
            rule=policy.get("A57:K57")
            if (len(rule)!=1 or len(rule[0])<11 or rule[0][0]!="M_QTC_UNIVERSAL"
                or NO_SCAN_RULE not in str(rule[0][5]) or rule[0][9]!="APPROVED"
                or rule[0][10]!=CHECKLIST_RULEBOOK_VERSION):
                return False,"Non-ODME checklist policy is not confirmed."
        return True,""
    except Exception:
        return False,"Current manual rulebook could not be read."


def _append_trade(row, store):
    """Append RAW, verify schema, and reconcile an ambiguous retry by its unique ID."""
    if not hasattr(store, "sheet"):
        raise RuntimeError("Google Sheets storage is not configured.")
    with _WRITE_LOCK:
        valid,reason=manual_policy_gate(store,require_no_scan="ODME_NOT_REQUESTED" in row[23])
        if not valid:
            raise RuntimeError(reason)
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


# Native Streamlit fragment: all choices rerun only this panel, never the scan
# or the outer instrument settings. No custom component or external JS dependency.
_LOG = logging.getLogger(__name__)
EVENTS = {
    "EDGE": ["Demand Defence", "Supply Defence", "Demand RUN", "Supply RUN"],
    "Trend": ["BUY", "SELL", "BUY+", "SELL+"],
}


def _new_state(seq=0):
    return {"step": "type", "history": [], "seq": seq, "type": "", "event": "",
            "grade": "", "aurora": "", "fpBias": "", "battlefield": False, "mode": "VERIFIED", "additionConfirmed": False,
            "entry": "", "target": "", "sl": "", "thesis": "", "request": None, "receipt": None}


def _clear_record(state):
    state.update(thesis="", request=None, receipt=None)


def _go(state, step):
    state["history"].append(state["step"])
    state["step"] = step
    state["seq"] += 1


def _reset(state):
    seq = state["seq"] + 1
    state.clear()
    state.update(_new_state(seq))


def _back(state):
    if not state["history"]:
        return
    prev = state["history"].pop()
    state["step"] = prev
    state["seq"] += 1
    _clear_record(state)
    if prev == "type":
        state.update(type="", event="", grade="")
    elif prev == "event":
        state.update(event="", grade="")
    elif prev == "grade":
        state["grade"] = ""
    elif prev == "battlefield":
        state["battlefield"] = False


def _gate(scan, event):
    rule = RULES.get(event)
    if not rule:
        return False, "Select a valid alert."
    side = rule[1]
    name = "Downside" if side == "PE" else "Upside"
    band = scan["down"] if side == "PE" else scan["up"]
    if band in {"HIGH", "ELEVATED"}:
        return False, f"{name} expansion {band} — adverse."
    if scan.get("mode") in DIRECTIONAL_ONLY_MODES:
        return True, ("No listed options — directional checklist only." if scan["mode"]=="NO_OPTIONS"
                      else ("ODME not requested — directional checklist only; expansion not cleared." if scan["mode"]=="ODME_NOT_REQUESTED" else "ODME unavailable — directional checklist only; expansion not cleared."))
    if scan.get("mode","VERIFIED") != "VERIFIED" or not {scan["up"], scan["down"]} <= VALID_BANDS:
        return False, "Both ODME expansion bands must be verified."
    return True, f"{name} expansion {band} — clear"


def _select(state, scan, field, value):
    if field == "type" and value in EVENTS:
        state.update(type=value, event="", grade="")
        _go(state, "event")
    elif field == "event" and value in EVENTS.get(state["type"], []):
        _clear_record(state)
        state.update(event=value, grade="", aurora="", fpBias="", additionConfirmed=False, battlefield=False,
                     mode=scan.get("mode","VERIFIED"), entry=_num_text(scan.get("spot")), target="", sl="")
        _go(state, "battlefield" if _gate(scan,value)[0] else "blocked")
    elif field == "grade" and value in [*GRADES, "WEAK"]:
        _clear_record(state)
        state["grade"] = value
        if value not in GRADES:
            _go(state,"grade-block")
        else:
            _go(state,"rr" if state["mode"] != "VERIFIED" else "option")


def _answer(state, field, choice):
    if field == "battlefield":
        state["battlefield"] = choice == "yes"
        if choice != "yes":
            _go(state,"battlefield-block")
            return
        kind = RULES[state["event"]][2]
        if kind == "defence":
            _go(state,"grade")
        elif kind == "run" and state["mode"] == "VERIFIED":
            _go(state,"option")
        else:
            _go(state,"aurora")
    elif field == "aurora":
        _clear_record(state)
        state.update(aurora=choice, fpBias="")
        if choice == "yes":
            _go(state,"rr")
        elif choice == "no" and state["mode"] == "VERIFIED" and RULES[state["event"]][2]=="trend":
            _go(state,"fp")
        else:
            _go(state,"aurora-unknown")
    elif field == "fp":
        _clear_record(state)
        state["fpBias"] = choice
        _go(state,"option" if choice == "yes" else "fp-block")


def _num_text(value):
    if value is None:
        return ""
    try:
        n = Decimal(str(value))
        return format(n, "f") if n.is_finite() else ""
    except (ValueError, ArithmeticError):
        return ""


def _directional_sl_instruction(event):
    if RULES[event][2]=="defence":
        return "SL: Use the structural zone invalidation — not AURORA."
    return "SL: Use the actual Renko AURORA SL on your execution timeframe."


def _rr_state(state):
    if not all(state[k] for k in ("entry", "target", "sl")):
        return None, "Enter entry, target and SL."
    try:
        e, t, s = (_price(state[k]) for k in ("entry", "target", "sl"))
        with localcontext() as ctx:
            ctx.prec = 80
            risk, reward = (e-s, t-e) if RULES[state["event"]][1]=="PE" else (s-e, e-t)
            if risk <= 0 or reward <= 0:
                return False, "Invalid directional order of entry, target and SL."
            ratio = reward / risk
            return (reward >= risk, reward >= 2*risk, float(ratio)), ""
    except (ValueError, ArithmeticError):
        return False, "Enter valid positive prices."


def _option_plan(scan, state):
    rule = RULES[state["event"]]
    if scan.get("mode","VERIFIED") != "VERIFIED" or not _gate(scan,state["event"])[0] or not state.get("battlefield"):
        return None, "Options require verified ODME and correct battlefield."
    rank = GRADES.get(state["grade"]) if rule[2] == "defence" else 2
    if not rank:
        return None, "WEAK or unconfirmed hold does not qualify."
    if rule[2] == "trend" and (state["aurora"] != "no" or state["fpBias"] != "yes"):
        return None, "AURORA/FP Bias route does not qualify."
    safer = scan["saferPE"] if rule[1] == "PE" else scan["saferCE"]
    spot = scan["spot"]
    if not safer or not spot or (rule[1] == "PE" and safer >= spot) or (rule[1] == "CE" and safer <= spot):
        return None, "ODME safer strike missing or on the wrong side of the scan price."
    return (rule[1], rank, safer, rule[3]), ""


def _save_from_widget(scan, state, thesis_key, price_keys=()):
    """Runs only on the user's Record/Retry button, never during rendering."""
    import streamlit as st
    from data_store import get_store

    if (state.get("receipt") or {}).get("ok"):
        return
    if state.get("request") is None:
        thesis = str(st.session_state.get(thesis_key, "") or "").strip()
        if not thesis:
            state["receipt"] = {"ok": False, "message": "Enter a trade thesis."}
            return
        # Read the latest widget values, even if the user clicked Record as
        # focus left a number field.
        for field, key in price_keys:
            state[field] = _num_text(st.session_state.get(key))
        state["thesis"] = thesis
        state["request"] = {
            "recordId": str(uuid.uuid4()), "attempt": 0, "scanKey": scan["scanKey"],
            "event": state["event"], "grade": state["grade"], "aurora": state["aurora"],
            "fpBias": state["fpBias"], "additionConfirmed": state["additionConfirmed"], "battlefield": state["battlefield"],
            "entry": state["entry"], "target": state["target"], "sl": state["sl"],
            "thesis": thesis,
        }
    request = state["request"]
    request["attempt"] += 1
    try:
        row = _journal_row(scan, request)
        _append_trade(row, get_store())
        state["receipt"] = {"ok": True, "message": "Trade thesis recorded."}
    except ValueError as exc:
        # This is a known validation rejection, not an ambiguous Sheets write.
        state["request"] = None
        state["receipt"] = {"ok": False, "message": str(exc)}
    except Exception:
        _LOG.exception("Manual trade journal write failed")
        state["receipt"] = {"ok": False, "message": "Record not confirmed. Retry to reconcile the same record."}


def _render_native(scan):
    import streamlit as st

    # Explicit session state access avoids custom-component lifecycle dependencies.
    if "quick_trade_native_states" not in st.session_state:
        st.session_state["quick_trade_native_states"] = {}
    states = st.session_state["quick_trade_native_states"]
    sk = scan["scanKey"]
    if sk not in states:
        states[sk] = _new_state()
    state = states[sk]
    while len(states) > 20:
        oldest = next(k for k in states if k != sk)
        states.pop(oldest)
    prefix = "qtc_native_" + sk + "_" + str(state["seq"])
    locked = bool(state.get("request"))
    receipt = state.get("receipt") or {}

    def selector(label, field, options):
        key = prefix + "_" + field
        def advance():
            _select(state, scan, field, st.session_state.get(key))
        st.selectbox(label, options, index=None, placeholder="Select…", key=key, on_change=advance)

    def answer(label, field, choice, primary=False):
        st.button(label, key=prefix + "_" + field + "_" + choice,
                  use_container_width=True, type="primary" if primary else "secondary",
                  on_click=_answer, args=(state, field, choice))

    def no_trade(reason):
        st.error("NO TRADE — " + reason)

    def journal(price_keys=()):
        thesis_key = prefix + "_thesis"
        state["thesis"] = st.text_area(
            "Trade thesis", value=state["thesis"], key=thesis_key,
            placeholder="Why this trade? Include actual strike/fill, quantity and risk if known.",
            max_chars=4000, height=120, disabled=locked,
        )
        label = "Recorded" if receipt.get("ok") else ("Retry record" if locked else "Record Trade")
        st.button(label, key=prefix+"_record", type="primary", use_container_width=True,
                  disabled=bool(receipt.get("ok")), on_click=_save_from_widget,
                  args=(scan, state, thesis_key, tuple(price_keys)))
        if receipt:
            (st.success if receipt.get("ok") else st.warning)(receipt["message"])

    with st.container(border=True):
        st.subheader("Quick Trade Check")
        if scan["mode"]=="ODME_NOT_REQUESTED":
            st.caption(f"{scan['instrument']} · Directional only · No ODME scan")
        else:
            st.caption(f"{scan['instrument']} · {scan['expiry'] or 'No option expiry'} · {scan['mode']} · Scan {scan['scanTime']}")
        if scan.get("reason"):
            st.caption(scan["reason"])
        if state["step"] != "type":
            left, right = st.columns(2)
            with left:
                st.button("Back", key=prefix+"_back", use_container_width=True,
                          disabled=not state["history"], on_click=_back, args=(state,))
            with right:
                st.button("Start over", key=prefix+"_reset", use_container_width=True,
                          on_click=_reset, args=(state,))
        path = " · ".join(v for v in (state["type"], state["event"], state["grade"]) if v)
        if path:
            st.caption(path)
        if not _fresh(scan) and not receipt.get("ok"):
            st.warning("Checklist expired. Use Restart directional check." if scan["mode"]=="ODME_NOT_REQUESTED" else "Scan expired. Use Scan now.")
            return
        step = state["step"]
        if state["event"] and step not in {"type", "event"}:
            ok, message = _gate(scan, state["event"])
            if not ok:
                no_trade(message)
                return
            (st.success if scan.get("mode","VERIFIED")=="VERIFIED" else st.info)(message)
        if step == "type":
            selector("Alert type", "type", list(EVENTS))
            st.caption("Chart eligibility and existing exposure checked manually.")
        elif step == "event":
            selector("Alert received", "event", EVENTS[state["type"]])
        elif step == "grade":
            if scan.get("mode") == "ODME_NOT_REQUESTED":
                st.markdown(
                    "**Hold Grade reference — standalone EDGE (6 points)**\n\n"
                    "| Factor | Points |\n"
                    "|---|---|\n"
                    "| Execution FP Bias | Strongly aligned = 2; aligned = 1; otherwise = 0 |\n"
                    "| MyStructure Major Trend | Aligned = 1; otherwise = 0 |\n"
                    "| Execution OF score | Demand ≥ +12 or Supply ≤ −12 = 1; otherwise = 0 |\n"
                    "| Tested zone strength | Strong = 2; Moderate = 1; Weak = 0 |"
                )
                st.caption(
                    "6 = VERY STRONG • 5 = STRONG • 4 = MODERATE • 0–3 = WEAK. "
                    "Use the exact eligible tested zone (including battlefield zones). "
                    "Missing required evidence = UNRESOLVED, not zero. "
                    "EDGE Defence requires at least MODERATE."
                )
            selector("Hold Grade", "grade", [*GRADES, "WEAK"])
        elif step == "battlefield":
            bullish = RULES[state["event"]][1]=="PE"
            if state["event"].endswith("+"):
                st.warning("Extension signal: avoid chasing; qualify this entry independently.")
            st.markdown("**Correct battlefield side?**")
            st.caption(("Lower half for LONG" if bullish else "Upper half for SHORT") +
                       "; a verified single-sided map has no half restriction. Current chart and event must qualify.")
            answer("Yes", "battlefield", "yes", True)
            answer("No / Unsure", "battlefield", "no")
        elif step == "battlefield-block":
            no_trade("Wrong or unverified battlefield side.")
        elif step == "grade-block":
            no_trade("WEAK or unconfirmed hold does not qualify.")
        elif step == "aurora":
            st.markdown("**Renko AURORA aligned on execution TF?**")
            answer("Yes", "aurora", "yes", True)
            answer("No", "aurora", "no")
            answer("Not confirmed", "aurora", "unknown")
        elif step == "aurora-unknown":
            no_trade("Verified execution-TF AURORA alignment is required for this route.")
        elif step == "fp":
            st.markdown("**FP Bias aligned with the signal?**")
            answer("Yes", "fp", "yes", True)
            answer("No / Unsure", "fp", "no")
        elif step == "fp-block":
            no_trade("FP Bias does not confirm the signal.")
        elif step == "rr":
            st.markdown("**Entry, target & SL**")
            sl_label = "Structural zone SL" if scan.get("mode","VERIFIED")!="VERIFIED" and RULES[state["event"]][2]=="defence" else "AURORA SL"
            if scan.get("mode")=="ODME_NOT_REQUESTED":
                st.caption(_directional_sl_instruction(state["event"]))
            fields = [("entry", "Entry price"), ("target", "Opposing zone target"), ("sl", sl_label)]
            price_keys = []
            for field, label in fields:
                key = prefix+"_"+field
                price_keys.append((field, key))
                v = float(state[field]) if state[field] else None
                # Keep widget state separate from durable workflow state; this
                # allows Back to restore the prior price values safely.
                value = st.number_input(label, min_value=0.0, value=v,
                                        format="%.12g", step=0.01, placeholder="Price",
                                        key=key, disabled=locked)
                state[field] = _num_text(value)
            rr, error = _rr_state(state)
            if rr is None:
                return
            if rr is False:
                no_trade(error)
                return
            ok, preferred, ratio = rr
            st.markdown(f"**R:R {ratio:.4g} : 1**")
            if not ok:
                no_trade("R:R below 1.")
                return
            (st.success if preferred else st.info)("Preferred R:R" if preferred else "R:R allowed")
            st.markdown("**Cash / Futures LONG**" if RULES[state["event"]][1]=="PE" else "**Cash / Futures SHORT**")
            st.caption("Confirm suitable instrument, actual entry, costs, margin, exposure and risk.")
            journal(price_keys)
        elif step == "option":
            plan, error = _option_plan(scan, state)
            if plan is None:
                no_trade(error)
                return
            side, rank, safer, structural = plan
            st.markdown(f"### SELL {side} — Level {rank}")
            st.caption("Non-Arrival · conditional plan" if state["type"] == "Trend" else "Zone alert · conditional plan")
            st.markdown(f"**Protection:** Level {rank} or farther; {'at or below' if side == 'PE' else 'at or above'} {safer:g} (ODME safer {side}).")
            st.markdown("**Structural SL:** "+structural if structural else "**Set protective exit plan before entry.**")
            st.caption("Verify chart level, listed strike, holding-window protection, quote and risk.")
            journal()
        elif step == "blocked":
            no_trade(_gate(scan, state["event"])[1])


def render_quick_trade_check(instrument, expiry, outcome, source="public"):
    import streamlit as st

    try:
        scan = _payload(instrument, expiry, outcome, source)
        fragment = getattr(st, "fragment", None) or getattr(st, "experimental_fragment", None)
        if fragment is None:
            st.warning("Quick Trade Check requires Streamlit's isolated fragment support (1.33+).")
            return
        # Decorate on the active runtime so both stable and experimental
        # Streamlit fragment versions work. No custom component registration.
        fragment(_render_native)(scan)
    except Exception as exc:
        _LOG.exception("Quick Trade Check render failed")
        st.warning("Quick Trade Check could not load ("+type(exc).__name__+").")
