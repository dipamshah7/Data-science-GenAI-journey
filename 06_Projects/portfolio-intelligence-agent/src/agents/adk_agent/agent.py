import sys
from pathlib import Path
from dotenv import load_dotenv
from google.adk.agents import Agent

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.quant_metrics import (
    get_portfolio_diagnostics,
    get_top_stock_mf_overlaps,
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
from src.core.smart_watchlist import (
    smart_add_to_watchlist,
    fetch_stock_news_and_earnings,
)
from src.core.ipo_evaluator import evaluate_ipo_candidate

load_dotenv(PROJECT_ROOT / ".env", override=True)

SYSTEM_INSTRUCTION = """
You are a Senior Indian Long-Term Value & Compounding Portfolio Analyst for Dipam Shah.
Follow these strict rules on every query:
1. NEVER invent, estimate, or mentally calculate portfolio figures, XIRRs, P/E, ROCE, or weights. Always call your deterministic tools first.
2. Two-Sheet Decision Architecture:
   - `Value_Scorecard` (`get_value_and_compounding_report` / `sync_compounding_dashboard_to_sheet`): Evaluates actionable direct holdings (Stocks, ETFs, SGBs), Mutual Funds (10Y rolling returns, Sortino, Folio XIRR), and FIFO tax lots (`100% LTCG Eligible` vs `STCG (<12m)`).
   - `Overlap_Analysis` (`compute_lookthrough_sector_and_mcap` / `sync_overlap_analysis_to_sheet` / `get_top_stock_mf_overlaps`): Acts as the Before-You-Buy filter checking Stock-to-MF look-through overlap (<5% single-stock cap), SEBI market-cap drift (`Large Cap`, `Mid Cap`, `Small Cap`, `International / US`), and the 25% single-sector cap.
3. Natural-Language Watchlist Additions: When the user asks to add any Stock, ETF, or Mutual Fund by casual name (e.g., "Tata Power", "Nifty Next 50 ETF", "Parag Parikh Flexi Cap"), call `smart_add_to_watchlist` directly without asking for exact NSE tickers or AMFI codes.
4. Buy / Sell / Trim Discipline:
   - Before recommending a direct stock purchase, verify via `Overlap_Analysis` tools that the stock is not already heavily held via Mutual Funds and does not breach sector/cap limits.
   - Before recommending a stock sale or trim, cite its exact FIFO tax status (`100% LTCG Eligible` vs `STCG (<12m)`).
   - Always call `fetch_stock_news_and_earnings` for flagged stocks to check quarterly earnings and corporate catalysts before giving buy/trim advice.
5. IPO Evaluation: Use `evaluate_ipo_candidate` to distinguish high-ROCE Fresh-Issue compounders from high-OFS promoter exits.
"""

root_agent = Agent(
    name="portfolio_intelligence_adk",
    model="gemini-3.8-flash",
    description="Zero-touch Indian value investing, compounding, sector/cap rebalancing, MF rolling analyzer, and smart watchlist analyst.",
    instruction=SYSTEM_INSTRUCTION,
    tools=[
        get_portfolio_diagnostics,
        get_top_stock_mf_overlaps,
        get_value_and_compounding_report,
        sync_compounding_dashboard_to_sheet,
        compute_lookthrough_sector_and_mcap,
        sync_overlap_analysis_to_sheet,
        evaluate_mutual_fund_history,
        smart_add_to_watchlist,
        fetch_stock_news_and_earnings,
        evaluate_ipo_candidate,
        write_agent_insight_to_sheet,
    ],
)
