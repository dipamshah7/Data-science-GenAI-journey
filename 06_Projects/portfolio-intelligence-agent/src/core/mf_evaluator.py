import math
import sys
from datetime import datetime
from pathlib import Path
import requests
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.mf_holdings_loader import get_portfolio_mutual_funds_with_amfi

RISK_FREE_RATE = 0.065  # 6.5% Indian T-Bill / G-Sec baseline


def _parse_mfapi_nav_series(amfi_code: str) -> pd.DataFrame:
    """Fetches full daily NAV history (oldest -> newest) from api.mfapi.in."""
    if not amfi_code:
        return pd.DataFrame()
    try:
        resp = requests.get(f"https://api.mfapi.in/mf/{amfi_code}", timeout=15)
        if resp.status_code != 200:
            return pd.DataFrame()
        raw = resp.json().get("data", [])
        if not raw:
            return pd.DataFrame()

        df = pd.DataFrame(raw)
        df["date"] = pd.to_datetime(df["date"], format="%d-%m-%Y", errors="coerce")
        df["nav"] = pd.to_numeric(df["nav"], errors="coerce")
        df = df.dropna(subset=["date", "nav"])
        df = df[df["nav"] > 0].sort_values("date").reset_index(drop=True)
        return df
    except Exception:
        return pd.DataFrame()


def _compute_rolling_cagr_stats(
    df: pd.DataFrame, years: int, target_hurdle: float = 12.0
) -> dict:
    """
    Computes rolling N-year annualized CAGR across every historical date window.
    Returns Median, Min, Max, and % of windows beating `target_hurdle` (e.g., 12%).
    """
    if df.empty:
        return {"median": None, "min": None, "max": None, "beat_12pct_rate": None}

    min_date = df["date"].iloc[0]
    max_date = df["date"].iloc[-1]
    if (max_date - min_date).days < int(years * 365.25):
        return {"median": None, "min": None, "max": None, "beat_12pct_rate": None}

    # Build a past-target DataFrame shifted forward by `years` to match via merge_asof
    past = df[["date", "nav"]].copy()
    past["match_date"] = past["date"] + pd.DateOffset(years=years)
    past = past.rename(columns={"nav": "start_nav", "date": "start_date"})

    merged = pd.merge_asof(
        df[["date", "nav"]],
        past[["match_date", "start_nav", "start_date"]],
        left_on="date",
        right_on="match_date",
        direction="nearest",
        tolerance=pd.Timedelta(days=7),
    ).dropna(subset=["start_nav"])

    if len(merged) < 20:
        return {"median": None, "min": None, "max": None, "beat_12pct_rate": None}

    exact_yrs = (merged["date"] - merged["start_date"]).dt.days / 365.25
    cagrs = (((merged["nav"] / merged["start_nav"]) ** (1.0 / exact_yrs)) - 1.0) * 100.0

    return {
        "median": round(float(cagrs.median()), 2),
        "min": round(float(cagrs.min()), 2),
        "max": round(float(cagrs.max()), 2),
        "beat_12pct_rate": round(float((cagrs >= target_hurdle).mean() * 100.0), 1),
    }


def evaluate_mutual_fund_history(amfi_code: str, fund_name: str = "") -> dict:
    """
    Computes Inception Date, Age, Since-Inception CAGR, 1Y/3Y/5Y/10Y Rolling Returns,
    Sortino Ratio, Max Drawdown %, and a 0-100 Compounder Consistency Score.
    """
    df = _parse_mfapi_nav_series(amfi_code)
    if df.empty:
        return {
            "AMFI_Code": amfi_code,
            "Fund_Name": fund_name,
            "error": "NAV history unavailable",
        }

    inception_dt = df["date"].iloc[0].date()
    latest_dt = df["date"].iloc[-1].date()
    age_years = round((latest_dt - inception_dt).days / 365.25, 2)

    first_nav = float(df["nav"].iloc[0])
    latest_nav = float(df["nav"].iloc[-1])
    since_inception_cagr = (
        round(((latest_nav / first_nav) ** (1.0 / age_years) - 1.0) * 100.0, 2)
        if age_years > 0.25
        else None
    )

    # Rolling returns across 1Y, 3Y, 5Y, and 10Y windows
    roll_1y = _compute_rolling_cagr_stats(df, years=1)
    roll_3y = _compute_rolling_cagr_stats(df, years=3)
    roll_5y = _compute_rolling_cagr_stats(df, years=5)
    roll_10y = _compute_rolling_cagr_stats(df, years=10)

    # Max Drawdown (%) across entire history
    running_peak = df["nav"].cummax()
    drawdowns = ((df["nav"] - running_peak) / running_peak) * 100.0
    max_drawdown_pct = round(float(drawdowns.min()), 2)

    # Annualized Sortino Ratio (using daily returns over last 3 years or available history)
    recent = df.tail(756).copy()
    recent["ret"] = recent["nav"].pct_change()
    rets = recent["ret"].dropna()
    sortino = None
    if len(rets) > 60:
        ann_ret = float(rets.mean() * 252)
        daily_rf = RISK_FREE_RATE / 252.0
        downside = rets[rets < daily_rf] - daily_rf
        downside_dev = (
            math.sqrt(float((downside**2).mean()) * 252) if len(downside) > 0 else 0.0
        )
        if downside_dev > 1e-6:
            sortino = round((ann_ret - RISK_FREE_RATE) / downside_dev, 2)

    # Deterministic 0-100 Mutual Fund Compounder Score
    score = 0
    # 1. Track Record Longevity (20 pts)
    score += (
        20
        if age_years >= 10
        else (15 if age_years >= 5 else (8 if age_years >= 3 else 3))
    )

    # 2. Rolling Return Consistency (45 pts: prefers 5Y/10Y rolling, falls back to 3Y)
    anchor_roll = roll_5y if roll_5y["median"] is not None else roll_3y
    med = anchor_roll["median"] or (since_inception_cagr or 0)
    beat_rate = anchor_roll["beat_12pct_rate"] or 0
    score += 25 if med >= 15 else (18 if med >= 12 else (10 if med >= 9 else 3))
    score += (
        20
        if beat_rate >= 80
        else (14 if beat_rate >= 60 else (7 if beat_rate >= 40 else 0))
    )

    # 3. Downside Risk & Sortino Protection (35 pts)
    if sortino is not None:
        score += (
            20
            if sortino >= 1.5
            else (14 if sortino >= 1.0 else (7 if sortino >= 0.5 else 0))
        )
    score += 15 if max_drawdown_pct >= -25 else (10 if max_drawdown_pct >= -35 else 4)

    verdict = (
        "CORE COMPOUNDER (Keep / Step-Up SIP)"
        if score >= 75
        else (
            "STEADY HOLD (Monitor Alpha)"
            if score >= 52
            else "LAGGARD (Review for Consolidation)"
        )
    )

    return {
        "AMFI_Code": amfi_code,
        "Fund_Name": fund_name,
        "Inception_Date": str(inception_dt),
        "Fund_Age_Years": age_years,
        "Since_Inception_CAGR_Pct": since_inception_cagr,
        "Rolling_1Y_Median_Pct": roll_1y["median"],
        "Rolling_3Y_Median_Pct": roll_3y["median"],
        "Rolling_3Y_Min_Pct": roll_3y["min"],
        "Rolling_5Y_Median_Pct": roll_5y["median"],
        "Rolling_5Y_Min_Pct": roll_5y["min"],
        "Rolling_5Y_Beat12_Pct": roll_5y["beat_12pct_rate"],
        "Rolling_10Y_Median_Pct": roll_10y["median"],
        "Rolling_10Y_Min_Pct": roll_10y["min"],
        "Sortino_Ratio": sortino,
        "Max_Drawdown_Pct": max_drawdown_pct,
        "MF_Compounder_Score": score,
        "Verdict": verdict,
    }


if __name__ == "__main__":
    import json

    mfs = get_portfolio_mutual_funds_with_amfi()
    for mf in mfs:
        res = evaluate_mutual_fund_history(mf["AMFI_Code"], mf["Symbol_or_Name"])
        print(json.dumps(res, indent=2))
