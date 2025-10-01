"""
Investment Screener - McKinsey Method
Small / Micro / Nano cap US stock screener with ROIC-based valuation.
"""

import io
import json
import math
import statistics
import logging
import time as _time
from datetime import datetime, date, timedelta
from typing import List, Optional

import numpy as np
import yfinance as yf
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, numbers
from openpyxl.utils import get_column_letter
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/screener", tags=["screener"])

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class ScreenerSettingsUpdate(BaseModel):
    cache_ttl_hours: Optional[int] = None
    risk_free_rate: Optional[float] = None
    equity_risk_premium: Optional[float] = None

class ScanRequest(BaseModel):
    cap_categories: List[str] = ["NANO", "MICRO", "SMALL", "MID"]
    sectors: List[str] = []
    limit: int = 500

class BatchFetchRequest(BaseModel):
    symbols: List[str] = []
    max_companies: int = 50

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.execute(
        text("SELECT setting_value FROM screener_settings WHERE setting_key = :k"),
        {"k": key},
    ).fetchone()
    return row[0] if row else default

def _set_setting(db: Session, key: str, value: str):
    db.execute(
        text("""INSERT INTO screener_settings (setting_key, setting_value, updated_at)
                VALUES (:k, :v, CURRENT_TIMESTAMP)
                ON CONFLICT(setting_key) DO UPDATE SET setting_value = :v, updated_at = CURRENT_TIMESTAMP"""),
        {"k": key, "v": value},
    )

def _log_fetch(db: Session, fetch_type: str, symbol: str | None, status: str, calls: int = 1, error: str | None = None):
    db.execute(
        text("""INSERT INTO screener_fetch_log (fetch_type, symbol, status, api_calls_used, error_message)
                VALUES (:ft, :sym, :st, :c, :err)"""),
        {"ft": fetch_type, "sym": symbol, "st": status, "c": calls, "err": error},
    )

def _cap_category(market_cap: float | None) -> str | None:
    if market_cap is None:
        return None
    if market_cap < 50_000_000:
        return "NANO"
    if market_cap < 300_000_000:
        return "MICRO"
    if market_cap < 2_000_000_000:
        return "SMALL"
    if market_cap < 10_000_000_000:
        return "MID"
    return None

def _safe_float(val) -> float | None:
    """Convert pandas/numpy values to Python float, handling NaN."""
    if val is None:
        return None
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None

def _df_val(df, row_label: str, col_idx: int = 0):
    """Safely get a value from a yfinance DataFrame by row label."""
    try:
        if row_label in df.index:
            return _safe_float(df.loc[row_label].iloc[col_idx])
    except (IndexError, KeyError):
        pass
    return None

# ---------------------------------------------------------------------------
# Settings endpoints (no API key needed — yfinance is free)
# ---------------------------------------------------------------------------

@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    return {
        "has_api_key": True,  # yfinance needs no key
        "cache_ttl_hours": int(_get_setting(db, "cache_ttl_hours", "24")),
        "risk_free_rate": float(_get_setting(db, "risk_free_rate", "4.25")),
        "equity_risk_premium": float(_get_setting(db, "equity_risk_premium", "5.5")),
    }

@router.put("/settings")
def update_settings(body: ScreenerSettingsUpdate, db: Session = Depends(get_db)):
    if body.cache_ttl_hours is not None:
        _set_setting(db, "cache_ttl_hours", str(body.cache_ttl_hours))
    if body.risk_free_rate is not None:
        _set_setting(db, "risk_free_rate", str(body.risk_free_rate))
    if body.equity_risk_premium is not None:
        _set_setting(db, "equity_risk_premium", str(body.equity_risk_premium))
    db.commit()
    return {"status": "ok"}

# ---------------------------------------------------------------------------
# Scan endpoint – use yfinance screener to find small/nano caps
# ---------------------------------------------------------------------------

# US exchanges to scan
_US_EXCHANGES = ["NYSE", "NASDAQ", "AMEX"]

@router.post("/scan")
def scan_companies(body: ScanRequest, db: Session = Depends(get_db)):
    """Scan entire US small/micro/nano cap universe using SEC EDGAR + yfinance bulk download."""
    import requests as req
    import time as _time

    cap_ranges = {
        "NANO":  (0, 50_000_000),
        "MICRO": (50_000_000, 300_000_000),
        "SMALL": (300_000_000, 2_000_000_000),
        "MID":   (2_000_000_000, 10_000_000_000),
    }
    active_cats = [c for c in body.cap_categories if c in cap_ranges]
    if not active_cats:
        return {"companies_found": 0, "source": "no valid cap categories"}

    global_lo = min(cap_ranges[c][0] for c in active_cats)
    global_hi = max(cap_ranges[c][1] for c in active_cats)

    # Step 1: Get all SEC-registered US tickers with CIK
    edgar_headers = {"User-Agent": "PersonalLedgerPro research@example.com"}
    try:
        resp = req.get("https://www.sec.gov/files/company_tickers_exchange.json",
                       headers=edgar_headers, timeout=15)
        resp.raise_for_status()
        exchange_data = resp.json()
        rows = exchange_data.get("data", [])
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch SEC ticker list: {e}")

    # Filter to US exchanges
    us_tickers = []
    for row in rows:
        if len(row) >= 4:
            cik, name, ticker, exchange = str(row[0]), row[1], row[2], str(row[3])
            if any(ex.lower() in exchange.lower() for ex in ["NYSE", "Nasdaq", "BATS", "CBOE"]):
                if ticker and len(ticker) <= 5 and "." not in ticker and "-" not in ticker:
                    us_tickers.append({"cik": cik, "name": name, "ticker": ticker, "exchange": exchange})

    logger.info(f"Found {len(us_tickers)} US exchange tickers from SEC EDGAR")

    # Step 2: Get shares outstanding from EDGAR XBRL frames (single bulk request)
    cik_shares = {}
    for period in ["CY2025Q3I", "CY2025Q2I", "CY2025Q1I", "CY2024Q4I"]:
        try:
            resp = req.get(
                f"https://data.sec.gov/api/xbrl/frames/dei/EntityCommonStockSharesOutstanding/shares/{period}.json",
                headers=edgar_headers, timeout=30)
            if resp.status_code == 200:
                for entry in resp.json().get("data", []):
                    c = str(entry.get("cik", ""))
                    s = entry.get("val", 0)
                    if c and s > 0:
                        cik_shares[c] = s
                logger.info(f"Got shares for {len(cik_shares)} companies from EDGAR frame {period}")
                break
        except Exception:
            continue

    # Step 3: Match tickers to shares and bulk-download prices
    valid = [(t["ticker"], t["cik"], t["name"], t["exchange"])
             for t in us_tickers if t["cik"] in cik_shares and cik_shares[t["cik"]] >= 1000]
    logger.info(f"Tickers with valid shares data: {len(valid)}")

    total_found = 0
    batch_size = 500
    for i in range(0, len(valid), batch_size):
        batch = valid[i:i + batch_size]
        syms = [t[0] for t in batch]
        try:
            prices = yf.download(syms, period="1d", progress=False, threads=True)
            if prices is None or prices.empty:
                continue
            close = prices["Close"]
            if not hasattr(close, "columns"):
                # Single ticker case
                if len(syms) == 1:
                    vals = close.dropna()
                    if len(vals) > 0:
                        close = {syms[0]: float(vals.iloc[-1])}
                    else:
                        continue
                else:
                    continue
            else:
                close = {str(sym): float(close[sym].dropna().iloc[-1])
                         for sym in close.columns if not close[sym].dropna().empty}

            for ticker, cik, name, exchange in batch:
                price = close.get(ticker)
                if not price or price <= 0:
                    continue
                shares = cik_shares.get(cik, 0)
                mc = price * shares
                if mc < global_lo or mc > global_hi or mc < 100_000:
                    continue
                cat = _cap_category(mc)
                if cat not in active_cats:
                    continue

                db.execute(
                    text("""INSERT INTO screener_companies
                            (symbol, company_name, exchange, market_cap, cap_category,
                             last_price, cik, fetched_at)
                            VALUES (:sym, :name, :ex, :mc, :cap, :pr, :cik, CURRENT_TIMESTAMP)
                            ON CONFLICT(symbol) DO UPDATE SET
                                company_name=COALESCE(:name, screener_companies.company_name),
                                exchange=:ex, market_cap=:mc, cap_category=:cap,
                                last_price=:pr, cik=:cik, fetched_at=CURRENT_TIMESTAMP"""),
                    {"sym": ticker, "name": name, "ex": exchange, "mc": mc,
                     "cap": cat, "pr": price, "cik": cik},
                )
                total_found += 1
        except Exception as e:
            logger.warning(f"Batch {i} error: {e}")
            continue

    _log_fetch(db, "SCREENER", None, "SUCCESS")
    db.commit()
    return {
        "companies_found": total_found,
        "source": "SEC EDGAR + yfinance (unlimited, no API key)",
        "tickers_scanned": len(valid),
    }

# ---------------------------------------------------------------------------
# Fetch financials using yfinance — unlimited, no API key
# ---------------------------------------------------------------------------

_rate_limit_state = {"paused_until": 0, "consecutive_errors": 0, "total_rate_limits": 0}

def _check_rate_limit():
    """Check if we're in a rate-limit cooldown. Returns seconds remaining or 0."""
    now = _time.time()
    if now < _rate_limit_state["paused_until"]:
        return _rate_limit_state["paused_until"] - now
    return 0

def _handle_rate_limit(symbol: str):
    """Back off exponentially on rate limit hits."""
    _rate_limit_state["consecutive_errors"] += 1
    _rate_limit_state["total_rate_limits"] += 1
    backoff = min(300, 30 * (2 ** (_rate_limit_state["consecutive_errors"] - 1)))  # 30s, 60s, 120s, 300s max
    _rate_limit_state["paused_until"] = _time.time() + backoff
    logger.warning(f"Rate limited on {symbol}. Backing off {backoff}s (hit #{_rate_limit_state['total_rate_limits']})")
    return backoff

def _clear_rate_limit():
    """Clear consecutive error count on success."""
    _rate_limit_state["consecutive_errors"] = 0

def _fetch_financials_for_symbol(db: Session, symbol: str) -> str:
    """Fetch all data for a symbol using yfinance. Returns status string."""
    # Wait out any active rate limit pause
    wait = _check_rate_limit()
    if wait > 0:
        logger.info(f"Rate limit cooldown: waiting {wait:.0f}s before fetching {symbol}")
        _time.sleep(wait)

    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info or {}
    except Exception as e:
        err_str = str(e).lower()
        if "429" in err_str or "rate" in err_str or "too many" in err_str:
            backoff = _handle_rate_limit(symbol)
            _log_fetch(db, "FINANCIALS", symbol, "RATE_LIMITED", error=f"Rate limited, backing off {backoff}s")
            db.commit()
            return "RATE_LIMITED"
        raise

    if not info.get("shortName") and not info.get("longName"):
        # Check if this is actually a rate limit disguised as empty response
        if info.get("trailingPegRatio") is None and info.get("symbol") is None:
            _rate_limit_state["consecutive_errors"] += 1
            if _rate_limit_state["consecutive_errors"] >= 5:
                backoff = _handle_rate_limit(symbol)
                return "RATE_LIMITED"
        return "NOT_FOUND"

    _clear_rate_limit()  # successful fetch

    # Update company profile
    mc = info.get("marketCap")
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    last_div = info.get("dividendRate") or 0
    div_yield = (info.get("dividendYield") or 0) * 100  # yfinance returns as decimal

    pe_ratio = _safe_float(info.get("trailingPE")) or _safe_float(info.get("forwardPE"))

    db.execute(
        text("""INSERT INTO screener_companies
                (symbol, company_name, exchange, sector, industry, market_cap, cap_category,
                 last_price, beta, volume_avg, description, ceo, full_time_employees,
                 website, ipo_date, last_div, div_yield, pe_ratio, fetched_at)
                VALUES (:sym, :name, :ex, :sec, :ind, :mc, :cap,
                        :pr, :beta, :vol, :desc, :ceo, :emp,
                        :web, :ipo, :ldiv, :dy, :pe, CURRENT_TIMESTAMP)
                ON CONFLICT(symbol) DO UPDATE SET
                    company_name=:name, exchange=:ex, sector=:sec, industry=:ind,
                    market_cap=:mc, cap_category=:cap, last_price=:pr, beta=:beta,
                    volume_avg=:vol, description=:desc, ceo=:ceo, full_time_employees=:emp,
                    website=:web, ipo_date=:ipo, last_div=:ldiv, div_yield=:dy,
                    pe_ratio=:pe, fetched_at=CURRENT_TIMESTAMP"""),
        {
            "sym": symbol,
            "name": info.get("shortName") or info.get("longName") or symbol,
            "ex": info.get("exchange"),
            "sec": info.get("sector"), "ind": info.get("industry"),
            "mc": mc, "cap": _cap_category(mc),
            "pr": price, "beta": info.get("beta"),
            "vol": info.get("averageVolume"),
            "desc": info.get("longBusinessSummary"),
            "ceo": None,
            "emp": info.get("fullTimeEmployees"),
            "web": info.get("website"),
            "ipo": None,
            "ldiv": last_div,
            "dy": div_yield if div_yield else None,
            "pe": pe_ratio,
        },
    )

    # Fetch financial statements (yfinance provides as DataFrames)
    try:
        inc_df = ticker.financials  # annual income statement
        bs_df = ticker.balance_sheet  # annual balance sheet
        cf_df = ticker.cashflow  # annual cash flow
    except Exception as e:
        logger.warning(f"Failed to fetch financials for {symbol}: {e}")
        db.commit()
        return "PARTIAL"

    if inc_df is None or inc_df.empty:
        db.commit()
        return "NO_FINANCIALS"

    # yfinance DataFrames: rows are line items, columns are dates (newest first)
    for col_idx, col_date in enumerate(inc_df.columns):
        yr = col_date.year if hasattr(col_date, 'year') else None
        if not yr:
            continue

        # Build raw JSON from all available line items
        raw_income = {}
        for row_name in inc_df.index:
            val = _safe_float(inc_df.loc[row_name].iloc[col_idx])
            if val is not None:
                raw_income[row_name] = val

        raw_balance = {}
        if bs_df is not None and not bs_df.empty and col_idx < len(bs_df.columns):
            for row_name in bs_df.index:
                val = _safe_float(bs_df.loc[row_name].iloc[col_idx])
                if val is not None:
                    raw_balance[row_name] = val

        raw_cashflow = {}
        if cf_df is not None and not cf_df.empty and col_idx < len(cf_df.columns):
            for row_name in cf_df.index:
                val = _safe_float(cf_df.loc[row_name].iloc[col_idx])
                if val is not None:
                    raw_cashflow[row_name] = val

        # Extract key fields (yfinance uses slightly different names)
        revenue = raw_income.get("Total Revenue") or raw_income.get("Operating Revenue")
        cogs = raw_income.get("Cost Of Revenue")
        gp = raw_income.get("Gross Profit")
        oi = raw_income.get("Operating Income") or raw_income.get("EBIT")
        ni = raw_income.get("Net Income")
        ie = raw_income.get("Interest Expense")
        tax = raw_income.get("Tax Provision") or raw_income.get("Income Tax Expense")
        ebitda = raw_income.get("EBITDA") or raw_income.get("Normalized EBITDA")
        opex = raw_income.get("Operating Expense") or raw_income.get("Total Operating Expenses")

        ta = raw_balance.get("Total Assets")
        tca = raw_balance.get("Current Assets")
        cash = raw_balance.get("Cash And Cash Equivalents") or raw_balance.get("Cash Cash Equivalents And Short Term Investments")
        td = raw_balance.get("Total Debt")
        tcl = raw_balance.get("Current Liabilities")
        tl = raw_balance.get("Total Liabilities Net Minority Interest") or raw_balance.get("Total Liabilities")
        eq = raw_balance.get("Stockholders Equity") or raw_balance.get("Total Equity Gross Minority Interest")
        gw = raw_balance.get("Goodwill")
        ia = raw_balance.get("Other Intangible Assets") or raw_balance.get("Goodwill And Other Intangible Assets")

        ocf = raw_cashflow.get("Operating Cash Flow") or raw_cashflow.get("Cash Flow From Continuing Operating Activities")
        capex = raw_cashflow.get("Capital Expenditure")
        fcf = raw_cashflow.get("Free Cash Flow")
        div_paid = raw_cashflow.get("Cash Dividends Paid") or raw_cashflow.get("Common Stock Dividend Paid")
        buyback = raw_cashflow.get("Repurchase Of Capital Stock") or raw_cashflow.get("Common Stock Payments")

        shares = raw_income.get("Diluted Average Shares") or raw_income.get("Basic Average Shares")

        # Get institutional ownership from info
        inst_pct = _safe_float(info.get("heldPercentInstitutions"))
        if inst_pct:
            inst_pct *= 100
        insider_pct = _safe_float(info.get("heldPercentInsiders"))
        if insider_pct:
            insider_pct *= 100

        db.execute(
            text("""INSERT INTO screener_financials
                    (symbol, fiscal_year,
                     revenue, cost_of_revenue, gross_profit, operating_income, net_income,
                     interest_expense, income_tax_expense, ebitda, operating_expenses,
                     total_assets, total_current_assets, cash_and_equivalents, total_debt,
                     total_current_liabilities, total_liabilities, total_equity, goodwill, intangible_assets,
                     operating_cash_flow, capital_expenditure, free_cash_flow, dividends_paid, share_repurchase,
                     shares_outstanding, institutional_ownership_pct, insider_ownership_pct,
                     raw_income_json, raw_balance_json, raw_cashflow_json,
                     fetched_at)
                    VALUES (:sym, :yr,
                            :rev, :cor, :gp, :oi, :ni,
                            :ie, :ite, :ebitda, :opex,
                            :ta, :tca, :cash, :td,
                            :tcl, :tl, :te, :gw, :ia,
                            :ocf, :capex, :fcf, :div, :sr,
                            :so, :inst, :insider,
                            :rij, :rbj, :rcj,
                            CURRENT_TIMESTAMP)
                    ON CONFLICT(symbol, fiscal_year) DO UPDATE SET
                        revenue=:rev, cost_of_revenue=:cor, gross_profit=:gp, operating_income=:oi, net_income=:ni,
                        interest_expense=:ie, income_tax_expense=:ite, ebitda=:ebitda, operating_expenses=:opex,
                        total_assets=:ta, total_current_assets=:tca, cash_and_equivalents=:cash, total_debt=:td,
                        total_current_liabilities=:tcl, total_liabilities=:tl, total_equity=:te, goodwill=:gw, intangible_assets=:ia,
                        operating_cash_flow=:ocf, capital_expenditure=:capex, free_cash_flow=:fcf, dividends_paid=:div, share_repurchase=:sr,
                        shares_outstanding=:so, institutional_ownership_pct=COALESCE(:inst, screener_financials.institutional_ownership_pct),
                        insider_ownership_pct=COALESCE(:insider, screener_financials.insider_ownership_pct),
                        raw_income_json=:rij, raw_balance_json=:rbj, raw_cashflow_json=:rcj,
                        fetched_at=CURRENT_TIMESTAMP"""),
            {
                "sym": symbol, "yr": yr,
                "rev": revenue, "cor": cogs, "gp": gp, "oi": oi, "ni": ni,
                "ie": ie, "ite": tax, "ebitda": ebitda, "opex": opex,
                "ta": ta, "tca": tca, "cash": cash, "td": td,
                "tcl": tcl, "tl": tl, "te": eq, "gw": gw, "ia": ia,
                "ocf": ocf, "capex": capex, "fcf": fcf, "div": div_paid, "sr": buyback,
                "so": shares, "inst": inst_pct, "insider": insider_pct,
                "rij": json.dumps(raw_income) if raw_income else None,
                "rbj": json.dumps(raw_balance) if raw_balance else None,
                "rcj": json.dumps(raw_cashflow) if raw_cashflow else None,
            },
        )

    _log_fetch(db, "FINANCIALS", symbol, "SUCCESS")

    # Fetch full XBRL data from SEC EDGAR for deep-dive export
    cik = info.get("cik") or None
    # yfinance doesn't always have CIK, so we pass what we have
    _fetch_edgar_xbrl(db, symbol, cik=str(cik) if cik else None)

    db.commit()
    return "OK"


# ---------------------------------------------------------------------------
# SEC EDGAR XBRL integration
# ---------------------------------------------------------------------------

EDGAR_HEADERS = {"User-Agent": "PersonalLedgerPro research@example.com"}

def _fetch_edgar_xbrl(db: Session, symbol: str, cik: str | None = None):
    """Fetch full XBRL companyfacts from SEC EDGAR and store in DB."""
    import requests as req

    if not cik:
        # Try to get CIK from yfinance info or existing DB record
        row = db.execute(text("SELECT cik FROM screener_companies WHERE symbol = :s"), {"s": symbol}).fetchone()
        if row and row[0]:
            cik = row[0]
        else:
            # Look up CIK from EDGAR
            try:
                lookup_url = f"https://efts.sec.gov/LATEST/search-index?q=%22{symbol}%22&dateRange=custom&forms=10-K"
                ticker_url = "https://www.sec.gov/files/company_tickers.json"
                resp = req.get(ticker_url, headers=EDGAR_HEADERS, timeout=15)
                tickers = resp.json()
                for entry in tickers.values():
                    if entry.get("ticker", "").upper() == symbol.upper():
                        cik = str(entry["cik_str"])
                        break
            except Exception:
                pass

    if not cik:
        logger.warning(f"Could not find CIK for {symbol}")
        return

    try:
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{str(cik).zfill(10)}.json"
        resp = req.get(url, headers=EDGAR_HEADERS, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        db.execute(
            text("""INSERT INTO screener_xbrl_facts (symbol, cik, entity_name, facts_json, fetched_at)
                    VALUES (:sym, :cik, :name, :facts, CURRENT_TIMESTAMP)
                    ON CONFLICT(symbol) DO UPDATE SET
                        cik=:cik, entity_name=:name, facts_json=:facts, fetched_at=CURRENT_TIMESTAMP"""),
            {
                "sym": symbol, "cik": cik,
                "name": data.get("entityName"),
                "facts": json.dumps(data.get("facts", {})),
            },
        )

        # Update CIK on the company record
        db.execute(
            text("UPDATE screener_companies SET cik = :cik WHERE symbol = :s"),
            {"cik": cik, "s": symbol},
        )

        _log_fetch(db, "EDGAR_XBRL", symbol, "SUCCESS")
        logger.info(f"Fetched EDGAR XBRL for {symbol} (CIK {cik})")
    except Exception as e:
        logger.warning(f"Failed to fetch EDGAR XBRL for {symbol}: {e}")
        _log_fetch(db, "EDGAR_XBRL", symbol, "ERROR", error=str(e))


def _get_xbrl_annual_values(facts_json: dict, concept: str, namespace: str = "us-gaap", last_n: int = 5) -> list[dict]:
    """Extract annual 10-K values for a concept from XBRL facts."""
    ns = facts_json.get(namespace, {})
    concept_data = ns.get(concept, {})
    units = concept_data.get("units", {})

    results = []
    for unit_type, vals in units.items():
        for v in vals:
            if v.get("form") == "10-K" and v.get("frame", "").startswith("CY"):
                results.append({
                    "year": int(v["end"][:4]) if v.get("end") else None,
                    "value": v.get("val"),
                    "unit": unit_type,
                    "end": v.get("end"),
                })
    # Dedupe by year, keep latest
    by_year = {}
    for r in results:
        yr = r.get("year")
        if yr:
            by_year[yr] = r
    sorted_vals = sorted(by_year.values(), key=lambda x: x["year"], reverse=True)
    return sorted_vals[:last_n]


def _get_200w_ma_stats(symbol: str) -> dict:
    """Compute 200-week moving average and standard deviation for a stock."""
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="5y", interval="1wk")
        if hist is None or hist.empty or len(hist) < 50:
            return {}

        closes = hist["Close"].dropna()
        if len(closes) < 50:
            return {}

        ma_200w = closes.rolling(window=min(200, len(closes))).mean()
        current_price = float(closes.iloc[-1])
        current_ma = float(ma_200w.iloc[-1]) if not math.isnan(ma_200w.iloc[-1]) else None

        if current_ma is None:
            return {}

        # Standard deviation of price around the 200-week MA
        deviations = closes - ma_200w
        deviations = deviations.dropna()
        std_dev = float(deviations.std()) if len(deviations) > 10 else None

        return {
            "current_price": current_price,
            "ma_200w": current_ma,
            "ma_200w_pct_diff": (current_price - current_ma) / current_ma if current_ma else None,
            "std_dev": std_dev,
            "upper_1sd": current_ma + std_dev if std_dev else None,
            "lower_1sd": current_ma - std_dev if std_dev else None,
            "upper_2sd": current_ma + 2 * std_dev if std_dev else None,
            "lower_2sd": current_ma - 2 * std_dev if std_dev else None,
        }
    except Exception as e:
        logger.warning(f"Failed to get 200-week MA for {symbol}: {e}")
        return {}


@router.post("/companies/{symbol}/fetch-financials")
def fetch_financials(symbol: str, db: Session = Depends(get_db)):
    status = _fetch_financials_for_symbol(db, symbol.upper())
    return {"symbol": symbol.upper(), "status": status, "source": "yfinance"}

# ---------------------------------------------------------------------------
# Batch fetch
# ---------------------------------------------------------------------------

@router.post("/batch-fetch")
def batch_fetch(body: BatchFetchRequest, db: Session = Depends(get_db)):
    symbols = body.symbols
    cache_ttl = int(_get_setting(db, "cache_ttl_hours", "24"))
    if not symbols:
        rows = db.execute(
            text("""SELECT c.symbol FROM screener_companies c
                    LEFT JOIN (
                        SELECT symbol, MAX(fetched_at) as latest_fetch
                        FROM screener_financials GROUP BY symbol
                    ) f ON c.symbol = f.symbol
                    WHERE f.symbol IS NULL
                       OR f.latest_fetch < datetime('now', :ttl)
                    ORDER BY c.market_cap DESC
                    LIMIT :lim"""),
            {"lim": body.max_companies, "ttl": f"-{cache_ttl} hours"},
        ).fetchall()
        symbols = [r[0] for r in rows]

    total_companies = db.execute(text("SELECT COUNT(*) FROM screener_companies")).fetchone()[0]
    skipped = total_companies - len(symbols)

    fetched = 0
    errors = 0
    rate_limited = 0
    for sym in symbols:
        try:
            status = _fetch_financials_for_symbol(db, sym)
            if status == "OK":
                fetched += 1
            elif status == "RATE_LIMITED":
                rate_limited += 1
                # Stop this batch — frontend will retry after cooldown
                break
            else:
                errors += 1
        except Exception as e:
            err_str = str(e).lower()
            if "429" in err_str or "rate" in err_str or "too many" in err_str:
                _handle_rate_limit(sym)
                rate_limited += 1
                break
            logger.warning(f"Failed to fetch {sym}: {e}")
            errors += 1

    cooldown_remaining = _check_rate_limit()
    return {
        "fetched": fetched, "errors": errors, "skipped": skipped,
        "remaining": len(symbols) - fetched - errors - rate_limited,
        "rate_limited": rate_limited > 0,
        "cooldown_seconds": int(cooldown_remaining),
        "source": "yfinance + SEC EDGAR",
    }

# ---------------------------------------------------------------------------
# McKinsey metrics computation
# ---------------------------------------------------------------------------

def _safe_div(a, b):
    if a is None or b is None or b == 0:
        return None
    return a / b

@router.post("/compute-metrics")
def compute_metrics(db: Session = Depends(get_db)):
    # Ensure mc_to_pretax_income column exists (migration)
    try:
        db.execute(text("ALTER TABLE screener_mckinsey_metrics ADD COLUMN mc_to_pretax_income REAL"))
        db.commit()
    except Exception:
        db.rollback()

    # Get all symbols with financials
    symbols = [r[0] for r in db.execute(
        text("SELECT DISTINCT symbol FROM screener_financials ORDER BY symbol")
    ).fetchall()]

    risk_free = float(_get_setting(db, "risk_free_rate", "4.25")) / 100
    erp = float(_get_setting(db, "equity_risk_premium", "5.5")) / 100
    computed = 0

    for sym in symbols:
        rows = db.execute(
            text("""SELECT * FROM screener_financials
                    WHERE symbol = :s ORDER BY fiscal_year ASC"""),
            {"s": sym},
        ).fetchall()
        if len(rows) < 2:
            continue

        cols = rows[0]._mapping.keys()
        financials = [dict(zip(cols, r)) for r in rows]

        # Calculate ROIC per year
        roics = []
        invested_capitals = []
        for f in financials:
            oi = f.get("operating_income")
            ni = f.get("net_income")
            tax = f.get("income_tax_expense")
            equity = f.get("total_equity")
            debt = f.get("total_debt")
            cash = f.get("cash_and_equivalents")

            if oi is None or equity is None:
                roics.append(None)
                invested_capitals.append(None)
                continue

            # Effective tax rate
            if ni is not None and tax is not None and (ni + tax) != 0:
                eff_tax = max(0, tax / (ni + tax))
            else:
                eff_tax = 0.21

            nopat = oi * (1 - eff_tax)
            ic = (equity or 0) + (debt or 0) - (cash or 0)
            invested_capitals.append(ic)

            if ic > 0:
                roics.append(nopat / ic)
            else:
                roics.append(None)

        valid_roics = [r for r in roics if r is not None]
        if not valid_roics:
            continue

        roic_current = valid_roics[-1]
        roic_avg = statistics.mean(valid_roics)
        roic_stdev = statistics.stdev(valid_roics) if len(valid_roics) > 1 else 0

        # Stability score
        stability_raw = max(0, 1 - roic_stdev / 0.15)
        stability_score = max(1, min(10, round(stability_raw * 9 + 1)))
        if any(r is not None and r < 0 for r in roics):
            stability_score = min(stability_score, 5)

        # Revenue CAGR
        revenues = [(f["fiscal_year"], f["revenue"]) for f in financials if f.get("revenue") and f["revenue"] > 0]
        rev_cagr = None
        if len(revenues) >= 2:
            r0 = revenues[0][1]
            r1 = revenues[-1][1]
            years = revenues[-1][0] - revenues[0][0]
            if years > 0 and r0 > 0 and r1 > 0:
                rev_cagr = (r1 / r0) ** (1 / years) - 1

        # Operating margin
        latest = financials[-1]
        op_margin_current = _safe_div(latest.get("operating_income"), latest.get("revenue"))
        op_margins = [_safe_div(f.get("operating_income"), f.get("revenue")) for f in financials]
        valid_margins = [m for m in op_margins if m is not None]
        op_margin_avg = statistics.mean(valid_margins) if valid_margins else None

        # Company info for WACC
        co_row = db.execute(
            text("SELECT market_cap, beta FROM screener_companies WHERE symbol = :s"),
            {"s": sym},
        ).fetchone()
        mkt_cap = co_row[0] if co_row else None
        beta = co_row[1] if co_row else None

        # WACC
        wacc = None
        coe = None
        cod = None
        d_e = None
        if beta is not None and mkt_cap and mkt_cap > 0:
            coe = risk_free + (beta * erp)
            total_debt = latest.get("total_debt") or 0
            ie = latest.get("interest_expense") or 0
            eff_tax_latest = 0.21
            ni_l = latest.get("net_income")
            tax_l = latest.get("income_tax_expense")
            if ni_l is not None and tax_l is not None and (ni_l + tax_l) != 0:
                eff_tax_latest = max(0, tax_l / (ni_l + tax_l))

            cod = (_safe_div(ie, total_debt) or 0) * (1 - eff_tax_latest) if total_debt > 0 else 0
            e_val = mkt_cap
            d_val = total_debt
            total_cap = e_val + d_val
            if total_cap > 0:
                wacc = (e_val / total_cap) * coe + (d_val / total_cap) * cod
            d_e = _safe_div(d_val, e_val)

        # Economic profit
        ic_latest = invested_capitals[-1] if invested_capitals else None
        ep = None
        ep_spread = None
        if ic_latest and ic_latest > 0 and roic_current is not None and wacc is not None:
            ep_spread = roic_current - wacc
            ep = ic_latest * ep_spread

        # FCF yield
        fcf_yield = _safe_div(latest.get("free_cash_flow"), mkt_cap)

        # EV / IC
        ev = None
        ev_ic = None
        if mkt_cap:
            ev = mkt_cap + (latest.get("total_debt") or 0) - (latest.get("cash_and_equivalents") or 0)
            ev_ic = _safe_div(ev, ic_latest) if ic_latest and ic_latest > 0 else None

        # PEG
        peg = None
        if latest.get("net_income") and latest["net_income"] > 0 and mkt_cap and rev_cagr and rev_cagr > 0:
            pe = mkt_cap / latest["net_income"]
            peg = pe / (rev_cagr * 100)

        # Reinvestment rate
        reinvest = None
        nopat_latest = None
        if latest.get("operating_income") is not None:
            eff_t = 0.21
            ni_x = latest.get("net_income")
            tax_x = latest.get("income_tax_expense")
            if ni_x is not None and tax_x is not None and (ni_x + tax_x) != 0:
                eff_t = max(0, tax_x / (ni_x + tax_x))
            nopat_latest = latest["operating_income"] * (1 - eff_t)
            if nopat_latest and nopat_latest != 0 and latest.get("free_cash_flow") is not None:
                reinvest = 1 - (latest["free_cash_flow"] / nopat_latest)

        # MC / Pre-tax Income
        pretax_income = None
        ni_for_ptx = latest.get("net_income")
        tax_for_ptx = latest.get("income_tax_expense")
        if ni_for_ptx is not None and tax_for_ptx is not None:
            pretax_income = ni_for_ptx + tax_for_ptx
        mc_to_pretax = _safe_div(mkt_cap, pretax_income) if pretax_income and pretax_income > 0 else None

        # Hidden gem score
        gem_score = 0.0
        # Will adjust after industry benchmarks are computed — for now use raw metrics
        if roic_current and roic_current > 0.10:
            gem_score += min(25, (roic_current - 0.05) / 0.20 * 25)
        if stability_score >= 7:
            gem_score += 20
        if ep is not None and ep > 0:
            gem_score += 20
        if fcf_yield is not None and fcf_yield > 0.05:
            gem_score += 15
        # Low institutional ownership
        inst_row = db.execute(
            text("""SELECT institutional_ownership_pct FROM screener_financials
                    WHERE symbol = :s AND institutional_ownership_pct IS NOT NULL
                    ORDER BY fiscal_year DESC LIMIT 1"""),
            {"s": sym},
        ).fetchone()
        if inst_row and inst_row[0] is not None and inst_row[0] < 30:
            gem_score += 10
        if rev_cagr is not None and rev_cagr > 0.05:
            gem_score += 10

        is_gem = 1 if gem_score >= 60 else 0

        db.execute(
            text("""INSERT INTO screener_mckinsey_metrics
                    (symbol, roic_current, roic_5yr_avg, roic_5yr_stdev, roic_stability_score, roic_vs_industry,
                     revenue_cagr_5yr, operating_margin_current, operating_margin_5yr_avg,
                     wacc_estimated, cost_of_equity, cost_of_debt, debt_to_equity,
                     economic_profit, ep_spread, ev_to_invested_capital, free_cash_flow_yield,
                     peg_ratio, reinvestment_rate, is_hidden_gem, gem_score, mc_to_pretax_income, computed_at)
                    VALUES (:sym, :rc, :ra, :rs, :rss, 'AVERAGE',
                            :rcagr, :omc, :oma,
                            :wacc, :coe, :cod, :de,
                            :ep, :eps, :evic, :fcfy,
                            :peg, :rr, :gem, :gs, :mcpt, CURRENT_TIMESTAMP)
                    ON CONFLICT(symbol) DO UPDATE SET
                        roic_current=:rc, roic_5yr_avg=:ra, roic_5yr_stdev=:rs, roic_stability_score=:rss,
                        revenue_cagr_5yr=:rcagr, operating_margin_current=:omc, operating_margin_5yr_avg=:oma,
                        wacc_estimated=:wacc, cost_of_equity=:coe, cost_of_debt=:cod, debt_to_equity=:de,
                        economic_profit=:ep, ep_spread=:eps, ev_to_invested_capital=:evic,
                        free_cash_flow_yield=:fcfy, peg_ratio=:peg, reinvestment_rate=:rr,
                        is_hidden_gem=:gem, gem_score=:gs, mc_to_pretax_income=:mcpt, computed_at=CURRENT_TIMESTAMP"""),
            {
                "sym": sym,
                "rc": roic_current, "ra": roic_avg, "rs": roic_stdev, "rss": stability_score,
                "rcagr": rev_cagr, "omc": op_margin_current, "oma": op_margin_avg,
                "wacc": wacc, "coe": coe, "cod": cod, "de": d_e,
                "ep": ep, "eps": ep_spread, "evic": ev_ic, "fcfy": fcf_yield,
                "peg": peg, "rr": reinvest, "gem": is_gem, "gs": round(gem_score, 1),
                "mcpt": mc_to_pretax,
            },
        )
        computed += 1

    # Compute industry benchmarks
    db.execute(text("DELETE FROM screener_industry_benchmarks"))
    db.execute(
        text("""INSERT INTO screener_industry_benchmarks
                (industry, sector, avg_roic, median_roic, avg_operating_margin, avg_revenue_growth, avg_wacc, company_count)
                SELECT c.industry, c.sector,
                       AVG(m.roic_current), AVG(m.roic_current),
                       AVG(m.operating_margin_current), AVG(m.revenue_cagr_5yr), AVG(m.wacc_estimated),
                       COUNT(*)
                FROM screener_mckinsey_metrics m
                JOIN screener_companies c ON c.symbol = m.symbol
                WHERE c.industry IS NOT NULL
                GROUP BY c.industry"""),
    )

    # Update roic_vs_industry
    db.execute(
        text("""UPDATE screener_mckinsey_metrics SET roic_vs_industry =
                CASE
                    WHEN roic_current > (SELECT avg_roic + 0.02 FROM screener_industry_benchmarks b
                         JOIN screener_companies c ON c.industry = b.industry
                         WHERE c.symbol = screener_mckinsey_metrics.symbol LIMIT 1) THEN 'ABOVE'
                    WHEN roic_current < (SELECT avg_roic - 0.02 FROM screener_industry_benchmarks b
                         JOIN screener_companies c ON c.industry = b.industry
                         WHERE c.symbol = screener_mckinsey_metrics.symbol LIMIT 1) THEN 'BELOW'
                    ELSE 'AVERAGE'
                END
                WHERE roic_current IS NOT NULL"""),
    )

    # Recompute gem scores with industry context
    above_rows = db.execute(
        text("SELECT symbol FROM screener_mckinsey_metrics WHERE roic_vs_industry = 'ABOVE'")
    ).fetchall()
    for r in above_rows:
        db.execute(
            text("""UPDATE screener_mckinsey_metrics
                    SET gem_score = MIN(100, gem_score + 10),
                        is_hidden_gem = CASE WHEN gem_score + 10 >= 60 THEN 1 ELSE is_hidden_gem END
                    WHERE symbol = :s"""),
            {"s": r[0]},
        )

    db.commit()
    gems_count = db.execute(text("SELECT COUNT(*) FROM screener_mckinsey_metrics WHERE is_hidden_gem = 1")).fetchone()[0]
    return {"computed": computed, "hidden_gems_found": gems_count}

# ---------------------------------------------------------------------------
# Query endpoints
# ---------------------------------------------------------------------------

@router.get("/companies")
def list_companies(
    search: Optional[str] = None,
    cap: Optional[str] = None,
    sector: Optional[str] = None,
    industry: Optional[str] = None,
    min_roic: Optional[float] = None,
    max_pe: Optional[float] = None,
    min_stability: Optional[int] = None,
    min_ep_spread: Optional[float] = None,
    max_mc_pretax: Optional[float] = None,
    gems_only: bool = False,
    sort_by: str = "market_cap",
    order: str = "desc",
    page: int = 1,
    per_page: int = 50,
    db: Session = Depends(get_db),
):
    where = ["1=1"]
    params: dict = {}

    # Text search on ticker or company name
    if search:
        where.append("(c.symbol LIKE :search OR c.company_name LIKE :search)")
        params["search"] = f"%{search}%"
    if cap:
        cap_list = [c.strip() for c in cap.split(",")]
        if len(cap_list) == 1:
            where.append("c.cap_category = :cap")
            params["cap"] = cap_list[0]
        else:
            placeholders = ", ".join(f":cap{i}" for i in range(len(cap_list)))
            where.append(f"c.cap_category IN ({placeholders})")
            for i, c in enumerate(cap_list):
                params[f"cap{i}"] = c
    if sector:
        where.append("c.sector = :sector")
        params["sector"] = sector
    if industry:
        where.append("c.industry = :industry")
        params["industry"] = industry
    if min_roic is not None:
        where.append("m.roic_current >= :min_roic")
        params["min_roic"] = min_roic / 100
    if max_pe is not None:
        where.append("c.pe_ratio IS NOT NULL AND c.pe_ratio > 0 AND c.pe_ratio <= :max_pe")
        params["max_pe"] = max_pe
    if min_stability is not None:
        where.append("m.roic_stability_score >= :min_stab")
        params["min_stab"] = min_stability
    if min_ep_spread is not None:
        where.append("m.ep_spread >= :min_ep_spread")
        params["min_ep_spread"] = min_ep_spread / 100
    if max_mc_pretax is not None:
        where.append("m.mc_to_pretax_income IS NOT NULL AND m.mc_to_pretax_income > 0 AND m.mc_to_pretax_income <= :max_mc_pretax")
        params["max_mc_pretax"] = max_mc_pretax
    if gems_only:
        where.append("m.is_hidden_gem = 1")

    sort_map = {
        "symbol": "c.symbol", "company_name": "c.company_name",
        "market_cap": "c.market_cap", "cap_category": "c.cap_category",
        "pe_ratio": "c.pe_ratio", "last_price": "c.last_price",
        "roic_current": "m.roic_current", "roic_5yr_avg": "m.roic_5yr_avg",
        "roic_stability_score": "m.roic_stability_score",
        "ep_spread": "m.ep_spread", "revenue_cagr_5yr": "m.revenue_cagr_5yr",
        "free_cash_flow_yield": "m.free_cash_flow_yield", "gem_score": "m.gem_score",
        "mc_to_pretax_income": "m.mc_to_pretax_income", "wacc_estimated": "m.wacc_estimated",
    }
    sort_col = sort_map.get(sort_by, "c.market_cap")
    order_dir = "DESC" if order.lower() == "desc" else "ASC"

    where_sql = " AND ".join(where)

    count_row = db.execute(
        text(f"""SELECT COUNT(*) FROM screener_companies c
                 LEFT JOIN screener_mckinsey_metrics m ON c.symbol = m.symbol
                 WHERE {where_sql}"""),
        params,
    ).fetchone()
    total = count_row[0]

    params["lim"] = per_page
    params["off"] = (page - 1) * per_page
    rows = db.execute(
        text(f"""SELECT c.symbol, c.company_name, c.sector, c.industry, c.market_cap, c.cap_category,
                        m.roic_current, m.roic_5yr_avg, m.roic_stability_score, m.roic_vs_industry,
                        m.ep_spread, m.revenue_cagr_5yr, m.free_cash_flow_yield, m.gem_score, m.is_hidden_gem,
                        m.wacc_estimated, m.economic_profit, m.operating_margin_current, m.peg_ratio,
                        c.pe_ratio, c.last_price, m.mc_to_pretax_income
                 FROM screener_companies c
                 LEFT JOIN screener_mckinsey_metrics m ON c.symbol = m.symbol
                 WHERE {where_sql}
                 ORDER BY {sort_col} {order_dir} NULLS LAST
                 LIMIT :lim OFFSET :off"""),
        params,
    ).fetchall()

    companies = []
    for r in rows:
        companies.append({
            "symbol": r[0], "company_name": r[1], "sector": r[2], "industry": r[3],
            "market_cap": r[4], "cap_category": r[5],
            "roic_current": r[6], "roic_5yr_avg": r[7], "roic_stability_score": r[8],
            "roic_vs_industry": r[9], "ep_spread": r[10], "revenue_cagr_5yr": r[11],
            "free_cash_flow_yield": r[12], "gem_score": r[13], "is_hidden_gem": bool(r[14]) if r[14] is not None else False,
            "wacc_estimated": r[15], "economic_profit": r[16],
            "operating_margin_current": r[17], "peg_ratio": r[18],
            "pe_ratio": r[19], "last_price": r[20], "mc_to_pretax_income": r[21],
        })

    return {"total": total, "page": page, "per_page": per_page, "companies": companies}

@router.get("/companies/{symbol}/detail")
def company_detail(symbol: str, db: Session = Depends(get_db)):
    sym = symbol.upper()
    co = db.execute(
        text("SELECT * FROM screener_companies WHERE symbol = :s"), {"s": sym}
    ).fetchone()
    if not co:
        raise HTTPException(status_code=404, detail="Company not found in screener cache")

    co_dict = dict(co._mapping)

    metrics = db.execute(
        text("SELECT * FROM screener_mckinsey_metrics WHERE symbol = :s"), {"s": sym}
    ).fetchone()
    metrics_dict = dict(metrics._mapping) if metrics else {}

    fin_rows = db.execute(
        text("SELECT * FROM screener_financials WHERE symbol = :s ORDER BY fiscal_year ASC"), {"s": sym}
    ).fetchall()
    financials = [dict(r._mapping) for r in fin_rows]

    ma_data = _get_200w_ma_stats(sym)

    has_xbrl = db.execute(
        text("SELECT 1 FROM screener_xbrl_facts WHERE symbol = :s"), {"s": sym}
    ).fetchone() is not None

    return {
        "company": co_dict, "metrics": metrics_dict, "financials": financials,
        "ma_200w": ma_data, "has_edgar_xbrl": has_xbrl,
    }

@router.get("/industries")
def list_industries(db: Session = Depends(get_db)):
    rows = db.execute(
        text("""SELECT sector, industry, COUNT(*) as cnt
                FROM screener_companies
                WHERE industry IS NOT NULL
                GROUP BY sector, industry
                ORDER BY sector, industry"""),
    ).fetchall()
    return [{"sector": r[0], "industry": r[1], "count": r[2]} for r in rows]

@router.get("/benchmarks")
def list_benchmarks(db: Session = Depends(get_db)):
    rows = db.execute(
        text("SELECT * FROM screener_industry_benchmarks ORDER BY avg_roic DESC"),
    ).fetchall()
    return [dict(r._mapping) for r in rows]

@router.get("/hidden-gems")
def hidden_gems(db: Session = Depends(get_db)):
    rows = db.execute(
        text("""SELECT c.symbol, c.company_name, c.sector, c.industry, c.market_cap, c.cap_category,
                       m.roic_current, m.roic_5yr_avg, m.roic_stability_score, m.ep_spread,
                       m.revenue_cagr_5yr, m.free_cash_flow_yield, m.gem_score
                FROM screener_mckinsey_metrics m
                JOIN screener_companies c ON c.symbol = m.symbol
                WHERE m.is_hidden_gem = 1
                ORDER BY m.gem_score DESC"""),
    ).fetchall()
    return [{
        "symbol": r[0], "company_name": r[1], "sector": r[2], "industry": r[3],
        "market_cap": r[4], "cap_category": r[5],
        "roic_current": r[6], "roic_5yr_avg": r[7], "roic_stability_score": r[8],
        "ep_spread": r[9], "revenue_cagr_5yr": r[10], "free_cash_flow_yield": r[11],
        "gem_score": r[12],
    } for r in rows]

@router.get("/api-usage")
def api_usage(db: Session = Depends(get_db)):
    row = db.execute(
        text("SELECT COALESCE(SUM(api_calls_used), 0) FROM screener_fetch_log WHERE date(created_at) = date('now')"),
    ).fetchone()
    used = row[0] if row else 0
    return {"calls_used_today": used, "daily_limit": "unlimited", "remaining": "unlimited", "source": "yfinance"}

@router.get("/api-status")
def api_status(db: Session = Depends(get_db)):
    """Comprehensive API rate limit and usage dashboard."""
    now = datetime.utcnow()
    today = now.strftime("%Y-%m-%d")

    # Calls by source today
    yf_calls = db.execute(
        text("SELECT COALESCE(SUM(api_calls_used), 0) FROM screener_fetch_log WHERE date(created_at) = date('now') AND fetch_type IN ('FINANCIALS', 'SCREENER')"),
    ).fetchone()[0]
    edgar_calls = db.execute(
        text("SELECT COALESCE(SUM(api_calls_used), 0) FROM screener_fetch_log WHERE date(created_at) = date('now') AND fetch_type = 'EDGAR_XBRL'"),
    ).fetchone()[0]

    # Calls by hour (last 24h)
    hourly = db.execute(
        text("""SELECT strftime('%H', created_at) as hour, COUNT(*) as cnt, SUM(api_calls_used) as calls
                FROM screener_fetch_log WHERE created_at >= datetime('now', '-24 hours')
                GROUP BY hour ORDER BY hour"""),
    ).fetchall()
    hourly_data = [{"hour": r[0], "requests": r[1], "api_calls": r[2]} for r in hourly]

    # Success/error/rate-limit breakdown today
    status_breakdown = db.execute(
        text("""SELECT status, COUNT(*) as cnt FROM screener_fetch_log
                WHERE date(created_at) = date('now') GROUP BY status"""),
    ).fetchall()
    statuses = {r[0]: r[1] for r in status_breakdown}

    # Companies fetched vs total
    total_companies = db.execute(text("SELECT COUNT(*) FROM screener_companies")).fetchone()[0]
    fetched_companies = db.execute(text("SELECT COUNT(DISTINCT symbol) FROM screener_financials")).fetchone()[0]
    with_metrics = db.execute(text("SELECT COUNT(*) FROM screener_mckinsey_metrics")).fetchone()[0]

    # Recent errors
    recent_errors = db.execute(
        text("""SELECT created_at, fetch_type, symbol, status, error_message
                FROM screener_fetch_log WHERE status IN ('ERROR', 'RATE_LIMITED')
                ORDER BY created_at DESC LIMIT 20"""),
    ).fetchall()
    errors_list = [{"time": str(r[0]), "type": r[1], "symbol": r[2], "status": r[3], "error": r[4]} for r in recent_errors]

    # Rate limit state
    cooldown = _check_rate_limit()

    # Last fetch times
    last_scan = db.execute(
        text("SELECT MAX(created_at) FROM screener_fetch_log WHERE fetch_type = 'SCREENER'"),
    ).fetchone()[0]
    last_financial = db.execute(
        text("SELECT MAX(created_at) FROM screener_fetch_log WHERE fetch_type = 'FINANCIALS'"),
    ).fetchone()[0]

    return {
        "sources": [
            {
                "name": "yfinance",
                "description": "Yahoo Finance (company data, financials, prices)",
                "calls_today": yf_calls,
                "daily_limit": None,  # no hard limit, but can get soft-throttled
                "rate_limit_type": "soft",
                "rate_limit_note": "~2000/hour recommended, auto-throttles on 429",
                "status": "paused" if cooldown > 0 else "active",
                "cooldown_seconds": int(cooldown),
            },
            {
                "name": "SEC EDGAR",
                "description": "SEC EDGAR XBRL (filings, shares outstanding)",
                "calls_today": edgar_calls,
                "daily_limit": None,
                "rate_limit_type": "10 req/sec",
                "rate_limit_note": "Max 10 requests/sec per SEC fair access policy",
                "status": "active",
                "cooldown_seconds": 0,
            },
        ],
        "totals": {
            "calls_today": yf_calls + edgar_calls,
            "success": statuses.get("SUCCESS", 0),
            "errors": statuses.get("ERROR", 0) + statuses.get("NOT_FOUND", 0),
            "rate_limited": statuses.get("RATE_LIMITED", 0),
            "partial": statuses.get("PARTIAL", 0),
        },
        "coverage": {
            "total_companies": total_companies,
            "with_financials": fetched_companies,
            "with_metrics": with_metrics,
            "pct_complete": round(fetched_companies / total_companies * 100, 1) if total_companies > 0 else 0,
        },
        "hourly_data": hourly_data,
        "recent_errors": errors_list,
        "rate_limit": {
            "is_limited": cooldown > 0,
            "cooldown_seconds": int(cooldown),
            "consecutive_errors": _rate_limit_state["consecutive_errors"],
            "total_rate_limits_session": _rate_limit_state["total_rate_limits"],
        },
        "last_scan": last_scan,
        "last_financial_fetch": last_financial,
    }

# ---------------------------------------------------------------------------
# Excel export
# ---------------------------------------------------------------------------

HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
HEADER_FILL = PatternFill(start_color="1B3A5C", end_color="1B3A5C", fill_type="solid")
HEADER_ALIGN = Alignment(horizontal="center", wrap_text=True)
PCT_FMT = '0.00%'
USD_FMT = '#,##0'
USD_DEC_FMT = '#,##0.00'

def _style_header(ws, col_count: int):
    for col in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGN
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(col_count)}{ws.max_row}"

def _auto_width(ws):
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = str(cell.value) if cell.value is not None else ""
            max_len = max(max_len, len(val))
        ws.column_dimensions[col_letter].width = min(max_len + 3, 30)

def _trunc(name: str, max_len: int = 31) -> str:
    """Excel sheet names limited to 31 chars."""
    return name[:max_len]

SECTION_FONT = Font(bold=True, size=12, color="1B3A5C")
TITLE_FONT = Font(bold=True, size=13, color="1B3A5C")

def _header_row(ws, row: int, count: int):
    for col in range(1, count + 1):
        c = ws.cell(row, col)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
        c.alignment = HEADER_ALIGN

def _company_title(ws, sym, name, subtitle):
    ws.append([f"{sym} — {name}", None, subtitle])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
    ws.cell(1, 1).font = TITLE_FONT
    ws.append([])

# FMP income statement GAAP line items in display order
_INCOME_LINES = [
    ("revenue", "Revenue"),
    ("costOfRevenue", "Cost of Revenue"),
    ("grossProfit", "Gross Profit"),
    ("researchAndDevelopmentExpenses", "Research & Development"),
    ("generalAndAdministrativeExpenses", "General & Administrative"),
    ("sellingAndMarketingExpenses", "Selling & Marketing"),
    ("sellingGeneralAndAdministrativeExpenses", "SG&A"),
    ("otherExpenses", "Other Expenses"),
    ("operatingExpenses", "Total Operating Expenses"),
    ("costAndExpenses", "Total Costs & Expenses"),
    ("operatingIncome", "Operating Income"),
    ("interestIncome", "Interest Income"),
    ("interestExpense", "Interest Expense"),
    ("totalOtherIncomeExpensesNet", "Other Income/Expense (Net)"),
    ("incomeBeforeTax", "Income Before Tax"),
    ("incomeTaxExpense", "Income Tax Expense"),
    ("netIncome", "Net Income"),
    ("eps", "EPS (Basic)"),
    ("epsdiluted", "EPS (Diluted)"),
    ("weightedAverageShsOut", "Shares Outstanding"),
    ("weightedAverageShsOutDil", "Diluted Shares Outstanding"),
    ("ebitda", "EBITDA"),
    ("ebitdaratio", "EBITDA Margin"),
    ("grossProfitRatio", "Gross Margin"),
    ("operatingIncomeRatio", "Operating Margin"),
    ("netIncomeRatio", "Net Margin"),
    ("depreciationAndAmortization", "Depreciation & Amortization"),
]

_BALANCE_LINES = [
    ("cashAndCashEquivalents", "Cash & Cash Equivalents"),
    ("shortTermInvestments", "Short-Term Investments"),
    ("cashAndShortTermInvestments", "Cash & Short-Term Investments"),
    ("netReceivables", "Net Receivables"),
    ("inventory", "Inventory"),
    ("otherCurrentAssets", "Other Current Assets"),
    ("totalCurrentAssets", "Total Current Assets"),
    ("propertyPlantEquipmentNet", "Property, Plant & Equipment (Net)"),
    ("goodwill", "Goodwill"),
    ("intangibleAssets", "Intangible Assets"),
    ("goodwillAndIntangibleAssets", "Goodwill & Intangibles"),
    ("longTermInvestments", "Long-Term Investments"),
    ("taxAssets", "Tax Assets"),
    ("otherNonCurrentAssets", "Other Non-Current Assets"),
    ("totalNonCurrentAssets", "Total Non-Current Assets"),
    ("otherAssets", "Other Assets"),
    ("totalAssets", "Total Assets"),
    ("accountPayables", "Accounts Payable"),
    ("shortTermDebt", "Short-Term Debt"),
    ("taxPayables", "Tax Payables"),
    ("deferredRevenue", "Deferred Revenue"),
    ("otherCurrentLiabilities", "Other Current Liabilities"),
    ("totalCurrentLiabilities", "Total Current Liabilities"),
    ("longTermDebt", "Long-Term Debt"),
    ("deferredRevenueNonCurrent", "Deferred Revenue (Non-Current)"),
    ("deferredTaxLiabilitiesNonCurrent", "Deferred Tax Liabilities"),
    ("otherNonCurrentLiabilities", "Other Non-Current Liabilities"),
    ("totalNonCurrentLiabilities", "Total Non-Current Liabilities"),
    ("otherLiabilities", "Other Liabilities"),
    ("capitalLeaseObligations", "Capital Lease Obligations"),
    ("totalLiabilities", "Total Liabilities"),
    ("preferredStock", "Preferred Stock"),
    ("commonStock", "Common Stock"),
    ("retainedEarnings", "Retained Earnings"),
    ("accumulatedOtherComprehensiveIncomeLoss", "Accumulated OCI"),
    ("othertotalStockholdersEquity", "Other Stockholders' Equity"),
    ("totalStockholdersEquity", "Total Stockholders' Equity"),
    ("totalLiabilitiesAndStockholdersEquity", "Total Liabilities & Equity"),
    ("minorityInterest", "Minority Interest"),
    ("totalEquity", "Total Equity"),
    ("totalLiabilitiesAndTotalEquity", "Total Liabilities & Total Equity"),
    ("totalInvestments", "Total Investments"),
    ("totalDebt", "Total Debt"),
    ("netDebt", "Net Debt"),
]

_CASHFLOW_LINES = [
    ("netIncome", "Net Income"),
    ("depreciationAndAmortization", "Depreciation & Amortization"),
    ("deferredIncomeTax", "Deferred Income Tax"),
    ("stockBasedCompensation", "Stock-Based Compensation"),
    ("changeInWorkingCapital", "Change in Working Capital"),
    ("accountsReceivables", "Accounts Receivable"),
    ("inventory", "Inventory"),
    ("accountsPayables", "Accounts Payable"),
    ("otherWorkingCapital", "Other Working Capital"),
    ("otherNonCashItems", "Other Non-Cash Items"),
    ("netCashProvidedByOperatingActivities", "Net Cash from Operations"),
    ("investmentsInPropertyPlantAndEquipment", "Capital Expenditures"),
    ("acquisitionsNet", "Acquisitions (Net)"),
    ("purchasesOfInvestments", "Purchases of Investments"),
    ("salesMaturitiesOfInvestments", "Sales of Investments"),
    ("otherInvestingActivites", "Other Investing Activities"),
    ("netCashUsedForInvestingActivites", "Net Cash from Investing"),
    ("debtRepayment", "Debt Repayment"),
    ("commonStockIssued", "Common Stock Issued"),
    ("commonStockRepurchased", "Common Stock Repurchased"),
    ("dividendsPaid", "Dividends Paid"),
    ("otherFinancingActivites", "Other Financing Activities"),
    ("netCashUsedProvidedByFinancingActivities", "Net Cash from Financing"),
    ("effectOfForexChangesOnCash", "Effect of Forex on Cash"),
    ("netChangeInCash", "Net Change in Cash"),
    ("cashAtEndOfPeriod", "Cash at End of Period"),
    ("cashAtBeginningOfPeriod", "Cash at Beginning of Period"),
    ("operatingCashFlow", "Operating Cash Flow"),
    ("capitalExpenditure", "Capital Expenditure"),
    ("freeCashFlow", "Free Cash Flow"),
]

def _build_gaap_sheet(wb, sym, name, db, sheet_suffix, line_defs, json_col):
    """Build a full GAAP statement sheet from raw JSON or fall back to line_defs with stored data."""
    ws = wb.create_sheet(_trunc(f"{sym} {sheet_suffix}"))
    _company_title(ws, sym, name, f"{sheet_suffix} (5-Year)")

    fins = db.execute(
        text(f"SELECT fiscal_year, {json_col} FROM screener_financials WHERE symbol = :s ORDER BY fiscal_year ASC"),
        {"s": sym},
    ).fetchall()

    years = [f[0] for f in fins]
    raw_data = []
    for f in fins:
        if f[1]:
            try:
                raw_data.append(json.loads(f[1]))
            except (json.JSONDecodeError, TypeError):
                raw_data.append({})
        else:
            raw_data.append({})

    # Build header row: Line Item | Year1 | Year2 | ...
    ws.append(["Line Item"] + [str(y) for y in years])
    _header_row(ws, 3, 1 + len(years))
    ws.freeze_panes = "B4"

    pct_keys = {"grossProfitRatio", "operatingIncomeRatio", "netIncomeRatio", "ebitdaratio"}

    for key, label in line_defs:
        values = [d.get(key) for d in raw_data]
        if all(v is None for v in values):
            continue  # skip empty lines
        ws.append([label] + values)
        # Format
        for col_idx in range(2, 2 + len(years)):
            cell = ws.cell(ws.max_row, col_idx)
            if cell.value is not None:
                if key in pct_keys:
                    cell.number_format = PCT_FMT
                elif isinstance(cell.value, float) and abs(cell.value) < 100:
                    cell.number_format = USD_DEC_FMT  # EPS-like
                else:
                    cell.number_format = USD_FMT

    # Bold section totals
    total_keys = {"totalAssets", "totalLiabilities", "totalStockholdersEquity",
                  "totalCurrentAssets", "totalCurrentLiabilities", "totalEquity",
                  "netCashProvidedByOperatingActivities", "netCashUsedForInvestingActivites",
                  "netCashUsedProvidedByFinancingActivities", "freeCashFlow",
                  "grossProfit", "operatingIncome", "netIncome", "ebitda"}
    for row in range(4, ws.max_row + 1):
        label_val = ws.cell(row, 1).value or ""
        matching_key = None
        for key, lbl in line_defs:
            if lbl == label_val:
                matching_key = key
                break
        if matching_key in total_keys:
            for col in range(1, 2 + len(years)):
                ws.cell(row, col).font = Font(bold=True)

    ws.column_dimensions["A"].width = 40
    for i in range(len(years)):
        ws.column_dimensions[get_column_letter(i + 2)].width = 18



def _build_business_sheet(wb, sym, name, db):
    """Business overview: description, industry, CEO, employees, website."""
    ws = wb.create_sheet(_trunc(f"{sym} Business"))
    _company_title(ws, sym, name, "Business Overview")

    co = db.execute(text("SELECT * FROM screener_companies WHERE symbol = :s"), {"s": sym}).fetchone()
    co_d = dict(co._mapping) if co else {}

    def _add(label, value):
        ws.append([label, value])

    def _section(title):
        ws.append([])
        ws.append([title])
        ws.cell(ws.max_row, 1).font = SECTION_FONT

    _section("Company Information")
    _add("Legal Name", name)
    _add("Ticker", sym)
    _add("Exchange", co_d.get("exchange"))
    _add("Sector", co_d.get("sector"))
    _add("Industry", co_d.get("industry"))
    _add("CEO", co_d.get("ceo") or "N/A")
    _add("Full-Time Employees", co_d.get("full_time_employees"))
    if co_d.get("full_time_employees"):
        ws.cell(ws.max_row, 2).number_format = '#,##0'
    _add("IPO Date", co_d.get("ipo_date") or "N/A")

    if co_d.get("website"):
        _add("Website", co_d.get("website"))
        cell = ws.cell(ws.max_row, 2)
        cell.hyperlink = co_d["website"]
        cell.font = Font(color="0563C1", underline="single")

    _add("CIK (SEC)", co_d.get("cik") or "N/A")

    _section("Market Data")
    _add("Market Cap", co_d.get("market_cap"))
    ws.cell(ws.max_row, 2).number_format = USD_FMT
    _add("Cap Category", co_d.get("cap_category"))
    _add("Last Price", co_d.get("last_price"))
    if co_d.get("last_price"):
        ws.cell(ws.max_row, 2).number_format = USD_DEC_FMT
    _add("Beta", co_d.get("beta"))
    if co_d.get("beta"):
        ws.cell(ws.max_row, 2).number_format = "0.00"

    _section("Business Description")
    desc = co_d.get("description") or "No description available. Fetch financials to populate."
    # Wrap description into cell
    ws.append([desc])
    ws.merge_cells(start_row=ws.max_row, start_column=1, end_row=ws.max_row, end_column=2)
    ws.cell(ws.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[ws.max_row].height = max(60, len(desc) // 2)

    ws.column_dimensions["A"].width = 25
    ws.column_dimensions["B"].width = 80


def _build_company_ownership_sheet(wb, sym, name, db):
    ws = wb.create_sheet(_trunc(f"{sym} Ownership"))
    _company_title(ws, sym, name, "Ownership History (5-Year)")

    headers = ["Year", "Institutional %", "Insider %", "Shares Outstanding"]
    ws.append(headers)
    _header_row(ws, 3, len(headers))
    ws.freeze_panes = "A4"

    fins = db.execute(
        text("""SELECT fiscal_year, institutional_ownership_pct, insider_ownership_pct, shares_outstanding
                FROM screener_financials WHERE symbol = :s ORDER BY fiscal_year ASC"""),
        {"s": sym},
    ).fetchall()
    for f in fins:
        ws.append(list(f))

    for row_idx in range(4, ws.max_row + 1):
        for col_idx in [2, 3]:
            cell = ws.cell(row=row_idx, column=col_idx)
            if cell.value is not None:
                cell.number_format = '0.00"%"'
        ws.cell(row=row_idx, column=4).number_format = '#,##0'
    _auto_width(ws)


# ===========================================================================
# XBRL concept definitions — Standard GAAP presentation order
# Each tuple: (xbrl_concept, display_label, is_section_header, is_total)
# ===========================================================================

_XBRL_INCOME_CONCEPTS = [
    # ── Revenue ──
    ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue"),
    ("Revenues", "Revenue (Alt)"),
    ("CostOfGoodsAndServicesSold", "Cost of Goods & Services Sold"),
    ("CostOfRevenue", "Cost of Revenue"),
    ("GrossProfit", "Gross Profit"),
    # ── Operating Expenses ──
    ("ResearchAndDevelopmentExpense", "  Research & Development"),
    ("SellingAndMarketingExpense", "  Sales & Marketing"),
    ("GeneralAndAdministrativeExpense", "  General & Administrative"),
    ("SellingGeneralAndAdministrativeExpense", "  Selling, General & Admin"),
    ("DepreciationDepletionAndAmortization", "  Depreciation & Amortization"),
    ("AmortizationOfIntangibleAssets", "  Amortization of Intangibles"),
    ("ShareBasedCompensation", "  Stock-Based Compensation"),
    ("RestructuringCharges", "  Restructuring Charges"),
    ("OtherOperatingIncomeExpenseNet", "  Other Operating Income/Expense"),
    ("OperatingExpenses", "Total Operating Expenses"),
    ("OperatingIncomeLoss", "Operating Income (Loss)"),
    # ── Non-Operating ──
    ("InterestExpense", "  Interest Expense"),
    ("InterestIncomeExpenseNonoperatingNet", "  Interest Income/Expense (Net)"),
    ("NonoperatingIncomeExpense", "  Non-Operating Income/Expense"),
    # ── Bottom Line ──
    ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", "Income Before Income Tax"),
    ("IncomeTaxExpenseBenefit", "Income Tax Expense (Benefit)"),
    ("NetIncomeLoss", "Net Income (Loss)"),
    ("ComprehensiveIncomeNetOfTax", "Comprehensive Income (Loss)"),
    # ── Per Share ──
    ("EarningsPerShareBasic", "Earnings Per Share (Basic)"),
    ("EarningsPerShareDiluted", "Earnings Per Share (Diluted)"),
    ("WeightedAverageNumberOfShareOutstandingBasic", "Weighted Avg Shares (Basic)"),
    ("WeightedAverageNumberOfDilutedSharesOutstanding", "Weighted Avg Shares (Diluted)"),
]

_XBRL_BALANCE_CONCEPTS = [
    # ── ASSETS ──
    # Current Assets
    ("CashAndCashEquivalentsAtCarryingValue", "  Cash & Cash Equivalents"),
    ("ShortTermInvestments", "  Short-Term Investments"),
    ("CashCashEquivalentsAndShortTermInvestments", "  Cash & Short-Term Investments"),
    ("AccountsReceivableNetCurrent", "  Accounts Receivable (Net)"),
    ("InventoryNet", "  Inventories"),
    ("PrepaidExpenseAndOtherAssetsCurrent", "  Prepaid Expenses & Other Current"),
    ("AssetsCurrent", "Total Current Assets"),
    # Non-Current Assets
    ("PropertyPlantAndEquipmentNet", "  Property, Plant & Equipment (Net)"),
    ("OperatingLeaseRightOfUseAsset", "  Operating Lease ROU Assets"),
    ("Goodwill", "  Goodwill"),
    ("IntangibleAssetsNetExcludingGoodwill", "  Intangible Assets (excl Goodwill)"),
    ("DeferredIncomeTaxAssetsNet", "  Deferred Tax Assets"),
    ("OtherAssetsNoncurrent", "  Other Non-Current Assets"),
    ("AssetsNoncurrent", "Total Non-Current Assets"),
    ("Assets", "TOTAL ASSETS"),
    # ── LIABILITIES ──
    # Current Liabilities
    ("AccountsPayableCurrent", "  Accounts Payable"),
    ("AccruedLiabilitiesCurrent", "  Accrued Liabilities"),
    ("DeferredRevenueCurrent", "  Deferred Revenue (Current)"),
    ("ShortTermBorrowings", "  Short-Term Borrowings"),
    ("LongTermDebtCurrent", "  Current Portion of Long-Term Debt"),
    ("OperatingLeaseLiabilityCurrent", "  Operating Lease Liability (Current)"),
    ("LiabilitiesCurrent", "Total Current Liabilities"),
    # Non-Current Liabilities
    ("LongTermDebtNoncurrent", "  Long-Term Debt"),
    ("OperatingLeaseLiabilityNoncurrent", "  Operating Lease Liability (Non-Current)"),
    ("DeferredRevenueNoncurrent", "  Deferred Revenue (Non-Current)"),
    ("DeferredIncomeTaxLiabilitiesNet", "  Deferred Tax Liabilities"),
    ("OtherLiabilitiesNoncurrent", "  Other Non-Current Liabilities"),
    ("LiabilitiesNoncurrent", "Total Non-Current Liabilities"),
    ("Liabilities", "TOTAL LIABILITIES"),
    # ── STOCKHOLDERS' EQUITY ──
    ("CommonStockValue", "  Common Stock"),
    ("AdditionalPaidInCapitalCommonStock", "  Additional Paid-In Capital"),
    ("RetainedEarningsAccumulatedDeficit", "  Retained Earnings (Deficit)"),
    ("AccumulatedOtherComprehensiveIncomeLossNetOfTax", "  Accumulated Other Comprehensive Income"),
    ("TreasuryStockValue", "  Treasury Stock"),
    ("StockholdersEquity", "Total Stockholders' Equity"),
    ("MinorityInterest", "  Minority Interest"),
    ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "Total Equity"),
    ("LiabilitiesAndStockholdersEquity", "TOTAL LIABILITIES & EQUITY"),
    # ── Supplemental ──
    ("CommonStockSharesOutstanding", "Shares Outstanding"),
    ("CommonStockSharesAuthorized", "Shares Authorized"),
    ("LongTermDebt", "Total Debt (Long-Term)"),
]

_XBRL_CASHFLOW_CONCEPTS = [
    # ── OPERATING ACTIVITIES ──
    ("NetIncomeLoss", "  Net Income (Loss)"),
    ("DepreciationDepletionAndAmortization", "  Depreciation & Amortization"),
    ("ShareBasedCompensation", "  Stock-Based Compensation"),
    ("DeferredIncomeTaxExpenseBenefit", "  Deferred Income Tax"),
    ("IncreaseDecreaseInAccountsReceivable", "  (Increase)/Decrease in Receivables"),
    ("IncreaseDecreaseInInventories", "  (Increase)/Decrease in Inventories"),
    ("IncreaseDecreaseInAccountsPayable", "  Increase/(Decrease) in Payables"),
    ("IncreaseDecreaseInAccruedLiabilities", "  Change in Accrued Liabilities"),
    ("IncreaseDecreaseInDeferredRevenue", "  Change in Deferred Revenue"),
    ("IncreaseDecreaseInOperatingCapital", "  Change in Working Capital"),
    ("OtherNoncashIncomeExpense", "  Other Non-Cash Items"),
    ("NetCashProvidedByUsedInOperatingActivities", "Net Cash from Operating Activities"),
    # ── INVESTING ACTIVITIES ──
    ("PaymentsToAcquirePropertyPlantAndEquipment", "  Capital Expenditures"),
    ("PaymentsToAcquireBusinessesNetOfCashAcquired", "  Acquisitions (Net of Cash)"),
    ("PaymentsToAcquireInvestments", "  Purchases of Investments"),
    ("ProceedsFromSaleOfInvestments", "  Proceeds from Sale of Investments"),
    ("ProceedsFromSaleOfPropertyPlantAndEquipment", "  Proceeds from Sale of PP&E"),
    ("NetCashProvidedByUsedInInvestingActivities", "Net Cash from Investing Activities"),
    # ── FINANCING ACTIVITIES ──
    ("ProceedsFromIssuanceOfLongTermDebt", "  Proceeds from Debt Issuance"),
    ("RepaymentsOfLongTermDebt", "  Repayment of Long-Term Debt"),
    ("ProceedsFromStockOptionsExercised", "  Proceeds from Stock Options"),
    ("PaymentsForRepurchaseOfCommonStock", "  Share Repurchases"),
    ("PaymentsOfDividendsCommonStock", "  Dividends Paid"),
    ("PaymentsOfDividends", "  Dividends Paid (Alt)"),
    ("NetCashProvidedByUsedInFinancingActivities", "Net Cash from Financing Activities"),
    # ── Reconciliation ──
    ("EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Effect of FX on Cash"),
    ("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect", "Net Change in Cash"),
]


def _build_xbrl_statement_sheet(wb, sym, name, xbrl_facts, sheet_suffix, concept_list):
    """Build a financial statement sheet from SEC EDGAR XBRL data."""
    ws = wb.create_sheet(_trunc(f"{sym} {sheet_suffix}"))
    _company_title(ws, sym, name, f"{sheet_suffix} — SEC EDGAR XBRL (5-Year)")

    # Collect all available years from 10-K filings
    all_years = set()
    ns = xbrl_facts.get("us-gaap", {})
    for concept, label in concept_list:
        concept_data = ns.get(concept, {})
        for unit_type, vals in concept_data.get("units", {}).items():
            for v in vals:
                if v.get("form") == "10-K" and v.get("frame", "").startswith("CY"):
                    yr = v.get("end", "")[:4]
                    if yr.isdigit():
                        all_years.add(int(yr))

    years = sorted(all_years, reverse=False)[-5:]  # Last 5 years

    if not years:
        ws.append(["No XBRL data available for this company"])
        return

    # Header row
    ws.append(["Line Item (XBRL)"] + [str(y) for y in years])
    _header_row(ws, 3, 1 + len(years))
    ws.freeze_panes = "B4"

    eps_concepts = {"EarningsPerShareBasic", "EarningsPerShareDiluted"}
    share_concepts = {"WeightedAverageNumberOfShareOutstandingBasic", "WeightedAverageNumberOfDilutedSharesOutstanding",
                      "CommonStockSharesOutstanding", "CommonStockSharesAuthorized"}
    total_concepts = {
        "Assets", "AssetsCurrent", "AssetsNoncurrent", "Liabilities", "LiabilitiesCurrent",
        "LiabilitiesNoncurrent", "StockholdersEquity", "LiabilitiesAndStockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "GrossProfit", "OperatingExpenses", "OperatingIncomeLoss", "NetIncomeLoss",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInInvestingActivities",
        "NetCashProvidedByUsedInFinancingActivities",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
    }
    # Concepts with ALL-CAPS labels get extra bold formatting
    major_total_labels = {"TOTAL ASSETS", "TOTAL LIABILITIES", "TOTAL LIABILITIES & EQUITY"}

    for concept, label in concept_list:
        concept_data = ns.get(concept, {})
        if not concept_data:
            continue

        # Get values by year
        by_year = {}
        for unit_type, vals in concept_data.get("units", {}).items():
            for v in vals:
                if v.get("form") == "10-K" and v.get("frame", "").startswith("CY"):
                    yr_str = v.get("end", "")[:4]
                    if yr_str.isdigit():
                        by_year[int(yr_str)] = v.get("val")

        values = [by_year.get(y) for y in years]
        if all(v is None for v in values):
            continue

        ws.append([label] + values)
        row_num = ws.max_row

        # Number formatting
        for col_idx in range(2, 2 + len(years)):
            cell = ws.cell(row_num, col_idx)
            if cell.value is not None:
                if concept in eps_concepts:
                    cell.number_format = USD_DEC_FMT
                elif concept in share_concepts:
                    cell.number_format = '#,##0'
                else:
                    cell.number_format = USD_FMT

        # Bold totals and section subtotals
        if concept in total_concepts:
            for col in range(1, 2 + len(years)):
                ws.cell(row_num, col).font = Font(bold=True)
            # Add top border for totals
            from openpyxl.styles import Border, Side
            thin = Side(style="thin")
            for col in range(2, 2 + len(years)):
                ws.cell(row_num, col).border = Border(top=thin)

        # Major totals (TOTAL ASSETS, etc.) get double underline
        if label in major_total_labels:
            from openpyxl.styles import Border, Side
            double = Side(style="double")
            for col in range(1, 2 + len(years)):
                ws.cell(row_num, col).font = Font(bold=True, size=11)
                ws.cell(row_num, col).border = Border(bottom=double)
            # Blank row after major section
            ws.append([])

    ws.column_dimensions["A"].width = 45
    for i in range(len(years)):
        ws.column_dimensions[get_column_letter(i + 2)].width = 18


@router.get("/export/excel")
def export_excel(
    symbol: str = Query(..., description="Ticker symbol to export"),
    db: Session = Depends(get_db),
):
    """Export a single company's full deep-dive workbook."""
    sym = symbol.upper()

    co = db.execute(
        text("SELECT symbol, company_name FROM screener_companies WHERE symbol = :s"),
        {"s": sym},
    ).fetchone()
    if not co:
        raise HTTPException(status_code=404, detail=f"Company {sym} not found in screener cache")

    name = co[1]
    wb = Workbook()

    # Sheet 1: Summary (McKinsey metrics + 10-K links)
    ws1 = wb.active
    ws1.title = "Summary"
    _build_summary_sheet_inline(ws1, sym, name, db)

    # Sheet 2: Business Overview
    _build_business_sheet(wb, sym, name, db)

    # Check if EDGAR XBRL data is available for full GAAP statements
    xbrl_row = db.execute(
        text("SELECT facts_json FROM screener_xbrl_facts WHERE symbol = :s"), {"s": sym}
    ).fetchone()

    if xbrl_row and xbrl_row[0]:
        # Use EDGAR XBRL for maximum detail
        xbrl_facts = json.loads(xbrl_row[0])
        _build_xbrl_statement_sheet(wb, sym, name, xbrl_facts, "Income Stmt", _XBRL_INCOME_CONCEPTS)
        _build_xbrl_statement_sheet(wb, sym, name, xbrl_facts, "Balance Sheet", _XBRL_BALANCE_CONCEPTS)
        _build_xbrl_statement_sheet(wb, sym, name, xbrl_facts, "Cash Flow", _XBRL_CASHFLOW_CONCEPTS)
    else:
        # Fallback to yfinance raw JSON
        _build_gaap_sheet(wb, sym, name, db, "Income Stmt", _INCOME_LINES, "raw_income_json")
        _build_gaap_sheet(wb, sym, name, db, "Balance Sheet", _BALANCE_LINES, "raw_balance_json")
        _build_gaap_sheet(wb, sym, name, db, "Cash Flow", _CASHFLOW_LINES, "raw_cashflow_json")

    # Sheet 6: Ownership
    _build_company_ownership_sheet(wb, sym, name, db)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"{sym}_deep_dive_{date.today().isoformat()}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _build_summary_sheet_inline(ws, sym, name, db):
    """Build summary content directly into the provided worksheet (for first sheet)."""
    ws.append([f"{sym} — {name}", None, "McKinsey Valuation Summary"])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
    ws.cell(1, 1).font = TITLE_FONT
    ws.append([])

    co = db.execute(text("SELECT * FROM screener_companies WHERE symbol = :s"), {"s": sym}).fetchone()
    co_d = dict(co._mapping) if co else {}

    m = db.execute(text("SELECT * FROM screener_mckinsey_metrics WHERE symbol = :s"), {"s": sym}).fetchone()
    md = dict(m._mapping) if m else {}

    def _add(label, value, fmt=None):
        ws.append([label, value])
        if fmt and value is not None:
            ws.cell(ws.max_row, 2).number_format = fmt

    def _section(title):
        ws.append([])
        ws.append([title])
        ws.cell(ws.max_row, 1).font = SECTION_FONT

    _section("Company Overview")
    _add("Symbol", sym)
    _add("Company", name)
    _add("Sector", co_d.get("sector"))
    _add("Industry", co_d.get("industry"))
    _add("Exchange", co_d.get("exchange"))
    _add("Cap Category", co_d.get("cap_category"))

    _section("Market Data")
    _add("Market Cap", co_d.get("market_cap"), USD_FMT)
    _add("Share Price", co_d.get("last_price"), USD_DEC_FMT)
    _add("Beta", co_d.get("beta"), "0.00")
    _add("Dividend (Annual)", co_d.get("last_div"), USD_DEC_FMT)
    _add("Dividend Yield", (co_d.get("div_yield") or 0) / 100 if co_d.get("div_yield") else None, PCT_FMT)
    _add("Avg Volume", co_d.get("volume_avg"), '#,##0')

    # 200-Week Moving Average analysis
    ma_data = _get_200w_ma_stats(sym)
    if ma_data:
        _section("200-Week Moving Average Analysis")
        _add("Current Price", ma_data.get("current_price"), USD_DEC_FMT)
        _add("200-Week MA", ma_data.get("ma_200w"), USD_DEC_FMT)
        _add("Price vs 200W MA", ma_data.get("ma_200w_pct_diff"), PCT_FMT)
        _add("Std Dev (Weekly)", ma_data.get("std_dev"), USD_DEC_FMT)
        _add("Upper Band (+1 SD)", ma_data.get("upper_1sd"), USD_DEC_FMT)
        _add("Lower Band (-1 SD)", ma_data.get("lower_1sd"), USD_DEC_FMT)
        _add("Upper Band (+2 SD)", ma_data.get("upper_2sd"), USD_DEC_FMT)
        _add("Lower Band (-2 SD)", ma_data.get("lower_2sd"), USD_DEC_FMT)

        # Flag if price is below the 200-week MA (potential value opportunity)
        pct_diff = ma_data.get("ma_200w_pct_diff")
        if pct_diff is not None:
            if pct_diff < -0.10:
                _add("Signal", "BELOW 200W MA (>10%) — Potential deep value")
            elif pct_diff < 0:
                _add("Signal", "BELOW 200W MA — Watch for reversal")
            elif pct_diff > 0.20:
                _add("Signal", "ABOVE 200W MA (>20%) — Extended")
            else:
                _add("Signal", "NEAR 200W MA — Normal range")

    _section("ROIC Analysis")
    _add("ROIC (Current)", md.get("roic_current"), PCT_FMT)
    _add("ROIC (5-Year Average)", md.get("roic_5yr_avg"), PCT_FMT)
    _add("ROIC Stability Score (1-10)", md.get("roic_stability_score"), "0")
    _add("ROIC vs Industry", md.get("roic_vs_industry"))

    _section("Cost of Capital & Economic Profit")
    _add("WACC", md.get("wacc_estimated"), PCT_FMT)
    _add("Cost of Equity", md.get("cost_of_equity"), PCT_FMT)
    _add("Cost of Debt (After-Tax)", md.get("cost_of_debt"), PCT_FMT)
    _add("EP Spread (ROIC - WACC)", md.get("ep_spread"), PCT_FMT)
    _add("Economic Profit ($)", md.get("economic_profit"), USD_FMT)

    _section("Growth & Margins")
    _add("Revenue CAGR (5-Year)", md.get("revenue_cagr_5yr"), PCT_FMT)
    _add("Operating Margin", md.get("operating_margin_current"), PCT_FMT)
    _add("Reinvestment Rate", md.get("reinvestment_rate"), PCT_FMT)

    _section("Valuation")
    _add("EV / Invested Capital", md.get("ev_to_invested_capital"), "0.00x")
    _add("Free Cash Flow Yield", md.get("free_cash_flow_yield"), PCT_FMT)
    _add("PEG Ratio", md.get("peg_ratio"), "0.00")
    _add("D/E Ratio", md.get("debt_to_equity"), "0.00")

    _section("Hidden Gem Assessment")
    _add("Gem Score", md.get("gem_score"), "0.0")
    _add("Hidden Gem?", "YES" if md.get("is_hidden_gem") else "NO")

    _section("ROIC Trend (5-Year)")
    fins = db.execute(
        text("""SELECT fiscal_year, operating_income, net_income, income_tax_expense,
                       total_equity, total_debt, cash_and_equivalents
                FROM screener_financials WHERE symbol = :s ORDER BY fiscal_year ASC"""),
        {"s": sym},
    ).fetchall()

    ws.append(["Year", "NOPAT", "Invested Capital", "ROIC"])
    _header_row(ws, ws.max_row, 4)
    for f in fins:
        yr, oi, ni, tax, eq, debt, cash = f
        if oi is None or eq is None:
            continue
        eff_tax = max(0, tax / (ni + tax)) if ni is not None and tax is not None and (ni + tax) != 0 else 0.21
        nopat = oi * (1 - eff_tax)
        ic = (eq or 0) + (debt or 0) - (cash or 0)
        roic = nopat / ic if ic > 0 else None
        ws.append([yr, nopat, ic, roic])
        ws.cell(ws.max_row, 2).number_format = USD_FMT
        ws.cell(ws.max_row, 3).number_format = USD_FMT
        if roic is not None:
            ws.cell(ws.max_row, 4).number_format = PCT_FMT

    _section("SEC 10-K Filings")
    cik = co_d.get("cik") or ""
    years_list = [f[0] for f in fins] if fins else list(range(date.today().year - 4, date.today().year + 1))

    for yr in years_list:
        if cik:
            url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=10-K&dateb={yr}1231&owner=include&count=1"
        else:
            url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company={sym}&CIK=&type=10-K&dateb={yr}1231&owner=include&count=1"
        ws.append([f"10-K Filing ({yr})", url])
        cell = ws.cell(ws.max_row, 2)
        cell.hyperlink = url
        cell.font = Font(color="0563C1", underline="single")

    ws.append([])
    if cik:
        full_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=10-K&dateb=&owner=include&count=10"
    else:
        full_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company={sym}&CIK=&type=10-K&dateb=&owner=include&count=10"
    ws.append(["All 10-K Filings (EDGAR)", full_url])
    cell = ws.cell(ws.max_row, 2)
    cell.hyperlink = full_url
    cell.font = Font(color="0563C1", underline="single")

    ws.column_dimensions["A"].width = 35
    ws.column_dimensions["B"].width = 80
