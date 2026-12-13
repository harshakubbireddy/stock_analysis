"""Schemas for the stock-picking research pipeline (deterministic shortlist)."""
from pydantic import BaseModel


class Candidate(BaseModel):
    symbol: str
    name: str = ""
    asset_type: str = "stock"  # stock | etf
    sector: str | None = None
    industry: str | None = None
    theme: str | None = None  # ETF theme/category, e.g. "Large Growth"
    price: float | None = None
    market_cap: float | None = None  # ETFs: total assets
    forward_pe: float | None = None
    trailing_pe: float | None = None
    peg_ratio: float | None = None
    price_to_book: float | None = None
    price_to_sales: float | None = None
    sector_pe_discount_pct: float | None = None  # vs sector median fwd PE; + = cheaper
    revenue_growth: float | None = None  # decimal, 0.12 = 12%
    earnings_growth: float | None = None
    profit_margin: float | None = None
    return_on_equity: float | None = None
    debt_to_equity: float | None = None
    free_cashflow: float | None = None
    beta: float | None = None
    expense_ratio: float | None = None  # percent
    dividend_yield: float | None = None  # percent
    fifty_two_week_position_pct: float | None = None
    return_1y_pct: float | None = None
    return_3y_pct: float | None = None
    volatility_pct: float | None = None  # annualized, from 1y daily closes
    max_drawdown_pct: float | None = None  # negative number
    rsi_14: float | None = None
    above_200dma: bool | None = None
    analyst_upside_pct: float | None = None
    consensus: str | None = None
    score: float = 0
    bucket: str | None = None  # growth | value (balanced portfolio only)
    weight_pct: float | None = None  # balanced portfolio only
    smart_money: str | None = None
    news_mentions: int = 0
    news_headline: str | None = None
    flags: list[str] = []


class Shortlist(BaseModel):
    category: str
    asset_type: str = "stocks"
    criteria: str = ""
    universe_size: int = 0
    scored: int = 0
    news_candidates: int = 0
    spy_return_1y_pct: float | None = None
    candidates: list[Candidate] = []
    notes: list[str] = []
    error: str | None = None
