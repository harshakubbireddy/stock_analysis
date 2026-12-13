"""Stock-picking research sub-agent.

The deterministic shortlist (services/stock_picks.py) supplies the numbers.
This bounded ReAct agent deep-dives the top names with a few read-only tools
(fundamentals, news, smart money), then writes the final markdown report.
If the agent fails, the deterministic shortlist is returned as the report.
"""
import hashlib
import re

from langchain.agents import create_agent
from langchain_core.tools import tool

from app.AlAgent.context import stock_analysis_context
from app.AlAgent.llm import llm
from app.AlAgent.prompts import NEWS_TICKER_PROMPT, PICKS_REPORT_FORMATS, PICKS_SYSTEM_PROMPT
from app.core.cache import get_raw, set_raw
from app.schemas.stock_picks import Shortlist
from app.services.smart_money_analysis import get_smart_money_analysis
from app.services.stock_analysis import get_stock_analysis
from app.services.stock_detail import get_news_for_query
from app.services.stock_picks import build_shortlist, shortlist_hash
from app.services.stock_universe import fetch_news_headlines, regex_tickers

REPORT_TTL = 600
NEWS_TTL = 1800
MAX_NEWS_HEADLINES = 20
MAX_NEWS_CANDIDATES = 15
_LLM_TICKER_LINE = re.compile(r"^\s*\$?([A-Z]{1,5}(?:-[A-Z])?)\s*[:|-]\s*\[?(\d+)")
RECURSION_LIMIT = 24  # ~10 tool rounds; keeps latency and cost bounded
DEEP_DIVE_COUNT = 5


def _pct(v, ratio: bool = False) -> str:
    return "n/a" if v is None else f"{v * 100 if ratio else v:.1f}%"


def _num(v) -> str:
    return "n/a" if v is None else f"{v:g}"


def _big(v) -> str:
    if v is None:
        return "n/a"
    return f"${v / 1e9:.1f}B" if v >= 1e9 else f"${v / 1e6:.0f}M"


def render_shortlist(sl: Shortlist) -> str:
    """Compact text of the shortlist: LLM input and deterministic fallback."""
    lines = [
        f"Category: {sl.category}; asset type: {sl.asset_type}",
        f"Screening criteria: {sl.criteria}",
        f"Universe screened: {sl.universe_size}, scored: {sl.scored}, news-sourced: {sl.news_candidates}; "
        f"S&P 500 (SPY) 1y return: {_pct(sl.spy_return_1y_pct)}",
        "Ranked candidates (score 0-100):",
    ]
    for i, c in enumerate(sl.candidates, 1):
        extra = ""
        if c.bucket:
            extra += f" | {c.bucket} bucket, weight {c.weight_pct}%"
        if c.smart_money:
            extra += f" | smart money: {c.smart_money}"
        if c.news_headline:
            extra += f" | news: \"{c.news_headline}\" ({c.news_mentions} headline(s))"
        if c.flags:
            extra += f" | flags: {'; '.join(c.flags)}"
        risk = (
            f"vol {_pct(c.volatility_pct)}, max drawdown {_pct(c.max_drawdown_pct)}, RSI {_num(c.rsi_14)}, "
            f"above 200DMA {c.above_200dma}"
        )
        if c.asset_type == "etf":
            body = (
                f"P/E {_num(c.trailing_pe)}, yield {_pct(c.dividend_yield)}, expense ratio {_num(c.expense_ratio)}%, "
                f"AUM {_big(c.market_cap)} | 1y return {_pct(c.return_1y_pct)}, 3y avg {_pct(c.return_3y_pct)}, "
                f"52w pos {_pct(c.fifty_two_week_position_pct)} | {risk}, beta {_num(c.beta)}"
            )
            tag = c.theme or "n/a"
        else:
            body = (
                f"fwd PE {_num(c.forward_pe)} (sector discount {_pct(c.sector_pe_discount_pct)}), PEG {_num(c.peg_ratio)}, "
                f"P/S {_num(c.price_to_sales)}, P/B {_num(c.price_to_book)} | rev growth {_pct(c.revenue_growth, True)}, "
                f"earnings growth {_pct(c.earnings_growth, True)} | margin {_pct(c.profit_margin, True)}, "
                f"ROE {_pct(c.return_on_equity, True)}, D/E {_num(c.debt_to_equity)} | "
                f"1y return {_pct(c.return_1y_pct)}, 52w pos {_pct(c.fifty_two_week_position_pct)} | {risk} | "
                f"analyst upside {_pct(c.analyst_upside_pct)} ({c.consensus or 'n/a'}), beta {_num(c.beta)}"
            )
            tag = c.sector or "n/a"
        lines.append(f"{i}. {c.symbol} ({c.name}; {tag}) score {c.score} | price {_num(c.price)} | {body}{extra}")
    lines.extend(f"Note: {n}" for n in sl.notes[:5])
    return "\n".join(lines)


def _fallback_report(sl: Shortlist) -> str:
    return (
        "## Picks\n(Automated screen only - deeper research was unavailable.)\n\n"
        f"{render_shortlist(sl)}\n\n"
        "*This is educational commentary, not financial advice.*"
    )


@tool
def get_fundamentals(symbol: str) -> str:
    """Full fundamentals for one ticker: valuation, growth, margins, balance
    sheet, analyst targets and 5y annual financials. Use on shortlist names."""
    data = get_stock_analysis(symbol)
    if data.error:
        return data.error
    return stock_analysis_context(data.model_dump())


@tool
def get_news(symbol: str) -> str:
    """Latest headlines for one ticker (title and publisher)."""
    try:
        items = get_news_for_query(f"{symbol} stock", count=4).items
    except Exception:
        return "News unavailable."
    return "\n".join(f"- {i.title} ({i.publisher or 'n/a'})" for i in items) or "No recent headlines."


@tool
def search_news(query: str) -> str:
    """Latest headlines for a free-text theme, sector or ETF (e.g. 'AI chip demand',
    'value ETFs'). Use for context beyond a single ticker."""
    try:
        items = get_news_for_query(query, count=6).items
    except Exception:
        return "News unavailable."
    return "\n".join(f"- {i.title} ({i.publisher or 'n/a'})" for i in items) or "No recent headlines."


@tool
def get_smart_money_for(symbol: str) -> str:
    """Whether tracked hedge funds (13F) or Congress recently bought/sold this
    ticker. Matches on the company name, so it may miss some names."""
    cached = get_raw(f"pick_metrics:v2:{symbol.upper()}", 6 * 3600) or {}
    word = (cached.get("name") or symbol).split()[0].upper().strip(",.")
    sm = get_smart_money_analysis()
    hits = [
        f"{s.fund_count} fund(s) {s.action.replace('_', ' ')} {s.issuer}, ~${s.combined_value_change / 1e6:.0f}M"
        for s in sm.signals if word in s.issuer.upper()
    ]
    for f in sm.fund_activity:
        hits += [
            f"{f.fund}: {m.action.replace('_', ' ')} {m.issuer} ({m.value_change / 1e6:+.0f}M)"
            for m in f.top_moves if word in m.issuer.upper()
        ]
    if sm.congress.top_buy and word in sm.congress.top_buy.upper():
        hits.append("top congressional buy")
    return "\n".join(hits) or "No notable smart-money activity found for this name."


_agent = create_agent(llm, [get_fundamentals, get_news, search_news, get_smart_money_for])


def _news_candidates(category: str, asset_type: str) -> dict[str, dict]:
    """Tickers surfaced by recent headlines: explicit tags via regex plus an LLM
    pass over the titles. Unvalidated - the screen drops anything it can't price."""
    key = f"picks_news:{category}:{asset_type}"
    hit = get_raw(key, NEWS_TTL)
    if hit is not None:
        return hit
    heads = fetch_news_headlines(category, asset_type)[:MAX_NEWS_HEADLINES]
    hits: dict[str, set[int]] = {}
    for i, h in enumerate(heads):
        for t in regex_tickers(h["title"]):
            hits.setdefault(t, set()).add(i)
    if heads:
        try:
            text = (NEWS_TICKER_PROMPT | llm).invoke({
                "kind": "ETFs" if asset_type == "etfs" else "stocks",
                "headlines": "\n".join(f"[{i + 1}] {h['title']}" for i, h in enumerate(heads)),
            }).content
            for line in text.splitlines():
                m = _LLM_TICKER_LINE.match(line)
                if m and 0 < int(m.group(2)) <= len(heads):
                    hits.setdefault(m.group(1), set()).add(int(m.group(2)) - 1)
        except Exception:
            pass
    ranked = sorted(hits.items(), key=lambda kv: -len(kv[1]))[:MAX_NEWS_CANDIDATES]
    found = {
        sym: {"mentions": len(idx), "headline": heads[min(idx)]["title"][:140]}
        for sym, idx in ranked
    }
    if heads:
        set_raw(key, found)
    return found


def run_stock_picks(category: str, question: str = "", asset_type: str = "stocks") -> str:
    """Build the shortlist, research it, and return a markdown report."""
    if category == "smart_money_buys":
        asset_type = "stocks"  # fund/congress flows are only tracked for individual stocks
    news = {} if category == "smart_money_buys" else _news_candidates(category, asset_type)
    sl = build_shortlist(category, asset_type, news)
    if sl.error or not sl.candidates:
        return f"I couldn't build a pick list right now: {sl.error or 'no candidates passed the screen'}."

    digest = hashlib.sha1(f"{category}|{asset_type}|{shortlist_hash(sl)}|{question}".encode()).hexdigest()
    key = f"picks_report:{digest}"
    cached = get_raw(key, REPORT_TTL)
    if cached:
        return cached["report"]

    prompt = PICKS_SYSTEM_PROMPT.format(
        question=question or category,
        kind="ETF" if asset_type == "etfs" else "stock",
        deep_dive=DEEP_DIVE_COUNT,
        report_format=PICKS_REPORT_FORMATS[category],
        shortlist=render_shortlist(sl),
    )
    try:
        result = _agent.invoke(
            {"messages": [("system", prompt), ("human", question or f"Give me {category} stock picks.")]},
            {"recursion_limit": RECURSION_LIMIT},
        )
        report = result["messages"][-1].content
        if not isinstance(report, str) or not report.strip():
            raise ValueError("empty report")
    except Exception:  # incl. GraphRecursionError: fall back to the deterministic screen
        return _fallback_report(sl)
    set_raw(key, {"report": report})
    return report
