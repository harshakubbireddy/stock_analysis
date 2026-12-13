"""Candidate universes for stock picking: curated lists + yfinance screeners,
plus an issuer-name -> ticker resolver for 13F / congress names."""
import re

import yfinance as yf

from app.core.cache import get_raw, set_raw
from app.services.stock_detail import get_news_for_query

SP500_LARGE_CAPS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "BRK-B", "LLY",
    "JPM", "V", "UNH", "XOM", "MA", "COST", "HD", "PG", "JNJ", "ABBV",
    "NFLX", "CRM", "BAC", "WMT", "ORCL", "CVX", "MRK", "KO", "AMD", "PEP",
    "ADBE", "TMO", "LIN", "ACN", "MCD", "CSCO", "ABT", "WFC", "GE", "IBM",
    "NOW", "QCOM", "INTU", "TXN", "CAT", "DIS", "AMGN", "VZ", "PFE", "AXP",
    "GS", "UBER", "ISRG", "BKNG", "PGR", "T", "RTX", "SPGI", "LOW", "HON",
    "UNP", "BLK", "NEE", "TJX", "AMAT", "MU", "ETN", "COP", "LMT", "SYK",
    "PANW", "DE", "ADI", "LRCX", "KLAC", "MDT", "C", "CB", "GILD",
    "SBUX", "BMY", "CMCSA", "INTC", "CVS", "MO", "PYPL", "NKE", "TGT", "MDLZ",
]

AI_STOCKS = [
    "NVDA", "MSFT", "GOOGL", "META", "AMZN", "AMD", "AVGO", "TSM", "PLTR", "ORCL",
    "CRM", "NOW", "SNOW", "ADBE", "MU", "ARM", "SMCI", "DELL", "ANET", "MRVL",
    "INTC", "QCOM", "AMAT", "LRCX", "ASML", "PATH", "AI", "SOUN", "CRWD", "PANW",
    "IBM", "TSLA", "UBER", "DDOG", "MDB", "NET", "VRT", "CEG", "VST",
]

GROWTH_STOCKS = [
    "NVDA", "META", "AMZN", "NFLX", "TSLA", "CRM", "NOW", "UBER", "PANW", "CRWD",
    "ISRG", "AVGO", "AMD", "SHOP", "DDOG", "ABNB", "PLTR", "ANET", "MELI", "LLY",
    "TTD", "DXCM", "ENPH", "FTNT", "ADBE",
]

VALUE_STOCKS = [
    "BRK-B", "JPM", "XOM", "CVX", "JNJ", "PFE", "MRK", "BAC", "WFC", "C",
    "CVS", "VZ", "T", "INTC", "GM", "F", "KO", "PEP", "MO", "BMY",
    "GILD", "CMCSA", "TGT", "DOW", "HPQ", "CSCO", "IBM", "MET", "PRU", "COP",
]

# ETF universes: symbol -> theme. Balanced portfolios take at most one ETF per
# theme so near-duplicates (VUG/SCHG/IWF...) don't crowd the list.
GROWTH_ETFS = {
    "VUG": "large_growth", "SCHG": "large_growth", "IWF": "large_growth", "MGK": "large_growth",
    "SPYG": "large_growth", "IVW": "large_growth", "QQQ": "nasdaq100", "QQQM": "nasdaq100",
    "VGT": "tech", "XLK": "tech", "VOT": "mid_growth", "IWP": "mid_growth",
    "VBK": "small_growth", "IWO": "small_growth",
}
VALUE_ETFS = {
    "VTV": "large_value", "SCHV": "large_value", "IWD": "large_value", "IVE": "large_value",
    "SPYV": "large_value", "VYM": "dividend", "SCHD": "dividend", "DGRO": "dividend",
    "VIG": "dividend", "VBR": "small_value", "IWN": "small_value", "VOE": "mid_value",
    "IWS": "mid_value", "EFV": "intl_value", "RPV": "pure_value",
}
BROAD_ETFS = {"VOO": "broad", "VTI": "broad", "SPY": "broad", "IVV": "broad", "RSP": "equal_weight"}
AI_ETFS = {
    "AIQ": "ai", "BOTZ": "robotics", "SMH": "semis", "SOXX": "semis", "QTUM": "quantum",
    "IGPT": "ai", "CHAT": "ai", "ROBO": "robotics", "XLK": "tech", "VGT": "tech",
    "IGV": "software", "CLOU": "cloud", "WCLD": "cloud", "ARKQ": "robotics", "ARKK": "innovation",
}
ETF_UNIVERSE = {
    "beat_sp500": {**GROWTH_ETFS, **BROAD_ETFS, **AI_ETFS},
    "undervalued": {**VALUE_ETFS, **BROAD_ETFS},
    "ai_undervalued": AI_ETFS,
    "balanced_portfolio": {**GROWTH_ETFS, **VALUE_ETFS},
}

# Headline searches per category (stocks / ETFs) used to surface news-driven ideas.
NEWS_QUERIES = {
    "stocks": {
        "beat_sp500": ["stocks to buy that could beat the S&P 500", "analyst upgrade growth stock"],
        "undervalued": ["undervalued stocks to buy now", "stocks analysts say are cheap"],
        "ai_undervalued": ["undervalued AI stocks to buy", "AI stock analyst upgrade"],
        "balanced_portfolio": ["best growth stocks to buy", "best value stocks to buy"],
        "smart_money_buys": ["hedge fund buys stock 13F", "stocks Congress members bought"],
    },
    "etfs": {
        "beat_sp500": ["best ETFs to beat the S&P 500", "top performing ETFs"],
        "undervalued": ["best value ETFs to buy", "cheap ETFs undervalued sectors"],
        "ai_undervalued": ["best AI ETFs to buy", "AI ETF inflows"],
        "balanced_portfolio": ["best growth ETFs to buy", "best value ETFs to buy"],
    },
}
NEWS_PER_QUERY = 10
_TICKER_HINT = re.compile(
    r"(?:NASDAQ|NYSE|NYSEARCA|NYSE American|AMEX|Nasdaq|NYSE Arca)\s*:\s*([A-Z]{1,5}(?:-[A-Z])?)"
    r"|\$([A-Z]{1,5})\b"
)

SCREENERS = {
    "beat_sp500": ["growth_technology_stocks", "undervalued_growth_stocks"],
    "undervalued": ["undervalued_large_caps", "undervalued_growth_stocks"],
    "ai_undervalued": ["growth_technology_stocks", "undervalued_growth_stocks"],
    "balanced_portfolio": ["undervalued_large_caps", "growth_technology_stocks"],
}

CURATED = {
    "beat_sp500": GROWTH_STOCKS + SP500_LARGE_CAPS,
    "undervalued": VALUE_STOCKS + SP500_LARGE_CAPS,
    "ai_undervalued": AI_STOCKS,
    "balanced_portfolio": GROWTH_STOCKS + VALUE_STOCKS,
    "smart_money_buys": [],
}

SCREENER_COUNT = 25
MAX_UNIVERSE = 90
_SUFFIX = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|ltd|plc|holdings?|group|"
    r"class [a-c]|cl [a-c]|com|new|del|n v|sa|ag|etf|trust)\b\.?",
    re.IGNORECASE,
)


def _screen(name: str) -> list[str]:
    try:
        quotes = yf.screen(name, count=SCREENER_COUNT).get("quotes", [])
    except Exception:
        return []
    return [q["symbol"] for q in quotes if q.get("symbol") and "." not in q["symbol"]]


def get_universe(category: str) -> list[str]:
    """Curated seeds first (stable ordering), then screener hits; deduped, capped."""
    symbols = list(CURATED.get(category, []))
    for name in SCREENERS.get(category, []):
        symbols.extend(_screen(name))
    seen: set[str] = set()
    unique = [s for s in symbols if not (s in seen or seen.add(s))]
    return unique[:MAX_UNIVERSE]


def _normalize(name: str) -> str:
    cleaned = _SUFFIX.sub(" ", name.replace(".", " ").replace(",", " "))
    return re.sub(r"\s+", " ", cleaned).strip()


def resolve_ticker(issuer: str) -> str | None:
    """13F issuers are names ('NVIDIA CORP'); look up a US-listed equity ticker."""
    if not issuer:
        return None
    if re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", issuer.strip()):
        return issuer.strip()
    query = _normalize(issuer)
    if not query:
        return None
    key = f"ticker_resolve:{query.lower()}"
    hit = get_raw(key, 30 * 86400)
    if hit is not None:
        return hit.get("symbol")
    symbol = None
    try:
        for q in yf.Search(query, max_results=6, news_count=0).quotes:
            sym = q.get("symbol", "")
            if q.get("quoteType") == "EQUITY" and sym and "." not in sym:
                symbol = sym
                break
    except Exception:
        return None
    set_raw(key, {"symbol": symbol})
    return symbol


def etf_universe(category: str) -> dict[str, str]:
    return dict(ETF_UNIVERSE.get(category, {}))


def fetch_news_headlines(category: str, asset_type: str = "stocks") -> list[dict]:
    """Recent headlines for the category's queries: [{title, summary, url}], deduped."""
    seen: set[str] = set()
    out: list[dict] = []
    for query in NEWS_QUERIES.get(asset_type, {}).get(category, []):
        try:
            items = get_news_for_query(query, count=NEWS_PER_QUERY).items
        except Exception:
            continue
        for item in items:
            if item.title and item.title not in seen:
                seen.add(item.title)
                out.append({"title": item.title, "summary": item.summary or ""})
    return out


def regex_tickers(text: str) -> list[str]:
    """Explicit ticker tags in a headline, e.g. '(NASDAQ: NVDA)' or '$NVDA'."""
    return [a or b for a, b in _TICKER_HINT.findall(text)]
