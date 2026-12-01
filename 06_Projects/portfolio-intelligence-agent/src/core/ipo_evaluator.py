import requests
import pandas as pd


def evaluate_ipo_candidate(
    company_name: str,
    sector: str,
    upper_price_band: float,
    post_issue_eps: float,
    sector_avg_pe: float,
    fresh_issue_cr: float,
    ofs_cr: float,
    roce_pct: float,
    qib_subscription_x: float = 0.0,
    nii_subscription_x: float = 0.0,
    gmp_pct: float = 0.0,
) -> dict:
    """
    Scores an Indian Mainboard IPO for Long-Term Value Investors vs. Listing Gains.
    """
    total_issue = fresh_issue_cr + ofs_cr
    fresh_pct = (
        round((fresh_issue_cr / total_issue) * 100, 1) if total_issue > 0 else 0.0
    )
    ipo_pe = round(upper_price_band / post_issue_eps, 2) if post_issue_eps > 0 else 0.0
    pe_discount_pct = (
        round(((sector_avg_pe - ipo_pe) / sector_avg_pe) * 100, 1)
        if (sector_avg_pe > 0 and ipo_pe > 0)
        else 0.0
    )

    score = 50
    flags = []

    # 1. Fresh Issue vs Offer-For-Sale (OFS) Check
    if fresh_pct >= 65:
        score += 15
        flags.append(f"Growth-oriented: {fresh_pct}% Fresh Issue stays in company")
    elif fresh_pct < 30:
        score -= 15
        flags.append(f"Heavy Promoter/PE Exit: {100 - fresh_pct:.1f}% OFS")

    # 2. Valuation Margin of Safety vs Listed Peers
    if 0 < ipo_pe and pe_discount_pct >= 15:
        score += 20
        flags.append(
            f"Valued at {pe_discount_pct}% discount ({ipo_pe}x) vs sector P/E ({sector_avg_pe}x)"
        )
    elif ipo_pe > sector_avg_pe * 1.15 or ipo_pe <= 0:
        score -= 20
        flags.append(
            f"Rich/Loss-making valuation (IPO P/E: {ipo_pe}x vs Sector: {sector_avg_pe}x)"
        )

    # 3. Return on Capital & Institutional Demand
    if roce_pct >= 18:
        score += 10
        flags.append(f"Healthy pre-IPO ROCE ({roce_pct}%)")
    if qib_subscription_x >= 15:
        score += 10
        flags.append(f"Strong QIB institutional demand ({qib_subscription_x}x)")

    score = max(0, min(100, score))

    if score >= 75:
        verdict = "APPLY FOR LONG-TERM CORE"
    elif score >= 55 and (qib_subscription_x >= 10 or gmp_pct >= 20):
        verdict = "APPLY FOR LISTING GAINS ONLY (Rich for long-term hold)"
    else:
        verdict = "AVOID (Insufficient margin of safety)"

    return {
        "Company": company_name,
        "Sector": sector,
        "IPO_PE": ipo_pe,
        "Sector_PE": sector_avg_pe,
        "Valuation_Discount_Pct": pe_discount_pct,
        "Fresh_Issue_Pct": fresh_pct,
        "Value_Score": score,
        "Verdict": verdict,
        "Key_Flags": flags,
    }
