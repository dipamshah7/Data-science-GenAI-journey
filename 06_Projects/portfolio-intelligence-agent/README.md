# Portfolio Intelligence Agent (Indian Long-Term Value & Compounding)

A zero-cost personal finance analytics engine and multi-agent AI copilot built in Python 3.11 for long-term value investing across **Indian Direct Equities, ETFs, Sovereign Gold Bonds (SGBs), and Mutual Funds (`CAS_Demat` & `CAS_SOA`)**.

Instead of relying on fragmented broker views, the pipeline unifies all holdings into a multi-tab Google Sheet (`Portfolio_Master_2026`), computes exact Newton-Raphson folio XIRRs and FIFO LTCG/STCG tax lots, and exposes deterministic quantitative tools to **Google ADK** and **LangGraph** agents powered by **Gemini**.

---

## Key Capabilities

### 1. Unified Multi-Source Ingestion & Live Valuation
* **Zerodha Kite & Coin:** Parses equity, ETF, and SGB holdings alongside multi-year tradebooks (`zerodha_tradebooks/`) with trade-ID deduplication.
* **CAMS / KFintech CAS PDF:** Extracts both `CAS_Demat` and `CAS_SOA` mutual fund folios, maps ISINs to AMFI scheme codes, fetches live daily NAVs via `mfapi.in`, and pulls underlying stock weights into `MF_Underlying_Holdings`.

### 2. Quantitative & Compounding Engine
* **Newton-Raphson XIRR Engine (`xirr_engine.py`):** Computes portfolio-wide, asset-class, and composite `(Source, ISIN)` folio XIRRs, including pre-FY21 opening lot reconciliation.
* **Zero-Touch Fundamentals (`fundamentals_fetcher.py`):** Scrapes public Screener.in ratios (`ROCE %`, `ROE %`, `P/E`, `P/B`, `Debt/Equity`, `5Y Profit Growth`, `Dividend Yield`) and Yahoo Finance metadata into `Fundamentals_Cache`.
* **5-Pillar Value Scorecard (`compounding_engine.py`):** Scores held and watchlist stocks (`0–100`) and tags each holding with FIFO tax eligibility (`100% LTCG Eligible` vs. `STCG <12m`).
* **10-Year Rolling Mutual Fund Analyzer (`mf_evaluator.py`):** Evaluates full NAV history for `Inception_Date`, `Since_Inception_CAGR`, `1Y / 3Y / 5Y / 10Y Rolling Median Returns`, `Sortino Ratio`, and `Max Drawdown %`.
* **Self-Calibrating SEBI Rank & Sector Exposure (`exposure_analyzer.py`):** Syncs semi-annual AMFI / Nifty 100 / Midcap 150 / Smallcap 250 classifications (`AMFI_Cap_Classification`) to compute true look-through market-cap drift and enforce a **25% single-sector concentration cap**.
* **Smart Watchlist & IPO Evaluator (`smart_watchlist.py`, `ipo_evaluator.py`):** Resolves casual stock, ETF, or mutual fund names to NSE tickers/AMFI codes, fetches recent quarterly earnings/news catalysts, and screens IPO candidates on Fresh Issue vs. OFS mix and ROCE.

### 3. Two-Sheet Decision Architecture (`Portfolio_Master_2026`)
| Google Sheet Tab | Decision Purpose | Key Sections |
| :--- | :--- | :--- |
| **`Value_Scorecard`** | **Direct Action (Sell / Trim / Hold / Buy)** | 1. Tax-Free Inflow Asset Rebalancing<br>2. Direct Stock & Watchlist Scorecard + FIFO Tax Lots<br>2B. ETF & Index Tracker Scorecard<br>3. Mutual Fund 10Y Rolling History & Folio XIRR<br>4. 3Y / 5Y / 10Y / 15Y Compounding Trajectory |
| **`Overlap_Analysis`** | **Before-You-Buy Concentration Filter** | 1. Stock-to-MF Look-Through Overlap (`Direct + Indirect INR`, `<5%` Single-Stock Cap)<br>2. SEBI Market-Cap & International Rebalancing (`45% Large / 25% Mid / 20% Small / 10% US`)<br>3. Look-Through Sector Exposure (`25%` Single-Sector Cap) |

### 4. Dual Multi-Agent AI Workflows
* **Google ADK Interactive Copilot (`src/agents/adk_agent/agent.py`):** Conversational analyst for natural-language watchlist additions, earnings/news checks, IPO screening, and portfolio Q&A.
* **LangGraph Automated Risk & Rebalancing Pipeline (`src/agents/langgraph_agent/graph.py`):** Conditional state graph (`quant_diagnostics` $\rightarrow$ `deep_risk_analyst` / `standard_summary_analyst` $\rightarrow$ `log_insights`) that writes timestamped memos to `Agent_Insights`.

---

## Project Structure

portfolio-intelligence-agent/
├── config/
│   └── settings.py                 # Central configuration & target thresholds
├── data/
│   ├── raw/                        # Local Zerodha Excel, tradebooks & CAS PDF (gitignored)
│   └── processed/                  # Intermediate normalized outputs
├── secrets/                        # Google Service Account JSON (gitignored)
├── src/
│   ├── agents/
│   │   ├── adk_agent/agent.py      # Google ADK conversational portfolio agent
│   │   └── langgraph_agent/graph.py# LangGraph automated rebalancing & risk graph
│   └── core/
│       ├── ingestion.py            # Zerodha & CAS PDF parser -> Master_Portfolio
│       ├── mf_holdings_loader.py   # AMFI scheme mapper & underlying stock weights
│       ├── xirr_engine.py          # Newton-Raphson XIRR & tradebook cash-flow engine
│       ├── quant_metrics.py        # Diagnostics, look-through overlaps & cached Sheets client
│       ├── fundamentals_fetcher.py # Screener.in & yfinance fundamentals sync
│       ├── compounding_engine.py   # Value_Scorecard builder & FIFO LTCG/STCG matcher
│       ├── exposure_analyzer.py    # SEBI rank resolver & Overlap_Analysis builder
│       ├── mf_evaluator.py         # 10Y rolling return, Sortino & drawdown engine
│       ├── smart_watchlist.py      # Name-to-ticker/AMFI resolver & earnings news fetcher
│       ├── ipo_evaluator.py        # IPO Fresh Issue vs. OFS & moat screener
│       └── run_pipeline.py         # End-to-end 6-step orchestrator
├── .env.example                    # Environment variable template
├── requirements.txt
└── README.md