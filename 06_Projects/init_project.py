from pathlib import Path

ROOT = Path("portfolio-intelligence-agent")

DIRS = [
    ".github/workflows",
    "config",
    "data/raw",
    "data/processed",
    "secrets",
    "src/core",
    "src/agents/adk_agent",
    "src/agents/langgraph_agent",
    "tests",
]

EMPTY_FILES = [
    "data/raw/.gitkeep",
    "data/processed/.gitkeep",
    "secrets/.gitkeep",
    "config/settings.py",
    "src/__init__.py",
    "src/core/__init__.py",
    "src/core/ingestion.py",
    "src/core/sheets_client.py",
    "src/core/quant_metrics.py",
    "src/agents/__init__.py",
    "src/agents/adk_agent/agent.py",
    "src/agents/langgraph_agent/graph.py",
    "src/main.py",
    "tests/test_ingestion.py",
    "README.md",
]

GITIGNORE_CONTENT = """# Virtual Environments
.venv/
venv/
env/
venv_*/
venv_portfolio-intelligence-agent/

# Secrets & Environment Variables
.env
.env.*
!.env.example
secrets/*
!secrets/.gitkeep
*service_account*.json
*.pem
*.key

# Personal Financial Data
data/raw/*
data/processed/*
!data/**/.gitkeep
*.xlsx
*.xls
*.csv
*.pdf
*.parquet

# Python & IDE Artifacts
__pycache__/
*.py[cod]
.pytest_cache/
.vscode/
.idea/
.DS_Store
"""

ENV_TEMPLATE = """GOOGLE_SHEET_NAME=Portfolio_Master_2026
GOOGLE_APPLICATION_CREDENTIALS=secrets/service_account.json
CAS_PDF_PASSWORD=your_pan_or_password_here
GEMINI_API_KEY=your_gemini_api_key_here
"""


def scaffold():
    for d in DIRS:
        (ROOT / d).mkdir(parents=True, exist_ok=True)
    for f in EMPTY_FILES:
        (ROOT / f).touch(exist_ok=True)

    (ROOT / ".gitignore").write_text(GITIGNORE_CONTENT.strip() + "\n", encoding="utf-8")
    (ROOT / ".env.example").write_text(ENV_TEMPLATE.strip() + "\n", encoding="utf-8")
    (ROOT / ".env").write_text(ENV_TEMPLATE.strip() + "\n", encoding="utf-8")

    print(f"Enterprise project scaffolded at: {ROOT.resolve()}")


if __name__ == "__main__":
    scaffold()
