# ODME On-Demand V3 — release candidate
This release is an additive manual workflow. The saved instrument scan, batch process,
EDGE, SuperBrain, other automations and journal schema remain available. No orders,
configuration rows or snapshots are written by the on-demand scanner. Explicit trade
journal submission is a separate retained action, with the actual fill unverified.

## Data checks
- Automatic monthly listed expiry: NSE exact option/futures monthly date intersection;
  MCX the unique earliest monthly option expiry and nearest strictly later future,
  corroborated by the exchange report. Ambiguous products are unavailable.
- Previous weekday official Bhavcopy: NSE F&O UDiFF ZIP; MCX date-wise report.
  Date, schema, source, exact option strike/side, underlying, expiry, and lot checks.
  NSE also reconciles exchange instrument IDs. On a missing or unverified report,
  supply the correct official file through optional recovery or use the directional
  fallback. Unverified holidays intentionally fail closed; no older automatic substitute.
- Angel FULL quotes: exact expected tokens, no missing/duplicate/foreign quotes,
  related futures and positive-OI feed timestamps within 15 minutes.
- Existing ODME analytical engine receives the EOD comparison anchor and live chain.
  Decimal strike identity is preserved rather than rounded. The existing calculations
  and option protection routes are not replaced.
- Fallback supports manual cash/futures checks only, marked NO_OPTIONS or
  ODME_UNAVAILABLE. Known adverse band remains a veto, and recent adverse data are
  retained within the session when a scan fails. No unknown option protection is inferred.

## Local verification
Run `python -m unittest -v test_odme_on_demand.py`.
Optional actual EOD replay: set ODME_NSE_FIXTURE and ODME_MCX_FIXTURE to local official
2026-12-30 CSV files. No files are included in this repository and tests never write
the user's Sheet or call a broker.

## Deployment gate (do NOT merge before testing)
1. Deploy a private test Streamlit app from branch odme-on-demand-v3 with existing
   app.py entry point and the operator's existing secrets (never publish or share).
2. During a live exchange session, scan NIFTY, NATURALGAS and at least one unregistered
   NSE equity F&O root (e.g. RELIANCE); confirm current expiry, prior exchange date,
   actual future symbol, current exchange feed time, >0 contracts, >=10 positive OI,
   zero missing contracts, and correct source comparison. Repeat for a fractional
   strike root and an MCX product; test explicit exchange prefix.
3. If official HTTP fails, exercise exact-date official CSV recovery. Test wrong-date
   rejection. Test a non-option/unavailable symbol and verify explicit fallback.
4. Confirm saved instrument scan, batch, EDGE and SuperBrain unchanged. Until the
   operator activates the matching manual rulebook version, data are visible but the
   new checklist and journal submissions are blocked deliberately.
5. Activate the approved manual V3 rulebook at release cutover, coordinated with the
   app version. Verify manual checklist flows, one explicitly authorized journal
   record, and its original 25-column schema. Never use a genuine trade as a test.
   A production V2 app with a V3 sheet deliberately cannot record under V2.
6. Merge only after runtime acceptance. Rollback requires reverting both app and
   manual rulebook version together. Historical journal rows remain untouched.

Live automatic HTTP on the Streamlit host is not yet verified. Neither fixture-derived
Angel identity nor mocked quote tests constitute that verification.
