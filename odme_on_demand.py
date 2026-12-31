"""Read-only on-demand ODME adapter. Original ODME analytical engine is unchanged.

Exchange EOD is comparison history; Angel supplies all current prices/positioning.
No instrument setting, live snapshot, order, or campaign is written by this adapter.
"""
from __future__ import annotations

from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from io import BytesIO
import json
import logging
import math
import re
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import streamlit as st

from odme_config import is_valid_configured_strike
from odme_engine import analyze_odme
from odme_identity import strike_key
from odme_expansion import expansion_view, expansion_known

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
MCX_URL = "https://www.mcxindia.com/market-data/bhavcopy"
MAX_BYTES = 40 * 1024 * 1024
SAMCO_PAGE = "https://www.samco.in/bhavcopy-nse-bse-mcx"
SAMCO_SOURCE = "Samco public archive (exchange EOD replica)"
NSE_ARCHIVES = ("https://archives.nseindia.com", "https://nsearchives.nseindia.com")


class DataUnavailable(RuntimeError):
    """Source, identity, or data quality is unresolved; never imply an ODME pass."""


class NoOptions(DataUnavailable):
    """Verified exact root exists but no currently listed option contracts."""


@dataclass
class ContractSet:
    instrument: str
    exchange: str
    expiry: date
    future_expiry: date
    options: pd.DataFrame
    future: pd.Series


def requested_instrument(raw: str):
    name = str(raw or "").strip().upper()
    if ":" in name:
        prefix, symbol = name.split(":", 1)
        exchange = {"NSE": "NFO", "NFO": "NFO", "MCX": "MCX"}.get(prefix, prefix)
    else:
        exchange, symbol = "", name
    if not re.fullmatch(r"[A-Z0-9&._-]{1,40}", symbol) or (exchange and not re.fullmatch(r"[A-Z0-9_-]{1,20}", exchange)):
        raise ValueError("Enter an exact instrument symbol, optionally NSE: or MCX:.")
    return exchange, symbol


def _date(value):
    try:
        return pd.to_datetime(value, dayfirst=False, errors="raise").date()
    except Exception as exc:
        raise DataUnavailable("Invalid exchange date.") from exc


def _num(value, *, positive=False):
    try:
        n = float(str(value).replace(",", "").strip())
        if not math.isfinite(n) or n < 0 or (positive and n <= 0):
            raise ValueError
        return n
    except (TypeError, ValueError, OverflowError) as exc:
        raise DataUnavailable("Invalid numeric market field.") from exc


def _numbers(values):
    return pd.to_numeric(values.astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce")


def _date_column(values, fmt=None):
    return pd.to_datetime(values.astype(str).str.strip(), format=fmt, errors="coerce").dt.date


def _require(frame, cols):
    if frame.empty or not set(cols) <= set(frame.columns):
        raise DataUnavailable("Unexpected or empty exchange report schema.")


def _unique(frame, cols):
    if frame.duplicated(cols).any():
        raise DataUnavailable("Duplicate or ambiguous contract identity.")


def prior_weekday(today):
    """Do not silently use an earlier weekday if the expected report is unavailable.
    This conservatively treats an unverified exchange holiday as unavailable."""
    day = today - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def parse_nse(frame, day):
    required = ["TradDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "TckrSymb",
                "XpryDt", "FininstrmActlXpryDt", "StrkPric", "OptnTp", "LastPric",
                "OpnIntrst", "TtlTradgVol", "NewBrdLotQty"]
    _require(frame, required)
    if not (_date_column(frame.TradDt, "%Y-%m-%d") == day).all() or not frame.Src.eq("NSE").all() or not frame.Sgmt.eq("FO").all():
        raise DataUnavailable("NSE source/date/segment is not the requested report.")
    x = frame.copy()
    x["root"] = x.TckrSymb.astype(str).str.strip().str.upper()
    x["expiry"] = _date_column(x.FininstrmActlXpryDt, "%Y-%m-%d")
    x["type"] = x.FinInstrmTp.map({"STO":"OPT","IDO":"OPT","STF":"FUT","IDF":"FUT"})
    x = x[x.type.notna()].copy()
    x["side"] = x.OptnTp.fillna("").str.strip().str.upper()
    x["strike"] = _numbers(x.StrkPric).where(x.type.eq("OPT"), 0)
    x["ltp"] = _numbers(x.LastPric)
    x["oi"] = _numbers(x.OpnIntrst)
    x["lot"] = _numbers(x.NewBrdLotQty)
    x["volume"] = _numbers(x.TtlTradgVol) * x.lot
    x["report_token"] = x.FinInstrmId.astype(str)
    x["price_basis"] = "NSE LastPric"
    return x[["root","expiry","type","side","strike","ltp","oi","lot","volume","report_token","price_basis"]]


def parse_mcx(frame, day):
    # CSV dates are displayed as "30 Dec 2026"; the date-wise JSON also
    # carries DateDisplay and its US-formatted machine Date (MM/DD/YYYY).
    # Parse these explicitly, rather than interpreting a January date as July.
    json_date = "DateDisplay" in frame.columns or "InstrumentName" in frame.columns
    x = frame.rename(columns={"InstrumentName":"Instrument Name","ExpiryDate":"Expiry Date",
        "OptionType":"Option Type","StrikePrice":"Strike Price","Volume":"Volume(Lots)",
        "VolumeInThousands":"Volume(In 000's)","OpenInterest":"Open Interest(Lots)",
        "TradeDate":"Date","TradingDate":"Date"}).copy()
    _require(x, ["Date","Instrument Name","Symbol","Expiry Date","Option Type","Strike Price","Close","Volume(Lots)","Volume(In 000's)","Open Interest(Lots)"])
    dates = x.Date.astype(str).str.strip()
    if json_date:
        parsed = pd.to_datetime(dates, format="%m/%d/%Y", errors="coerce").dt.date
        # ISO and unambiguous named-month dates are also acceptable.
        for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
            parsed = parsed.fillna(pd.to_datetime(dates,format=fmt,errors="coerce").dt.date)
    else:
        parsed = pd.to_datetime(dates, format="mixed", dayfirst=True, errors="coerce").dt.date
    if not parsed.eq(day).all():
        raise DataUnavailable("MCX report date is missing or does not match.")
    if "DateDisplay" in x.columns:
        shown = pd.to_datetime(x.DateDisplay.astype(str).str.strip(),format="mixed",dayfirst=True,errors="coerce").dt.date
        if not shown.eq(day).all():
            raise DataUnavailable("MCX report display date disagrees with the requested session.")
    x["root"] = x.Symbol.astype(str).str.strip().str.upper()
    x["expiry"] = _date_column(x["Expiry Date"], "%d%b%Y")
    x["type"] = x["Instrument Name"].astype(str).str.strip().map({"FUTCOM":"FUT","FUTIDX":"FUT","OPTFUT":"OPT","OPTIDX":"OPT"})
    x = x[x.type.notna()].copy()
    x["side"] = x["Option Type"].fillna("").astype(str).str.strip().str.upper().replace("-","")
    x["strike"] = _numbers(x["Strike Price"]).where(x.type.eq("OPT"), 0)
    x["ltp"] = _numbers(x.Close)
    x["volume"] = _numbers(x["Volume(Lots)"])
    x["oi_lots"] = _numbers(x["Open Interest(Lots)"])
    quantity = _numbers(x["Volume(In 000's)"].astype(str).str.extract(r"^\s*([\d,.]+)")[0])
    x["observed_lot"] = quantity*1000 / x.volume.where(x.volume > 0)
    # Derive per-contract-month quantity conversion from exchange-reported volume.
    # Require a single consistent positive ratio; never guess a new product's multiplier.
    group = x.groupby(["root","expiry","type"])["observed_lot"]
    x["lot"] = group.transform("median")
    lows, highs = group.transform("min"), group.transform("max")
    x.loc[~np.isclose(lows, highs, rtol=1e-6, atol=1e-8), "lot"] = np.nan
    x["oi"] = x.oi_lots * x.lot
    x["report_token"] = ""
    x["price_basis"] = "MCX EOD Close (exchange does not publish LastPric in this report)"
    return x[["root","expiry","type","side","strike","ltp","oi","lot","volume","report_token","price_basis"]]


def _replica_identity(x):
    if (x.root.isna().any() or x.root.str.strip().isin(["","NAN"]).any()
            or x.expiry.isna().any() or not x.type.isin(["OPT","FUT"]).all()
            or not x[x.type.eq("OPT")].side.isin(["CE","PE"]).all()
            or not x[x.type.eq("FUT")].side.eq("").all()
            or not np.isfinite(x.strike).all() or (x[x.type.eq("OPT")].strike<=0).any()
            or not {"OPT","FUT"} <= set(x.type)):
        raise DataUnavailable("Invalid archive contract identity or incomplete derivatives report.")
    _unique(x, ["root","expiry","type","side","strike"])
    x.attrs["anchor_source"] = SAMCO_SOURCE
    return x


def parse_samco_mcx(frame, day):
    mapping = {"DATE":"Date","INSTRUMENTNAME":"Instrument Name","SYMBOL":"Symbol",
        "EXPIRY_DATE":"Expiry Date","OPTIONTYPE":"Option Type","STRIKEPRICE":"Strike Price",
        "CLOSE":"Close","VOLUME_IN_LOTS":"Volume(Lots)",
        "VOLUME_IN_000_S":"Volume(In 000's)","OPEN_INTEREST_IN_LOTS":"Open Interest(Lots)"}
    _require(frame, mapping)
    if not _date_column(frame.DATE,"%d %b %Y").eq(day).all():
        raise DataUnavailable("MCX archive trading date mismatch.")
    expiry = pd.to_datetime(frame.EXPIRY_DATE,format="%d %b %Y",errors="coerce")
    if expiry.isna().any() or not frame.INSTRUMENTNAME.isin(["FUTCOM","FUTIDX","OPTFUT","OPTIDX"]).all():
        raise DataUnavailable("MCX archive expiry or instrument type invalid.")
    x = frame.rename(columns=mapping).copy()
    x["Expiry Date"] = expiry.dt.strftime("%d%b%Y").str.upper()
    return _replica_identity(parse_mcx(x,day))


def parse_samco_nse(frame, day):
    _require(frame, ["INSTRUMENT","SYMBOL","EXPIRY_DT","EXPIRY_DT_FINAL","STRIKE_PR",
                     "OPTION_TYP","CLOSE","OPEN_INT","CONTRACTS","TIMESTAMP"])
    if not _date_column(frame.TIMESTAMP,"%d-%b-%Y").eq(day).all():
        raise DataUnavailable("NSE archive trading date mismatch.")
    x = pd.DataFrame()
    x["root"] = frame.SYMBOL.astype(str).str.strip().str.upper()
    x["expiry"] = _date_column(frame.EXPIRY_DT_FINAL,"%Y-%m-%d")
    if not x.expiry.eq(_date_column(frame.EXPIRY_DT,"%d-%b-%Y")).all():
        raise DataUnavailable("NSE archive expiry fields disagree.")
    x["type"] = frame.INSTRUMENT.map({"OPTSTK":"OPT","OPTIDX":"OPT","FUTSTK":"FUT","FUTIDX":"FUT"})
    x["side"] = frame.OPTION_TYP.fillna("").astype(str).str.strip().str.upper()
    x["strike"] = _numbers(frame.STRIKE_PR).where(x.type.eq("OPT"),0)
    x["ltp"] = _numbers(frame.CLOSE)
    x["oi"] = _numbers(frame.OPEN_INT)
    x["volume"] = _numbers(frame.CONTRACTS)  # lots; converted after exact Angel match
    x["lot"] = np.nan  # historical lot is not furnished by this archive
    x["report_token"] = ""  # archive provides contract identity, not exchange token
    x["price_basis"] = "NSE EOD Close (not LastPric); trade volume in lots"
    x = _replica_identity(x[["root","expiry","type","side","strike","ltp","oi","lot","volume","report_token","price_basis"]])
    x.attrs["nse_replica"] = True
    return x


def _archive_url(exchange,day):
    # Samco publishes the same dated public download-link format for both
    # markets (observed on 29 and 30 Dec 2026). The path is strictly limited to
    # the requested calendar date and the two public Bhavcopy filenames.
    market={"MCX":"MCX","NFO":"NSEFO"}[exchange]
    path=f"/var/www/html/samco/public_html/Downloads/bhavcopy_data/{day:%Y-%m-%d}/{day:%Y%m%d}_{market}.csv"
    key=urlsafe_b64encode(path.encode("ascii")).decode("ascii").rstrip("=")
    return f"https://www.samco.in/bse_nse_mcx/datacopy/{key}"


def _download_replica(exchange,day):
    # Use the public dated CSV URL directly. No alternate hosts or attempts to
    # evade access restrictions. The CSV schema and all dates must validate.
    with requests.Session() as session:
        response=session.get(_archive_url(exchange,day),headers={"Referer":SAMCO_PAGE},
                             timeout=(6,20),allow_redirects=False)
        if response.is_redirect:
            raise DataUnavailable("Archive download unexpectedly redirected.")
        raw=_bounded(response)
    frame=pd.read_csv(BytesIO(raw),low_memory=False)
    return (parse_samco_mcx if exchange=="MCX" else parse_samco_nse)(frame,day)


def _replica_or_unavailable(exchange,day,official_detail):
    try:
        return _download_replica(exchange,day)
    except Exception as exc:
        status=getattr(getattr(exc,"response",None),"status_code",None)
        detail=f"HTTP {status}" if isinstance(status,int) else (str(exc) if isinstance(exc,DataUnavailable) else type(exc).__name__)
        raise DataUnavailable(f"{official_detail} Archive fallback: {detail.rstrip(chr(46))}. Upload the official dated CSV, or use Saved instruments.") from exc



class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = self.value = ""
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name","").lower() == "x-xsrf-token":
            self.meta = a.get("content","")
        elif tag == "input" and a.get("value"):
            self.value = a["value"]


def _bounded(response):
    # Use normal exchange HTTP interfaces; blocked access remains an explicit failure.
    response.raise_for_status()
    if len(response.content) > MAX_BYTES:
        raise DataUnavailable("Exchange response exceeds safe size.")
    return response.content


@st.cache_data(ttl=1800, show_spinner=False)
def download_bhavcopy(exchange, day):
    headers = {"User-Agent":"ODME/1.0 market data reader","Accept":"*/*"}
    if exchange == "NFO":
        filename = f"BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv"
        for host in NSE_ARCHIVES:
            try:
                with requests.Session() as session:
                    raw = _bounded(session.get(f"{host}/content/fo/{filename}.zip", headers=headers, timeout=(6,18)))
                with ZipFile(BytesIO(raw)) as z:
                    info = [i for i in z.infolist() if i.filename.rsplit("/",1)[-1] == filename]
                    if len(info) != 1 or info[0].file_size > MAX_BYTES:
                        raise DataUnavailable("NSE archive has unexpected members.")
                    frame = pd.read_csv(BytesIO(z.read(info[0])), low_memory=False)
                return parse_nse(frame, day)
            except Exception:
                continue
        return _replica_or_unavailable(exchange,day,f"Official NSE F&O Bhavcopy {day:%d %b %Y} unavailable.")
    if exchange == "MCX":
        stage = "exchange page"
        try:
            with requests.Session() as session:
                page = session.get(MCX_URL, headers=headers, timeout=(6,18))
                _bounded(page)
                stage = "request verification token"
                parser = _MetaParser()
                parser.feed(page.text)
                token_parser = _MetaParser()
                token_parser.feed(parser.meta)
                if not token_parser.value:
                    raise DataUnavailable("MCX report token unavailable.")
                stage = "date-wise report request"
                response = session.get(MCX_URL+"/GetDateWiseBhavCopy",
                    params={"InstrumentName":"ALL","fromDate":day.strftime("%d/%m/%Y")},
                    headers={**headers,"Referer":MCX_URL,"Accept":"application/json",
                             "Content-Type":"application/json","X-Requested-With":"XMLHttpRequest",
                             "__requestverificationtoken":token_parser.value},
                    timeout=(6,20))
                _bounded(response)
                stage = "report JSON"
                data = response.json()
                if isinstance(data, dict) and "d" in data:
                    data = data["d"]
                    if isinstance(data,str):
                        data = json.loads(data)
                if isinstance(data,dict):
                    records = data.get("Data")
                    count = data.get("Summary",{}).get("Count")
                    if count is not None and isinstance(records,list) and int(count) != len(records):
                        raise DataUnavailable("MCX response count mismatch.")
                else:
                    records = data
                if not isinstance(records,list):
                    raise DataUnavailable("MCX report records missing.")
                stage = "report schema/date validation"
                return parse_mcx(pd.DataFrame(records), day)
        except Exception as exc:
            # No tokens, response bodies, or session details in user-facing errors.
            status = getattr(getattr(exc,"response",None),"status_code",None)
            if isinstance(status,int):
                detail=f"HTTP {status}"
            elif isinstance(exc,DataUnavailable):
                detail=str(exc)
            else:
                detail=type(exc).__name__
            return _replica_or_unavailable(exchange,day,f"Official MCX Bhavcopy {day:%d %b %Y} unavailable — {stage}: {detail}.")
    raise DataUnavailable("No supported exchange Bhavcopy adapter.")


def _uploaded_frame(raw):
    if len(raw)>MAX_BYTES:
        raise DataUnavailable("Uploaded exchange report exceeds safe size.")
    try:
        if raw[:2]==b"PK":
            with ZipFile(BytesIO(raw)) as archive:
                members=[m for m in archive.infolist() if m.filename.lower().endswith(".csv")]
                if len(members)!=1 or members[0].file_size>MAX_BYTES:
                    raise DataUnavailable("Upload must contain exactly one bounded CSV.")
                raw=archive.read(members[0])
        return pd.read_csv(BytesIO(raw),low_memory=False)
    except DataUnavailable:
        raise
    except Exception as exc:
        raise DataUnavailable("Uploaded Bhavcopy cannot be read as CSV or ZIP.") from exc


def inspect_nse_upload(raw, latest_day):
    """Validate source/schema/date before any market request; older is not live clearance."""
    frame=_uploaded_frame(raw)
    if {"TradDt","Src","Sgmt"} <= set(frame.columns):
        dates=_date_column(frame.TradDt,"%Y-%m-%d")
        parser=parse_nse
        source="User-uploaded official NSE Bhavcopy"
    elif {"TIMESTAMP","INSTRUMENT","EXPIRY_DT_FINAL"} <= set(frame.columns):
        dates=_date_column(frame.TIMESTAMP,"%d-%b-%Y")
        parser=parse_samco_nse
        source="User-uploaded Samco NSE EOD replica"
    else:
        raise DataUnavailable("Not a supported NSE F&O Bhavcopy. Download the NSE file using the link.")
    if frame.empty or dates.isna().any() or dates.nunique()!=1:
        raise DataUnavailable("Report must contain exactly one valid trading date.")
    day=dates.iloc[0]
    if day>latest_day:
        raise DataUnavailable(f"Report date {day:%d %b %Y} is later than required historical session {latest_day:%d %b %Y}.")
    report=parser(frame,day)
    if report.empty or report.expiry.isna().any() or not {"OPT","FUT"}<=set(report.type):
        raise DataUnavailable("NSE F&O report is incomplete.")
    _unique(report,["root","expiry","type","side","strike"])
    report.attrs["anchor_source"]=source
    report.attrs["anchor_date"]=day.isoformat()
    return day,report


def uploaded_bhavcopy(raw, exchange, day):
    # Legacy exact-date recovery adapter; retained for existing tests/workflows.
    if exchange=="NFO":
        actual,report=inspect_nse_upload(raw,day)
        if actual!=day:raise DataUnavailable("NSE report is older than the required date.")
        return report
    if exchange=="MCX":
        return parse_mcx(_uploaded_frame(raw),day)
    raise DataUnavailable("Unsupported exchange report.")



def _active(expiry, now, exchange):
    if expiry > now.date():
        return True
    if expiry != now.date():
        return False
    # NSE settlement close; MCX remains eligible only until a fresh quote proves
    # it is still active, and is rolled automatically on the next exchange date.
    return exchange == "MCX" or (now.hour, now.minute) < (15,30)


def resolve_monthly(master, raw, now=None):
    """Resolve exact root and current listed monthly expiry without saved settings."""
    now = (now or datetime.now(IST)).astimezone(IST)
    requested, symbol = requested_instrument(raw)
    if requested and requested not in {"NFO","MCX"}:
        raise DataUnavailable("ODME not supported for the requested exchange.")
    _require(master, ["name","symbol","exch_seg","instrumenttype","expiry","token","strike","lotsize"])
    x = master.copy()
    x["root"] = x.name.astype(str).str.strip().str.upper()
    x["exchange"] = x.exch_seg.astype(str).str.strip().str.upper()
    x = x[x.root.eq(symbol)].copy()
    if requested:
        x = x[x.exchange.eq(requested) | ((requested=="NFO") & x.exchange.eq("NSE"))]
    if x.empty:
        raise DataUnavailable("Exact Angel instrument root not found.")
    x["is_option"] = x.instrumenttype.astype(str).str.upper().str.startswith("OPT")
    x["is_future"] = x.instrumenttype.astype(str).str.upper().str.startswith("FUT")
    d = x[x.exchange.isin(["NFO","MCX"]) & (x.is_option | x.is_future)].copy()
    if not d.is_option.any():
        raise NoOptions("No listed option contracts for this exact Angel root.")
    if d.exchange.nunique() != 1:
        raise DataUnavailable("Instrument occurs on multiple exchanges; specify NSE: or MCX:.")
    exchange = d.exchange.iloc[0]
    d["date"] = _date_column(d.expiry, "%d%b%Y")
    if d.date.isna().any():
        raise DataUnavailable("Instrument master expiry cannot be parsed.")
    d = d[d.date.map(lambda e:_active(e,now,exchange))]
    opts, futures = d[d.is_option].copy(),d[d.is_future].copy()
    if opts.empty:
        raise NoOptions("No unexpired listed options.")
    if futures.empty:
        raise DataUnavailable("Related futures contract unavailable.")
    optdates, futdates = sorted(opts.date.unique()), sorted(futures.date.unique())
    if exchange == "NFO":
        monthly = sorted(set(optdates)&set(futdates))
        if not monthly:
            raise DataUnavailable("No exchange-listed option expiry matching a monthly futures expiry.")
        e = fe = monthly[0]
    else:
        e = optdates[0]
        if sum((dt.year,dt.month)==(e.year,e.month) for dt in optdates) != 1:
            raise DataUnavailable("Multiple commodity option expiries in the month; monthly series ambiguous.")
        after = [dt for dt in futdates if dt>e]
        if not after:
            raise DataUnavailable("No verified later related commodity futures expiry.")
        fe = after[0]
        if (fe-e).days>62:
            raise DataUnavailable("Commodity futures proxy too far from the option expiry.")
    opts = opts[opts.date.eq(e)].copy()
    opts["side"] = opts.symbol.astype(str).str.upper().str.extract(r"(CE|PE)$",expand=False)
    if not opts.side.isin(["CE","PE"]).all():
        raise DataUnavailable("Unknown option type in current master.")
    # Angel master strikes for NFO and MCX have 100x encoding; validate every
    # comparable strike against actual exchange-listed EOD contracts below.
    opts["strike"] = _numbers(opts.strike)/100.0
    opts = opts[opts.strike.map(lambda s:is_valid_configured_strike(symbol,s))].copy()
    if opts.empty or not np.isfinite(opts.strike).all() or (opts.strike<=0).any():
        raise DataUnavailable("Option strike encoding invalid.")
    opts["key"] = opts.strike.map(strike_key)
    opts["token"] = opts.token.astype(str)
    _unique(opts,["token"]);_unique(opts,["key","side"])
    f = futures[futures.date.eq(fe)]
    if len(f)!=1 or f.symbol.astype(str).str.upper().str.endswith(("CE","PE")).any():
        raise DataUnavailable("Related future identity is ambiguous.")
    return ContractSet(symbol,exchange,e,fe,opts,f.iloc[0])


def anchor_from_report(report, contracts):
    s,e,fe=contracts.instrument,contracts.expiry,contracts.future_expiry
    root=report[report.root.eq(s)]
    opts=root[root.type.eq("OPT") & root.expiry.eq(e)].copy()
    f=root[root.type.eq("FUT") & root.expiry.eq(fe)]
    if len(f)!=1 or opts.empty:
        raise DataUnavailable("Matching exchange-listed expiry/future absent from prior report.")
    replica_nse=contracts.exchange=="NFO" and report.attrs.get("nse_replica") is True
    if replica_nse:
        # Exact identity replaces the absent historical exchange token; live quote
        # token/identity is independently verified downstream. Check lot consistency
        # without claiming an independently published historical lot.
        lot=_num(contracts.future.lotsize,positive=True)
        oi=_num(f.iloc[0].oi)
        if not np.isclose(oi/lot,round(oi/lot),rtol=0,atol=1e-7):
            raise DataUnavailable("NSE archive futures OI inconsistent with current Angel lot.")
    if contracts.exchange=="NFO" and not replica_nse:
        if str(f.iloc[0].report_token)!=str(contracts.future.token):
            raise DataUnavailable("NSE futures token disagrees with Angel master.")
        if not np.isclose(_num(f.iloc[0].lot,positive=True),_num(contracts.future.lotsize,positive=True),rtol=1e-6,atol=1e-8):
            raise DataUnavailable("NSE futures lot size disagrees with Angel master.")
    if contracts.exchange=="MCX":
        dates=sorted(root[root.type.eq("FUT") & root.expiry.map(lambda d:d is not None and not pd.isna(d) and d>e)].expiry.unique())
        if not dates or dates[0]!=fe:
            raise DataUnavailable("MCX related futures differs between Angel and exchange report.")
        edates=root[root.type.eq("OPT")].expiry.dropna().unique()
        if sum((x.year,x.month)==(e.year,e.month) for x in edates)!=1:
            raise DataUnavailable("MCX month has ambiguous option expiries in exchange report.")
    opts=opts[opts.strike.map(lambda x:is_valid_configured_strike(s,x))].copy()
    if opts.empty or not opts.side.isin(["CE","PE"]).all() or not np.isfinite(opts.strike).all() or (opts.strike<=0).any():
        raise DataUnavailable("Invalid prior exchange option strikes.")
    opts["key"]=opts.strike.map(strike_key)
    _unique(opts,["key","side"])
    joined=opts.merge(contracts.options[["key","side","token","lotsize"]],on=["key","side"],how="left",validate="one_to_one",indicator=True)
    if not joined._merge.eq("both").all():
        raise DataUnavailable("Exchange anchor contracts not all matched to current Angel master.")
    if report.attrs.get("anchor_source")==SAMCO_SOURCE or replica_nse:
        if len(joined)<0.95*len(contracts.options) or set(joined.side)!={"CE","PE"}:
            raise DataUnavailable("Archive option coverage is incomplete against the current master.")
    if replica_nse:
        lot=_numbers(joined.lotsize)
        if not np.isfinite(lot).all() or (lot<=0).any():
            raise DataUnavailable("Invalid current NSE contract lot size.")
        units=joined.oi / lot
        if not np.isclose(units,np.round(units),rtol=0,atol=1e-7).all():
            raise DataUnavailable("NSE archive option OI inconsistent with current Angel lot.")
        joined["lot"]=lot
        joined["volume"]=joined.volume*lot
    elif not np.isclose(_numbers(joined.lotsize),joined.lot,rtol=1e-6,atol=1e-8).all():
        raise DataUnavailable("Angel and exchange contract multiplier mismatch.")
    if contracts.exchange=="NFO" and not replica_nse and not joined.report_token.astype(str).eq(joined.token.astype(str)).all():
        raise DataUnavailable("NSE listed exchange token disagrees with Angel master.")
    if not np.isfinite(joined[["oi","volume","ltp"]]).all().all() or (joined[["oi","volume","ltp"]]<0).any().any():
        raise DataUnavailable("Anchor contains unavailable market fields.")
    if (joined.oi>0).sum()<10:
        raise DataUnavailable("Prior report has insufficient positive OI.")
    anchor=analyze_odme(joined.rename(columns={"side":"option_type"}),s,_num(f.iloc[0].ltp,positive=True))
    if anchor.get("error") or not anchor.get("key_strikes") or not anchor.get("ce_wall") or not anchor.get("pe_wall"):
        raise DataUnavailable("Historical anchor could not be constructed.")
    return anchor


def _quote_stamp(value):
    try:
        stamp=pd.to_datetime(value,errors="raise")
        if pd.isna(stamp):
            raise ValueError
        if stamp.tzinfo is None:
            stamp=stamp.tz_localize(IST)
        return stamp.to_pydatetime().astimezone(timezone.utc)
    except Exception as exc:
        raise DataUnavailable("Angel exchange feed timestamp missing or invalid.") from exc


def fetch_verified_live(angel, contracts, now=None):
    """Do not infer contract quotes from chain rows, expiry or an unrelated future."""
    start=now or datetime.now(timezone.utc)
    token=str(contracts.future.token)
    meta={str(row.token):(str(row.symbol), row) for _,row in contracts.options.iterrows()}
    if token in meta:
        raise DataUnavailable("Futures token conflicts with options.")
    expected={**meta,token:(str(contracts.future.symbol),contracts.future)}
    md=angel.get_market_data_full(contracts.exchange,list(expected))
    if md.get("unfetched"):
        raise DataUnavailable("Angel reported unfetched contracts.")
    rows=md.get("fetched") or []
    by={}
    for q in rows:
        k=str(q.get("symbolToken",""))
        if k not in expected or k in by or str(q.get("exchange","")).upper()!=contracts.exchange or str(q.get("tradingSymbol","")).upper()!=expected[k][0].upper():
            raise DataUnavailable("Unexpected, duplicated, or mismatching live quote identity.")
        by[k]=q
    if set(by)!=set(expected):
        raise DataUnavailable("Angel did not return every requested contract.")
    finished=now or datetime.now(timezone.utc)
    f=by[token]
    spot=_num(f.get("ltp"),positive=True)
    feed=_quote_stamp(f.get("exchFeedTime"))
    age=(finished-feed).total_seconds()
    if not -60<=age<=900 or feed.astimezone(IST).date()!=start.astimezone(IST).date():
        raise DataUnavailable("Related futures exchange feed is not current; analytical options path withheld.")
    mn,mx=float(contracts.options.strike.min()),float(contracts.options.strike.max())
    if not mn-max((mx-mn)*.05,spot*.01)<=spot<=mx+max((mx-mn)*.05,spot*.01):
        raise DataUnavailable("Live futures LTP outside verified option strike universe.")
    chain=[]
    for k,(_,row) in meta.items():
        q=by[k]
        oi=_num(q.get("opnInterest",q.get("openInterest")))
        ltp=_num(q.get("ltp"))
        volume=_num(q.get("tradeVolume"))
        if oi>0:
            t=_quote_stamp(q.get("exchFeedTime"))
            if not -60<=(finished-t).total_seconds()<=900:
                raise DataUnavailable("A positive-OI contract has an unverified/stale exchange feed.")
        depth=q.get("depth") or {}
        def book(side):
            values=depth.get(side) or []
            return _num(values[0].get("price",0)) if values else 0
        chain.append({"strike":row.strike,"option_type":row.side,"ltp":ltp,"oi":oi,"volume":volume,
                      "bid":book("buy"),"ask":book("sell"),"token":k,"symbol":row.symbol})
    chain=pd.DataFrame(chain)
    if (chain.oi>0).sum()<10:
        raise DataUnavailable("Fewer than ten current positive-OI contracts.")
    return chain,spot,feed


def scan_on_demand(raw, angel, master, *, now=None, report_loader=download_bhavcopy):
    """Return one same-scan packet; no settings or snapshot write."""
    now=now or datetime.now(timezone.utc)
    contracts=resolve_monthly(master,raw,now)
    day=prior_weekday(now.astimezone(IST).date())
    report=report_loader(contracts.exchange,day)
    anchor=anchor_from_report(report,contracts)
    # Live quotes are fetched only after validated prior anchor and identity.
    angel.ensure_session_ready()
    chain,spot,feed=fetch_verified_live(angel,contracts)
    result=analyze_odme(chain,contracts.instrument,spot,previous_summary=anchor)
    if result.get("error"):
        raise DataUnavailable("ODME engine did not return a usable result.")
    e=contracts.expiry.strftime("%d%b%Y").upper()
    ts=datetime.now(timezone.utc).isoformat()
    meta={"instrument":contracts.instrument,"expiry":e,"ts":ts,
          "exchange":contracts.exchange,"snapshot_id":"on-demand:"+ts,
          "notes":f"contracts={len(chain)}; unfetched=0; anchor={day.isoformat()}; future={contracts.future.symbol}",
          "anchor_date":day.isoformat(),"anchor_source":report.attrs.get("anchor_source","Automatic official exchange Bhavcopy"),
          "anchor_price_basis":str(report.price_basis.iloc[0]),"future_symbol":str(contracts.future.symbol),
          "future_expiry":contracts.future_expiry.isoformat(),"feed_time":feed.isoformat()}
    return {"result":result,"meta":meta,"usable":int((chain.oi>0).sum()),"contracts":len(chain),
            "future_ltp":spot,"saved":False,"on_demand":True,"anchor":anchor,
            "odme_status":"VERIFIED" if expansion_known(result.get("assessment")) else "ODME_UNAVAILABLE"}
