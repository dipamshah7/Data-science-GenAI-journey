import sys
from datetime import date
from pathlib import Path
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.quant_metrics import get_portfolio_diagnostics, get_top_stock_mf_overlaps

SCREENER_CSV_PATH = PROJECT_ROOT / "data" / "raw" / "screener_fundamentals.csv"

# Customize your long-term target asset allocation (%)
TARGET_ALLOCATION = {
    "Stock": 40.0,
    "Mutual_Fund": 45.0,
    "ETF": 5.0,
    "SGB": 10.0,
}


def score_value_stock(row: pd.Series) -> dict:
    """
    Deterministic Long-Term Value & Quality Scoring (0-100):
    Rewards high ROCE/ROE, low Debt/Equity, P/E discount to Industry P/E,
    reasonable P/B, and consistent dividend yield.
    """
    pe = float(row.get("P/E", 0) or 0)
    ind_pe = float(row.get("Industry PE", 0) or pe)
    pb = float(row.get("P/B", 0) or 0)
    roce = float(row.get("ROCE %", 0) or 0)
    roe = float(row.get("ROE %", 0) or 0)
    de = float(row.get("Debt to equity", 0) or 0)
    div_yld = float(row.get("Div Yld %", 0) or 0)
    growth_5y = float(row.get("Profit growth 5Years", 0) or 0)

    score = 0
    reasons = []

    # 1. Capital Efficiency (35 pts)
    if roce >= 20:
        score += 20
        reasons.append(f"Strong ROCE ({roce:.1f}%)")
    elif roce >= 14:
        score += 12
    if roe >= 16:
        score += 15
    elif roe >= 12:
        score += 8

    # 2. Valuation Margin of Safety (35 pts)
    if 0 < pe <= 18:
        score += 20
        reasons.append(f"Attractive P/E ({pe:.1f}x)")
    elif 0 < pe <= 28:
        score += 10
    elif pe > 45 or pe <= 0:
        score -= 10
        reasons.append(f"Expensive/Negative P/E ({pe:.1f}x)")

    if ind_pe > 0 and 0 < pe < (0.85 * ind_pe):
        score += 15
        reasons.append(f"Trading at >15% discount to Industry P/E ({ind_pe:.1f}x)")
    elif 0 < pb <= 2.5:
        score += 8

    # 3. Balance Sheet & Shareholder Payout (30 pts)
    if de <= 0.3:
        score += 15
        reasons.append(f"Low leverage (D/E {de:.2f})")
    elif de > 1.0:
        score -= 10
        reasons.append(f"High debt (D/E {de:.2f})")

    if div_yld >= 1.5:
        score += 8
        reasons.append(f"Healthy dividend yield ({div_yld:.2f}%)")
    if growth_5y >= 12:
        score += 7

    score = max(0, min(100, score))
    return {
        "Value_Score": score,
        "Key_Drivers": "; ".join(reasons) or "Neutral metrics",
    }


def generate_value_action_plan(new_capital_inr: float = 50000.0) -> dict:
    """
    Combines portfolio diagnostics, look-through overlaps, Screener fundamentals,
    and target allocation drift into concrete Buy / Hold / Trim / Rebalance actions.
    """
    diag = get_portfolio_diagnostics(single_stock_max_pct=5.0, drawdown_alert_pct=-15.0)
    overlaps = {o["Symbol"].upper(): o for o in get_top_stock_mf_overlaps(top_n=30)}
    total_curr = diag["summary"]["total_current"]

    # 1. Rebalancing Plan (Inflow-first to avoid LTCG/STCG drag)
    rebalance_actions = []
    for item in diag["asset_allocation"]:
        ac = item["Asset_Class"]
        curr_val = item["Current_Value"]
        curr_wt = item["Weight_Pct"]
        target_wt = TARGET_ALLOCATION.get(ac, curr_wt)
        drift_pct = round(curr_wt - target_wt, 2)
        target_val = (target_wt / 100.0) * (total_curr + new_capital_inr)
        gap_inr = round(target_val - curr_val, 2)

        rebalance_actions.append(
            {
                "Asset_Class": ac,
                "Current_Wt_Pct": curr_wt,
                "Target_Wt_Pct": target_wt,
                "Drift_Pct": drift_pct,
                "Suggested_New_Inflow_INR": max(0.0, gap_inr),
                "Action": (
                    "OVERWEIGHT (Pause fresh buys)"
                    if drift_pct > 3.0
                    else (
                        "UNDERWEIGHT (Direct fresh capital)"
                        if drift_pct < -2.0
                        else "ON TARGET"
                    )
                ),
            }
        )

    # 2. Current Holdings & Watchlist Value Decisions (if Screener CSV is present)
    stock_decisions = []
    if SCREENER_CSV_PATH.exists():
        df_scr = pd.read_csv(SCREENER_CSV_PATH)
        sym_col = next(
            (
                c
                for c in df_scr.columns
                if c.strip().lower() in {"symbol", "nse code", "name"}
            ),
            df_scr.columns[0],
        )

        for _, row in df_scr.iterrows():
            sym = str(row[sym_col]).strip().upper()
            scored = score_value_stock(row)
            ov = overlaps.get(sym, {})
            lookthrough_pct = float(ov.get("Total_Portfolio_Pct", 0.0))
            direct_val = float(ov.get("Direct_Value", 0.0))

            if scored["Value_Score"] >= 70 and lookthrough_pct < 4.0:
                verdict = "BUY / ACCUMULATE"
            elif scored["Value_Score"] <= 40 or lookthrough_pct >= 5.5:
                verdict = "TRIM / DO NOT ADD (Overvalued or >5.5% Look-Through Overlap)"
            else:
                verdict = "HOLD"

            stock_decisions.append(
                {
                    "Symbol": sym,
                    "Held_Direct_INR": direct_val,
                    "Total_Lookthrough_Pct": lookthrough_pct,
                    "Value_Score": scored["Value_Score"],
                    "Verdict": verdict,
                    "Drivers": scored["Key_Drivers"],
                }
            )

    return {
        "rebalance_plan": rebalance_actions,
        "value_decisions": sorted(
            stock_decisions, key=lambda x: x["Value_Score"], reverse=True
        ),
        "deep_drawdown_review": diag.get("deep_drawdown_stocks", []),
    }
