import sys
import time
from pathlib import Path
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.ingestion import (
    ZERODHA_EXCEL_PATH,
    CAS_PDF_PATH,
    CAS_PASSWORD,
    parse_zerodha_excel,
    parse_external_cas,
    push_to_google_sheet,
)
from src.core.mf_holdings_loader import sync_mf_underlying_holdings
from src.core.quant_metrics import sync_xirr_to_google_sheet
from src.core.fundamentals_fetcher import sync_all_stock_fundamentals
from src.core.compounding_engine import sync_compounding_dashboard_to_sheet
from src.core.exposure_analyzer import sync_overlap_analysis_to_sheet


def run_full_portfolio_pipeline(
    refresh_ingestion: bool = True,
    refresh_mf_holdings: bool = False,
    refresh_fundamentals: bool = True,
    monthly_sip_inr: float = 50000.0,
):
    """
    Runs the complete zero-touch portfolio pipeline in dependency order:
      1. Master_Portfolio (Zerodha Excel + CAS Demat/SOA PDF)
      2. MF_Underlying_Holdings (monthly when AMC factsheets update)
      3. XIRR_Pct (Col K) & Portfolio_Summary
      4. Fundamentals_Cache (Screener.in public ratios + yfinance)
      5. Value_Scorecard (Direct Stocks, ETFs, 10Y Rolling MF History, Trajectory)
      6. Overlap_Analysis (Stock-to-MF Overlap Filter, SEBI Market-Cap Split, Sector Caps)
    """
    t0 = time.time()

    if refresh_ingestion:
        print("\n[1/6] Syncing Master_Portfolio from Zerodha & CAS...")
        df_z, z_cats = parse_zerodha_excel(ZERODHA_EXCEL_PATH)
        df_c = parse_external_cas(CAS_PDF_PATH, CAS_PASSWORD, z_cats)
        df_master = pd.concat([df_z, df_c], ignore_index=True)
        if not df_master.empty:
            push_to_google_sheet(df_master)
        time.sleep(2)

    if refresh_mf_holdings:
        print("\n[2/6] Syncing MF_Underlying_Holdings...")
        sync_mf_underlying_holdings()
    else:
        print(
            "\n[2/6] Skipping MF_Underlying_Holdings (run monthly when AMC factsheets update)."
        )

    print(
        "\n[3/6] Computing Folio & ISIN XIRRs -> Master_Portfolio (Col K) & Portfolio_Summary..."
    )
    sync_xirr_to_google_sheet()

    if refresh_fundamentals:
        print(
            "\n[4/6] Auto-fetching Stock & Watchlist Fundamentals -> Fundamentals_Cache..."
        )
        sync_all_stock_fundamentals()
    else:
        print("\n[4/6] Using existing Fundamentals_Cache...")

    print(
        "\n[5/6] Building Value_Scorecard (Direct Stocks, ETFs, 10Y Rolling MF History)..."
    )
    print("     ", sync_compounding_dashboard_to_sheet(monthly_sip_inr=monthly_sip_inr))

    print(
        "\n[6/6] Building Overlap_Analysis (Stock-MF Overlap, Market-Cap & Sector Caps)..."
    )
    print("     ", sync_overlap_analysis_to_sheet())

    elapsed = round(time.time() - t0, 1)
    print(f"\nFull Portfolio Intelligence Pipeline completed in {elapsed}s!")


if __name__ == "__main__":
    run_full_portfolio_pipeline(
        refresh_ingestion=True,
        refresh_mf_holdings=False,
        refresh_fundamentals=True,
        monthly_sip_inr=50000.0,
    )
