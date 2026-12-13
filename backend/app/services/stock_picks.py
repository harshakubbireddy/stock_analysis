"""Deterministic stock/ETF screening for the AI picks agent.

Pipeline: universe (curated + screeners + news-sourced tickers) -> threaded
yfinance metrics + batched price stats (volatility, drawdown, RSI, 200DMA) ->
percentile-rank scoring with per-category factor weights (sector-relative
valuation for stocks, cost/risk for ETFs) -> flags -> shortlist.
The LLM never ranks on raw numbers; it only researches this shortlist.
"""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from statistics import median

import yfinance as yf

from app.core.cache import cached_model, get_raw, set_raw, store_model
from app.schemas.stock_picks import Candidate, Shortlist
from app.services.stock_analysis_helpers import _round
from app.services.stock_universe import GROWTH_ETFS, VALUE_ETFS, etf_universe, get_universe, resolve_ticker

CATEGORIES = ["beat_sp500", "undervalued", "ai_undervalued", "balanced_portfolio", "smart_money_buys"]
ASSET_TYPES = ["stocks", "etfs"]

METRICS_TTL = 6 * 3600
SHORTLIST_TTL = 1800
MIN_MARKET_CAP = 2e9
MIN_ETF_ASSETS = 5e8
MIN_FIELDS = {"stocks": 5, "etfs": 4}
TOP_N = 8
MAX_WORKERS = 8
MISSING_RANK = 0.35  # neutral-ish penalty for factors with no data
MIN_SECTOR_PEERS = 4

# factor group -> weight, per category (normalized in _score)
WEIGHTS = {
    "beat_sp500": {"growth": 0.28, "momentum": 0.22, "quality": 0.22, "upside": 0.10, "value": 0.08, "risk": 0.05, "news": 0.05},
    "undervalued": {"value": 0.40, "quality": 0.18, "upside": 0.18, "growth": 0.08, "momentum": 0.04, "risk": 0.07, "news": 0.05},
    "ai_undervalued": {"value": 0.30, "growth": 0.22, "quality": 0.14, "upside": 0.18, "momentum": 0.04, "risk": 0.05, "news": 0.07},
    "smart_money_buys": {"smart": 0.30, "quality": 0.22, "value": 0.14, "growth": 0.08, "upside": 0.13, "risk": 0.05, "news": 0.08},
}
GROWTH_WEIGHTS = {"growth": 0.35, "momentum": 0.22, "quality": 0.18, "upside": 0.12, "risk": 0.08, "news": 0.05}
VALUE_WEIGHTS = {"value": 0.40, "quality": 0.22, "upside": 0.17, "growth": 0.08, "risk": 0.08, "news": 0.05}

ETF_WEIGHTS = {
    "beat_sp500": {"momentum": 0.45, "risk": 0.15, "cost": 0.15, "value": 0.05, "news": 0.10},
    "undervalued": {"value": 0.45, "cost": 0.15, "risk": 0.15, "momentum": 0.15, "news": 0.10},
    "ai_undervalued": {"value": 0.30, "momentum": 0.30, "cost": 0.15, "risk": 0.15, "news": 0.10},
}
ETF_GROWTH_WEIGHTS = {"momentum": 0.45, "risk": 0.20, "cost": 0.15, "value": 0.10, "news": 0.10}
ETF_VALUE_WEIGHTS = {"value": 0.40, "risk": 0.20, "cost": 0.15, "momentum": 0.15, "news": 0.10}

CRITERIA = {
    "stocks": {
        "beat_sp500": "Growth, momentum and quality weighted highest, with analyst upside, valuation, risk and news interest as tiebreakers.",
        "undervalued": "Cheap forward P/E, PEG, P/S, P/B (also vs sector median) backed by quality, free cash flow and analyst upside; value-trap flags applied.",
        "ai_undervalued": "AI-exposed names ranked on valuation (incl. vs sector), growth, quality and analyst upside.",
        "balanced_portfolio": "Top growth names (60%) plus top value names (40%), max 2 per sector, equal-weighted within each bucket.",
        "smart_money_buys": "Names bought/added by multiple 13F funds or congress, filtered for quality, valuation and upside.",
    },
    "etfs": {
        "beat_sp500": "Momentum (1y/3y return) first, then volatility/drawdown, low expense ratio and valuation.",
        "undervalued": "Cheap holdings (low P/E, higher yield) with low costs, controlled risk and positive momentum.",
        "ai_undervalued": "AI/tech theme ETFs ranked on P/E, momentum, expense ratio and risk.",
        "balanced_portfolio": "Top growth ETFs (50%) plus top value ETFs (50%), one ETF per theme to avoid overlap, equal-weighted within each bucket.",
    },
}

# (field, group, higher_is_better); fields set on Candidate
STOCK_FACTORS = [
    ("forward_pe", "value", False), ("peg_ratio", "value", False),
    ("price_to_sales", "value", False), ("price_to_book", "value", False),
    ("sector_pe_discount_pct", "value", True),
    ("revenue_growth", "growth", True), ("earnings_growth", "growth", True),
    ("profit_margin", "quality", True), ("return_on_equity", "quality", True),
    ("debt_to_equity", "quality", False),
    ("return_1y_pct", "momentum", True), ("fifty_two_week_position_pct", "momentum", True),
    ("analyst_upside_pct", "upside", True),
    ("volatility_pct", "risk", False), ("max_drawdown_pct", "risk", True),
]
ETF_FACTORS = [
    ("trailing_pe", "value", False), ("dividend_yield", "value", True),
    ("return_1y_pct", "momentum", True), ("return_3y_pct", "momentum", True),
    ("fifty_two_week_position_pct", "momentum", True),
    ("expense_ratio", "cost", False),
    ("volatility_pct", "risk", False), ("max_drawdown_pct", "risk", True),
]
POSITIVE_ONLY = {"forward_pe", "peg_ratio", "price_to_sales", "price_to_book", "trailing_pe"}


def _fetch_metrics(symbol: str) -> dict | None:
    key = f"pick_metrics:v2:{symbol}"
    hit = get_raw(key, METRICS_TTL)
    if hit is not None:
        return hit or None
    try:
        info = yf.Ticker(symbol).info or {}
    except Exception:
        return None
    qtype = (info.get("quoteType") or "").upper()
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    low, high = info.get("fiftyTwoWeekLow"), info.get("fiftyTwoWeekHigh")
    target = info.get("targetMeanPrice")
    three_y = info.get("threeYearAverageReturn")
    metrics = {
        "symbol": symbol,
        "name": info.get("shortName") or info.get("longName") or symbol,
        "asset_type": "etf" if qtype == "ETF" else "stock" if qtype == "EQUITY" else qtype.lower(),
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "theme": info.get("category"),
        "price": _round(price),
        "market_cap": info.get("marketCap") or info.get("totalAssets"),
        "forward_pe": _round(info.get("forwardPE")),
        "trailing_pe": _round(info.get("trailingPE")) if qtype == "ETF" else None,
        "peg_ratio": _round(info.get("pegRatio") or info.get("trailingPegRatio")),
        "price_to_book": _round(info.get("priceToBook")),
        "price_to_sales": _round(info.get("priceToSalesTrailing12Months")),
        "revenue_growth": _round(info.get("revenueGrowth"), 3),
        "earnings_growth": _round(info.get("earningsGrowth"), 3),
        "profit_margin": _round(info.get("profitMargins"), 3),
        "return_on_equity": _round(info.get("returnOnEquity"), 3),
        "debt_to_equity": _round(info.get("debtToEquity")),
        "free_cashflow": info.get("freeCashflow"),
        "beta": _round(info.get("beta") or info.get("beta3Year")),
        "expense_ratio": _round(info.get("netExpenseRatio") or (info.get("annualReportExpenseRatio") or 0) * 100 or None, 3),
        "dividend_yield": _round(info.get("dividendYield") if qtype == "ETF" else None),
        "return_3y_pct": round(three_y * 100, 1) if isinstance(three_y, (int, float)) else None,
        "fifty_two_week_position_pct": (
            round((price - low) / (high - low) * 100, 1)
            if price and low is not None and high and high != low else None
        ),
        "analyst_upside_pct": round((target - price) / price * 100, 1) if price and target else None,
        "consensus": info.get("recommendationKey"),
    }
    set_raw(key, metrics if info else {})
    return metrics if info else None


def _rsi(close, period: int = 14) -> float | None:
    delta = close.diff().dropna()
    if len(delta) < period + 1:
        return None
    up = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean().iloc[-1]
    down = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean().iloc[-1]
    return 100.0 if down == 0 else round(float(100 - 100 / (1 + up / down)), 1)


def _price_stats(symbols: list[str]) -> tuple[dict[str, dict], float | None]:
    """1y return, volatility, max drawdown, RSI, 200DMA trend per symbol (one
    batched download) plus SPY's 1y return."""
    try:
        closes = yf.download(
            symbols + ["SPY"], period="1y", interval="1d", progress=False, auto_adjust=True
        )["Close"]
    except Exception:
        return {}, None
    stats: dict[str, dict] = {}
    for col in closes.columns:
        s = closes[col].dropna()
        if len(s) <= 20 or not s.iloc[0]:
            continue
        daily = s.pct_change().dropna()
        stats[col] = {
            "return_1y_pct": round(float(s.iloc[-1] / s.iloc[0] - 1) * 100, 1),
            "volatility_pct": round(float(daily.std() * (252 ** 0.5)) * 100, 1),
            "max_drawdown_pct": round(float((s / s.cummax() - 1).min()) * 100, 1),
            "rsi_14": _rsi(s),
            "above_200dma": bool(s.iloc[-1] > s.tail(200).mean()) if len(s) >= 150 else None,
        }
    spy = stats.pop("SPY", {}).get("return_1y_pct")
    return stats, spy


def _percentile_ranks(values: list[float | None], higher_better: bool) -> list[float | None]:
    valid = sorted(v for v in values if v is not None)
    if len(valid) < 3:
        return [None] * len(values)
    out: list[float | None] = []
    for v in values:
        if v is None:
            out.append(None)
            continue
        below = sum(1 for x in valid if x < v)
        equal = sum(1 for x in valid if x == v)
        rank = (below + (equal - 1) / 2) / (len(valid) - 1)
        out.append(rank if higher_better else 1 - rank)
    return out


def _group_scores(cands: list[Candidate], factors: list[tuple[str, str, bool]]) -> list[dict[str, float]]:
    """Per candidate: factor group -> mean percentile rank (0-1), plus the
    non-ranked `smart` and `news` signals (0 when absent)."""
    per_group: list[dict[str, list[float]]] = [{} for _ in cands]
    for field, group, higher in factors:
        raw = [getattr(c, field) for c in cands]
        if field in POSITIVE_ONLY:
            raw = [v if v is not None and v > 0 else None for v in raw]
        for i, rank in enumerate(_percentile_ranks(raw, higher)):
            per_group[i].setdefault(group, []).append(MISSING_RANK if rank is None else rank)
    out = [{g: sum(r) / len(r) for g, r in groups.items()} for groups in per_group]
    for g, c in zip(out, cands):
        g["smart"] = 1.0 if c.smart_money else 0.0
        g["news"] = min(c.news_mentions, 3) / 3
    return out


def _score(groups: dict[str, float], weights: dict[str, float]) -> float:
    total = sum(weights.values())
    return round(sum(w * groups.get(g, MISSING_RANK) for g, w in weights.items()) / total * 100, 1)


def _add_sector_valuation(cands: list[Candidate]) -> None:
    by_sector: dict[str, list[float]] = {}
    for c in cands:
        if c.sector and c.forward_pe and c.forward_pe > 0:
            by_sector.setdefault(c.sector, []).append(c.forward_pe)
    medians = {s: median(v) for s, v in by_sector.items() if len(v) >= MIN_SECTOR_PEERS}
    for c in cands:
        m = medians.get(c.sector or "")
        if m and c.forward_pe and c.forward_pe > 0:
            c.sector_pe_discount_pct = round((m - c.forward_pe) / m * 100, 1)


def _add_flags(c: Candidate, groups: dict[str, float]) -> None:
    flags: list[str] = []
    if c.news_mentions:
        flags.append("news-sourced")
    if (c.asset_type == "stock" and groups.get("value", 0) > 0.7
            and c.revenue_growth is not None and c.revenue_growth < 0
            and c.earnings_growth is not None and c.earnings_growth < 0):
        flags.append("possible value trap (cheap but shrinking)")
    if c.rsi_14 is not None and c.rsi_14 > 75:
        flags.append(f"overbought (RSI {c.rsi_14:.0f})")
    elif c.rsi_14 is not None and c.rsi_14 < 30:
        flags.append(f"oversold (RSI {c.rsi_14:.0f})")
    if c.above_200dma is False:
        flags.append("below 200-day average")
    if c.volatility_pct is not None and c.volatility_pct > 60:
        flags.append(f"high volatility ({c.volatility_pct:.0f}%)")
    if c.asset_type == "stock" and c.free_cashflow is not None and c.free_cashflow < 0:
        flags.append("negative free cash flow")
    c.flags = flags


def _smart_money_names() -> dict[str, str]:
    """ticker -> why smart money likes it (resolved from 13F issuers + congress)."""
    from app.services.smart_money_analysis import get_smart_money_analysis

    try:
        sm = get_smart_money_analysis()
    except Exception:
        return {}
    named: dict[str, str] = {}
    for s in sm.signals:
        named.setdefault(s.issuer, f"{s.fund_count} fund(s) {s.action.replace('_', ' ')}, ~${s.combined_value_change / 1e6:.0f}M")
    for f in sm.fund_activity:
        for m in f.top_moves:
            if m.action in ("new_buy", "add"):
                named.setdefault(m.issuer, f"{f.fund} {m.action.replace('_', ' ')}")
    if sm.congress.top_buy:
        named.setdefault(sm.congress.top_buy, "top congressional buy")
    names = list(named)[:20]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        tickers = list(ex.map(resolve_ticker, names))
    return {t: named[n] for n, t in zip(names, tickers) if t}


def _etf_style_ok(c: Candidate, bucket: str) -> bool:
    """An ETF only fills the bucket matching its style (curated lists, else its name)."""
    own, other = (GROWTH_ETFS, VALUE_ETFS) if bucket == "growth" else (VALUE_ETFS, GROWTH_ETFS)
    if c.symbol in own:
        return True
    if c.symbol in other:
        return False
    return bucket in c.name.lower()


def _pick_buckets(
    cands: list[Candidate],
    groups: list[dict[str, float]],
    specs: list[tuple[str, dict[str, float], int, float]],
    max_per_sector: int | None,
    unique_theme: bool,
) -> list[Candidate]:
    """Fill each (bucket, weights, size, total_weight_pct) greedily by score,
    skipping repeats and (optionally) crowded sectors / duplicate ETF themes."""
    picked: list[Candidate] = []
    sectors: dict[str, int] = {}
    themes: set[str] = set()
    used: set[str] = set()
    for bucket, weights, size, total in specs:
        order = sorted(range(len(cands)), key=lambda i: _score(groups[i], weights), reverse=True)
        chosen: list[tuple[int, Candidate]] = []
        for i in order:
            c = cands[i]
            sector = c.sector or "n/a"
            if c.symbol in used or (unique_theme and not _etf_style_ok(c, bucket)):
                continue
            if max_per_sector and sectors.get(sector, 0) >= max_per_sector:
                continue
            if unique_theme and c.theme in themes:
                continue
            chosen.append((i, c))
            used.add(c.symbol)
            sectors[sector] = sectors.get(sector, 0) + 1
            if c.theme:
                themes.add(c.theme)
            if len(chosen) == size:
                break
        for i, c in chosen:
            c.bucket = bucket
            c.score = _score(groups[i], weights)
            c.weight_pct = round(total / max(len(chosen), 1), 1)
            picked.append(c)
    return picked


def build_shortlist(
    category: str, asset_type: str = "stocks", news: dict[str, dict] | None = None
) -> Shortlist:
    """`news`: ticker -> {"mentions": int, "headline": str} sourced from headlines."""
    news = news or {}
    etf = asset_type == "etfs"
    if category not in CATEGORIES or asset_type not in ASSET_TYPES:
        return Shortlist(category=category, asset_type=asset_type, error=f"Unknown category/asset type '{category}/{asset_type}'")
    if etf and category == "smart_money_buys":
        return Shortlist(category=category, asset_type=asset_type, error="Smart-money buy lists only cover individual stocks.")

    news_hash = hashlib.sha1(",".join(sorted(news)).encode()).hexdigest()[:8]
    key = f"stock_picks:v2:{category}:{asset_type}:{news_hash}"
    hit = cached_model(key, Shortlist, ttl=SHORTLIST_TTL)
    if hit is not None:
        return hit

    smart: dict[str, str] = {}
    themes: dict[str, str] = etf_universe(category) if etf else {}
    if category == "smart_money_buys":
        smart = _smart_money_names()
        symbols = list(smart)
    else:
        symbols = list(themes) if etf else get_universe(category)
    symbols = list(dict.fromkeys(symbols + list(news)))
    result = Shortlist(
        category=category, asset_type=asset_type,
        criteria=CRITERIA[asset_type][category], universe_size=len(symbols),
    )
    if not symbols:
        result.error = "No candidate universe available (smart-money data or screeners unavailable)."
        return result

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        fetched = [m for m in ex.map(_fetch_metrics, symbols) if m]
    stats, spy = _price_stats([m["symbol"] for m in fetched])
    result.spy_return_1y_pct = spy

    want = "etf" if etf else "stock"
    factors = ETF_FACTORS if etf else STOCK_FACTORS
    cands: list[Candidate] = []
    for m in fetched:
        if m["asset_type"] != want:
            continue
        sym = m["symbol"]
        n = news.get(sym) or {}
        c = Candidate(
            **{**m, "theme": themes.get(sym) or m.get("theme")},
            **stats.get(sym, {}),
            smart_money=smart.get(sym),
            news_mentions=n.get("mentions", 0),
            news_headline=n.get("headline") or None,
        )
        floor = MIN_ETF_ASSETS if etf else MIN_MARKET_CAP
        filled = sum(1 for f, _, _ in factors if getattr(c, f) is not None)
        if (c.market_cap or 0) < floor or filled < MIN_FIELDS[asset_type]:
            continue
        if not etf and category in ("undervalued", "ai_undervalued") and (c.free_cashflow or 0) <= 0:
            result.notes.append(f"{c.symbol} excluded: non-positive free cash flow")
            continue
        cands.append(c)
    result.scored = len(cands)
    result.news_candidates = sum(1 for c in cands if c.news_mentions)
    if not cands:
        result.error = "Not enough market data to score candidates right now."
        return result

    if not etf:
        _add_sector_valuation(cands)
    groups = _group_scores(cands, factors)

    if category == "balanced_portfolio":
        specs = (
            [("growth", ETF_GROWTH_WEIGHTS, 3, 50.0), ("value", ETF_VALUE_WEIGHTS, 3, 50.0)]
            if etf else
            [("growth", GROWTH_WEIGHTS, 4, 60.0), ("value", VALUE_WEIGHTS, 4, 40.0)]
        )
        result.candidates = _pick_buckets(cands, groups, specs, None if etf else 2, etf)
    else:
        weights = (ETF_WEIGHTS if etf else WEIGHTS)[category]
        for i, c in enumerate(cands):
            c.score = _score(groups[i], weights)
        result.candidates = sorted(cands, key=lambda c: c.score, reverse=True)[:TOP_N]

    by_symbol = {c.symbol: g for c, g in zip(cands, groups)}
    for c in result.candidates:
        _add_flags(c, by_symbol[c.symbol])
    if category == "smart_money_buys":
        unresolved = max(len(smart) - len(fetched), 0)
        if unresolved:
            result.notes.append(f"{unresolved} smart-money names could not be priced or resolved and were skipped")
    store_model(key, result)
    return result


def shortlist_hash(sl: Shortlist) -> str:
    return hashlib.sha1(f"{sl.asset_type}:" .encode() + ",".join(c.symbol for c in sl.candidates).encode()).hexdigest()[:12]
