import re
from datetime import date, datetime
from pathlib import Path
import casparser
import pandas as pd

MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
    "NV": 11,
    "OC": 10,
    "DE": 12,
    "JA": 1,
    "FE": 2,
    "MR": 3,
    "AP": 4,
    "MY": 5,
    "JN": 6,
    "JL": 7,
    "AU": 8,
    "SP": 9,
}


def calculate_xirr(
    cashflows: list[tuple[date, float]], guess: float = 0.12
) -> float | None:
    """Pure-Python Newton-Raphson XIRR solver (no numpy/scipy DLLs required)."""
    if len(cashflows) < 2:
        return None
    amounts = [cf[1] for cf in cashflows]
    if not (any(a < 0 for a in amounts) and any(a > 0 for a in amounts)):
        return None

    cashflows = sorted(cashflows, key=lambda x: x[0])
    d0 = cashflows[0][0]
    days = [(cf[0] - d0).days / 365.0 for cf in cashflows]

    rate = guess
    for _ in range(120):
        if rate <= -0.9999:
            rate = -0.5
        npv = sum(amt / ((1.0 + rate) ** t) for amt, t in zip(amounts, days))
        d_npv = sum(
            -t * amt / ((1.0 + rate) ** (t + 1.0)) for amt, t in zip(amounts, days)
        )
        if abs(d_npv) < 1e-10:
            break
        new_rate = rate - npv / d_npv
        if abs(new_rate - rate) < 1e-7:
            return round(new_rate * 100, 2)
        rate = new_rate
    return round(rate * 100, 2)


def _infer_sgb_issue_date(symbol: str) -> date | None:
    """Infers SGB issue date (maturity year minus 8 years) from NSE SGB symbol."""
    m = re.search(r"SGB([A-Z]{2,3})(\d{2})", symbol.upper())
    if not m:
        return None
    mon_str, yr_str = m.group(1), m.group(2)
    month = MONTH_MAP.get(mon_str)
    if not month:
        return None
    return date(2000 + int(yr_str) - 8, month, 15)


def _parse_trade_date(raw_val) -> date | None:
    """Parses both YYYY-MM-DD and DD-MM-YYYY tradebook dates cleanly without pandas warnings."""
    if pd.isna(raw_val):
        return None
    if isinstance(raw_val, (datetime, date, pd.Timestamp)):
        return (
            raw_val.date() if isinstance(raw_val, (datetime, pd.Timestamp)) else raw_val
        )

    s = str(raw_val).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _read_zerodha_tradebook_file(file: Path) -> pd.DataFrame:
    """Finds the true header row containing 'isin' (case-insensitive) in Zerodha Tradebook files."""
    if file.suffix.lower() == ".csv":
        raw = pd.read_csv(file, header=None)
        header_idx = raw[
            raw.apply(
                lambda r: r.astype(str).str.strip().str.lower().eq("isin").any(), axis=1
            )
        ].index
        if len(header_idx) == 0:
            return pd.DataFrame()
        return pd.read_csv(file, skiprows=header_idx[0])

    if file.suffix.lower() in {".xlsx", ".xls"}:
        xl = pd.ExcelFile(file)
        frames = []
        for sheet in xl.sheet_names:
            raw = pd.read_excel(xl, sheet_name=sheet, header=None)
            header_idx = raw[
                raw.apply(
                    lambda r: r.astype(str).str.strip().str.lower().eq("isin").any(),
                    axis=1,
                )
            ].index
            if len(header_idx) > 0:
                frames.append(
                    pd.read_excel(xl, sheet_name=sheet, skiprows=header_idx[0])
                )
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    return pd.DataFrame()


def compute_portfolio_xirrs(
    df_master: pd.DataFrame,
    cas_pdf_path: Path,
    cas_password: str,
    tradebook_dir: Path,
) -> dict:
    """
    Computes folio-level Mutual Fund XIRR (keyed by (Source, ISIN)) and
    ISIN-level Stock/ETF/SGB XIRR, plus Asset-Class and Overall Portfolio XIRR.
    """
    flows_by_key: dict[tuple[str, str], list[tuple[date, float]]] = {}

    # 1. Mutual Fund Cashflows from Detailed CAS PDF (per folio)
    if cas_pdf_path.exists():
        cas_data = casparser.read_cas_pdf(str(cas_pdf_path), cas_password)
        if hasattr(cas_data, "folios"):
            for folio in cas_data.folios:
                folio_num = str(getattr(folio, "folio", "") or "").strip()
                clean_folio = folio_num.split("/")[0].strip() if folio_num else "NA"

                for scheme in folio.schemes:
                    isin = (scheme.isin or "").strip()
                    scheme_name = (scheme.scheme or "").strip()
                    if not isin:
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
                    source_label = (
                        f"{'CAS_Demat' if is_demat else 'CAS_SOA'} ({clean_folio})"
                    )
                    key = (source_label, isin)

                    for txn in getattr(scheme, "transactions", []) or []:
                        amt = float(getattr(txn, "amount", 0) or 0)
                        txn_date = getattr(txn, "date", None)
                        if not txn_date or amt == 0:
                            continue
                        if isinstance(txn_date, str):
                            txn_date = datetime.strptime(
                                txn_date[:10], "%Y-%m-%d"
                            ).date()
                        flows_by_key.setdefault(key, []).append((txn_date, -amt))

    # 2. Direct Stock & ETF Cashflows from multi-year Zerodha Tradebook CSVs/XLSXs
    net_qty_by_isin: dict[str, float] = {}
    seen_trade_ids: set[str] = set()
    tb_trades_loaded = 0

    if tradebook_dir.exists():
        for file in sorted(tradebook_dir.glob("*")):
            df_tb = _read_zerodha_tradebook_file(file)
            if df_tb.empty:
                continue

            cols = {str(c).strip().lower().replace("_", " "): c for c in df_tb.columns}
            if {"isin", "trade date", "trade type", "quantity", "price"}.issubset(
                cols.keys()
            ):
                trade_id_col = cols.get("trade id")

                for _, row in df_tb.iterrows():
                    if trade_id_col:
                        tid = str(row[trade_id_col]).strip()
                        if tid and tid.lower() != "nan":
                            if tid in seen_trade_ids:
                                continue
                            seen_trade_ids.add(tid)

                    isin = str(row[cols["isin"]]).strip()
                    if not isin or isin.lower() == "nan":
                        continue

                    t_date = _parse_trade_date(row[cols["trade date"]])
                    if t_date is None:
                        continue

                    t_type = str(row[cols["trade type"]]).lower().strip()
                    qty = float(
                        pd.to_numeric(row[cols["quantity"]], errors="coerce") or 0
                    )
                    price = float(
                        pd.to_numeric(row[cols["price"]], errors="coerce") or 0
                    )
                    val = qty * price

                    if val > 0:
                        if t_type == "buy":
                            cf = -val
                            net_qty_by_isin[isin] = net_qty_by_isin.get(isin, 0.0) + qty
                        else:
                            cf = val
                            net_qty_by_isin[isin] = net_qty_by_isin.get(isin, 0.0) - qty

                        flows_by_key.setdefault(("Zerodha_Eq", isin), []).append(
                            (t_date, cf)
                        )
                        tb_trades_loaded += 1

    print(
        f"[Info] Loaded {tb_trades_loaded} unique equity/ETF trades from {tradebook_dir.name}."
    )

    # 2b. Reconcile any pre-FY21 opening units (bought before 2021-04-01)
    for _, row in df_master[df_master["Asset_Class"].isin(["Stock", "ETF"])].iterrows():
        isin = str(row["ISIN"]).strip()
        held_units = float(row["Units"] or 0)
        avg_buy = float(row["Avg_Buy_Price"] or 0)
        tracked_net_units = net_qty_by_isin.get(isin, 0.0)

        missing_units = round(held_units - tracked_net_units, 4)
        if missing_units > 0.01 and avg_buy > 0:
            flows_by_key.setdefault(("Zerodha_Eq", isin), []).append(
                (date(2021, 4, 1), -(missing_units * avg_buy))
            )

    # 3. Fallback Cashflows for SGBs (if not present in Tradebooks)
    for _, row in df_master.iterrows():
        src = str(row["Source"]).strip()
        isin = str(row["ISIN"]).strip()
        asset_class = str(row["Asset_Class"]).strip()
        inv_val = float(row["Invested_Value"] or 0)
        if asset_class == "SGB" and (src, isin) not in flows_by_key and inv_val > 0:
            issue_dt = _infer_sgb_issue_date(str(row["Symbol_or_Name"]))
            if issue_dt:
                flows_by_key[(src, isin)] = [(issue_dt, -inv_val)]

    # 4. Compute Per-Row (Source, ISIN), Per-Asset-Class, and Overall Portfolio XIRR
    today = date.today()
    curr_val_by_key = (
        df_master.groupby(["Source", "ISIN"])["Current_Value"].sum().to_dict()
    )
    asset_class_by_key = (
        df_master.groupby(["Source", "ISIN"])["Asset_Class"].first().to_dict()
    )

    xirr_by_key: dict[tuple[str, str], float] = {}
    flows_by_asset_class: dict[str, list[tuple[date, float]]] = {}
    all_portfolio_flows: list[tuple[date, float]] = []

    for key, flows in flows_by_key.items():
        curr_val = float(curr_val_by_key.get(key, 0.0))
        if curr_val > 0:
            res = calculate_xirr(flows + [(today, curr_val)])
            if res is not None:
                xirr_by_key[key] = res

            ac = asset_class_by_key.get(key, "Other")
            flows_by_asset_class.setdefault(ac, []).extend(flows)
            all_portfolio_flows.extend(flows)

    xirr_by_asset_class: dict[str, float] = {}
    for ac, ac_flows in flows_by_asset_class.items():
        ac_curr_val = sum(
            float(curr_val_by_key.get(k, 0.0))
            for k in flows_by_key
            if asset_class_by_key.get(k) == ac
        )
        if ac_curr_val > 0:
            ac_res = calculate_xirr(ac_flows + [(today, ac_curr_val)])
            if ac_res is not None:
                xirr_by_asset_class[ac] = ac_res

    tracked_total_curr = sum(float(curr_val_by_key.get(k, 0.0)) for k in flows_by_key)
    overall_xirr = (
        calculate_xirr(all_portfolio_flows + [(today, tracked_total_curr)])
        if tracked_total_curr > 0
        else None
    )

    return {
        "xirr_by_key": xirr_by_key,
        "xirr_by_asset_class": xirr_by_asset_class,
        "overall_portfolio_xirr": overall_xirr,
    }
