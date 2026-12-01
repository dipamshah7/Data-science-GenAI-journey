import os
import sys
import time
from pathlib import Path
import requests
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "Portfolio_Master_2026")
SERVICE_ACCOUNT_FILE = PROJECT_ROOT / os.getenv(
    "GOOGLE_APPLICATION_CREDENTIALS", "secrets/service_account.json"
)
MF_API_KEY = os.getenv("MF_HOLDINGS_API_KEY", "").strip()
RAPIDAPI_HOST = "indian-mutual-fund-portfolio-holding.p.rapidapi.com"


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


def get_portfolio_mutual_funds_with_amfi() -> list[dict]:
    """Reads unique Mutual_Fund ISINs from Master_Portfolio and maps AMFI Scheme Codes from AMFI_NAV."""
    sh = _get_spreadsheet()
    df_master = pd.DataFrame(sh.worksheet("Master_Portfolio").get_all_records())
    mfs = df_master[df_master["Asset_Class"] == "Mutual_Fund"][
        ["ISIN", "Symbol_or_Name"]
    ].drop_duplicates("ISIN")

    amfi_rows = sh.worksheet("AMFI_NAV").get_all_values()
    isin_to_code = {}
    for row in amfi_rows[1:]:
        if len(row) >= 3:
            code = str(row[0]).strip()
            isin_growth = str(row[1]).strip()
            isin_reinv = str(row[2]).strip()
            if code.isdigit():
                if isin_growth:
                    isin_to_code[isin_growth] = code
                if isin_reinv:
                    isin_to_code[isin_reinv] = code

    return [
        {
            "ISIN": str(r["ISIN"]).strip(),
            "Symbol_or_Name": str(r["Symbol_or_Name"]).strip(),
            "AMFI_Code": isin_to_code.get(str(r["ISIN"]).strip(), ""),
        }
        for _, r in mfs.iterrows()
    ]


def _extract_holdings_list(payload, mf_isin: str, mf_name: str) -> list[dict]:
    """Normalizes MF Forecast API JSON response into MF_Underlying_Holdings rows."""
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        raw_list = (
            payload.get("holdings")
            or payload.get("portfolio")
            or (
                payload.get("data", {}) if isinstance(payload.get("data"), dict) else {}
            ).get("holdings")
            or []
        )
    else:
        raw_list = []

    rows = []
    for h in raw_list:
        if not isinstance(h, dict):
            continue
        stock_isin = str(
            h.get("isin") or h.get("stock_isin") or h.get("security_isin") or ""
        ).strip()
        weight = float(
            h.get("weight_pct")
            or h.get("weight")
            or h.get("pct_to_nav")
            or h.get("allocation")
            or 0
        )
        if stock_isin and weight > 0:
            rows.append(
                {
                    "MF_ISIN": mf_isin,
                    "MF_Name": mf_name,
                    "Stock_ISIN": stock_isin,
                    "Stock_Symbol": str(
                        h.get("ticker")
                        or h.get("symbol")
                        or h.get("stock_name")
                        or h.get("instrument_name")
                        or h.get("name")
                        or stock_isin
                    ).strip(),
                    "Weight_Pct": round(weight, 4),
                }
            )
    return rows


def fetch_holdings_for_fund(mf: dict) -> list[dict]:
    """Fetches underlying stock holdings via MF Forecast RapidAPI using AMFI scheme code."""
    if not MF_API_KEY:
        raise ValueError("MF_HOLDINGS_API_KEY is missing in .env.")

    mf_isin = mf["ISIN"]
    mf_name = mf["Symbol_or_Name"]
    amfi_code = mf["AMFI_Code"]
    if not amfi_code:
        return []

    url = f"https://{RAPIDAPI_HOST}/funds/{amfi_code}/holdings"
    headers = {
        "x-rapidapi-host": RAPIDAPI_HOST,
        "x-rapidapi-key": MF_API_KEY,
    }

    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            return _extract_holdings_list(resp.json(), mf_isin, mf_name)
        print(f"    [HTTP {resp.status_code} for {amfi_code}]: {resp.text[:120]}")
    except requests.RequestException as e:
        print(f"    [Request error for {amfi_code}]: {e}")

    return []


def sync_mf_underlying_holdings():
    mfs = get_portfolio_mutual_funds_with_amfi()
    print(f"Found {len(mfs)} unique Mutual Fund ISINs. Fetching underlying stocks...")

    all_rows = []
    for mf in mfs:
        holdings = fetch_holdings_for_fund(mf)
        print(
            f"  - {mf['Symbol_or_Name'][:38]:<38} ({mf['ISIN']} | AMFI:{mf['AMFI_Code'] or 'NA'}): {len(holdings)} stocks"
        )
        all_rows.extend(holdings)
        time.sleep(0.35)

    sh = _get_spreadsheet()
    ws = sh.worksheet("MF_Underlying_Holdings")
    headers = ["MF_ISIN", "MF_Name", "Stock_ISIN", "Stock_Symbol", "Weight_Pct"]
    sheet_values = [headers] + [
        [
            r["MF_ISIN"],
            r["MF_Name"],
            r["Stock_ISIN"],
            r["Stock_Symbol"],
            r["Weight_Pct"],
        ]
        for r in all_rows
    ]

    ws.clear()
    ws.update(values=sheet_values, range_name="A1", value_input_option="USER_ENTERED")
    print(
        f"\nSynced {len(all_rows)} underlying stock rows to 'MF_Underlying_Holdings'."
    )


if __name__ == "__main__":
    sync_mf_underlying_holdings()
