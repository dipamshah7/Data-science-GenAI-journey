import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
import requests
from bs4 import BeautifulSoup
import yfinance as yf
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env", override=True)

SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Portfolio_Master_2026")
SERVICE_ACCOUNT_FILE = PROJECT_ROOT / os.getenv(
    "GOOGLE_APPLICATION_CREDENTIALS", "secrets/service_account.json"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


def _get_spreadsheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(
        str(SERVICE_ACCOUNT_FILE), scopes=scopes
    )
    gc = gspread.authorize(creds)
    return gc.open(SHEET_NAME)


def _parse_number(text: str) -> float:
    cleaned = re.sub(r"[^\d.\-]", "", str(text or ""))
    try:
        return float(cleaned) if cleaned not in {"", "-", "."} else 0.0
    except ValueError:
        return 0.0


def fetch_screener_public_ratios(symbol: str) -> dict:
    """
    Scrapes public top-ratios & 5Y compounded profit growth directly from Screener.in
    without needing login or manual CSV exports.
    """
    clean_sym = symbol.split("-")[0].strip().upper()
    data = {
        "Symbol": clean_sym,
        "PE": 0.0,
        "PB": 0.0,
        "ROCE_Pct": 0.0,
        "ROE_Pct": 0.0,
        "Div_Yield_Pct": 0.0,
        "Profit_Growth_5Y_Pct": 0.0,
        "Debt_to_Equity": 0.0,
        "Data_Source": "None",
    }

    for suffix in ("consolidated/", ""):
        url = f"https://www.screener.in/company/{clean_sym}/{suffix}"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=12)
            if resp.status_code != 200:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            ratios_ul = soup.find("ul", id="top-ratios")
            if not ratios_ul:
                continue

            cmp_val, book_val = 0.0, 0.0
            for li in ratios_ul.find_all("li"):
                name_el = li.find("span", class_="name")
                num_el = li.find("span", class_="number")
                if not name_el or not num_el:
                    continue
                label = name_el.get_text(strip=True).lower()
                val = _parse_number(num_el.get_text(strip=True))

                if "current price" in label:
                    cmp_val = val
                elif "stock p/e" in label:
                    data["PE"] = val
                elif "book value" in label:
                    book_val = val
                elif "dividend yield" in label:
                    data["Div_Yield_Pct"] = val
                elif "roce" in label:
                    data["ROCE_Pct"] = val
                elif "roe" in label:
                    data["ROE_Pct"] = val

            if cmp_val > 0 and book_val > 0:
                data["PB"] = round(cmp_val / book_val, 2)

            # Extract 5 Years Compounded Profit Growth table if present
            for table in soup.find_all("table", class_="ranges-table"):
                header = table.find("th")
                if (
                    header
                    and "compounded profit growth"
                    in header.get_text(strip=True).lower()
                ):
                    for tr in table.find_all("tr"):
                        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
                        if len(cells) == 2 and "5 years" in cells[0].lower():
                            data["Profit_Growth_5Y_Pct"] = _parse_number(cells[1])

            if data["PE"] > 0 or data["ROCE_Pct"] > 0:
                data["Data_Source"] = "Screener_Auto"
                break
        except requests.RequestException:
            continue

    # Enrich Debt/Equity (and fill any missing P/E, P/B, ROE) via yfinance .NS
    try:
        info = yf.Ticker(f"{clean_sym}.NS").info or {}
        de_raw = info.get("debtToEquity")
        if de_raw is not None:
            # yfinance reports debtToEquity as percentage (e.g. 42.5 -> 0.43)
            data["Debt_to_Equity"] = round(float(de_raw) / 100.0, 2)
        if data["PE"] == 0.0 and info.get("trailingPE"):
            data["PE"] = round(float(info["trailingPE"]), 2)
        if data["PB"] == 0.0 and info.get("priceToBook"):
            data["PB"] = round(float(info["priceToBook"]), 2)
        if data["ROE_Pct"] == 0.0 and info.get("returnOnEquity"):
            data["ROE_Pct"] = round(float(info["returnOnEquity"]) * 100.0, 2)
        if data["Div_Yield_Pct"] == 0.0 and info.get("dividendYield"):
            data["Div_Yield_Pct"] = round(float(info["dividendYield"]) * 100.0, 2)
        if data["Data_Source"] == "None" and data["PE"] > 0:
            data["Data_Source"] = "yfinance_NS"
    except Exception:
        pass

    return data


def sync_all_stock_fundamentals() -> pd.DataFrame:
    """
    Automatically reads all current Stocks from Master_Portfolio + any symbols in
    the optional 'Watchlist' tab, fetches live fundamentals, and caches them in
    'Fundamentals_Cache' in Google Sheets.
    """
    sh = _get_spreadsheet()
    df_master = pd.DataFrame(sh.worksheet("Master_Portfolio").get_all_records())
    held_symbols = set(
        df_master[df_master["Asset_Class"] == "Stock"]["Symbol_or_Name"]
        .astype(str)
        .str.strip()
        .str.upper()
    )

    # Optional Watchlist tab for evaluating new stock purchases before buying
    watchlist_symbols = set()
    try:
        ws_watch = sh.worksheet("Watchlist")
        watch_rows = ws_watch.get_all_values()
        for r in watch_rows[1:]:
            if r and r[0].strip():
                watchlist_symbols.add(r[0].strip().upper())
    except gspread.WorksheetNotFound:
        ws_watch = sh.add_worksheet(title="Watchlist", rows=100, cols=3)
        ws_watch.append_row(["Symbol", "Thesis_Notes"])

    all_symbols = sorted(held_symbols | watchlist_symbols)
    print(
        f"Auto-fetching fundamentals for {len(all_symbols)} held + watchlist stocks..."
    )

    records = []
    for sym in all_symbols:
        metrics = fetch_screener_public_ratios(sym)
        metrics["Status"] = "Held" if sym in held_symbols else "Watchlist"
        metrics["Updated_At"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        records.append(metrics)
        print(
            f"  - {sym:<14} | P/E: {metrics['PE']:>6} | P/B: {metrics['PB']:>5} | "
            f"ROCE: {metrics['ROCE_Pct']:>5}% | D/E: {metrics['Debt_to_Equity']:>4} ({metrics['Data_Source']})"
        )
        time.sleep(0.6)  # Polite rate limit for Screener public pages

    df_out = pd.DataFrame(records)
    if not df_out.empty:
        try:
            ws_cache = sh.worksheet("Fundamentals_Cache")
        except gspread.WorksheetNotFound:
            ws_cache = sh.add_worksheet(title="Fundamentals_Cache", rows=200, cols=12)

        headers = list(df_out.columns)
        ws_cache.clear()
        ws_cache.update(
            values=[headers] + df_out.values.tolist(),
            range_name="A1",
            value_input_option="USER_ENTERED",
        )
        print(f"Synced {len(df_out)} rows to 'Fundamentals_Cache' tab.")

    return df_out


if __name__ == "__main__":
    sync_all_stock_fundamentals()
