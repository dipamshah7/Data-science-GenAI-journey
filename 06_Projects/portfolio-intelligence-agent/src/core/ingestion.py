import math
import os
import sys
from pathlib import Path
import pandas as pd
import casparser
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
CAS_PASSWORD = os.getenv("CAS_PDF_PASSWORD", "")

ZERODHA_EXCEL_PATH = PROJECT_ROOT / "data" / "raw" / "zerodha_holdings.xlsx"
CAS_PDF_PATH = PROJECT_ROOT / "data" / "raw" / "cas_statement.pdf"


def _clean_float(val, default: float = 0.0) -> float:
    """Guarantees finite JSON-safe floats (prevents NaN/Inf gspread errors)."""
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _classify_mf_category(
    scheme_name: str, isin: str, zerodha_cat_map: dict[str, str]
) -> str:
    """Returns granular SEBI Mutual Fund category matching Zerodha's Instrument Type taxonomy."""
    if isin in zerodha_cat_map and zerodha_cat_map[isin]:
        return zerodha_cat_map[isin]

    name = scheme_name.lower()
    if any(
        k in name for k in ("index", "etf", "fof", "fund of fund", "fang+", "nasdaq")
    ):
        return "Others - Index Funds/ETFs"
    if "large & mid" in name or "large and mid" in name:
        return "Equity - Large & Mid Cap"
    if "flexi cap" in name or "flexicap" in name:
        return "Equity - Flexi Cap"
    if "small cap" in name or "smallcap" in name:
        return "Equity - Small Cap"
    if "mid cap" in name or "midcap" in name:
        return "Equity - Mid Cap"
    if "large cap" in name or "bluechip" in name:
        return "Equity - Large Cap"
    if "elss" in name or "tax saver" in name:
        return "Equity - ELSS"
    if "contra" in name:
        return "Equity - Contra"
    if any(k in name for k in ("liquid", "overnight", "debt")):
        return "Debt"
    return "Equity - Diversified"


def parse_zerodha_excel(file_path: Path) -> tuple[pd.DataFrame, dict[str, str]]:
    """
    Parses direct Equities, ETFs, and SGBs from Zerodha Console XLSX.
    Extracts {ISIN: Instrument Type} from the Mutual Funds tab so CAS Mutual Funds
    inherit Zerodha's granular SEBI categories without duplicating holdings.
    """
    if not file_path.exists():
        raise FileNotFoundError(f"Zerodha file not found at {file_path}")

    xl = pd.ExcelFile(file_path)
    frames = []
    zerodha_mf_categories: dict[str, str] = {}

    for sheet in xl.sheet_names:
        if sheet.strip().lower() == "combined":
            continue

        raw = pd.read_excel(xl, sheet_name=sheet, header=None)
        header_idx = raw[
            raw.apply(lambda r: r.astype(str).str.contains("ISIN").any(), axis=1)
        ].index
        if len(header_idx) == 0:
            continue

        df = (
            pd.read_excel(xl, sheet_name=sheet, skiprows=header_idx[0])
            .dropna(subset=["ISIN"])
            .copy()
        )

        if "Instrument Type" in df.columns:
            for _, r in df.iterrows():
                isin = str(r.get("ISIN", "")).strip()
                cat = str(r.get("Instrument Type", "")).strip()
                if isin and cat and cat.lower() != "nan":
                    zerodha_mf_categories[isin] = cat
            continue

        qty_cols = [
            c
            for c in [
                "Quantity Available",
                "Quantity Pledged (Margin)",
                "Quantity Pledged (Loan)",
            ]
            if c in df.columns
        ]
        df["Units"] = (
            df[qty_cols].apply(pd.to_numeric, errors="coerce").fillna(0.0).sum(axis=1)
        )
        df = df[df["Units"] > 0]

        def classify_asset(row):
            isin = str(row["ISIN"]).strip()
            if isin.startswith("IN00"):
                return "SGB"
            if isin.startswith("INF"):
                return "ETF"
            return "Stock"

        normalized = pd.DataFrame(
            {
                "Source": "Zerodha_Eq",
                "Asset_Class": df.apply(classify_asset, axis=1),
                "Symbol_or_Name": df["Symbol"]
                .fillna("UNKNOWN")
                .astype(str)
                .str.strip(),
                "ISIN": df["ISIN"].fillna("").astype(str).str.strip(),
                "Category_Sector": df.get(
                    "Sector", pd.Series("Unknown", index=df.index)
                )
                .fillna("Unknown")
                .astype(str)
                .str.strip(),
                "Units": pd.to_numeric(df["Units"], errors="coerce")
                .fillna(0.0)
                .round(4),
                "Avg_Buy_Price": pd.to_numeric(df["Average Price"], errors="coerce")
                .fillna(0.0)
                .round(4),
                "Fallback_Price": pd.to_numeric(
                    df["Previous Closing Price"], errors="coerce"
                )
                .fillna(0.0)
                .round(4),
            }
        )
        frames.append(normalized)

    if not frames:
        return pd.DataFrame(), zerodha_mf_categories

    result = pd.concat(frames, ignore_index=True)
    result = result.drop_duplicates(subset=["ISIN"], keep="first").reset_index(
        drop=True
    )
    return result, zerodha_mf_categories


def parse_external_cas(
    pdf_path: Path, password: str, zerodha_cat_map: dict[str, str]
) -> pd.DataFrame:
    """
    Parses ALL active Mutual Fund folios from CAMS/KFintech CAS PDF.
    Labels holdings as 'CAS_Demat (<Folio>)' vs 'CAS_SOA (<Folio>)' with granular SEBI categories.
    """
    if not pdf_path.exists():
        print(f"CAS PDF not found at {pdf_path}, skipping external CAS.")
        return pd.DataFrame()

    cas_data = casparser.read_cas_pdf(str(pdf_path), password)
    rows = []

    if hasattr(cas_data, "folios"):
        for folio in cas_data.folios:
            folio_num = str(getattr(folio, "folio", "") or "").strip()
            clean_folio = folio_num.split("/")[0].strip() if folio_num else "NA"

            for scheme in folio.schemes:
                isin = (scheme.isin or "").strip()
                scheme_name = (scheme.scheme or "").strip()
                units = _clean_float(scheme.close)
                if not isin or units <= 0:
                    continue

                s_lower = scheme_name.lower()
                f_lower = folio_num.lower()
                advisor = str(getattr(scheme, "advisor", "") or "").lower()
                is_demat = (
                    "(demat)" in s_lower
                    or (
                        "demat" in s_lower
                        and "non demat" not in s_lower
                        and "non-demat" not in s_lower
                    )
                    or "demat" in f_lower
                    or "inz000031633" in advisor
                )
                holding_mode = "CAS_Demat" if is_demat else "CAS_SOA"

                nav = _clean_float(getattr(scheme.valuation, "nav", 0))
                curr_val = _clean_float(getattr(scheme.valuation, "value", 0))
                inv_val = _clean_float(getattr(scheme.valuation, "cost", 0)) or curr_val

                rows.append(
                    {
                        "Source": f"{holding_mode} ({clean_folio})",
                        "Asset_Class": "Mutual_Fund",
                        "Symbol_or_Name": scheme_name,
                        "ISIN": isin,
                        "Category_Sector": _classify_mf_category(
                            scheme_name, isin, zerodha_cat_map
                        ),
                        "Units": round(units, 4),
                        "Avg_Buy_Price": round(inv_val / units, 4) if units else 0.0,
                        "Fallback_Price": round(nav, 4),
                    }
                )

    return pd.DataFrame(rows)


def push_to_google_sheet(df: pd.DataFrame):
    """Writes normalized holdings + unified live price formulas to Master_Portfolio."""
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(
        str(SERVICE_ACCOUNT_FILE), scopes=scopes
    )
    gc = gspread.authorize(creds)

    sh = gc.open(SHEET_NAME)
    ws = sh.worksheet("Master_Portfolio")

    headers = [
        "Source",
        "Asset_Class",
        "Symbol_or_Name",
        "ISIN",
        "Category_Sector",
        "Units",
        "Avg_Buy_Price",
        "Invested_Value",
        "Live_Price",
        "Current_Value",
    ]

    rows_to_write = [headers]

    for idx, row in df.reset_index(drop=True).iterrows():
        r = idx + 2
        asset_class = str(row["Asset_Class"] or "Unknown")
        units = _clean_float(row["Units"])
        avg_price = _clean_float(row["Avg_Buy_Price"])
        fallback = _clean_float(row["Fallback_Price"])

        f_invested = f"=F{r}*G{r}"
        f_live = (
            f'=IF(C{r}="", "", '
            f'IF(B{r}="Mutual_Fund", IFERROR(VLOOKUP(D{r}, AMFI_NAV!B:G, 6, FALSE), {fallback}), '
            f'IF(B{r}="SGB", IFERROR(GOOGLEFINANCE("NSE:"&C{r}, "price"), IFERROR(GOOGLEFINANCE("CURRENCY:XAUINR")/31.1035, {fallback})), '
            f'IFERROR(GOOGLEFINANCE("NSE:"&C{r}, "price"), {fallback}))))'
        )
        f_current = f"=F{r}*I{r}"

        rows_to_write.append(
            [
                str(row["Source"] or ""),
                asset_class,
                str(row["Symbol_or_Name"] or ""),
                str(row["ISIN"] or ""),
                str(row["Category_Sector"] or ""),
                units,
                avg_price,
                f_invested,
                f_live,
                f_current,
            ]
        )

    ws.clear()
    ws.update(values=rows_to_write, range_name="A1", value_input_option="USER_ENTERED")
    print(f"Success! Synced {len(df)} holdings to '{SHEET_NAME} -> Master_Portfolio'.")


if __name__ == "__main__":
    df_zerodha, zerodha_mf_cats = parse_zerodha_excel(ZERODHA_EXCEL_PATH)
    print(f"Parsed {len(df_zerodha)} Zerodha direct equity/ETF/SGB holdings.")

    df_cas = parse_external_cas(CAS_PDF_PATH, CAS_PASSWORD, zerodha_mf_cats)
    print(f"Parsed {len(df_cas)} total CAS mutual fund folios (Demat + SOA).")

    df_master = pd.concat([df_zerodha, df_cas], ignore_index=True)
    if not df_master.empty:
        push_to_google_sheet(df_master)
