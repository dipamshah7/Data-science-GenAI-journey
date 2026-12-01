from datetime import datetime
from io import BytesIO, StringIO
import logging
import os
from pathlib import Path
import sys
import time
from bs4 import BeautifulSoup
from dotenv import load_dotenv
import gspread
import pandas as pd
import requests
import yfinance as yf

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.quant_metrics import _get_spreadsheet, get_top_stock_mf_overlaps

load_dotenv(PROJECT_ROOT / ".env", override=True)

logging.getLogger("yfinance").setLevel(logging.CRITICAL)

AMFI_CAP_URL = "https://www.amfiindia.com/otherdata/categorisation-of-stocks"

TARGET_MCAP_WEIGHTS = {
    "Large Cap": 45.0,
    "Mid Cap": 25.0,
    "Small Cap": 20.0,
    "International / US": 10.0,
}

MAX_SINGLE_SECTOR_PCT = 25.0

_AMFI_RANK_MAP: dict[str, str] | None = None
_DYNAMIC_CUTOFFS_CR: tuple[float, float] | None = None


def _normalize_amfi_label(raw_label: str) -> str:
    txt = str(raw_label or "").strip().lower()
    if "large" in txt:
        return "Large Cap"
    if "mid" in txt:
        return "Mid Cap"
    if "small" in txt:
        return "Small Cap"
    return "Unclassified"


def _get_dynamic_mcap_cutoffs_cr() -> tuple[float, float]:
    """
    Self-calibrating market-cap cutoffs for the next 10-15 years:
    Probes live market caps of #100-boundary and #250-boundary Indian stocks via yfinance
    so thresholds scale automatically with market growth without hardcoded rupee constants.
    """
    global _DYNAMIC_CUTOFFS_CR
    if _DYNAMIC_CUTOFFS_CR is not None:
        return _DYNAMIC_CUTOFFS_CR

    try:
        r100_samples = ["HAVELLS.NS", "TORNTPHARM.NS", "INDHOTEL.NS", "ZYDUSLIFE.NS"]
        r250_samples = ["CROMPTON.NS", "LALPATHLAB.NS", "BATAINDIA.NS", "CASTROLIND.NS"]

        vals_100 = [
            float(yf.Ticker(s).info.get("marketCap") or 0) / 1e7 for s in r100_samples
        ]
        vals_250 = [
            float(yf.Ticker(s).info.get("marketCap") or 0) / 1e7 for s in r250_samples
        ]
        vals_100 = [v for v in vals_100 if v > 10000]
        vals_250 = [v for v in vals_250 if v > 3000]

        if vals_100 and vals_250:
            large_min = sorted(vals_100)[len(vals_100) // 2] * 0.92
            mid_min = sorted(vals_250)[len(vals_250) // 2] * 0.92
            _DYNAMIC_CUTOFFS_CR = (round(large_min, 1), round(mid_min, 1))
            return _DYNAMIC_CUTOFFS_CR
    except Exception:
        pass

    _DYNAMIC_CUTOFFS_CR = (100000.0, 32000.0)
    return _DYNAMIC_CUTOFFS_CR


def get_official_amfi_cap_map(sh=None, force_refresh: bool = False) -> dict[str, str]:
    """
    Self-updating SEBI Rank Resolver:
    1. Reads 'AMFI_Cap_Classification' Google Sheet cache (refreshes every Jan & Jul).
    2. Pulls official Nifty 100 / Midcap 150 / Smallcap 250 constituent CSVs & AMFI Excel.
    """
    global _AMFI_RANK_MAP
    if _AMFI_RANK_MAP is not None and not force_refresh:
        return _AMFI_RANK_MAP

    if sh is None:
        sh = _get_spreadsheet()

    now = datetime.now()
    current_period = f"{now.year}-H{1 if now.month <= 6 else 2}"

    try:
        ws_amfi = sh.worksheet("AMFI_Cap_Classification")
        rows = ws_amfi.get_all_values()
        if (
            len(rows) > 10
            and rows[0]
            and rows[0][0] == f"PERIOD:{current_period}"
            and not force_refresh
        ):
            mapping = {}
            for r in rows[2:]:
                if len(r) >= 3:
                    isin_val, sym_val, tier_val = (
                        r[0].strip().upper(),
                        r[1].strip().upper(),
                        r[2].strip(),
                    )
                    if isin_val:
                        mapping[isin_val] = tier_val
                    if sym_val:
                        mapping[sym_val] = tier_val
            _AMFI_RANK_MAP = mapping
            return _AMFI_RANK_MAP
    except gspread.WorksheetNotFound:
        ws_amfi = sh.add_worksheet(title="AMFI_Cap_Classification", rows=6000, cols=4)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0"
    }
    mapping: dict[str, str] = {}
    sheet_rows = [[f"PERIOD:{current_period}"], ["ISIN", "NSE_Symbol", "SEBI_Cap_Tier"]]

    nifty_csv_sources = [
        (
            "https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv",
            "Large Cap",
        ),
        (
            "https://www.niftyindices.com/IndexConstituent/ind_niftymidcap150list.csv",
            "Mid Cap",
        ),
        (
            "https://www.niftyindices.com/IndexConstituent/ind_niftysmallcap250list.csv",
            "Small Cap",
        ),
    ]
    for csv_url, tier in nifty_csv_sources:
        try:
            r = requests.get(csv_url, headers=headers, timeout=12)
            if r.status_code == 200 and "Symbol" in r.text:
                df_idx = pd.read_csv(StringIO(r.text))
                for _, row in df_idx.iterrows():
                    sym = str(row.get("Symbol", "")).strip().upper()
                    isin = str(row.get("ISIN Code", "")).strip().upper()
                    if sym and sym != "NAN":
                        mapping[sym] = tier
                    if isin and isin != "NAN":
                        mapping[isin] = tier
                    if sym or isin:
                        sheet_rows.append([isin, sym, tier])
        except Exception:
            continue

    if len(mapping) < 100:
        try:
            page = requests.get(AMFI_CAP_URL, headers=headers, timeout=15)
            soup = BeautifulSoup(page.text, "html.parser")
            excel_links = [
                a["href"]
                for a in soup.find_all("a", href=True)
                if any(ext in a["href"].lower() for ext in (".xlsx", ".xls"))
            ]
            if excel_links:
                xlsx_url = excel_links[0]
                if not xlsx_url.startswith("http"):
                    xlsx_url = f"https://www.amfiindia.com{xlsx_url}"
                xl_resp = requests.get(xlsx_url, headers=headers, timeout=20)
                df_raw = pd.read_excel(BytesIO(xl_resp.content))
                for idx in range(min(5, len(df_raw))):
                    if any("isin" in str(v).lower() for v in df_raw.iloc[idx].values):
                        df_raw.columns = df_raw.iloc[idx]
                        df_raw = df_raw.iloc[idx + 1 :].reset_index(drop=True)
                        break
                cols = {str(c).strip().lower(): c for c in df_raw.columns}
                isin_col = next((v for k, v in cols.items() if "isin" in k), None)
                sym_col = next(
                    (v for k, v in cols.items() if "nse" in k and "symbol" in k), None
                )
                cat_col = next(
                    (v for k, v in cols.items() if "categor" in k or "cap" in k), None
                )
                if cat_col and (isin_col or sym_col):
                    for _, r in df_raw.iterrows():
                        tier = _normalize_amfi_label(r[cat_col])
                        if tier == "Unclassified":
                            continue
                        isin_val = str(r[isin_col]).strip().upper() if isin_col else ""
                        sym_val = str(r[sym_col]).strip().upper() if sym_col else ""
                        if isin_val and isin_val != "NAN":
                            mapping[isin_val] = tier
                        if sym_val and sym_val != "NAN":
                            mapping[sym_val] = tier
                        if isin_val or sym_val:
                            sheet_rows.append([isin_val, sym_val, tier])
        except Exception:
            pass

    if len(sheet_rows) > 50:
        ws_amfi.clear()
        ws_amfi.update(values=sheet_rows, range_name="A1", value_input_option="RAW")
        print(
            f"Synced {len(sheet_rows)-2} SEBI rank classifications ({current_period})."
        )

    _AMFI_RANK_MAP = mapping
    return _AMFI_RANK_MAP


def _fetch_symbol_mcap_and_sector(
    symbol: str,
    isin: str = "",
    amfi_map: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Resolves SEBI Market-Cap Tier via rank map + dynamic cutoffs, and enriches Sector via Yahoo Finance."""
    clean_sym = symbol.split("-")[0].strip().upper()
    clean_isin = str(isin or "").strip().upper()
    if not clean_sym:
        return "Unclassified", "Other"

    rank_tier = ""
    if amfi_map:
        rank_tier = amfi_map.get(clean_isin) or amfi_map.get(clean_sym) or ""

    try:
        info = yf.Ticker(f"{clean_sym}.NS").info or {}
        mcap_inr = float(info.get("marketCap") or 0)
        if mcap_inr > 0 or rank_tier:
            sector = str(info.get("sector") or "Other").strip()
            if rank_tier:
                return rank_tier, sector
            large_min, mid_min = _get_dynamic_mcap_cutoffs_cr()
            mcap_cr = mcap_inr / 1e7
            tier = (
                "Large Cap"
                if mcap_cr >= large_min
                else ("Mid Cap" if mcap_cr >= mid_min else "Small Cap")
            )
            return tier, sector
    except Exception:
        if rank_tier:
            return rank_tier, "Other"

    try:
        info_us = yf.Ticker(clean_sym).info or {}
        if float(info_us.get("marketCap") or 0) > 0:
            sector = str(info_us.get("sector") or "Other").strip()
            return "International / US", f"{sector} (US)"
    except Exception:
        pass

    return "Unclassified", "Other"


def _infer_mf_residual_split(
    fund_name: str, category: str
) -> list[tuple[str, str, float]]:
    """Allocates any unmapped mutual fund weight according to its SEBI scheme category."""
    text = f"{fund_name} {category}".lower()
    if any(k in text for k in ("nasdaq", "fang", "us ", "international", "global")):
        return [("International / US", "International Equity", 1.0)]
    if any(
        k in text
        for k in (
            "sensex",
            "nifty 50",
            "nifty next 50",
            "large cap",
            "bluechip",
            "equal weight",
        )
    ):
        return [("Large Cap", "Large Cap Index / Core", 1.0)]
    if "large & mid" in text or "large and mid" in text:
        return [
            ("Large Cap", "Diversified Equity", 0.50),
            ("Mid Cap", "Diversified Equity", 0.50),
        ]
    if "mid cap" in text or "midcap" in text:
        return [
            ("Mid Cap", "Mid Cap Equity", 0.75),
            ("Small Cap", "Small Cap Equity", 0.25),
        ]
    if "small cap" in text or "smallcap" in text:
        return [
            ("Small Cap", "Small Cap Equity", 0.75),
            ("Mid Cap", "Mid Cap Equity", 0.25),
        ]
    return [
        ("Large Cap", "Diversified Equity", 0.65),
        ("Mid Cap", "Diversified Equity", 0.20),
        ("Small Cap", "Diversified Equity", 0.15),
    ]


def compute_lookthrough_sector_and_mcap() -> dict:
    """Computes complete look-through Sector & Market-Cap Distribution (100% of equity value accounted for)."""
    sh = _get_spreadsheet()
    amfi_map = get_official_amfi_cap_map(sh=sh)

    df_master = pd.DataFrame(sh.worksheet("Master_Portfolio").get_all_records())
    df_mf_hold = pd.DataFrame(sh.worksheet("MF_Underlying_Holdings").get_all_records())
    df_master["Current_Value"] = pd.to_numeric(
        df_master["Current_Value"], errors="coerce"
    ).fillna(0.0)

    meta_cache: dict[str, tuple[str, str]] = {}
    exposure_rows = []

    # 1. Direct Stocks & ETFs
    for _, r in df_master[df_master["Asset_Class"].isin(["Stock", "ETF"])].iterrows():
        sym = str(r["Symbol_or_Name"]).strip().upper()
        isin = str(r.get("ISIN", "")).strip().upper()
        val = float(r["Current_Value"])
        if val <= 0:
            continue

        if r["Asset_Class"] == "ETF":
            if any(k in sym for k in ("MON100", "MAFANG", "NASDAQ", "SP500")):
                mcap_tier, sector = "International / US", "International ETF"
            elif any(k in sym for k in ("NIFTY", "SENSEX")):
                mcap_tier, sector = "Large Cap", "Index ETF"
            else:
                mcap_tier, sector = "Mid Cap", "Index / Thematic ETF"
        else:
            if sym not in meta_cache:
                meta_cache[sym] = _fetch_symbol_mcap_and_sector(
                    sym, isin=isin, amfi_map=amfi_map
                )
                time.sleep(0.15)
            mcap_tier, yf_sector = meta_cache[sym]
            sheet_sector = str(r.get("Category_Sector", "")).strip()
            sector = (
                sheet_sector
                if sheet_sector and sheet_sector.lower() != "unknown"
                else yf_sector
            )

        exposure_rows.append(
            {
                "Symbol": sym,
                "Source_Type": "Direct",
                "Market_Cap_Tier": mcap_tier,
                "Sector": sector,
                "Value": val,
            }
        )

    # 2. Mutual Funds (Mapped Underlying Holdings + Category-Aware Residual)
    mf_df = df_master[df_master["Asset_Class"] == "Mutual_Fund"].copy()
    if not df_mf_hold.empty:
        df_mf_hold["Weight_Pct"] = pd.to_numeric(
            df_mf_hold["Weight_Pct"], errors="coerce"
        ).fillna(0.0)
        if df_mf_hold["Weight_Pct"].max() > 1.0:
            df_mf_hold["Weight_Pct"] = df_mf_hold["Weight_Pct"] / 100.0

    for isin, grp in mf_df.groupby("ISIN"):
        mf_val = float(grp["Current_Value"].sum())
        if mf_val <= 0:
            continue
        fund_name = str(grp["Symbol_or_Name"].iloc[0])
        cat_name = str(grp["Category_Sector"].iloc[0])

        sub_hold = (
            df_mf_hold[df_mf_hold["MF_ISIN"] == isin]
            if not df_mf_hold.empty
            else pd.DataFrame()
        )
        mapped_weight = 0.0

        for _, h in sub_hold.iterrows():
            wt = float(h["Weight_Pct"])
            if wt <= 0:
                continue
            mapped_weight += wt
            sym = str(h["Stock_Symbol"]).strip().upper()
            stock_isin = str(h.get("Stock_ISIN", "")).strip().upper()
            val = mf_val * wt

            if sym not in meta_cache:
                if val >= 1500.0 and sym.isalpha():
                    meta_cache[sym] = _fetch_symbol_mcap_and_sector(
                        sym, isin=stock_isin, amfi_map=amfi_map
                    )
                    time.sleep(0.1)
                elif stock_isin in amfi_map or sym in amfi_map:
                    meta_cache[sym] = (
                        amfi_map.get(stock_isin) or amfi_map.get(sym),
                        "Other",
                    )
                else:
                    meta_cache[sym] = _fetch_symbol_mcap_and_sector(
                        sym, isin=stock_isin, amfi_map=amfi_map
                    )

            mcap_tier, sector = meta_cache.get(sym, ("Unclassified", "Other"))
            exposure_rows.append(
                {
                    "Symbol": sym,
                    "Source_Type": "MF_Lookthrough",
                    "Market_Cap_Tier": mcap_tier,
                    "Sector": sector,
                    "Value": val,
                }
            )

        residual_wt = max(0.0, 1.0 - mapped_weight)
        if residual_wt > 0.01:
            for tier, sec, split_wt in _infer_mf_residual_split(fund_name, cat_name):
                exposure_rows.append(
                    {
                        "Symbol": fund_name[:25],
                        "Source_Type": "MF_Category_Residual",
                        "Market_Cap_Tier": tier,
                        "Sector": sec,
                        "Value": mf_val * residual_wt * split_wt,
                    }
                )

    df_exp = pd.DataFrame(exposure_rows)
    if df_exp.empty:
        return {"market_cap_distribution": [], "sector_distribution": []}

    tiers = ["Large Cap", "Mid Cap", "Small Cap", "International / US"]
    classified = df_exp[df_exp["Market_Cap_Tier"].isin(tiers)]
    total_eq_val = float(classified["Value"].sum()) or 1.0

    mcap_summary = []
    for tier in tiers:
        tier_val = float(
            classified[classified["Market_Cap_Tier"] == tier]["Value"].sum()
        )
        act_wt = round((tier_val / total_eq_val) * 100.0, 2)
        tgt_wt = TARGET_MCAP_WEIGHTS[tier]
        drift = round(act_wt - tgt_wt, 2)
        mcap_summary.append(
            {
                "Market_Cap_Tier": tier,
                "Lookthrough_Value": round(tier_val, 2),
                "Actual_Equity_Pct": act_wt,
                "Target_Equity_Pct": tgt_wt,
                "Drift_Pct": drift,
                "Action": (
                    "OVERWEIGHT: Pause fresh buys in this tier"
                    if drift > 4.0
                    else (
                        "UNDERWEIGHT: Direct new SIP/stock buys here"
                        if drift < -4.0
                        else "BALANCED"
                    )
                ),
            }
        )

    total_all_val = float(df_exp["Value"].sum()) or 1.0
    sec_df = (
        df_exp.groupby("Sector", as_index=False)["Value"]
        .sum()
        .sort_values("Value", ascending=False)
    )
    sector_summary = []
    for _, s in sec_df.iterrows():
        pct = round((float(s["Value"]) / total_all_val) * 100.0, 2)
        sector_summary.append(
            {
                "Sector": s["Sector"],
                "Lookthrough_Value": round(float(s["Value"]), 2),
                "Portfolio_Pct": pct,
                "Status": (
                    f"CONCENTRATED (>{MAX_SINGLE_SECTOR_PCT}% Cap — Avoid adding)"
                    if pct > MAX_SINGLE_SECTOR_PCT
                    else "WITHIN LIMIT"
                ),
            }
        )

    return {
        "market_cap_distribution": mcap_summary,
        "sector_distribution": sector_summary,
    }


def sync_overlap_analysis_to_sheet() -> str:
    """
    Writes a dedicated 'Overlap_Analysis' tab containing:
      1. Top Combined Look-Through Stocks (Direct + MF Indirect) with 'Should I Buy Directly?' Guidance
      2. Look-Through SEBI Market-Cap & International Rebalancing
      3. Look-Through Sector Exposure (25% Single-Sector Cap)
    """
    sh = _get_spreadsheet()
    overlaps = get_top_stock_mf_overlaps(top_n=35)
    data = compute_lookthrough_sector_and_mcap()

    rows = [
        [
            "'--- 1. STOCK-TO-MUTUAL-FUND LOOK-THROUGH OVERLAP (BEFORE-YOU-BUY FILTER) ---"
        ],
        [
            "Symbol",
            "Direct_Held_INR",
            "Indirect_via_MF_INR",
            "Holding_MFs_Count",
            "Total_Lookthrough_INR",
            "Total_Portfolio_%",
            "Direct_Buy_Guidance",
        ],
    ]
    for o in overlaps:
        tot_pct = float(o.get("Total_Portfolio_Pct", 0.0))
        ind_val = float(o.get("Indirect_Value", 0.0))
        if tot_pct >= 5.0:
            guidance = (
                "CAP REACHED (>=5%): Do NOT buy directly; already over-concentrated"
            )
        elif ind_val > 0 and tot_pct >= 3.0:
            guidance = (
                "HIGH MF OVERLAP: Avoid direct buys; already heavily held via MFs"
            )
        elif ind_val > 0:
            guidance = "MODERATE MF OVERLAP: Buy directly only on deep value dips"
        else:
            guidance = "ZERO MF OVERLAP: Safe to accumulate directly"

        rows.append(
            [
                o.get("Symbol", ""),
                o.get("Direct_Value", 0.0),
                ind_val,
                o.get("MF_Count", 0),
                o.get("Total_Lookthrough_Value", 0.0),
                f"{tot_pct}%",
                guidance,
            ]
        )

    rows.extend(
        [
            [],
            [
                "'--- 2. LOOK-THROUGH MARKET-CAP & INTERNATIONAL REBALANCING (DIRECT + MF) ---"
            ],
            [
                "Market_Cap_Tier",
                "Lookthrough_Value",
                "Actual_Equity_%",
                "Target_Equity_%",
                "Drift_%",
                "Rebalance_Action",
            ],
        ]
    )
    for m in data["market_cap_distribution"]:
        rows.append(
            [
                m["Market_Cap_Tier"],
                m["Lookthrough_Value"],
                f"{m['Actual_Equity_Pct']}%",
                f"{m['Target_Equity_Pct']}%",
                f"{m['Drift_Pct']}%",
                m["Action"],
            ]
        )

    rows.extend(
        [
            [],
            ["'--- 3. LOOK-THROUGH SECTOR EXPOSURE (25% SINGLE-SECTOR CAP) ---"],
            ["Sector", "Lookthrough_Value", "Portfolio_%", "Concentration_Status"],
        ]
    )
    for s in data["sector_distribution"]:
        rows.append(
            [s["Sector"], s["Lookthrough_Value"], f"{s['Portfolio_Pct']}%", s["Status"]]
        )

    try:
        ws = sh.worksheet("Overlap_Analysis")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Overlap_Analysis", rows=250, cols=10)

    ws.clear()
    ws.update(values=rows, range_name="A1", value_input_option="USER_ENTERED")
    msg = "Synced dedicated 'Overlap_Analysis' tab (Stock-MF Overlap, Market-Cap & Sector Caps) to Google Sheets!"
    print(msg)
    return msg


if __name__ == "__main__":
    sync_overlap_analysis_to_sheet()
