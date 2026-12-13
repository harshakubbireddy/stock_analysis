# AGENTS.md — Stock Analysis App

Context for any LLM assistant (Devin, Claude, Cursor, etc.) working on this repo. Read this first, then the linked files for area-specific rules.

## What this app is

A stock market research app: a FastAPI backend that pulls live market data, sentiment, congressional trades, and institutional 13F filings, plus a Next.js frontend with a TailAdmin-inspired dashboard. A **Generative UI** AI chat agent is **planned but not yet built** — it will render real dashboard components inline in the chat by calling existing services as tools (see `plan.md`).

## Repo layout

```
backend/   FastAPI backend — data services only (no LLM yet)
frontend/  Next.js 16 + React 19 + Tailwind v4 + TypeScript
Mentor-mode.md  "I Build, You Guide" mentoring rules
plan.md         AI agent design + step-by-step build plan
README.md       Project overview, setup, endpoints
```

## Backend (`backend/app/`)

**Entry:** `main.py` — FastAPI app, CORS, registers 3 routers: `congress`, `market`, `thirteenf`.

**Routers (`api/`):**
- `market.py` — `/api/market/*` (overview, sentiment, cnn-fng, crypto-fng, trending, stock/{symbol}, news, news/more)
- `congress.py` — `/api/congress/{traders,trades}`
- `thirteenf.py` — `/api/thirteenf/{funds,holdings/{cik},transactions/{cik}}`
- `stocks.py` — **placeholder, not registered**

**Services (`services/`) — all data logic lives here:**
- `market_data.py` — yfinance quotes for US/India indices, crypto, US sector ETFs (5d daily + 1d hourly sparklines).
- `sentiment.py` — VIX (yfinance), CNN Fear & Greed (`fear-greed` pkg), Crypto Fear & Greed (alternative.me API).
- `stock_detail.py` — yfinance stock quote/PE/52w/intraday; news via yfinance → Google News RSS fallback.
- `trending.py` — yfinance `screen` for most active / gainers / losers.
- `congress.py` — House Clerk PTR PDFs parsed with `pdfplumber`; SQLite-cached index (6h) + PDF cache + trades response cache.
- `thirteenf.py` — SEC EDGAR 13F-HR XML parsing; holdings + diff of two latest filings (new_buy/add/trim/exit); SQLite-cached (1h).
- `macro.py` — bond-market data for AI chat tools: Treasury yields (^IRX/^FVX/^TNX/^TYX via yfinance; auto-detects Yahoo's yield vs yield×10 convention), bond ETFs (SHY/IEF/TLT/TIP/LQD/HYG), CPI report (FRED fredgraph CSV: CPIAUCSL headline / CPILFESL core, no key needed), upcoming US economic events (FairEconomy public calendar JSON). Cached: bonds 5m, CPI 6h, events 1h.
- `smart_money_analysis.py` — cross-source smart-money aggregation for AI chat: reuses `thirteenf.get_latest_transactions` for a curated 6-fund subset (`ANALYSIS_FUNDS`) + `congress.get_trades` for all `TRADERS`; produces summary, key points, high-conviction signals (issuers bought by multiple funds), per-fund activity, congress buy/sell flow. Cached 1h; each fund/trader call fails gracefully.
- `stock_data.py` — **placeholder, not used.**

**AI agent (`AlAgent/`):** LangGraph chat agent — `llm.py` (`ChatOpenAI` pointed at OpenRouter (override with `LLM_BASE_URL`), configured by `LLM_API_KEY`, `LARGE_LLM` (`llm`), `SMALL_LLM` (`llm_small`); loads `.env` then `.env.langsmith` with `override=True` BEFORE importing langchain so `LANGSMITH_*` tracing vars are in `os.environ` before langchain-core's `lru_cache`-backed env reads), `graph.py` (guardrail → agent+tools → news → synthesize), `tools.py` (`@tool`s returning `{"component": ..., "props": ...}` for generative UI), `prompts.py` (all prompt templates incl. per-tool `TAKE_FORMATS` + `SYNTHESIS_PROMPT`), `context.py` (`CONTEXT_BUILDERS`: tool props → compact text for the LLM), `stockAgent.py` (CLI test). The `synthesize` node writes one data+news take per component tool called this turn (cached 10m in `core/cache`), emitted as a final `AIMessage`; the news node's `ai_take` is news-only. API: `POST /api/ai/chat` (`api/ai.py`) streams SSE: `{"type": "text"}` and `{"type": "component"}` events. Frontend renders assistant text as markdown (`react-markdown`, `prose-news-summary`). Tools: `greet_user`, `stock_market_overview` (indices + sectors + VIX/CNN Fear & Greed via `sentiment.get_stock_sentiment`), `trending_stocks` (most active / gainers / losers), `crypto_market_overview` (`market_data.get_crypto_quotes` + `sentiment.get_crypto_sentiment`), `bond_market_overview`, `cpi_report`, `upcoming_economic_events`, `smart_money` (reuses congress + 13F services), `stock_analysis_by_symbol`, `stock_picks` (text-only; see below).

**LangSmith tracing:** Observability for the LangGraph agent + LLM calls. Driven entirely by env vars (no code changes per call site) — `langchain-core` auto-traces when `LANGSMITH_TRACING=true` + `LANGSMITH_API_KEY` are set. Keys live in `backend/.env.langsmith` (gitignored via `.env.*` in `.gitignore`, with `!.env.example` kept tracked); `llm.py` loads it before any langchain import. Vars: `LANGSMITH_TRACING` (master switch), `LANGSMITH_API_KEY` (`lsv2_sk_...`), `LANGSMITH_PROJECT` (UI project name, default `stock-analysis-app`), `LANGSMITH_ENDPOINT` (default hosted). The `langsmith` package is a transitive dep of `langchain-core` but is pinned explicitly in `requirements.txt`. View traces at https://smith.langchain.com.

**Stock picking:** `tools.stock_picks(category, question, asset_type)` (`asset_type` = `stocks`|`etfs`) -> `AlAgent/picks_agent.py` (`run_stock_picks`). Candidates: curated lists + `yf.screen` (`services/stock_universe.py`; ETF universes are symbol->theme dicts) + **news-sourced tickers** (`_news_candidates`: Google News headlines per category, regex `(NASDAQ: X)`/`$X` plus an LLM extraction pass; unvalidated names are dropped when yfinance can't price them). `services/stock_picks.py` fetches metrics (threaded, cached 6h as `pick_metrics:v2:*`) and batched price stats (volatility, max drawdown, RSI, 200DMA), scores by percentile rank with per-category weights (stocks: value incl. sector-relative P/E, growth, quality, momentum, upside, risk, news, smart-money; ETFs: value, momentum, cost, risk, news), adds flags (value trap, overbought, below 200DMA, high volatility, news-sourced), and builds balanced portfolios (stocks 60/40 growth/value max 2 per sector; ETFs 50/50, one ETF per theme, style-checked). A bounded `langchain.agents.create_agent` ReAct sub-agent (tools: fundamentals, news, search_news, smart-money lookup; recursion_limit 24) writes the markdown report (`prompts.PICKS_REPORT_FORMATS`); falls back to the plain shortlist on failure. The report is NOT relayed by the chat agent: `graph.py` routes `stock_picks` ToolMessages straight to news -> synthesize, which puts the report in the News Summary card's AI's Take. Categories: `beat_sp500`, `undervalued`, `ai_undervalued`, `balanced_portfolio`, `smart_money_buys` (stocks only). Shortlist cached 30m (`stock_picks:v2:*`), report 10m, news extraction 30m.

**Schemas (`schemas/`):** Pydantic models matching each response — `market`, `sentiment`, `stock_detail`, `trending`, `congress`, `thirteenf`, `macro` (bonds/CPI/events), `smart_money`, `stock_picks`.

**Cache (`core/cache.py`):** Persistent SQLite-backed response cache (default: `backend/data/app.db`). Shared by all services. Replaces the old in-memory dict caches that were lost on restart. API: `cached_model(key, Model, ttl)` / `store_model(key, model)` for Pydantic models; `get_raw(key, ttl)` / `set_raw(key, value)` for plain JSON. Configurable via `CACHE_DB_PATH` in settings.

**Config (`core/config.py`):** `Settings` via `pydantic-settings` — `API_HOST`, `API_PORT`, `CORS_ORIGINS`, `SEC_USER_AGENT`, `CACHE_DB_PATH`. Reads `.env`.

**Dependencies (`requirements.txt`):** fastapi, uvicorn, yfinance, pandas, numpy, ta, fear-greed, pydantic, pydantic-settings, python-dotenv, httpx, pdfplumber. (Plus langchain, langchain-openai, langgraph for the AI agent.)

## Frontend (`frontend/src/`)

**Rules:** Read `frontend/AGENTS.md` (Next.js 16 / React 19 / Tailwind v4 breaking changes) and `frontend/UI_STYLE_GUIDE.md` (TailAdmin-inspired design system) before editing any frontend code.

**Pages (`app/`):** `/` (Overview), `/trending`, `/smart-money`, `/ai-analysis` (static mockup). `layout.tsx` renders the `Sidebar` + main wrapper.

**Components (`components/`):** Dashboard widgets for each page — `MarketOverviewDashboard`, `MarketSnapshotStrip`, `SectorHeatmap`, `SentimentCards`, `FearGreedGauge`, `NewsFeed`, `QuoteCard`, `StockDetailPanel`, `TrendingDashboard`, `SmartMoneyDashboard`, `CongressTradesPanel`, `ThirteenFDashboard`, `Sidebar`. (`components/index.ts` is an empty placeholder.)

**Hooks (`hooks/`):** One per backend endpoint group — `useMarketOverview`, `useSentiment`, `useFngDetail`, `useTrending`, `useStockDetail`, `useNewsFeed`, `useCongressTrades`, `useThirteenF`. (`hooks/index.ts` is an empty placeholder.)

**Lib (`lib/`):** `api.ts` (shared Axios client, `NEXT_PUBLIC_API_BASE_URL`, 30s timeout), `utils.ts` (`cn()` helper).

**Types (`types/`):** TS interfaces mirroring backend schemas.

**Design system:** `tailadmin-theme.css` tokens + `UI_STYLE_GUIDE.md` rules. Use `ui-card`, `ui-button`, `ui-input`, `ui-badge`, `ui-table`, `ui-icon-box`, `ui-container`, `ui-page` primitives. `brand-500` (`#465fff`) for primary/active. Support light + dark themes.

## Data flow

```
Frontend hook → src/lib/api.ts (Axios) → FastAPI router → service → external source
External sources: yfinance, SEC EDGAR, House Clerk PDFs, alternative.me, Google News RSS, fear-greed pkg
```

## Conventions

- Backend: FastAPI routers are thin wrappers over `services/`; all data logic and external calls live in `services/`. Pydantic schemas in `schemas/` define response shapes. Defensive try/except per external call (services degrade gracefully, returning `error` fields rather than crashing). All services cache responses in the shared SQLite cache (`core/cache.py`) with per-endpoint TTLs; cache survives restarts.
- Frontend: server pages are thin shells that render a client dashboard component; data fetching lives in hooks, not components. Follow the UI style guide primitives; never revert to default Next.js styling.
- No git commits exist yet (repo is untracked).

## Known placeholders / TODO

- `backend/app/api/stocks.py`, `backend/app/services/stock_data.py` — empty placeholders.
- `frontend/src/components/index.ts`, `frontend/src/hooks/index.ts` — empty barrel placeholders.
- `frontend/src/app/ai-analysis/page.tsx` — live AI chat (`AiChatDashboard` + `useChat`, SSE against `/api/ai/chat`); generative components render via the registry in `components/ChatComponent.tsx`.
- `ta` (technical analysis) is in `requirements.txt` but unused.
- The AI agent (LangGraph + pluggable LLM + tools wrapping existing services + Generative UI rendering of existing components) is designed in `plan.md` but not implemented.

## Mentoring mode

`Mentor-mode.md` establishes an "I Build, You Guide" rule: the user builds the app themselves to learn. Default to guiding (approaches, trade-offs, questions, pseudo-code) rather than writing full implementations, unless the user explicitly asks for code.

## Split module layout

- `frontend/src/components/ChatComponent.tsx` is the small generative-UI registry. Its implementations live in `components/chat/`, with separate market, news, macro, smart-money, stock-analysis, chart, and financials components plus shared formatters. Their extracted types live in `types/chat.ts` and `types/stockAnalysis.ts`.
- `frontend/src/components/ThirteenFDashboard.tsx` handles fund selection and loading/error states; `ThirteenFTransactions.tsx` contains transaction cards and grouped summaries.
- `backend/app/services/stock_analysis.py` retains the cached stock-analysis entry point; `stock_analysis_helpers.py` contains financial-statement, analyst, calendar, and chart helpers.
- `backend/app/services/thirteenf.py` retains HTTP fetching, caching, and public service functions; `thirteenf_parser.py` contains XML parsing and filing selection. Extracted helper names remain importable from the original service modules.

## Verification

- Frontend (from `frontend/`): `npm run lint`, `./node_modules/.bin/tsc --noEmit --incremental false`, and `npm run build`.
- No committed automated test suite or frontend `test` script currently exists. For behavior-preserving refactors, compare mocked service outputs and rendered React markup against the pre-change revision, including null, zero, negative, and missing-data cases.
- Backend offline smoke checks can use `.venv/bin/python -B` from `backend/`, import `app.main.app`, and exercise `/` and `/health` via FastAPI `TestClient`, plus `app.openapi()`. Set process-local `LLM_API_KEY=dummy` and `LARGE_LLM=verification-only` to avoid requiring real LLM credentials; these checks do not invoke the model or fetch market data.
