import sys
import time
from datetime import date
from pathlib import Path
import pandas as pd
import gspread
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.quant_metrics import _get_spreadsheet, get_portfolio_diagnostics
from src.core.xirr_engine import _read_zerodha_tradebook_file, _parse_trade_date
from src.core.fundamentals_fetcher import sync_all_stock_fundamentals
from src.core.mf_holdings_loader import get_portfolio_mutual_funds_with_amfi
from src.core.mf_evaluator import evaluate_mutual_fund_history

load_dotenv(PROJECT_ROOT / ".env", override=True)

TRADEBOOK_DIR = PROJECT_ROOT / "data" / "raw" / "zerodha_tradebooks"

# Long-term target asset allocation (%)
TARGET_ALLOCATION = {
    "Stock": 40.0,
    "Mutual_Fund": 45.0,
    "ETF": 5.0,
    "SGB": 10.0,
}


def get_ltcg_eligible_units_by_isin() -> dict[str, dict]:
    """FIFO matching across Zerodha tradebooks to classify LTCG (>365d) vs STCG units."""
    if not TRADEBOOK_DIR.exists():
        return {}

    trades = []
    seen_ids = set()
    for file in sorted(TRADEBOOK_DIR.glob("*")):
        df_tb = _read_zerodha_tradebook_file(file)
        if df_tb.empty:
            continue
        cols = {str(c).strip().lower().replace("_", " "): c for c in df_tb.columns}
        if not {"isin", "trade date", "trade type", "quantity", "price"}.issubset(
            cols.keys()
        ):
            continue

        tid_col = cols.get("trade id")
        for _, row in df_tb.iterrows():
            if tid_col:
                tid = str(row[tid_col]).strip()
                if tid and tid.lower() != "nan":
                    if tid in seen_ids:
                        continue
                    seen_ids.add(tid)

            isin = str(row[cols["isin"]]).strip().upper()
            t_date = _parse_trade_date(row[cols["trade date"]])
            t_type = str(row[cols["trade type"]]).lower().strip()
            qty = float(pd.to_numeric(row[cols["quantity"]], errors="coerce") or 0)
            price = float(pd.to_numeric(row[cols["price"]], errors="coerce") or 0)
            if isin and t_date and qty > 0:
                trades.append((t_date, isin, t_type, qty, price))

    trades.sort(key=lambda x: x[0])
    lots_by_isin: dict[str, list[list]] = {}

    for t_date, isin, t_type, qty, price in trades:
        lots = lots_by_isin.setdefault(isin, [])
        if t_type == "buy":
            lots.append([t_date, qty, price])
        elif t_type == "sell":
            rem = qty
            while rem > 1e-6 and lots:
                if lots[0][1] <= rem:
                    rem -= lots[0][1]
                    lots.pop(0)
                else:
                    lots[0][1] -= rem
                    rem = 0.0

    today = date.today()
    summary = {}
    for isin, lots in lots_by_isin.items():
        ltcg_units = sum(l[1] for l in lots if (today - l[0]).days > 365)
        stcg_units = sum(l[1] for l in lots if (today - l[0]).days <= 365)
        summary[isin] = {
            "LTCG_Units": round(ltcg_units, 4),
            "STCG_Units": round(stcg_units, 4),
            "Tax_Status": (
                "100% LTCG Eligible"
                if stcg_units == 0 and ltcg_units > 0
                else ("Mixed LTCG/STCG" if ltcg_units > 0 else "STCG (<12m)")
            ),
        }
    return summary


def compute_tickertape_scorecard(row: pd.Series) -> dict:
    """5-Pillar Value & Quality Scorecard (0-100) using Fundamentals_Cache columns."""
    pe = float(row.get("PE", 0) or 0)
    pb = float(row.get("PB", 0) or 0)
    roce = float(row.get("ROCE_Pct", 0) or 0)
    roe = float(row.get("ROE_Pct", 0) or 0)
    de = float(row.get("Debt_to_Equity", 0) or 0)
    div_yld = float(row.get("Div_Yield_Pct", 0) or 0)
    prof_5y = float(row.get("Profit_Growth_5Y_Pct", 0) or 0)

    prof_score = (
        20
        if (roce >= 20 and roe >= 16)
        else (14 if roce >= 14 else (8 if roce >= 10 else 2))
    )
    val_score = (
        20
        if (0 < pe <= 18)
        else (14 if (0 < pe <= 28) else (7 if (0 < pe <= 42) else 0))
    )
    if 0 < pb <= 2.0 and val_score < 20:
        val_score += 3
    growth_score = (
        20 if prof_5y >= 18 else (14 if prof_5y >= 12 else (8 if prof_5y >= 6 else 2))
    )
    safety_score = 20 if de <= 0.2 else (15 if de <= 0.5 else (8 if de <= 1.0 else 0))
    yield_score = (
        20
        if div_yld >= 2.5
        else (14 if div_yld >= 1.2 else (8 if div_yld >= 0.4 else 4))
    )

    total_score = min(
        100, prof_score + val_score + growth_score + safety_score + yield_score
    )
    badge = (
        "STRONG COMPOUNDER"
        if total_score >= 75
        else ("FAIR VALUE HOLD" if total_score >= 52 else "EXPENSIVE / WEAK MOAT")
    )
    return {"Score": total_score, "Badge": badge}


def _get_mf_watchlist_entries(sh) -> list[dict]:
    """Reads prospective Mutual Fund candidates from 'MF_Watchlist' tab (creates tab if missing)."""
    try:
        ws_mf_watch = sh.worksheet("MF_Watchlist")
        rows = ws_mf_watch.get_all_values()
    except gspread.WorksheetNotFound:
        ws_mf_watch = sh.add_worksheet(title="MF_Watchlist", rows=100, cols=4)
        ws_mf_watch.append_row(["AMFI_Code", "Fund_Name", "Category", "Notes"])
        return []

    entries = []
    for r in rows[1:]:
        if r and str(r[0]).strip().isdigit():
            entries.append(
                {
                    "AMFI_Code": str(r[0]).strip(),
                    "Fund_Name": (
                        str(r[1]).strip()
                        if len(r) > 1 and r[1].strip()
                        else f"AMFI_{r[0].strip()}"
                    ),
                    "Category": (
                        str(r[2]).strip()
                        if len(r) > 2 and r[2].strip()
                        else "Watchlist Candidate"
                    ),
                    "Notes": str(r[3]).strip() if len(r) > 3 else "",
                }
            )
    return entries


def get_value_and_compounding_report(
    monthly_sip_inr: float = 50000.0,
    force_refresh_cache: bool = False,
) -> dict:
    """
    Actionable Decision Engine for 'Value_Scorecard':
    - Asset-Class Inflow Rebalancing
    - Direct Stocks & Watchlist Scorecard (Fundamental Score + FIFO LTCG/STCG Tax Status)
    - Separate ETF & Index Tracker Scorecard (Held + Watchlist ETFs)
    - Mutual Fund History & 10-Year Rolling Consistency Scorecard (Held + MF_Watchlist)
    """
    sh = _get_spreadsheet()
    try:
        df_cache = pd.DataFrame(sh.worksheet("Fundamentals_Cache").get_all_records())
    except gspread.WorksheetNotFound:
        df_cache = pd.DataFrame()

    if df_cache.empty or force_refresh_cache:
        df_cache = sync_all_stock_fundamentals()

    diag = get_portfolio_diagnostics()
    total_portfolio_val = float(diag["summary"]["total_current"] or 1.0)

    tax_lots = get_ltcg_eligible_units_by_isin()
    df_master = pd.DataFrame(sh.worksheet("Master_Portfolio").get_all_records())
    for col in ["Current_Value", "Invested_Value"]:
        df_master[col] = pd.to_numeric(df_master[col], errors="coerce").fillna(0.0)

    stocks_master = df_master[df_master["Asset_Class"] == "Stock"].copy()
    stocks_master["Clean_Sym"] = (
        stocks_master["Symbol_or_Name"]
        .astype(str)
        .str.split("-")
        .str[0]
        .str.strip()
        .str.upper()
    )
    stocks_master["Clean_ISIN"] = (
        stocks_master["ISIN"].astype(str).str.strip().str.upper()
    )

    direct_val_by_isin = (
        stocks_master.groupby("Clean_ISIN")["Current_Value"].sum().to_dict()
    )
    isin_by_sym = dict(zip(stocks_master["Clean_Sym"], stocks_master["Clean_ISIN"]))

    # 1. Asset-Class Rebalancing Plan
    rebalance_plan = []
    for ac_row in diag["asset_allocation"]:
        ac = ac_row["Asset_Class"]
        wt = ac_row["Weight_Pct"]
        tgt = TARGET_ALLOCATION.get(ac, wt)
        drift = round(wt - tgt, 2)
        rebalance_plan.append(
            {
                "Asset_Class": ac,
                "Current_Value": ac_row["Current_Value"],
                "Current_Wt_Pct": wt,
                "Target_Wt_Pct": tgt,
                "Drift_Pct": drift,
                "Action": (
                    "OVERWEIGHT: Pause fresh buys"
                    if drift > 3.0
                    else (
                        "UNDERWEIGHT: Direct new SIP/lumpsum here"
                        if drift < -2.0
                        else "ON TARGET"
                    )
                ),
            }
        )

    # 2A. Direct Stock & Watchlist Scorecard (Focused on Direct Value, Fundamentals & Tax Lots)
    stock_scorecards = []
    if not df_cache.empty:
        for _, s_row in df_cache.iterrows():
            sym = str(s_row["Symbol"]).split("-")[0].strip().upper()
            status_val = str(s_row.get("Status", "Held")).strip()
            isin = isin_by_sym.get(sym, "")

            direct_val = (
                round(float(direct_val_by_isin.get(isin, 0.0)), 2) if isin else 0.0
            )
            direct_wt_pct = (
                round((direct_val / total_portfolio_val) * 100.0, 2)
                if direct_val > 0
                else 0.0
            )

            if status_val == "Held" and isin:
                tax_status = tax_lots.get(isin, {}).get(
                    "Tax_Status", "Held (IPO / Pre-Tradebook)"
                )
            else:
                tax_status = "Watchlist Candidate"

            sc = compute_tickertape_scorecard(s_row)
            if status_val == "Watchlist":
                rec = (
                    "BUY CANDIDATE (Verify Overlap_Analysis first)"
                    if sc["Score"] >= 72
                    else (
                        "WATCH / WAIT FOR BETTER VALUATION"
                        if sc["Score"] >= 52
                        else "AVOID (Weak Moat / Expensive)"
                    )
                )
            else:
                if sc["Score"] >= 72 and direct_wt_pct < 5.0:
                    rec = "ACCUMULATE / HOLD (Strong Compounder)"
                elif sc["Score"] < 48:
                    rec = f"SELL / TRIM CANDIDATE ({tax_status})"
                elif direct_wt_pct >= 5.0:
                    rec = f"TRIM EXCESS >5% ({tax_status})"
                else:
                    rec = "HOLD & COMPOUND"

            stock_scorecards.append(
                {
                    "Symbol": sym,
                    "Status": status_val,
                    "Held_Direct_INR": direct_val,
                    "Direct_Wt_Pct": direct_wt_pct,
                    "PE": s_row.get("PE", 0),
                    "ROCE_Pct": s_row.get("ROCE_Pct", 0),
                    "Debt_to_Equity": s_row.get("Debt_to_Equity", 0),
                    "Score_100": sc["Score"],
                    "Badge": sc["Badge"],
                    "Tax_Lot_Status": tax_status,
                    "Recommended_Action": rec,
                }
            )

    # 2B. Separate ETF & Index Tracker Scorecard (Held ETFs + Watchlist ETFs)
    etf_scorecards = []
    held_etf_syms = set()
    for _, r in df_master[df_master["Asset_Class"] == "ETF"].iterrows():
        sym = str(r["Symbol_or_Name"]).strip().upper()
        held_etf_syms.add(sym)
        inv = float(r["Invested_Value"])
        curr = float(r["Current_Value"])
        ret_pct = round(((curr - inv) / inv) * 100.0, 2) if inv > 0 else 0.0
        etf_scorecards.append(
            {
                "Symbol": sym,
                "Status": "Held",
                "Category": str(r.get("Category_Sector", "ETF")),
                "Invested_INR": round(inv, 2),
                "Current_Value_INR": round(curr, 2),
                "Portfolio_Wt_Pct": round((curr / total_portfolio_val) * 100.0, 2),
                "Abs_Return_Pct": ret_pct,
                "Action": "CORE ETF HOLD" if ret_pct >= 0 else "ACCUMULATE ON DIP",
            }
        )

    try:
        ws_watch = sh.worksheet("Watchlist")
        for w_row in ws_watch.get_all_records():
            w_sym = str(w_row.get("Symbol", "")).strip().upper()
            w_type = str(w_row.get("Asset_Type", "")).strip().upper()
            if w_sym and w_type == "ETF" and w_sym not in held_etf_syms:
                etf_scorecards.append(
                    {
                        "Symbol": w_sym,
                        "Status": "Watchlist",
                        "Category": str(w_row.get("Name", "Watchlist ETF")),
                        "Invested_INR": 0.0,
                        "Current_Value_INR": 0.0,
                        "Portfolio_Wt_Pct": 0.0,
                        "Abs_Return_Pct": 0.0,
                        "Action": "WATCHLIST ETF CANDIDATE",
                    }
                )
    except gspread.WorksheetNotFound:
        pass

    # 3. Mutual Fund Full History & 10-Year Rolling Evaluation (Held + MF_Watchlist)
    amfi_map = {
        m["ISIN"]: m["AMFI_Code"] for m in get_portfolio_mutual_funds_with_amfi()
    }
    history_cache_by_code: dict[str, dict] = {}
    held_amfi_codes: set[str] = set()
    mf_scorecards = []

    for mf in diag["mutual_fund_performance"]:
        code = amfi_map.get(mf["ISIN"], "")
        if code:
            held_amfi_codes.add(code)
        if code not in history_cache_by_code:
            history_cache_by_code[code] = evaluate_mutual_fund_history(
                code, mf["Symbol_or_Name"]
            )
            time.sleep(0.25)

        hist = history_cache_by_code[code]
        mf_scorecards.append(
            {
                "Fund_Name": mf["Symbol_or_Name"],
                "Status": "Held",
                "Source": mf["Source"],
                "AMFI_Code": code,
                "Category": mf["Category_Sector"],
                "Current_Value": mf["Current_Value"],
                "Folio_XIRR_Pct": mf["XIRR_Pct"],
                "Inception_Date": hist.get("Inception_Date"),
                "Fund_Age_Years": hist.get("Fund_Age_Years"),
                "Since_Inception_CAGR_Pct": hist.get("Since_Inception_CAGR_Pct"),
                "Rolling_1Y_Median_Pct": hist.get("Rolling_1Y_Median_Pct"),
                "Rolling_3Y_Median_Pct": hist.get("Rolling_3Y_Median_Pct"),
                "Rolling_5Y_Median_Pct": hist.get("Rolling_5Y_Median_Pct"),
                "Rolling_10Y_Median_Pct": hist.get("Rolling_10Y_Median_Pct"),
                "Sortino_Ratio": hist.get("Sortino_Ratio"),
                "Max_Drawdown_Pct": hist.get("Max_Drawdown_Pct"),
                "MF_Compounder_Score": hist.get("MF_Compounder_Score"),
                "Verdict": hist.get("Verdict"),
            }
        )

    for w_mf in _get_mf_watchlist_entries(sh):
        code = w_mf["AMFI_Code"]
        if code in held_amfi_codes:
            continue
        if code not in history_cache_by_code:
            history_cache_by_code[code] = evaluate_mutual_fund_history(
                code, w_mf["Fund_Name"]
            )
            time.sleep(0.25)

        hist = history_cache_by_code[code]
        mf_scorecards.append(
            {
                "Fund_Name": w_mf["Fund_Name"],
                "Status": "Watchlist",
                "Source": "MF_Watchlist",
                "AMFI_Code": code,
                "Category": w_mf["Category"],
                "Current_Value": 0.0,
                "Folio_XIRR_Pct": None,
                "Inception_Date": hist.get("Inception_Date"),
                "Fund_Age_Years": hist.get("Fund_Age_Years"),
                "Since_Inception_CAGR_Pct": hist.get("Since_Inception_CAGR_Pct"),
                "Rolling_1Y_Median_Pct": hist.get("Rolling_1Y_Median_Pct"),
                "Rolling_3Y_Median_Pct": hist.get("Rolling_3Y_Median_Pct"),
                "Rolling_5Y_Median_Pct": hist.get("Rolling_5Y_Median_Pct"),
                "Rolling_10Y_Median_Pct": hist.get("Rolling_10Y_Median_Pct"),
                "Sortino_Ratio": hist.get("Sortino_Ratio"),
                "Max_Drawdown_Pct": hist.get("Max_Drawdown_Pct"),
                "MF_Compounder_Score": hist.get("MF_Compounder_Score"),
                "Verdict": hist.get("Verdict"),
            }
        )

    return {
        "portfolio_summary": diag["summary"],
        "rebalance_plan": rebalance_plan,
        "stock_scorecards": sorted(
            stock_scorecards, key=lambda x: x["Score_100"], reverse=True
        ),
        "etf_scorecards": etf_scorecards,
        "mutual_fund_scorecards": mf_scorecards,
    }


def _fmt_pct(val) -> str:
    return f"{val}%" if val is not None else "N/A"


def sync_compounding_dashboard_to_sheet(monthly_sip_inr: float = 50000.0) -> str:
    """Writes the actionable 'Value_Scorecard' tab (Sell/Hold/Buy Direct Stocks, ETFs, MFs) to Google Sheets."""
    report = get_value_and_compounding_report(monthly_sip_inr=monthly_sip_inr)
    sh = _get_spreadsheet()

    rows = [
        ["'--- 1. TAX-FREE INFLOW REBALANCING PLAN ---"],
        [
            "Asset_Class",
            "Current_Value",
            "Current_Wt_%",
            "Target_Wt_%",
            "Drift_%",
            "Action",
        ],
    ]
    for r in report["rebalance_plan"]:
        rows.append(
            [
                r["Asset_Class"],
                r["Current_Value"],
                f"{r['Current_Wt_Pct']}%",
                f"{r['Target_Wt_Pct']}%",
                f"{r['Drift_Pct']}%",
                r["Action"],
            ]
        )

    rows.extend(
        [
            [],
            [
                "'--- 2. DIRECT STOCK & WATCHLIST SCORECARD (SELL / HOLD / BUY DECISIONS) ---"
            ],
            [
                "Symbol",
                "Status",
                "Held_Direct_INR",
                "Direct_Wt_%",
                "PE",
                "ROCE_%",
                "D/E",
                "Score_100",
                "Badge",
                "Tax_Status",
                "Direct_Action",
            ],
        ]
    )
    for s in report["stock_scorecards"]:
        rows.append(
            [
                s["Symbol"],
                s["Status"],
                s["Held_Direct_INR"],
                f"{s['Direct_Wt_Pct']}%",
                s["PE"],
                f"{s['ROCE_Pct']}%",
                s["Debt_to_Equity"],
                s["Score_100"],
                s["Badge"],
                s["Tax_Lot_Status"],
                s["Recommended_Action"],
            ]
        )

    rows.extend(
        [
            [],
            ["'--- 2B. ETF & INDEX TRACKER SCORECARD ---"],
            [
                "Symbol",
                "Status",
                "Category",
                "Invested_INR",
                "Current_Value_INR",
                "Portfolio_Wt_%",
                "Abs_Return_%",
                "Action",
            ],
        ]
    )
    for e in report["etf_scorecards"]:
        rows.append(
            [
                e["Symbol"],
                e["Status"],
                e["Category"],
                e["Invested_INR"],
                e["Current_Value_INR"],
                f"{e['Portfolio_Wt_Pct']}%",
                f"{e['Abs_Return_Pct']}%",
                e["Action"],
            ]
        )

    rows.extend(
        [
            [],
            [
                "'--- 3. MUTUAL FUND HISTORY, 10Y ROLLING RETURNS & COMPOUNDER SCORECARD ---"
            ],
            [
                "Fund_Name",
                "Status",
                "Source",
                "AMFI_Code",
                "Category",
                "Current_Value",
                "Folio_XIRR_%",
                "Inception_Date",
                "Age_Yrs",
                "Since_Inc_CAGR_%",
                "Roll_1Y_Med_%",
                "Roll_3Y_Med_%",
                "Roll_5Y_Med_%",
                "Roll_10Y_Med_%",
                "Sortino",
                "Max_DD_%",
                "MF_Score_100",
                "Verdict",
            ],
        ]
    )
    for m in report["mutual_fund_scorecards"]:
        rows.append(
            [
                m["Fund_Name"],
                m["Status"],
                m["Source"],
                m["AMFI_Code"],
                m["Category"],
                m["Current_Value"],
                _fmt_pct(m["Folio_XIRR_Pct"]),
                m["Inception_Date"] or "N/A",
                m["Fund_Age_Years"] if m["Fund_Age_Years"] is not None else "N/A",
                _fmt_pct(m["Since_Inception_CAGR_Pct"]),
                _fmt_pct(m["Rolling_1Y_Median_Pct"]),
                _fmt_pct(m["Rolling_3Y_Median_Pct"]),
                _fmt_pct(m["Rolling_5Y_Median_Pct"]),
                _fmt_pct(m["Rolling_10Y_Median_Pct"]),
                m["Sortino_Ratio"] if m["Sortino_Ratio"] is not None else "N/A",
                _fmt_pct(m["Max_Drawdown_Pct"]),
                (
                    m["MF_Compounder_Score"]
                    if m["MF_Compounder_Score"] is not None
                    else "N/A"
                ),
                m["Verdict"] or "N/A",
            ]
        )

    total_curr = report["portfolio_summary"]["total_current"]
    cagr = (report["portfolio_summary"]["overall_portfolio_xirr_pct"] or 12.5) / 100.0
    rows.extend(
        [
            [],
            [
                f"'--- 4. COMPOUNDING TRAJECTORY (Current XIRR: {round(cagr*100, 2)}% | Monthly SIP: INR {monthly_sip_inr:,.0f}) ---"
            ],
            [
                "Horizon",
                "Projected_Corpus_at_Current_XIRR",
                "Projected_Corpus_at_15%_Target",
            ],
        ]
    )
    for yrs in (3, 5, 10, 15):
        fv_curr = total_curr * ((1 + cagr) ** yrs) + monthly_sip_inr * (
            ((1 + cagr / 12) ** (yrs * 12) - 1) / (cagr / 12)
        )
        fv_15 = total_curr * ((1.15) ** yrs) + monthly_sip_inr * (
            ((1 + 0.15 / 12) ** (yrs * 12) - 1) / (0.15 / 12)
        )
        rows.append([f"{yrs} Years", f"INR {fv_curr:,.0f}", f"INR {fv_15:,.0f}"])

    try:
        ws = sh.worksheet("Value_Scorecard")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Value_Scorecard", rows=300, cols=20)

    ws.clear()
    ws.update(values=rows, range_name="A1", value_input_option="USER_ENTERED")
    return "Synced 'Value_Scorecard' tab (Direct Stocks, ETFs, 10Y Rolling MF History) to Google Sheets."


if __name__ == "__main__":
    print(sync_compounding_dashboard_to_sheet())
