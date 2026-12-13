"""Tools the AI agent can call.

Tools that return a dict with a "component" key produce UI components.
Tools that return a string produce text answers — and go back to the agent
so it can summarize the result into its reply.
The @tool docstring tells the LLM when to call each tool.
"""
from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel

from app.AlAgent.picks_agent import run_stock_picks
from app.services.macro import (
    get_bond_market_overview,
    get_cpi_report,
    get_upcoming_economic_events,
)
from app.services.market_data import get_crypto_quotes, get_market_overview
from app.services.sentiment import get_crypto_sentiment, get_stock_sentiment
from app.services.smart_money_analysis import get_smart_money_analysis
from app.services.stock_analysis import get_stock_analysis
from app.services.trending import get_trending


def _component_response(name: str, data: BaseModel) -> dict:
    return {"component": name, "props": data.model_dump()}


@tool
def greet_user() -> str:
    """Call this when the user says hi, hello, or greets you."""
    return (
        "Hi! How are you? How may I help you? "
        "I can help with stock-related queries."
    )


@tool
def stock_market_overview() -> dict:
    """Call this when the user asks about the overall stock market today —
    US/India indices, sector performance, or market sentiment (VIX, CNN
    Fear & Greed). For crypto prices use crypto_market_overview; for
    today's top movers use trending_stocks."""
    props = get_market_overview().model_dump()
    props["sentiment"] = [card.model_dump() for card in get_stock_sentiment().cards]
    return {"component": "stock_market_overview", "props": props}


@tool
def trending_stocks() -> dict:
    """Call this when the user asks about trending stocks, today's biggest
    movers, top gainers, top losers, or the most actively traded stocks."""
    return _component_response("trending_stocks", get_trending())


@tool
def crypto_market_overview() -> dict:
    """Call this when the user asks about crypto, Bitcoin, Ethereum, or
    other cryptocurrency prices and crypto market sentiment today."""
    return {
        "component": "crypto_market_overview",
        "props": {
            "quotes": [q.model_dump() for q in get_crypto_quotes()],
            "fear_greed": get_crypto_sentiment().model_dump(),
        },
    }


@tool
def bond_market_overview() -> dict:
    """Call this when the user asks about the bond market, Treasury yields,
    yield curve, or fixed income today. This covers Treasury yields and bond
    ETFs only — for inflation/CPI use the cpi_report tool, and for the
    economic calendar use the upcoming_economic_events tool."""
    return _component_response("bond_market_overview", get_bond_market_overview())


@tool
def cpi_report() -> dict:
    """Call this when the user asks about inflation, CPI, consumer price
    index, or price data. This is separate from the bond market tool."""
    return _component_response("cpi_report", get_cpi_report())


@tool
def upcoming_economic_events() -> dict:
    """Call this when the user asks about upcoming economic events, the
    economic calendar, Fed events, or macro reports this week. This is
    separate from the bond market and CPI tools."""
    events = get_upcoming_economic_events()
    return {
        "component": "upcoming_economic_events",
        "props": {"events": [event.model_dump() for event in events]},
    }


@tool
def smart_money() -> dict:
    """Call this when the user asks about smart money, hedge fund moves,
    whale activity, institutional flows, what big funds (Berkshire,
    Bridgewater, Citadel, ARK, Soros...) are buying/selling, or
    congressional (politician) stock trading."""
    return _component_response("smart_money", get_smart_money_analysis())


@tool
def stock_picks(
    category: Literal[
        "beat_sp500", "undervalued", "ai_undervalued", "balanced_portfolio", "smart_money_buys"
    ],
    question: str = "",
    asset_type: Literal["stocks", "etfs"] = "stocks",
) -> str:
    """Call this when the user wants stock or ETF RECOMMENDATIONS or a list of
    investments to buy. Set asset_type to "etfs" if the user asks for ETFs/funds,
    otherwise "stocks". Pick the category:
    - beat_sp500: stocks that could outperform the S&P 500 / best growth picks
    - undervalued: undervalued / cheap / value stocks (any sector)
    - ai_undervalued: undervalued AI stocks
    - balanced_portfolio: build a balanced portfolio of growth and value stocks
    - smart_money_buys: a buy list based on what hedge funds / Congress are buying
    Pass the user's original request in `question`. Candidates come from a
    market screen and from news headlines. Runs a research agent
    (takes a while); its finished report is shown to the user automatically in
    the AI's Take card, so do not repeat it. For ONE named ticker use stock_analysis_by_symbol; for a
    summary of smart-money flows without a buy list use smart_money."""
    return run_stock_picks(category, question, asset_type)


@tool
def stock_analysis_by_symbol(symbol: str) -> dict:
    """Call this when the user asks about a specific stock by ticker symbol
    (e.g. AAPL, TSLA, MSFT, NVDA, GOOGL). Returns a full analysis: price,
    52-week range, valuation (PE, PEG, P/B), growth, profitability,
    balance sheet, analyst price targets + consensus, and charts. Always
    pass the ticker symbol in uppercase."""
    return _component_response("stock_analysis_by_symbol", get_stock_analysis(symbol))
