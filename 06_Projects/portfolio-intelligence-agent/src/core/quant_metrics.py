import os
import sys
import time
from datetime import datetime
from pathlib import Path
import pandas as pd
import gspread
from google.auth.exceptions import TransportError
from google.oauth2.service_account import Credentials
from requests.exceptions import ConnectionError as RequestsConnectionError
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.xirr_engine import compute_portfolio_xirrs

load_dotenv(PROJECT_ROOT / ".env", override=True)

SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Portfolio_Master_2026")
SERVICE_ACCOUNT_FILE = PROJECT_ROOT / os.getenv(
    "GOOGLE_APPLICATION_CREDENTIALS", "secrets/service_account.json"
)
CAS_PDF_PATH = PROJECT_ROOT / "data" / "raw" / "cas_statement.pdf"
CAS_PASSWORD = os.getenv("CAS_PDF_PASSWORD", "")
TRADEBOOK_DIR = PROJECT_ROOT / "data" / "raw" / "zerodha_tradebooks"

_CACHED_SPREADSHEET = None


def _get_spreadsheet(force_refresh: bool = False):
    """Returns a cached gspread Spreadsheet handle with retry on OAuth/network drops."""
    global _CACHED_SPREADSHEET
    if _CACHED_SPREADSHEET is not None and not force_refresh:
        return _CACHED_SPREADSHEET

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    for attempt in range(4):
        try:
            creds = Credentials.from_service_account_file(
                str(SERVICE_ACCOUNT_FILE), scopes=scopes
            )
            gc = gspread.authorize(creds)
            _CACHED_SPREADSHEET = gc.open(SHEET_NAME)
            return _CACHED_SPREADSHEET
        except (TransportError, RequestsConnectionError, Exception):
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))


def load_master_portfolio() -> tuple[pd.DataFrame, dict]:
    """Fetches Master_Portfolio and attaches folio-level & ISIN-level XIRRs."""
    sh = _get_spreadsheet()
    ws = sh.worksheet("Master_Portfolio")
    records = ws.get_all_records()
    df = pd.DataFrame(records)
    if df.empty:
        return df, {}

    for col in [
        "Units",
        "Avg_Buy_Price",
        "Invested_Value",
        "Live_Price",
        "Current_Value",
    ]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    df["Unrealized_PnL"] = (df["Current_Value"] - df["Invested_Value"]).round(2)
    df["Return_Pct"] = (
        (
            (
                (df["Current_Value"] - df["Invested_Value"])
                / df["Invested_Value"].replace(0, pd.NA)
            )
            * 100
        )
        .fillna(0.0)
        .round(2)
    )

    xirr_bundle = compute_portfolio_xirrs(
        df_master=df,
        cas_pdf_path=CAS_PDF_PATH,
        cas_password=CAS_PASSWORD,
        tradebook_dir=TRADEBOOK_DIR,
    )
    xirr_map = xirr_bundle.get("xirr_by_key", {})
    df["XIRR_Pct"] = (
        df.apply(
            lambda r: xirr_map.get((str(r["Source"]).strip(), str(r["ISIN"]).strip())),
            axis=1,
        )
        if not df.empty
        else pd.Series(dtype="float64")
    )
    return df, xirr_bundle


def get_top_stock_mf_overlaps(
    top_n: int = 15,
    df_master: pd.DataFrame | None = None,
    total_current: float | None = None,
) -> list[dict]:
    """Calculates exact look-through rupee and % exposure across Direct Stocks & Mutual Funds."""
    if df_master is None:
        df_master, _ = load_master_portfolio()
    if total_current is None:
        total_current = float(df_master["Current_Value"].sum())

    stocks_df = df_master[df_master["Asset_Class"] == "Stock"].copy()
    sh = _get_spreadsheet()
    ws_overlap = sh.worksheet("MF_Underlying_Holdings")
    overlap_raw = pd.DataFrame(ws_overlap.get_all_records())

    if overlap_raw.empty or not {
        "MF_ISIN",
        "Stock_ISIN",
        "Stock_Symbol",
        "Weight_Pct",
    }.issubset(overlap_raw.columns):
        return []

    overlap_raw["Weight_Pct"] = pd.to_numeric(
        overlap_raw["Weight_Pct"], errors="coerce"
    ).fillna(0.0)
    if overlap_raw["Weight_Pct"].max() > 1.0:
        overlap_raw["Weight_Pct"] = overlap_raw["Weight_Pct"] / 100.0

    mf_values = (
        df_master[df_master["Asset_Class"] == "Mutual_Fund"]
        .groupby("ISIN", as_index=False)["Current_Value"]
        .sum()
        .rename(columns={"ISIN": "MF_ISIN", "Current_Value": "MF_Value"})
    )

    indirect = overlap_raw.merge(mf_values, on="MF_ISIN", how="inner")
    indirect["Indirect_Exposure"] = indirect["MF_Value"] * indirect["Weight_Pct"]

    indirect_grouped = indirect.groupby(
        ["Stock_ISIN", "Stock_Symbol"], as_index=False
    ).agg(Indirect_Value=("Indirect_Exposure", "sum"), MF_Count=("MF_ISIN", "nunique"))

    direct_grouped = (
        stocks_df.groupby(["ISIN", "Symbol_or_Name"], as_index=False)["Current_Value"]
        .sum()
        .rename(columns={"ISIN": "Stock_ISIN", "Current_Value": "Direct_Value"})
    )

    combined = pd.merge(indirect_grouped, direct_grouped, on="Stock_ISIN", how="outer")
    for num_col in ["Indirect_Value", "MF_Count", "Direct_Value"]:
        combined[num_col] = pd.to_numeric(combined[num_col], errors="coerce").fillna(
            0.0
        )

    combined["Symbol"] = (
        combined["Symbol_or_Name"]
        .replace("", pd.NA)
        .fillna(combined["Stock_Symbol"])
        .fillna(combined["Stock_ISIN"])
        .astype(str)
        .str.strip()
    )

    combined["Total_Lookthrough_Value"] = (
        combined["Direct_Value"] + combined["Indirect_Value"]
    ).round(2)
    combined["Total_Portfolio_Pct"] = (
        ((combined["Total_Lookthrough_Value"] / total_current) * 100).round(2)
        if total_current > 0
        else 0.0
    )

    overlapped = combined[
        ((combined["Direct_Value"] > 0) & (combined["Indirect_Value"] > 0))
        | (combined["MF_Count"] >= 2)
    ].sort_values("Total_Lookthrough_Value", ascending=False)

    return (
        overlapped[
            [
                "Symbol",
                "Stock_ISIN",
                "Direct_Value",
                "Indirect_Value",
                "MF_Count",
                "Total_Lookthrough_Value",
                "Total_Portfolio_Pct",
            ]
        ]
        .head(top_n)
        .round(2)
        .to_dict(orient="records")
    )


def _build_diagnostics_from_loaded(
    df: pd.DataFrame,
    xirr_bundle: dict,
    single_stock_max_pct: float = 5.0,
    drawdown_alert_pct: float = -15.0,
) -> dict:
    """Computes diagnostics from an already-loaded Master_Portfolio DataFrame."""
    if df.empty:
        return {"error": "Master_Portfolio is empty."}

    total_invested = round(float(df["Invested_Value"].sum()), 2)
    total_current = round(float(df["Current_Value"].sum()), 2)
    total_pnl = round(total_current - total_invested, 2)
    total_return_pct = (
        round((total_pnl / total_invested) * 100, 2) if total_invested else 0.0
    )
    ac_xirr_map = xirr_bundle.get("xirr_by_asset_class", {})

    alloc_df = (
        df.groupby("Asset_Class", as_index=False)[["Invested_Value", "Current_Value"]]
        .sum()
        .assign(
            Weight_Pct=lambda x: ((x["Current_Value"] / total_current) * 100).round(2),
            Return_Pct=lambda x: (
                ((x["Current_Value"] - x["Invested_Value"]) / x["Invested_Value"]) * 100
            ).round(2),
        )
    )
    alloc_df["XIRR_Pct"] = alloc_df["Asset_Class"].map(ac_xirr_map)
    alloc = alloc_df.where(pd.notnull, None).to_dict(orient="records")

    df["Portfolio_Weight_Pct"] = ((df["Current_Value"] / total_current) * 100).round(2)
    stocks_df = df[df["Asset_Class"] == "Stock"].copy()

    over_concentrated = (
        stocks_df[stocks_df["Portfolio_Weight_Pct"] > single_stock_max_pct][
            [
                "Symbol_or_Name",
                "ISIN",
                "Category_Sector",
                "Current_Value",
                "Portfolio_Weight_Pct",
                "Return_Pct",
                "XIRR_Pct",
            ]
        ]
        .where(pd.notnull, None)
        .to_dict(orient="records")
    )

    deep_drawdowns = (
        stocks_df[stocks_df["Return_Pct"] <= drawdown_alert_pct][
            [
                "Symbol_or_Name",
                "ISIN",
                "Category_Sector",
                "Invested_Value",
                "Current_Value",
                "Return_Pct",
                "XIRR_Pct",
            ]
        ]
        .sort_values("Return_Pct")
        .where(pd.notnull, None)
        .to_dict(orient="records")
    )

    mf_performance = (
        df[df["Asset_Class"] == "Mutual_Fund"][
            [
                "Source",
                "Symbol_or_Name",
                "ISIN",
                "Category_Sector",
                "Invested_Value",
                "Current_Value",
                "Return_Pct",
                "XIRR_Pct",
            ]
        ]
        .sort_values("Return_Pct")
        .where(pd.notnull, None)
        .to_dict(orient="records")
    )

    overlap_report = get_top_stock_mf_overlaps(
        top_n=25, df_master=df, total_current=total_current
    )

    return {
        "summary": {
            "total_holdings": len(df),
            "total_invested": total_invested,
            "total_current": total_current,
            "total_pnl": total_pnl,
            "total_return_pct": total_return_pct,
            "overall_portfolio_xirr_pct": xirr_bundle.get("overall_portfolio_xirr"),
        },
        "asset_allocation": alloc,
        "over_concentrated_stocks": over_concentrated,
        "deep_drawdown_stocks": deep_drawdowns,
        "mutual_fund_performance": mf_performance,
        "top_stock_mf_overlaps": overlap_report,
    }


def get_portfolio_diagnostics(
    single_stock_max_pct: float = 5.0,
    drawdown_alert_pct: float = -15.0,
) -> dict:
    """Deterministic quantitative diagnostics tool for AI Agents."""
    df, xirr_bundle = load_master_portfolio()
    return _build_diagnostics_from_loaded(
        df=df,
        xirr_bundle=xirr_bundle,
        single_stock_max_pct=single_stock_max_pct,
        drawdown_alert_pct=drawdown_alert_pct,
    )


def sync_xirr_to_google_sheet():
    """Writes per-holding XIRR_Pct to Master_Portfolio Col K and summary XIRR to Portfolio_Summary."""
    df, xirr_bundle = load_master_portfolio()
    if df.empty:
        return

    sh = _get_spreadsheet()

    ws_master = sh.worksheet("Master_Portfolio")
    col_k = [["XIRR_Pct"]]
    for val in df["XIRR_Pct"]:
        col_k.append([f"{val}%" if pd.notnull(val) else "N/A"])
    ws_master.update(values=col_k, range_name="K1", value_input_option="USER_ENTERED")

    try:
        ws_sum = sh.worksheet("Portfolio_Summary")
    except gspread.WorksheetNotFound:
        ws_sum = sh.add_worksheet(title="Portfolio_Summary", rows=50, cols=10)

    diag = _build_diagnostics_from_loaded(df=df, xirr_bundle=xirr_bundle)
    summary = diag["summary"]
    overall_xirr = (
        f"{summary['overall_portfolio_xirr_pct']}%"
        if summary["overall_portfolio_xirr_pct"] is not None
        else "N/A"
    )

    rows = [
        ["Metric", "Value"],
        ["Total Invested (INR)", summary["total_invested"]],
        ["Total Current Value (INR)", summary["total_current"]],
        ["Total Unrealized P&L (INR)", summary["total_pnl"]],
        ["Absolute Return (%)", f"{summary['total_return_pct']}%"],
        ["Overall Portfolio XIRR (%)", overall_xirr],
        [],
        [
            "Asset_Class",
            "Invested_Value",
            "Current_Value",
            "Weight_Pct",
            "Return_Pct",
            "XIRR_Pct",
        ],
    ]
    for item in diag["asset_allocation"]:
        ac_xirr = f"{item['XIRR_Pct']}%" if item["XIRR_Pct"] is not None else "N/A"
        rows.append(
            [
                item["Asset_Class"],
                round(item["Invested_Value"], 2),
                round(item["Current_Value"], 2),
                f"{item['Weight_Pct']}%",
                f"{item['Return_Pct']}%",
                ac_xirr,
            ]
        )

    ws_sum.clear()
    ws_sum.update(values=rows, range_name="A1", value_input_option="USER_ENTERED")
    print("Synced XIRR_Pct to Master_Portfolio (Col K) & Portfolio_Summary tab.")


def write_agent_insight_to_sheet(
    agent_framework: str, query_topic: str, recommendation_summary: str
) -> str:
    """Logs AI-generated portfolio insights into the 'Agent_Insights' tab with a timestamp."""
    sh = _get_spreadsheet()
    try:
        ws = sh.worksheet("Agent_Insights")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Agent_Insights", rows=200, cols=5)
        ws.append_row(["Timestamp", "Framework", "Topic", "Summary"])

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ws.append_row([ts, agent_framework, query_topic, recommendation_summary])
    return f"Logged insight to Agent_Insights at {ts}."


if __name__ == "__main__":
    import json

    sync_xirr_to_google_sheet()
    report = get_portfolio_diagnostics()

    print("\n=== PORTFOLIO SUMMARY ===")
    print(json.dumps(report["summary"], indent=2))

    print("\n=== ASSET CLASS XIRR BREAKDOWN ===")
    print(json.dumps(report["asset_allocation"], indent=2))

    print("\n=== MUTUAL FUND XIRR ===")
    for mf in report["mutual_fund_performance"]:
        xirr_str = f"{mf['XIRR_Pct']}%" if mf["XIRR_Pct"] is not None else "N/A"
        print(
            f"  - {mf['Source']:<22} | {mf['Symbol_or_Name'][:32]:<32} | Ret: {mf['Return_Pct']:>6}% | XIRR: {xirr_str}"
        )
