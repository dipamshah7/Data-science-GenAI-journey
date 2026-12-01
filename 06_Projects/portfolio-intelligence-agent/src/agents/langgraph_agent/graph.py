import os
import sys
from pathlib import Path
from typing import TypedDict
from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import StateGraph, END

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.quant_metrics import (
    get_portfolio_diagnostics,
    write_agent_insight_to_sheet,
)
from src.core.compounding_engine import (
    get_value_and_compounding_report,
    sync_compounding_dashboard_to_sheet,
)
from src.core.exposure_analyzer import (
    compute_lookthrough_sector_and_mcap,
    sync_overlap_analysis_to_sheet,
)
from src.core.mf_evaluator import evaluate_mutual_fund_history
from src.core.smart_watchlist import fetch_stock_news_and_earnings

load_dotenv(PROJECT_ROOT / ".env", override=True)


class PortfolioGraphState(TypedDict):
    user_query: str
    candidate_mf_codes: list[str]
    diagnostics: dict
    value_report: dict
    sector_mcap_report: dict
    candidate_mf_evaluations: list[dict]
    news_context: dict
    overlaps: list[dict]
    has_risk_alerts: bool
    analyst_memo: str
    sheet_log_status: str


def quant_diagnostics_node(state: PortfolioGraphState) -> dict:
    """Node 1: Computes XIRR, Value Scorecards, 10Y Rolling MF History, Sector/Cap Drift, and News."""
    diag = get_portfolio_diagnostics(single_stock_max_pct=5.0, drawdown_alert_pct=-15.0)
    overlaps = diag.get("top_stock_mf_overlaps", [])[:10]

    value_rep = get_value_and_compounding_report(monthly_sip_inr=50000.0)
    sync_compounding_dashboard_to_sheet(monthly_sip_inr=50000.0)

    sector_mcap = compute_lookthrough_sector_and_mcap()
    sync_overlap_analysis_to_sheet()

    candidate_evals = [
        evaluate_mutual_fund_history(code.strip())
        for code in state.get("candidate_mf_codes", [])
        if code and code.strip()
    ]

    # Fetch recent news/earnings for top drawdown or action-flagged stocks
    flagged_syms = [
        s["Symbol"]
        for s in value_rep.get("stock_scorecards", [])
        if "ACCUMULATE" in s.get("Recommended_Action", "")
        or "TRIM" in s.get("Recommended_Action", "")
        or "SELL" in s.get("Recommended_Action", "")
    ][:5]
    news_map = {
        sym: fetch_stock_news_and_earnings(sym, max_items=3) for sym in flagged_syms
    }

    sector_alerts = any(
        "CONCENTRATED" in s.get("Status", "")
        for s in sector_mcap.get("sector_distribution", [])
    )
    alerts_present = bool(
        diag.get("over_concentrated_stocks")
        or diag.get("deep_drawdown_stocks")
        or sector_alerts
        or any(o.get("Total_Portfolio_Pct", 0) > 4.0 for o in overlaps)
    )

    return {
        "diagnostics": diag,
        "value_report": value_rep,
        "sector_mcap_report": sector_mcap,
        "candidate_mf_evaluations": candidate_evals,
        "news_context": news_map,
        "overlaps": overlaps,
        "has_risk_alerts": alerts_present,
    }


def route_after_quant(state: PortfolioGraphState) -> str:
    return (
        "deep_risk_analyst"
        if state.get("has_risk_alerts")
        else "standard_summary_analyst"
    )


def _get_gemini_llm() -> ChatGoogleGenerativeAI:
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Missing GOOGLE_API_KEY or GEMINI_API_KEY in .env")
    return ChatGoogleGenerativeAI(
        model="gemini-3.8-flash",
        temperature=0.1,
        google_api_key=api_key,
    )


def deep_risk_analyst_node(state: PortfolioGraphState) -> dict:
    """Node 2A: Full Compounding, Rebalancing, Sector/Cap Drift, Tax-Lot, and News Decision Memo."""
    llm = _get_gemini_llm()
    prompt = f"""
You are a Senior Indian Long-Term Value & Compounding Portfolio Analyst for Dipam Shah.
Using ONLY the exact deterministic metrics below, write a structured, actionable decision memo covering:

1. **Tax-Free Inflow Rebalancing (Asset Class + SEBI Market-Cap + Sector):**
   - State exact drift across Asset Classes (`Stock`, `Mutual_Fund`, `ETF`, `SGB`) and Market-Cap tiers (`Large Cap`, `Mid Cap`, `Small Cap`, `International / US`).
   - Flag any sector exceeding the 25% single-sector concentration cap and specify where to route next month's SIP/lumpsum.
2. **Direct Stock & Watchlist Value Scorecard (with News & LTCG Tax Check):**
   - List stocks to **ACCUMULATE**, **HOLD**, or **SELL / TRIM**, citing exact `Score_100`, `ROCE_Pct`, `PE`, `Direct_Wt_Pct`, `Tax_Lot_Status` (`100% LTCG Eligible` vs `STCG (<12m)`), and relevant earnings/news headlines.
3. **Mutual Fund 10-Year Rolling Consistency & Folio XIRR Review:**
   - Compare held folios (`CAS_SOA` and `CAS_Demat`) and any `MF_Watchlist` / candidate funds using `Inception_Date`, `Since_Inception_CAGR_Pct`, `Rolling_3Y/5Y/10Y_Median_Pct`, `Sortino_Ratio`, `Max_Drawdown_Pct`, and `Folio_XIRR_Pct`.
4. **Top Look-Through Overlaps & Before-You-Buy Filter:**
   - Identify stocks with highest combined Direct + MF exposure (`Total_Portfolio_Pct`) and concrete steps to avoid over-concentration.

USER QUERY:
{state['user_query']}

VALUE & COMPOUNDING REPORT:
{state['value_report']}

LOOK-THROUGH SECTOR & MARKET-CAP REPORT:
{state['sector_mcap_report']}

PROSPECTIVE CANDIDATE MF EVALUATIONS:
{state['candidate_mf_evaluations']}

RECENT NEWS & EARNINGS HEADLINES FOR FLAGGED STOCKS:
{state['news_context']}

TOP LOOK-THROUGH OVERLAPS:
{state['overlaps']}
"""
    response = llm.invoke(prompt)
    return {"analyst_memo": response.content}


def standard_summary_analyst_node(state: PortfolioGraphState) -> dict:
    """Node 2B: Concise Compounding Health & Rebalancing Summary when no risk alerts fire."""
    llm = _get_gemini_llm()
    prompt = f"""
Summarize portfolio compounding health, asset/market-cap/sector rebalancing plan, and top value compounders using ONLY these exact figures:
User Query: {state['user_query']}
Value Report: {state['value_report']}
Sector & Cap Report: {state['sector_mcap_report']}
Candidate MFs: {state['candidate_mf_evaluations']}
"""
    response = llm.invoke(prompt)
    return {"analyst_memo": response.content}


def log_insights_node(state: PortfolioGraphState) -> dict:
    """Node 3: Persists the generated memo into Google Sheets 'Agent_Insights'."""
    status = write_agent_insight_to_sheet(
        agent_framework="LangGraph_Value_Compounder",
        query_topic=state["user_query"][:80],
        recommendation_summary=state["analyst_memo"][:4000],
    )
    return {"sheet_log_status": status}


def build_portfolio_graph():
    workflow = StateGraph(PortfolioGraphState)
    workflow.add_node("quant_diagnostics", quant_diagnostics_node)
    workflow.add_node("deep_risk_analyst", deep_risk_analyst_node)
    workflow.add_node("standard_summary_analyst", standard_summary_analyst_node)
    workflow.add_node("log_insights", log_insights_node)

    workflow.set_entry_point("quant_diagnostics")
    workflow.add_conditional_edges(
        "quant_diagnostics",
        route_after_quant,
        {
            "deep_risk_analyst": "deep_risk_analyst",
            "standard_summary_analyst": "standard_summary_analyst",
        },
    )
    workflow.add_edge("deep_risk_analyst", "log_insights")
    workflow.add_edge("standard_summary_analyst", "log_insights")
    workflow.add_edge("log_insights", END)
    return workflow.compile()


if __name__ == "__main__":
    graph = build_portfolio_graph()
    initial_state: PortfolioGraphState = {
        "user_query": (
            "Give me my complete long-term compounding and rebalancing plan across asset classes, "
            "market caps, sectors, stocks, and 10Y rolling mutual fund consistency."
        ),
        "candidate_mf_codes": [],
        "diagnostics": {},
        "value_report": {},
        "sector_mcap_report": {},
        "candidate_mf_evaluations": [],
        "news_context": {},
        "overlaps": [],
        "has_risk_alerts": False,
        "analyst_memo": "",
        "sheet_log_status": "",
    }
    final_state = graph.invoke(initial_state)
    print("\n=== LANGGRAPH VALUE COMPOUNDER REPORT ===\n")
    print(final_state["analyst_memo"])
    print(f"\n[{final_state['sheet_log_status']}]")
