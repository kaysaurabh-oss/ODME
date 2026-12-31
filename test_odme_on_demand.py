"""Deterministic release tests; use ODME_NSE_FIXTURE/ODME_MCX_FIXTURE for actual EOD replay.
No credentials, network, orders, Sheet writes or user data are required."""
import os
import sys
import types
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
import uuid
import pandas as pd

# The pure data/flow tests may also run in a minimal Python environment.
try:
    import streamlit
except ImportError:
    sys.modules["streamlit"] = types.SimpleNamespace(cache_data=lambda **kw:lambda f:f)
try:
    import requests
except ImportError:
    sys.modules["requests"]=types.SimpleNamespace()
from odme_on_demand import (resolve_monthly, parse_nse, parse_mcx, anchor_from_report,
    fetch_verified_live, prior_weekday, DataUnavailable, NoOptions,
    parse_samco_mcx, parse_samco_nse, _archive_url, SAMCO_SOURCE, inspect_nse_upload, uploaded_bhavcopy)
from odme_identity import strike_key, exact_key_map
from odme_engine import analyze_odme
from quick_trade_check import (_new_state,_select,_answer,_gate,_rr_state,_journal_row,_payload,manual_policy_gate,CHECKLIST_RULEBOOK_VERSION,NO_SCAN_RULE,_fresh,_directional_sl_instruction)

NOW=datetime(2026,12,31,8,0,tzinfo=timezone.utc)
DAY=date(2026,12,30)

def master_from_report(report,exchange):
    x=report.copy()
    x=x[x.expiry.notna()].copy()
    x["name"]=x.root
    x["symbol"]=x.root+x.expiry.map(lambda d:d.strftime("%d%b%y").upper())+x.strike.astype(str)+x.side
    x["instrumenttype"]=x.type.map({"OPT":"OPTSTK" if exchange=="NFO" else "OPTFUT","FUT":"FUTSTK" if exchange=="NFO" else "FUTCOM"})
    x["exch_seg"]=exchange
    x["token"]=x.report_token if exchange=="NFO" else [str(i+1000) for i in range(len(x))]
    x["lotsize"]=x.lot
    x["strike"]=x.strike*100
    x["expiry"]=x.expiry.map(lambda d:d.strftime("%d%b%Y").upper())
    return x

def synthetic():
    rows=[]
    for i,e in enumerate((date(2027,1,5),date(2027,1,25),date(2027,2,23))):
        for j,strike in enumerate((8,9,10,10.5,11,12,13)):
            for side in ("CE","PE"):
                token=str(100+i*100+j*2+(side=="PE"))
                rows.append(dict(root="TEST",expiry=e,type="OPT",side=side,strike=strike,
                    ltp=2,oi=100,lot=10,volume=20,report_token=token,price_basis="test"))
        if i:
            rows.append(dict(root="TEST",expiry=e,type="FUT",side="",strike=0,
                ltp=10.5,oi=100,lot=10,volume=20,report_token=str(999+i),price_basis="test"))
    return pd.DataFrame(rows)

class QuoteMock:
    def __init__(self,contracts):
        self.quotes=[]
        for _,r in contracts.options.iterrows():
            self.quotes.append(dict(symbolToken=str(r.token),exchange=contracts.exchange,
                tradingSymbol=r.symbol,ltp=2,opnInterest=100,tradeVolume=20,exchFeedTime=NOW.isoformat()))
        f=contracts.future
        self.quotes.append(dict(symbolToken=str(f.token),exchange=contracts.exchange,
             tradingSymbol=f.symbol,ltp=10.5,exchFeedTime=NOW.isoformat()))
    def get_market_data_full(self,*args):
        return {"fetched":self.quotes,"unfetched":[]}

def receipt(mode="VERIFIED",up="LOW",down="LOW"):
    return _payload("TEST","25JAN2027",{"odme_status":mode,
        "meta":{"ts":datetime.now(timezone.utc).isoformat(),"snapshot_id":"fixture"},
        "future_ltp":100,"result":{"assessment":{"upside_expansion_band":up,"downside_expansion_band":down},
        "safer_sell_pe":90,"safer_sell_ce":110}})

def request(scan,event,**k):
    return dict(scanKey=scan["scanKey"],recordId=str(uuid.uuid4()),attempt=1,thesis="Test",
        event=event,battlefield=True,**k)

class ReleaseTests(unittest.TestCase):
    def test_decimal_identity(self):
        self.assertEqual(strike_key(12),"12")
        self.assertNotEqual(strike_key(12),strike_key(12.5))
        self.assertEqual(exact_key_map({"12":{"strike":12.5}}),{"12.5":{"strike":12.5}})
    def test_monthly_and_quote_completeness(self):
        r=synthetic();m=master_from_report(r,"NFO")
        c=resolve_monthly(m,"TEST",NOW)
        self.assertEqual(c.expiry,date(2027,1,25))
        self.assertEqual(resolve_monthly(m,"TEST",datetime(2027,1,25,11,tzinfo=timezone.utc)).expiry,date(2027,2,23))
        self.assertTrue(anchor_from_report(r,c)["key_strikes"])
        q=QuoteMock(c);chain,spot,feed=fetch_verified_live(q,c,NOW)
        self.assertEqual(len(chain),14);self.assertEqual(spot,10.5)
        q.quotes.pop(1)
        with self.assertRaises(DataUnavailable):fetch_verified_live(q,c,NOW)
        q=QuoteMock(c);q.quotes.append(q.quotes[0])
        with self.assertRaises(DataUnavailable):fetch_verified_live(q,c,NOW)
        q=QuoteMock(c);q.quotes[0]["exchFeedTime"]="2026-12-30T10:00:00+00:00"
        with self.assertRaises(DataUnavailable):fetch_verified_live(q,c,NOW)
        bad=m.copy();bad.loc[bad.token==str(c.options.iloc[0].token),"strike"]*=100
        with self.assertRaises(DataUnavailable):anchor_from_report(r,resolve_monthly(bad,"TEST",NOW))
    def test_fail_closed_and_nonoption(self):
        self.assertEqual(prior_weekday(date(2027,1,4)),date(2027,1,1))
        m=master_from_report(synthetic(),"NFO")
        with self.assertRaises(DataUnavailable):resolve_monthly(m,"UNKNOWN",NOW)
        with self.assertRaises(NoOptions):resolve_monthly(m[m.instrumenttype.str.startswith("FUT")],"TEST",NOW)
        scan=receipt("ODME_UNAVAILABLE","HIGH","UNKNOWN")
        self.assertFalse(_gate(scan,"SELL")[0]);self.assertTrue(_gate(scan,"BUY")[0])
        self.assertFalse(_gate(receipt("VERIFIED","UNKNOWN","LOW"),"BUY")[0])
        self.assertFalse(_gate(receipt("VERIFIED","LOW","HIGH"),"Demand Defence")[0])
    def test_fallback_routes(self):
        scan=receipt("ODME_UNAVAILABLE","UNKNOWN","UNKNOWN")
        for event,a,b,c in [("Demand Defence","100","110","90"),("Supply Defence","100","90","110"),
                             ("Demand RUN","100","90","110"),("Supply RUN","100","110","90"),
                             ("BUY+","100","110","90"),("SELL+","100","90","110")]:
            st=_new_state()
            _select(st,scan,"type","Trend" if event.startswith(("BUY","SELL")) else "EDGE")
            _select(st,scan,"event",event);self.assertEqual(st["step"],"battlefield")
            _answer(st,"battlefield","yes")
            if "Defence" in event:
                self.assertEqual(st["step"],"grade")
                _select(st,scan,"grade","MODERATE")
            else:
                self.assertEqual(st["step"],"aurora")
                _answer(st,"aurora","yes")
            self.assertEqual(st["step"],"rr")
            st.update(entry=a,target=b,sl=c)
            self.assertEqual(_rr_state(st)[0],(True,False,1.0))
            row=_journal_row(scan,request(scan,event,grade=st["grade"],aurora=st["aurora"],entry=a,target=b,sl=c))
            self.assertIn("Cash / Futures",row[4]);self.assertIn("ODME_UNAVAILABLE",row[23])
            self.assertNotIn("SELL PE",row[4]);self.assertNotIn("SELL CE",row[4])
        with self.assertRaises(ValueError):_journal_row(scan,request(scan,"BUY",aurora="no",fpBias="yes",entry="100",target="120",sl="90"))
        with self.assertRaises(ValueError):_journal_row(scan,request(scan,"Supply Defence",grade="WEAK",entry="100",target="90",sl="110"))
    def test_existing_option_routes(self):
        scan=receipt()
        for event,grade,aurora,fp,expected in [
            ("Demand Defence","STRONG","","","SELL PE — Level 1"),
            ("Supply Defence","MODERATE","","","SELL CE — Level 3"),
            ("Demand RUN","","","","SELL CE — Level 2"),
            ("BUY+","","no","yes","SELL PE — Level 2"),
            ("SELL+","","yes","","Cash / Futures SHORT")]:
            kw=dict(grade=grade,aurora=aurora,fpBias=fp,entry="100",target="90",sl="110")
            result=_journal_row(scan,request(scan,event,**kw))
            self.assertEqual(result[4],expected)
        bad=request(scan,"Demand Defence",grade="STRONG");bad["battlefield"]=False
        with self.assertRaises(ValueError):_journal_row(scan,bad)
    def test_mcx_json_date_validation(self):
        r=pd.DataFrame([{"Date":"01/07/2027","DateDisplay":"7 Jan 2027","InstrumentName":"OPTFUT",
                         "Symbol":"TEST","ExpiryDate":"21JAN2027","OptionType":"CE","StrikePrice":100,
                         "Close":2,"Volume":1,"VolumeInThousands":"1.000 KGS","OpenInterest":2}])
        parsed=parse_mcx(r,date(2027,1,7))
        self.assertEqual(parsed.iloc[0].oi,2000)
        with self.assertRaises(DataUnavailable):parse_mcx(r,date(2027,7,1))
        r.loc[0,"DateDisplay"]="1 Jul 2027"
        with self.assertRaises(DataUnavailable):parse_mcx(r,date(2027,1,7))
    def test_manual_policy_gate(self):
        class MockPolicy:
            def __init__(self,value):self.value=value
            def get(self,range_name):
                return [["Rule ID"]+[""]*9+["RULEBOOK_VERSION"],
                        ["M_VERSION"]+[""]*9+[self.value]]
        def store(value):
            return types.SimpleNamespace(sheet=types.SimpleNamespace(worksheet=lambda name:MockPolicy(value)))
        self.assertEqual(manual_policy_gate(store(CHECKLIST_RULEBOOK_VERSION)),(True,""))
        ok,why=manual_policy_gate(store("MANUAL_TRADING_20261229_V2_DRAFT"))
        self.assertFalse(ok);self.assertIn("MANUAL_TRADING_20261229_V2_DRAFT",why)
        self.assertFalse(manual_policy_gate(store(None))[0])
        self.assertFalse(manual_policy_gate(object())[0])
    def test_no_odme_check_has_no_scan_or_option_route(self):
        scan=_payload("BTCUSD","",{"odme_status":"ODME_NOT_REQUESTED","meta":{"ts":datetime.now(timezone.utc).isoformat()},"result":{"assessment":{}}},source="directional")
        self.assertEqual(scan["scanTime"],"")
        self.assertTrue(_fresh(scan))
        self.assertTrue(_gate(scan,"BUY")[0])
        state=_new_state()
        _select(state,scan,"type","Trend")
        _select(state,scan,"event","BUY")
        _answer(state,"battlefield","yes")
        _answer(state,"aurora","yes")
        self.assertEqual(state["step"],"rr")
        self.assertEqual(state["entry"],"")
        row=_journal_row(scan,request(scan,"BUY",aurora="yes",entry="100",target="120",sl="90"))
        self.assertEqual(row[4],"Cash / Futures LONG")
        self.assertEqual(row[7],"")
        self.assertIn("ODME_NOT_REQUESTED",row[23])
        scan["down"]="HIGH"
        self.assertFalse(_gate(scan,"BUY")[0])
    def test_directional_sl_reminders_and_no_data_route(self):
        import ast
        tree=ast.parse(Path(__file__).with_name("app.py").read_text())
        render=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="_render_on_demand")
        calls={n.func.attr if isinstance(n.func,ast.Attribute) else n.func.id
               for n in ast.walk(render) if isinstance(n,ast.Call) and isinstance(n.func,(ast.Attribute,ast.Name))}
        self.assertNotIn("radio",calls)
        self.assertNotIn("file_uploader",calls)
        self.assertNotIn("link_button",calls)
        self.assertNotIn("scan_on_demand",calls)
        self.assertNotIn("load_instrument_master",calls)
        self.assertNotIn("login_automatic",calls)
        self.assertNotIn("download_bhavcopy",calls)
        self.assertIn("render_quick_trade_check",calls)
        for e in ["Demand Defence","Supply Defence"]:
            self.assertIn("structural zone invalidation",_directional_sl_instruction(e))
        for e in ["Demand RUN","Supply RUN","BUY","BUY+","SELL","SELL+"]:
            self.assertIn("AURORA SL",_directional_sl_instruction(e))
    def test_no_scan_policy_requires_current_approved_clause(self):
        class MockPolicy:
            def __init__(self,clause):self.clause=clause
            def get(self,range_name):
                if range_name=="A57:K57":
                    return [["M_QTC_UNIVERSAL"]+[""]*4+[self.clause]+[""]*3+["APPROVED",CHECKLIST_RULEBOOK_VERSION]]
                return [["Rule ID"]+[""]*9+["RULEBOOK_VERSION"],["M_VERSION"]+[""]*9+[CHECKLIST_RULEBOOK_VERSION]]
        def store(clause):
            return types.SimpleNamespace(sheet=types.SimpleNamespace(worksheet=lambda name:MockPolicy(clause)))
        self.assertTrue(manual_policy_gate(store(NO_SCAN_RULE),require_no_scan=True)[0])
        self.assertFalse(manual_policy_gate(store("old policy"),require_no_scan=True)[0])
        self.assertTrue(manual_policy_gate(store("old policy"))[0])
    def test_nse_upload_actual_dates_and_sources(self):
        for env in ["ODME_NSE_FIXTURE","ODME_SAMCO_NSE_FIXTURE"]:
            path=os.getenv(env)
            if not path:self.skipTest("Set official and archive NSE fixtures")
            raw=Path(path).read_bytes()
            actual,report=inspect_nse_upload(raw,DAY)
            self.assertEqual(actual,DAY)
            self.assertTrue(report.attrs["anchor_source"].startswith("User-uploaded"))
            self.assertEqual(inspect_nse_upload(raw,date(2026,12,31))[0],DAY)
            with self.assertRaises(DataUnavailable):inspect_nse_upload(raw,date(2026,12,29))
            with self.assertRaises(DataUnavailable):uploaded_bhavcopy(raw,"NFO",date(2026,12,31))
        with self.assertRaises(DataUnavailable):inspect_nse_upload(b"bad,header\n1,2",DAY)
    def test_archive_urls_match_published_links(self):
        base="https://www.samco.in/bse_nse_mcx/datacopy/"
        self.assertEqual(_archive_url("MCX",DAY),base+"L3Zhci93d3cvaHRtbC9zYW1jby9wdWJsaWNfaHRtbC9Eb3dubG9hZHMvYmhhdmNvcHlfZGF0YS8yMDI2LTEyLTMwLzIwMjYxMjMwX01DWC5jc3Y")
        self.assertEqual(_archive_url("NFO",DAY),base+"L3Zhci93d3cvaHRtbC9zYW1jby9wdWJsaWNfaHRtbC9Eb3dubG9hZHMvYmhhdmNvcHlfZGF0YS8yMDI2LTEyLTMwLzIwMjYxMjMwX05TRUZPLmNzdg")
        self.assertEqual(_archive_url("MCX",date(2026,12,29)),base+"L3Zhci93d3cvaHRtbC9zYW1jby9wdWJsaWNfaHRtbC9Eb3dubG9hZHMvYmhhdmNvcHlfZGF0YS8yMDI2LTEyLTI5LzIwMjYxMjI5X01DWC5jc3Y")
        self.assertEqual(_archive_url("NFO",date(2026,12,29)),base+"L3Zhci93d3cvaHRtbC9zYW1jby9wdWJsaWNfaHRtbC9Eb3dubG9hZHMvYmhhdmNvcHlfZGF0YS8yMDI2LTEyLTI5LzIwMjYxMjI5X05TRUZPLmNzdg")
        with self.assertRaises(KeyError):_archive_url("../../other",DAY)
    def test_actual_archive_replays(self):
        for exchange,official,broker,of,bf,roots in [
            ("MCX","ODME_MCX_FIXTURE","ODME_SAMCO_MCX_FIXTURE",parse_mcx,parse_samco_mcx,
             ["CRUDEOILM","NATURALGAS","GOLDM","SILVERM","COPPER"]),
            ("NFO","ODME_NSE_FIXTURE","ODME_SAMCO_NSE_FIXTURE",parse_nse,parse_samco_nse,
             ["NIFTY","BANKNIFTY","MIDCPNIFTY","RELIANCE","SBIN","IDEA","COALINDIA","ONGC","TATASTEEL"])]:
            if not (os.getenv(official) and os.getenv(broker)):self.skipTest("Set official and archive fixtures")
            with self.subTest(exchange=exchange):
                a=of(pd.read_csv(os.environ[official],low_memory=False),DAY)
                raw=pd.read_csv(os.environ[broker],low_memory=False)
                b=bf(raw,DAY)
                self.assertEqual(b.attrs["anchor_source"],SAMCO_SOURCE)
                with self.assertRaises(DataUnavailable):bf(raw,date(2026,12,29))
                with self.assertRaises(DataUnavailable):bf(pd.concat([raw,raw.iloc[:1]],ignore_index=True),DAY)
                keys=["root","expiry","type","side","strike"]
                aa=a.sort_values(keys).reset_index(drop=True)
                bb=b.sort_values(keys).reset_index(drop=True)
                pd.testing.assert_frame_equal(aa[keys+["oi"]],bb[keys+["oi"]],check_dtype=False)
                if exchange=="MCX":
                    pd.testing.assert_frame_equal(aa[["ltp","lot","volume"]],bb[["ltp","lot","volume"]],check_dtype=False)
                else:
                    pd.testing.assert_series_equal(aa.volume/aa.lot,bb.volume,check_names=False,check_dtype=False)
                m=master_from_report(a,exchange)
                for root in roots:
                    c=resolve_monthly(m,root,NOW)
                    self.assertTrue(anchor_from_report(b,c)["key_strikes"])
                    incomplete=b.drop(b[b.root.eq(root)&b.type.eq("OPT")&b.expiry.eq(c.expiry)&b.side.eq("PE")].index)
                    with self.assertRaises(DataUnavailable):anchor_from_report(incomplete,c)
    def test_real_nse_report(self):
        path=os.getenv("ODME_NSE_FIXTURE")
        if not path:self.skipTest("Set ODME_NSE_FIXTURE for actual-file replay")
        r=parse_nse(pd.read_csv(path,low_memory=False),DAY);m=master_from_report(r,"NFO")
        for root in ["NIFTY","BANKNIFTY","MIDCPNIFTY","RELIANCE","SBIN","IDEA","COALINDIA","ONGC","TATASTEEL"]:
            c=resolve_monthly(m,root,NOW);self.assertEqual(c.expiry,date(2027,1,25))
            a=anchor_from_report(r,c);self.assertTrue(a["key_strikes"])
            self.assertTrue(all(strike_key(v["strike"])==k for k,v in a["key_strikes"].items()))
    def test_real_mcx_report(self):
        path=os.getenv("ODME_MCX_FIXTURE")
        if not path:self.skipTest("Set ODME_MCX_FIXTURE for actual-file replay")
        r=parse_mcx(pd.read_csv(path,low_memory=False),DAY);m=master_from_report(r,"MCX")
        for root,n in [("CRUDEOILM",408),("NATURALGAS",186),("GOLDM",296),("SILVERM",524),("COPPER",126)]:
            c=resolve_monthly(m,root,NOW);self.assertEqual(len(c.options),n)
            self.assertTrue(anchor_from_report(r,c)["key_strikes"])

if __name__=="__main__":
    unittest.main(verbosity=2)
