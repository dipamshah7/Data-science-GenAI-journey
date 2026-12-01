import os
import sys
from pathlib import Path
import requests
import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.fundamentals_fetcher import fetch_screener_public_ratios

load_dotenv(PROJECT_ROOT / ".env", override=True)

SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Portfolio_Master_2026")
SERVICE_ACCOUNT_FILE = PROJECT_ROOT / os.getenv(
    "GOOGLE_APPLICATION_CREDENTIALS", "secrets/service_account.json"
)
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0"}


def _get_spreadsheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(
        str(SERVICE_ACCOUNT_FILE), scopes=scopes
    )
    return gspread.authorize(creds).open(SHEET_NAME)


def resolve_mutual_fund_by_name(query: str) -> dict | None:
    """Searches mfapi.in by partial name and picks the Direct Plan - Growth scheme."""
    resp = requests.get(
        "https://api.mfapi.in/mf/search",
        params={"q": query.strip()},
        headers=HEADERS,
        timeout=12,
    )
    if resp.status_code != 200:
        return None
    matches = resp.json() or []
    if not matches:
        return None

    # Prefer Direct Plan + Growth
    direct_growth = [
        m
        for m in matches
        if "direct" in m.get("schemeName", "").lower()
        and "growth" in m.get("schemeName", "").lower()
    ]
    best = direct_growth[0] if direct_growth else matches[0]
    return {
        "AMFI_Code": str(best["schemeCode"]),
        "Fund_Name": best["schemeName"].strip(),
    }


def resolve_nse_equity_or_etf_by_name(query: str) -> dict | None:
    """Searches Yahoo Finance for an NSE Stock or ETF by company/fund name."""
    resp = requests.get(
        "https://query2.finance.yahoo.com/v1/finance/search",
        params={"q": query.strip(), "quotesCount": 8, "newsCount": 0},
        headers=HEADERS,
        timeout=12,
    )
    if resp.status_code != 200:
        return None
    quotes = resp.json().get("quotes", [])
    ns_quotes = [q for q in quotes if str(q.get("symbol", "")).endswith(".NS")]
    if not ns_quotes:
        return None

    best = ns_quotes[0]
    raw_sym = best["symbol"].replace(".NS", "").upper()
    q_type = "ETF" if best.get("quoteType", "").upper() == "ETF" else "Stock"
    return {
        "Symbol": raw_sym,
        "Name": best.get("shortname") or best.get("longname") or raw_sym,
        "Asset_Type": q_type,
    }


def smart_add_to_watchlist(
    user_input_name: str,
    asset_type_hint: str = "auto",
    notes: str = "",
) -> dict:
    """
    Agent Tool: Resolves any casual Stock, ETF, or Mutual Fund name into its exact
    NSE ticker or AMFI Direct-Growth Scheme Code and adds it to Google Sheets.
    asset_type_hint: 'stock', 'etf', 'mf', or 'auto'
    """
    sh = _get_spreadsheet()
    hint = asset_type_hint.strip().lower()
    is_mf = hint in {"mf", "mutual_fund", "mutual fund"} or (
        hint == "auto"
        and any(
            k in user_input_name.lower()
            for k in ("fund", "cap", "nifty 50 index", "elss", "contra", "flexi")
        )
    )

    if is_mf:
        resolved = resolve_mutual_fund_by_name(user_input_name)
        if not resolved:
            return {
                "status": "error",
                "message": f"Could not find an AMFI Mutual Fund matching '{user_input_name}'.",
            }

        try:
            ws = sh.worksheet("MF_Watchlist")
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title="MF_Watchlist", rows=100, cols=4)
            ws.append_row(["AMFI_Code", "Fund_Name", "Category", "Notes"])

        existing_codes = {str(r[0]).strip() for r in ws.get_all_values()[1:] if r}
        if resolved["AMFI_Code"] in existing_codes:
            return {
                "status": "exists",
                "resolved": resolved,
                "message": "Already in MF_Watchlist.",
            }

        ws.append_row(
            [resolved["AMFI_Code"], resolved["Fund_Name"], "Auto-Resolved MF", notes]
        )
        return {"status": "added", "tab": "MF_Watchlist", "resolved": resolved}

    # Otherwise resolve NSE Stock or ETF
    resolved = resolve_nse_equity_or_etf_by_name(user_input_name)
    if not resolved:
        return {
            "status": "error",
            "message": f"Could not find an NSE Stock or ETF matching '{user_input_name}'.",
        }

    try:
        ws = sh.worksheet("Watchlist")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Watchlist", rows=100, cols=4)
        ws.append_row(["Symbol", "Name", "Asset_Type", "Thesis_Notes"])

    existing_syms = {str(r[0]).strip().upper() for r in ws.get_all_values()[1:] if r}
    if resolved["Symbol"] in existing_syms:
        return {
            "status": "exists",
            "resolved": resolved,
            "message": "Already in Watchlist.",
        }

    ws.append_row([resolved["Symbol"], resolved["Name"], resolved["Asset_Type"], notes])
    fundamentals = fetch_screener_public_ratios(resolved["Symbol"])
    return {
        "status": "added",
        "tab": "Watchlist",
        "resolved": resolved,
        "initial_fundamentals": fundamentals,
    }


def fetch_stock_news_and_earnings(
    symbol_or_company: str, max_items: int = 5
) -> list[dict]:
    """
    Agent Tool: Fetches recent Indian financial news & quarterly result headlines
    from Google News RSS for any held or watchlist company.
    """
    import xml.etree.ElementTree as ET

    query = f"{symbol_or_company} NSE share results OR earnings OR news"
    resp = requests.get(
        "https://news.google.com/rss/search",
        params={"q": query, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"},
        headers=HEADERS,
        timeout=12,
    )
    if resp.status_code != 200:
        return []

    root = ET.fromstring(resp.text)
    items = []
    for item in root.findall(".//item")[:max_items]:
        title = item.findtext("title", "").strip()
        pub_date = item.findtext("pubDate", "").strip()
        link = item.findtext("link", "").strip()
        items.append({"title": title, "published": pub_date, "link": link})
    return items
