"""Market data provider abstraction.

PortfolioIQ separates *where data comes from* (a provider) from *how it is
used* (MarketDataService). This lets a real brokerage/market-data API be
dropped in later without touching any calling code.

Two providers are implemented:

- ``DevSampleProvider``: generates deterministic, clearly-labeled synthetic
  OHLCV data using a seeded random walk anchored to a realistic base price
  per symbol. This is what the app uses by default, since this development
  environment has no outbound network access to live market-data vendors.
  Data returned by this provider is always tagged ``DataSource.DEV_SAMPLE``.

- ``LiveYFinanceProvider``: a real implementation using the ``yfinance``
  package. It is wired into the abstraction so it can be enabled by setting
  ``USE_LIVE_MARKET_DATA=true`` in ``.env`` on a machine that has internet
  access. Data returned by this provider is tagged ``DataSource.LIVE``.
"""

from __future__ import annotations

import hashlib
import math
import random
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, timedelta

from app.models.stock import DataSource

# Realistic base prices (INR) used only to seed synthetic development data.
BASE_PRICES: dict[str, float] = {
    "TCS": 3450.0,
    "RELIANCE": 2950.0,
    "HDFCBANK": 1650.0,
    "INFY": 1850.0,
    "ICICIBANK": 1150.0,
    "LT": 3550.0,
    "ITC": 465.0,
    # Additional discovery-universe stocks (not in the seeded demo portfolio,
    # so /discover has real, currently-unheld candidates to rank).
    "HINDUNILVR": 2450.0,
    "BHARTIARTL": 1550.0,
    "SBIN": 780.0,
    "WIPRO": 550.0,
    "MARUTI": 11500.0,
    "SUNPHARMA": 1750.0,
    # Benchmark index (Phase 5, for beta calculations). Level is an
    # illustrative approximation, not fetched from a live source -- see
    # docs/limitations.md. Only used to seed the synthetic DevSampleProvider
    # series; LiveYFinanceProvider fetches the real ^NSEI level instead.
    "^NSEI": 24500.0,
    # Secondary index overview tiles (real-data upgrade Phase E). Levels are
    # illustrative approximations, same honesty caveat as ^NSEI above --
    # never cited as a real index value. SENSEX is NOT included here: it's
    # a BSE index, and this project's real-time feed only ever subscribes
    # via Angel One's NSE cash-market exchange type (EXCHANGE_TYPE_NSE_CM
    # in angelone_ws_client.py) -- no BSE exchange wiring exists, so
    # there's nowhere for a real SENSEX quote to come from. See
    # docs/limitations.md.
    "^NSEBANK": 51000.0,
    "^NSEIT": 35000.0,
}

# Friendly display name -> internal provider symbol, for index overview
# tiles (real-data upgrade Phase E). Not a Stock/DB entity -- indices are
# fetched straight from the provider, same pattern as the existing NIFTY 50
# benchmark (see MarketDataService.get_benchmark_history/get_index_history).
INDEX_SYMBOLS: dict[str, str] = {
    "NIFTY 50": "^NSEI",
    "NIFTY BANK": "^NSEBANK",
    "NIFTY IT": "^NSEIT",
}

# Internal index symbol -> the actual ticker LiveYFinanceProvider passes to
# yfinance. Kept as its own mapping (not the generic "^ passthrough" logic
# used for ^NSEI) because this project's confidence in each ticker differs:
# ^NSEI is already used successfully elsewhere in this codebase; ^NSEBANK
# is a commonly-cited Yahoo Finance ticker for NIFTY BANK; the NIFTY IT
# ticker is NOT confidently known -- Yahoo Finance is believed to still use
# the pre-rebrand "CNX IT" name (^CNXIT) rather than a NIFTY-branded one,
# but this has NOT been verified from any sandbox session (network-blocked
# to finance.yahoo.com throughout this project's history). Confirm this
# against a real response before relying on NIFTY IT's live data.
YFINANCE_INDEX_TICKERS: dict[str, str] = {
    "^NSEI": "^NSEI",
    "^NSEBANK": "^NSEBANK",
    "^NSEIT": "^CNXIT",  # UNVERIFIED -- see comment above
}

SECTORS: dict[str, tuple[str, str]] = {
    "TCS": ("Information Technology", "IT Services"),
    "INFY": ("Information Technology", "IT Services"),
    "WIPRO": ("Information Technology", "IT Services"),
    "RELIANCE": ("Energy", "Oil & Gas / Conglomerate"),
    "HDFCBANK": ("Financial Services", "Private Bank"),
    "ICICIBANK": ("Financial Services", "Private Bank"),
    "SBIN": ("Financial Services", "Public Sector Bank"),
    "LT": ("Industrials", "Engineering & Construction"),
    "ITC": ("Consumer Staples", "FMCG / Diversified"),
    "HINDUNILVR": ("Consumer Staples", "FMCG"),
    "BHARTIARTL": ("Communication Services", "Telecom"),
    "MARUTI": ("Consumer Discretionary", "Automobile"),
    "SUNPHARMA": ("Healthcare", "Pharmaceuticals"),
}

# Approximate market beta per symbol, used to inject realistic co-movement
# (a shared market factor) into the otherwise-independent per-stock random
# walks below. Without this, synthetic stocks would show near-zero
# correlation with each other, which is unrealistic and undersells the
# correlation/risk-contribution analytics.
BETAS: dict[str, float] = {
    "TCS": 0.85,
    "INFY": 0.9,
    "WIPRO": 0.85,
    "RELIANCE": 1.05,
    "HDFCBANK": 1.1,
    "ICICIBANK": 1.15,
    "SBIN": 1.25,
    "LT": 1.0,
    "ITC": 0.6,
    "HINDUNILVR": 0.55,
    "BHARTIARTL": 0.9,
    "MARUTI": 1.0,
    "SUNPHARMA": 0.5,
}

STOCK_NAMES: dict[str, str] = {
    "TCS": "Tata Consultancy Services",
    "RELIANCE": "Reliance Industries",
    "HDFCBANK": "HDFC Bank",
    "INFY": "Infosys",
    "ICICIBANK": "ICICI Bank",
    "LT": "Larsen & Toubro",
    "ITC": "ITC Limited",
    "HINDUNILVR": "Hindustan Unilever",
    "BHARTIARTL": "Bharti Airtel",
    "SBIN": "State Bank of India",
    "WIPRO": "Wipro",
    "MARUTI": "Maruti Suzuki India",
    "SUNPHARMA": "Sun Pharmaceutical Industries",
}


@dataclass
class OHLCVBar:
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass
class CorporateEventData:
    """One corporate event as a provider returns it -- ``event_type``
    matches app.models.corporate_event.CorporateEventType's string values.
    Real-data upgrade Phase G."""

    event_type: str
    event_date: date
    description: str


@dataclass
class FundamentalSnapshot:
    """A point-in-time fundamentals snapshot (Phase 26).

    Every field is Optional -- a provider that genuinely has no figure for
    a field returns None, never a fabricated placeholder. ``roce`` in
    particular has no yfinance equivalent at all, so
    ``LiveYFinanceProvider`` always returns None for it; only
    ``DevSampleProvider``'s synthetic data populates it, for demo
    completeness. See ``docs/limitations.md`` for the ``debt_to_equity``
    units caveat (Yahoo Finance's own percent-like convention, unverified
    against a live response in this sandbox).
    """

    pe_ratio: float | None
    market_cap: float | None
    eps: float | None
    dividend_yield: float | None
    book_value: float | None
    revenue_growth_yoy: float | None
    profit_growth_yoy: float | None
    roe: float | None
    roce: float | None
    debt_to_equity: float | None


class MarketDataProvider(ABC):
    source: DataSource
    # Whether this provider's OHLCV series is split/dividend-adjusted.
    # Exists so callers can label history responses honestly rather than
    # leaving it an undocumented implicit fact -- see docs/limitations.md.
    adjusted: bool

    @abstractmethod
    def get_history(self, symbol: str, days: int = 365) -> list[OHLCVBar]:
        ...

    @abstractmethod
    def get_quote(self, symbol: str) -> OHLCVBar:
        ...

    @abstractmethod
    def get_fundamentals(self, symbol: str) -> FundamentalSnapshot:
        ...

    @abstractmethod
    def get_corporate_events(self, symbol: str) -> list[CorporateEventData]:
        ...


class DevSampleProvider(MarketDataProvider):
    """Deterministic synthetic OHLCV generator.

    NOTE: This is clearly-labeled development sample data, not real market
    data. It uses a per-symbol seeded random walk so results are stable
    across runs (important for reproducible demos and ML training).
    """

    source = DataSource.DEV_SAMPLE
    # Vacuously True: this synthetic series has no corporate actions (splits/
    # dividends/bonuses) baked in at all, so there is nothing for it to be
    # unadjusted FOR -- the raw series already equals what an adjusted
    # series would look like. Never read this as "verified against a real
    # corporate action," just "nothing here would need adjusting."
    adjusted = True

    def _seed_for(self, symbol: str) -> int:
        return int(hashlib.sha256(symbol.encode()).hexdigest(), 16) % (2**31)

    def _market_shocks(self, all_dates: list[date]) -> list[float]:
        """Shared daily market-factor shocks, same for every symbol/run (fixed seed).

        Injecting a common factor gives synthetic stocks realistic
        (positive, sector-correlated) co-movement instead of being
        statistically independent of each other.
        """
        market_rng = random.Random(20240101)
        return [market_rng.gauss(0, 0.011) for _ in all_dates]

    def get_history(self, symbol: str, days: int = 365) -> list[OHLCVBar]:
        is_index = symbol.startswith("^")  # e.g. ^NSEI -- see note below
        base_price = BASE_PRICES.get(symbol, 1000.0)
        rng = random.Random(self._seed_for(symbol))
        beta = 1.0 if is_index else BETAS.get(symbol, 1.0)

        bars: list[OHLCVBar] = []
        price = base_price * 0.85  # start a bit below "current" so there's a visible trend
        today = date.today()

        # simple drift + mean-reversion + noise random walk, business days only
        annual_drift = rng.uniform(0.04, 0.14)
        daily_drift = annual_drift / 252
        daily_vol = rng.uniform(0.012, 0.024)

        all_dates: list[date] = []
        d = today - timedelta(days=days)
        while d <= today:
            if d.weekday() < 5:
                all_dates.append(d)
            d += timedelta(days=1)

        market_shocks = self._market_shocks(all_dates)

        # A broad index is approximately the diversified market factor itself
        # -- real-world index idiosyncratic noise is much smaller than any
        # single constituent's, since stock-specific moves average out
        # across ~50-100 holdings. Modeled here by heavily damping the
        # idiosyncratic term for index symbols rather than removing it
        # entirely (a real index still has some tracking noise day to day).
        idio_multiplier = 0.08 if is_index else 0.7

        for i, d in enumerate(all_dates):
            idiosyncratic_shock = rng.gauss(0, daily_vol * idio_multiplier)
            market_shock = beta * market_shocks[i]
            mean_reversion = (base_price - price) / base_price * 0.02
            change = daily_drift + idiosyncratic_shock + market_shock + mean_reversion
            open_p = price
            close_p = max(price * (1 + change), 1.0)
            high_p = max(open_p, close_p) * (1 + abs(rng.gauss(0, daily_vol / 2)))
            low_p = min(open_p, close_p) * (1 - abs(rng.gauss(0, daily_vol / 2)))
            volume = int(rng.uniform(0.6, 1.6) * 2_500_000)

            bars.append(
                OHLCVBar(
                    date=d,
                    open=round(open_p, 2),
                    high=round(high_p, 2),
                    low=round(low_p, 2),
                    close=round(close_p, 2),
                    volume=volume,
                )
            )
            price = close_p

        return bars

    def get_quote(self, symbol: str) -> OHLCVBar:
        history = self.get_history(symbol, days=5)
        return history[-1]

    def get_fundamentals(self, symbol: str) -> FundamentalSnapshot:
        """Deterministic synthetic fundamentals, seeded by symbol (same
        pattern as get_history) -- clearly labeled DEV_SAMPLE by the caller
        (MarketDataService), never presented as real financial data.
        """
        rng = random.Random(self._seed_for(symbol) + 1)  # offset so this doesn't reuse get_history's exact draws
        base_price = BASE_PRICES.get(symbol, 1000.0)
        pe_ratio = round(rng.uniform(12.0, 45.0), 2)
        eps = round(base_price / pe_ratio, 2)
        shares_outstanding = rng.uniform(1e8, 3.5e9)
        return FundamentalSnapshot(
            pe_ratio=pe_ratio,
            market_cap=round(base_price * shares_outstanding, 2),
            eps=eps,
            dividend_yield=round(rng.uniform(0.0, 2.5), 2),
            book_value=round(base_price / rng.uniform(1.5, 6.0), 2),
            revenue_growth_yoy=round(rng.uniform(-0.05, 0.25), 4),
            profit_growth_yoy=round(rng.uniform(-0.10, 0.30), 4),
            roe=round(rng.uniform(0.08, 0.28), 4),
            roce=round(rng.uniform(0.10, 0.32), 4),
            debt_to_equity=round(rng.uniform(0.0, 80.0), 2),
        )

    def get_corporate_events(self, symbol: str) -> list[CorporateEventData]:
        """Deterministic synthetic EARNINGS dates only, seeded by symbol --
        quarterly, spanning roughly 2 years back and 2 quarters ahead of
        today. Dividend/split/bonus/buyback events are deliberately NOT
        synthesized: a report DATE is a structural calendar fact
        (companies report roughly quarterly, same reasoning as the
        synthetic OHLCV random walk needing no real price to anchor its
        shape), but a dividend amount or split ratio would be a genuinely
        invented number this project has no basis for -- see
        docs/limitations.md.
        """
        rng = random.Random(self._seed_for(symbol) + 2)  # offset so this doesn't reuse get_history/get_fundamentals draws
        today = date.today()
        offset_days = rng.randint(0, 44)
        anchor = today - timedelta(days=offset_days)
        events: list[CorporateEventData] = []
        for i in range(-8, 3):  # 8 quarters back, 2 ahead -- bounded, not unbounded
            event_date = anchor + timedelta(days=91 * i)
            quarter = ((event_date.month - 1) // 3) + 1
            events.append(
                CorporateEventData(
                    event_type="EARNINGS",
                    event_date=event_date,
                    description=f"Q{quarter} FY{event_date.year} results (synthetic estimate)",
                )
            )
        return sorted(events, key=lambda e: e.event_date)


class LiveYFinanceProvider(MarketDataProvider):
    """Real market-data provider backed by Yahoo Finance via yfinance.

    Requires outbound internet access and the ``yfinance`` package. Not used
    by default in this development environment (no external network access),
    but implemented so a production deployment can flip ``USE_LIVE_MARKET_DATA``
    on without any other code changes.

    Cache-first (Phase 4): before calling the network, this checks the local
    Parquet cache (``app/services/market_data/cache.py``), populated by
    running ``backend/scripts/fetch_nifty100.py`` on a machine with internet
    access. This lets tests, CI, and this sandbox exercise the live-data code
    path against *real*, previously-fetched history without needing live
    network access at request time. If a symbol isn't cached, this falls
    through to an actual network call (which will fail here, by design --
    see docs/limitations.md).
    """

    source = DataSource.LIVE
    # auto_adjust=True is passed explicitly below on every yfinance call --
    # this provider's OHLC is always split/dividend-adjusted by yfinance
    # itself. See docs/adr/0014-portfolio-transaction-ledger.md.
    adjusted = True

    def get_history(self, symbol: str, days: int = 365) -> list[OHLCVBar]:
        from app.services.market_data import cache

        cached = cache.read_cache(symbol)
        if cached is not None:
            tail = cached.tail(days)
            return [
                OHLCVBar(
                    # Cache stores dates as ISO strings (scripts/fetch_nifty100.py);
                    # normalize to datetime.date so sync_history's dedup matches DB rows.
                    date=date.fromisoformat(str(row["date"])[:10]),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=int(row["volume"]),
                )
                for _, row in tail.iterrows()
            ]

        import yfinance as yf  # local import: optional dependency

        if symbol in YFINANCE_INDEX_TICKERS:
            yf_symbol = YFINANCE_INDEX_TICKERS[symbol]
        else:
            yf_symbol = symbol if symbol.startswith("^") else f"{symbol}.NS"
        ticker = yf.Ticker(yf_symbol)
        # auto_adjust=True (explicit, not relying on yfinance's own default):
        # OHLC is split/dividend-adjusted by yfinance itself, so return
        # calculations downstream are already correct without separate
        # corporate-action handling -- see docs/adr/0014-portfolio-transaction-ledger.md.
        hist = ticker.history(period=f"{days}d", auto_adjust=True)
        bars = []
        for idx, row in hist.iterrows():
            bars.append(
                OHLCVBar(
                    date=idx.date(),
                    open=float(row["Open"]),
                    high=float(row["High"]),
                    low=float(row["Low"]),
                    close=float(row["Close"]),
                    volume=int(row["Volume"]),
                )
            )
        return bars

    def get_quote(self, symbol: str) -> OHLCVBar:
        history = self.get_history(symbol, days=5)
        if not history:
            raise ValueError(f"No live data available for {symbol}")
        return history[-1]

    def get_fundamentals(self, symbol: str) -> FundamentalSnapshot:
        """Cache-first fundamentals via yfinance's ``Ticker.info`` dict.

        HONESTY NOTE: yfinance's field coverage for NSE-listed tickers is
        unverified in this sandbox (no network access to confirm which
        fields actually come back non-null for Indian stocks) -- any
        field yfinance doesn't return is passed through as None, never
        guessed. ``roce`` has no yfinance equivalent at all and is always
        None here. ``debt_to_equity`` is stored exactly as yfinance
        returns it (Yahoo's own percent-like convention, not confirmed
        against a live response here) -- see docs/limitations.md.
        """
        from app.services.market_data import cache

        cached = cache.read_fundamentals_cache(symbol)
        if cached is not None:
            return FundamentalSnapshot(**cached)

        import yfinance as yf  # local import: optional dependency

        yf_symbol = symbol if symbol.startswith("^") else f"{symbol}.NS"
        info = yf.Ticker(yf_symbol).info
        return FundamentalSnapshot(
            pe_ratio=info.get("trailingPE"),
            market_cap=info.get("marketCap"),
            eps=info.get("trailingEps"),
            dividend_yield=info.get("dividendYield"),
            book_value=info.get("bookValue"),
            revenue_growth_yoy=info.get("revenueGrowth"),
            profit_growth_yoy=info.get("earningsGrowth"),
            roe=info.get("returnOnEquity"),
            roce=None,  # no yfinance equivalent -- never fabricated
            debt_to_equity=info.get("debtToEquity"),
        )

    def get_corporate_events(self, symbol: str) -> list[CorporateEventData]:
        """Real dividends/splits (historical) and the next earnings date,
        via yfinance's ``Ticker.dividends``/``Ticker.splits``/``Ticker.calendar``.

        HONESTY NOTE: like every other yfinance-backed method in this
        class, this has NEVER been executed against live Yahoo Finance
        from any sandbox session in this project's history (network
        blocked, verified repeatedly) -- built from documented yfinance
        API shape, not a confirmed response. ``Ticker.calendar``'s exact
        return shape has changed across yfinance versions; this reads it
        defensively (several known key spellings) and returns no
        EARNINGS event rather than guessing if none of them match.
        """
        import yfinance as yf  # local import: optional dependency

        yf_symbol = symbol if symbol.startswith("^") else f"{symbol}.NS"
        ticker = yf.Ticker(yf_symbol)
        events: list[CorporateEventData] = []

        try:
            for event_date, amount in ticker.dividends.items():
                events.append(
                    CorporateEventData(
                        event_type="DIVIDEND",
                        event_date=event_date.date(),
                        description=f"Dividend of {float(amount):.2f} per share",
                    )
                )
        except Exception:  # noqa: BLE001 -- a field this provider can't supply is None/empty, never guessed
            pass

        try:
            for event_date, ratio in ticker.splits.items():
                events.append(
                    CorporateEventData(
                        event_type="SPLIT",
                        event_date=event_date.date(),
                        description=f"Stock split, ratio {float(ratio):.4f}",
                    )
                )
        except Exception:  # noqa: BLE001
            pass

        try:
            calendar = ticker.calendar
            raw_dates = None
            if isinstance(calendar, dict):
                raw_dates = calendar.get("Earnings Date") or calendar.get("earningsDate")
            elif calendar is not None and hasattr(calendar, "get"):
                raw_dates = calendar.get("Earnings Date")
            if raw_dates:
                for d in raw_dates if isinstance(raw_dates, (list, tuple)) else [raw_dates]:
                    event_date = d.date() if hasattr(d, "date") else d
                    events.append(
                        CorporateEventData(
                            event_type="EARNINGS",
                            event_date=event_date,
                            description="Upcoming earnings announcement",
                        )
                    )
        except Exception:  # noqa: BLE001
            pass

        return sorted(events, key=lambda e: e.event_date)


def get_provider(use_live: bool) -> MarketDataProvider:
    if use_live:
        return LiveYFinanceProvider()
    return DevSampleProvider()
