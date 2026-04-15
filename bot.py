"""
BTC 15-Min Kalshi Direction Strategy — Real-Time Architecture
==============================================================

Market: KXBTC15M — "BTC price up in next 15 mins?"
  Strike = opening BTC price of each window (floor_strike)
  YES wins if BTC ends >= strike; NO wins if BTC ends < strike

Edge sources:
  1. SPEED: Coinbase WebSocket gives us real-time BTC price.
     Kalshi's order book reprices with a 5-30 second lag.
     When BTC moves, we compute the updated fair value instantly
     and trade before the Kalshi market fully reprices.

  2. MOMENTUM: Short-term EMA crossover on live ticks.
     Strong momentum tilts our fair value estimate ahead of the market's.

  3. LATE-WINDOW COMPRESSION: Near expiry, if BTC is firmly
     above/below strike, P(YES) approaches 1/0 faster than most
     participants model. We buy the collapsing side.

Fair value model: Black-Scholes digital option
  P(YES) = N(d2) + momentum_tilt
  d2 = log(S/K) / (sigma * sqrt(T_minutes / 525600))
  sigma = realized vol from last 10 tick-derived 1-min returns

Polling:
  - Coinbase: WebSocket (push, real-time price ticks)
  - Kalshi:   REST every KALSHI_POLL_S seconds
  - Signal check: on every Kalshi poll

Usage:
    python strategies/btc_momentum.py [--dry-run] [--verbose]
    python strategies/btc_momentum.py --live  (requires KALSHI_KEY_ID env var)

Dependencies: ccxt, httpx, cryptography, pyyaml
"""

import argparse
import asyncio
import logging
import math
import os
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import ccxt.async_support as ccxt_async
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from kalshi.client import KalshiClient
from kalshi.models import KalshiMarket

# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------
CONFIG_PATH = Path(__file__).parent / "config.yaml"

KALSHI_POLL_S   = 1       # how often to poll Kalshi (seconds)
TICK_BUFFER     = 60      # keep last N price ticks for vol + EMA
VOL_LOOKBACK    = 10      # ticks for realized vol (in 1-min equiv space)
EMA_FAST        = 5       # EMA periods on ticks
EMA_SLOW        = 13
MOM_MAX_TILT    = 0.12    # max momentum adjustment to fair value
EDGE_THRESHOLD  = 0.04    # 4c minimum edge after slippage
SLIPPAGE        = 0.02    # estimated 2c entry slippage
BANKROLL        = 200.0   # starting wallet size
MAX_POSITION_PCT = 0.20   # max 20% of bankroll per trade
MAX_POSITION_USD = BANKROLL * MAX_POSITION_PCT  # = $40
MIN_BET_USD     = 2.0
KELLY_FRACTION  = 0.25
KELLY_FRACTION_HIGH = 0.15  # reduced Kelly when entry_price > HIGH_ENTRY_THRESHOLD
HIGH_ENTRY_THRESHOLD = 0.75 # entry prices above this get reduced sizing
MAX_HOLD_FRAC   = 0.85    # exit at 85% of window elapsed
STOP_LOSS_FRAC  = 0.20    # stop-loss: exit if position down 20% from entry
MAX_OPEN_TRADES = 4       # max concurrent positions
STOP_COOLDOWN_S = 90      # seconds to wait before re-entering after a stop-loss
LATE_WINDOW_MIN = 3       # minutes remaining to trigger certainty-compression
MAX_MONEYNESS   = 0.0020  # skip entry if |spot-strike|/strike > 0.20% (~$150 on $74k)

SERIES = "KXBTC15M"

logger = logging.getLogger("btc_momentum")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class PriceTick:
    ts: datetime
    price: float


@dataclass
class FairValueEstimate:
    p_yes: float          # P(BTC ends above strike)
    market_price: float   # what Kalshi shows for YES
    edge_yes: float       # our_p_yes - market_yes_ask (after slippage)
    edge_no: float        # (1 - our_p_yes) - market_no_ask (after slippage)
    sigma: float
    tilt: float
    t_remaining: float    # minutes


@dataclass
class Position:
    ticker: str
    side: str               # "YES" or "NO"
    entry_price: float
    size_usd: float
    size_contracts: float
    entry_time: datetime
    window_close: datetime
    strike: float
    entry_reason: str


# ---------------------------------------------------------------------------
# Price feed (Coinbase WebSocket via ccxt)
# ---------------------------------------------------------------------------

class PriceFeed:
    """
    Rolling buffer of BTC price ticks from Coinbase REST polling.
    Polls every KALSHI_POLL_S seconds (same cadence as our Kalshi poll).
    Each tick represents a real-time spot price, not a 1-min candle.
    """

    def __init__(self, symbol: str = "BTC/USD"):
        self.symbol = symbol
        self._ticks: deque[PriceTick] = deque(maxlen=TICK_BUFFER)
        self._latest: Optional[float] = None
        self._exchange = ccxt_async.coinbase({"enableRateLimit": True})
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        await self._seed_from_candles()
        self._task = asyncio.create_task(self._poll_loop())

    async def _seed_from_candles(self) -> None:
        """Prime the tick buffer with recent 1-min candle closes."""
        try:
            raw = await self._exchange.fetch_ohlcv(self.symbol, "1m", limit=TICK_BUFFER)
            for bar in raw:
                self._ticks.append(PriceTick(
                    ts=datetime.fromtimestamp(bar[0] / 1000, tz=timezone.utc),
                    price=float(bar[4]),
                ))
            if self._ticks:
                self._latest = self._ticks[-1].price
            logger.info(f"Seeded price buffer with {len(self._ticks)} candles (last: ${self._latest:,.2f})")
        except Exception as e:
            logger.warning(f"Buffer seed failed: {e}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._exchange.close()

    async def _poll_loop(self) -> None:
        while True:
            try:
                ticker = await self._exchange.fetch_ticker(self.symbol)
                price = float(ticker["last"])
                self._latest = price
                self._ticks.append(PriceTick(
                    ts=datetime.now(tz=timezone.utc),
                    price=price,
                ))
                logger.debug(f"Coinbase tick: ${price:,.2f}")
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"Price poll failed: {e}")
            await asyncio.sleep(KALSHI_POLL_S)

    def latest_price(self) -> Optional[float]:
        return self._latest

    def recent_closes(self, n: int = TICK_BUFFER) -> list[float]:
        ticks = list(self._ticks)[-n:]
        return [t.price for t in ticks]


# ---------------------------------------------------------------------------
# Indicators (computed on live ticks)
# ---------------------------------------------------------------------------

def _ema_of(values: list[float], period: int) -> float:
    """Return current EMA value."""
    if len(values) < period:
        return values[-1] if values else float("nan")
    k = 2 / (period + 1)
    v = sum(values[:period]) / period
    for x in values[period:]:
        v = v * (1 - k) + x * k
    return v


def realized_vol_ann(prices: list[float]) -> float:
    """Annualized realized vol from tick prices treated as ~1-min returns."""
    if len(prices) < 2:
        return 0.65
    returns = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices)) if prices[i - 1] > 0]
    if not returns:
        return 0.65
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / len(returns)
    # Each "tick" approximates 1 minute; scale to annual
    return math.sqrt(var) * math.sqrt(525600)


def momentum_tilt(prices: list[float]) -> float:
    """
    Return tilt in [-MOM_MAX_TILT, +MOM_MAX_TILT].
    Positive = bullish (raise P(YES)); Negative = bearish.
    """
    if len(prices) < EMA_SLOW + 1:
        return 0.0
    ef = _ema_of(prices, EMA_FAST)
    es = _ema_of(prices, EMA_SLOW)
    if math.isnan(ef) or math.isnan(es) or prices[-1] == 0:
        return 0.0
    gap = (ef - es) / prices[-1]
    raw = gap / 0.005 * MOM_MAX_TILT
    return max(-MOM_MAX_TILT, min(MOM_MAX_TILT, raw))


def norm_cdf(x: float) -> float:
    a = abs(x)
    t = 1 / (1 + 0.2316419 * a)
    p = t * (0.319381530 + t * (-0.356563782 + t * (
        1.781477937 + t * (-1.821255978 + t * 1.330274429))))
    q = 1 - (1 / math.sqrt(2 * math.pi)) * math.exp(-0.5 * a ** 2) * p
    return q if x >= 0 else 1 - q


def digital_fair_p(spot: float, strike: float, t_minutes: float, sigma_ann: float) -> float:
    """P(spot_end >= strike) under log-normal model."""
    if t_minutes <= 0:
        return 1.0 if spot >= strike else 0.0
    t_years = t_minutes / 525600.0
    if sigma_ann <= 0:
        return 1.0 if spot >= strike else 0.0
    d2 = math.log(spot / strike) / (sigma_ann * math.sqrt(t_years))
    return max(0.01, min(0.99, norm_cdf(d2)))


def estimate_fair_value(
    spot: float,
    strike: float,
    t_remaining: float,
    prices: list[float],
    market_yes: float,
) -> FairValueEstimate:
    """
    Compute our fair value for the active KXBTC15M market.
    market_yes = Kalshi's last YES price (ask or mid).
    """
    sigma = realized_vol_ann(prices[-VOL_LOOKBACK:])
    p_base = digital_fair_p(spot, strike, t_remaining, sigma)
    tilt = momentum_tilt(prices)
    p_yes = max(0.01, min(0.99, p_base + tilt))

    yes_ask = market_yes + SLIPPAGE
    no_ask = (1 - market_yes) + SLIPPAGE

    edge_yes = p_yes - yes_ask
    edge_no = (1 - p_yes) - no_ask

    return FairValueEstimate(
        p_yes=p_yes,
        market_price=market_yes,
        edge_yes=edge_yes,
        edge_no=edge_no,
        sigma=sigma,
        tilt=tilt,
        t_remaining=t_remaining,
    )


# ---------------------------------------------------------------------------
# Kalshi market helpers
# ---------------------------------------------------------------------------

def current_window_close() -> datetime:
    now = datetime.now(tz=timezone.utc)
    minute_boundary = (now.minute // 15 + 1) * 15
    if minute_boundary == 60:
        return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return now.replace(minute=minute_boundary, second=0, microsecond=0)


def minutes_remaining() -> float:
    close = current_window_close()
    return (close - datetime.now(tz=timezone.utc)).total_seconds() / 60


async def get_active_market_raw(kalshi: KalshiClient) -> Optional[dict]:
    try:
        markets, _ = await kalshi.list_markets(status="open", series_ticker=SERIES, limit=5)
        if not markets:
            return None
        now = datetime.now(tz=timezone.utc)
        active = min(
            (m for m in markets if m.close_time and m.close_time > now),
            key=lambda m: m.close_time,
            default=None,
        )
        if not active:
            return None
        raw = await kalshi._get(f"/markets/{active.ticker}")
        return raw.get("market")
    except Exception as e:
        logger.warning(f"Failed to fetch active market: {e}")
        return None


def parse_market_prices(raw: dict) -> tuple[float, float]:
    """Return (yes_mid, no_mid) from raw market dict."""
    try:
        yes_ask = float(raw.get("yes_ask_dollars") or 0)
        yes_bid = float(raw.get("yes_bid_dollars") or 0)
        if yes_ask > 0 and yes_bid > 0:
            yes_mid = (yes_ask + yes_bid) / 2
        elif yes_bid > 0:
            yes_mid = yes_bid
        elif yes_ask > 0:
            yes_mid = yes_ask
        else:
            last = float(raw.get("last_price_dollars") or 0.5)
            yes_mid = last
        return yes_mid, 1.0 - yes_mid
    except Exception:
        return 0.5, 0.5


def kelly_size(p: float, ask: float, kelly_frac: float = KELLY_FRACTION) -> float:
    """Kelly fractional bet size in USD, scaled to BANKROLL."""
    payout = 1.0 - ask
    loss = ask
    if payout <= 0 or p <= 0:
        return 0.0
    raw = (p * payout - (1 - p) * loss) / payout
    if raw <= 0:
        return 0.0
    return min(raw * kelly_frac * BANKROLL, MAX_POSITION_USD)


# ---------------------------------------------------------------------------
# Main bot
# ---------------------------------------------------------------------------

class MomentumBot:

    def __init__(self, dry_run: bool = True):
        self.dry_run = dry_run
        self.positions: list[Position] = []
        self.pnl: float = 0.0
        self.trade_count: int = 0

        cfg = self._load_config()
        self.api_key = cfg.get("kalshi_key_id", os.environ.get("KALSHI_KEY_ID", ""))
        self.key_path = cfg.get("kalshi_key_path", "kalshi_private_key.pem")

        # Cached Kalshi market state (updated every KALSHI_POLL_S seconds)
        self._cached_market: Optional[dict] = None
        self._last_kalshi_poll: float = 0.0

        self._last_stop_time: float = 0.0               # monotonic time of last stop-loss exit

    @staticmethod
    def _load_config() -> dict:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH) as f:
                return (yaml.safe_load(f) or {}).get("momentum_strategy", {})
        return {}

    async def run(self) -> None:
        logger.info(
            f"BTC 15-Min Momentum Bot | dry_run={self.dry_run} "
            f"kalshi_poll={KALSHI_POLL_S}s edge={EDGE_THRESHOLD*100:.0f}c "
            f"max_positions={MAX_OPEN_TRADES}"
        )

        feed = PriceFeed()
        await feed.start()

        # Brief warm-up
        logger.info("Waiting for initial price data...")
        for _ in range(20):
            if feed.latest_price():
                break
            await asyncio.sleep(0.5)

        if not feed.latest_price():
            logger.error("Could not connect to Coinbase price feed")
            await feed.stop()
            return

        try:
            async with KalshiClient(
                api_key=self.api_key,
                private_key_path=self.key_path,
                dry_run=self.dry_run,
            ) as kalshi:
                await self._main_loop(feed, kalshi)
        finally:
            await feed.stop()

    async def _main_loop(self, feed: PriceFeed, kalshi: KalshiClient) -> None:
        while True:
            try:
                await self._scan(feed, kalshi)
            except Exception as e:
                logger.error(f"Scan error: {e}", exc_info=True)
            await asyncio.sleep(KALSHI_POLL_S)

    async def _scan(self, feed: PriceFeed, kalshi: KalshiClient) -> None:
        spot = feed.latest_price()
        if not spot:
            return

        prices = feed.recent_closes(TICK_BUFFER)
        if len(prices) < EMA_SLOW + 2:
            return

        t_rem = minutes_remaining()

        # 1. Check exits
        await self._check_exits(kalshi, t_rem)

        # 2. Skip entry if window is almost over or we're at max positions
        if t_rem < 1.5 or len(self.positions) >= MAX_OPEN_TRADES:
            return

        # Skip if we're in a stop-loss cooldown
        import time as _time
        if _time.monotonic() - self._last_stop_time < STOP_COOLDOWN_S:
            return

        # 3. Poll Kalshi market (rate-limited by KALSHI_POLL_S sleep above)
        market_raw = await get_active_market_raw(kalshi)
        if not market_raw:
            return
        self._cached_market = market_raw

        ticker = market_raw.get("ticker", "")
        strike = float(market_raw.get("floor_strike") or 0)
        if not strike:
            return

        yes_mid, no_mid = parse_market_prices(market_raw)

        # 4. Compute fair value
        fv = estimate_fair_value(spot, strike, t_rem, prices, yes_mid)

        logger.debug(
            f"[{15-t_rem:.1f}m in / {t_rem:.1f}m left] "
            f"spot=${spot:,.0f} strike=${strike:,.0f} "
            f"market_yes={yes_mid:.3f} our_fv={fv.p_yes:.3f} "
            f"tilt={fv.tilt:+.3f} edge_yes={fv.edge_yes:+.3f} edge_no={fv.edge_no:+.3f}"
        )

        # 5a. Sanity check — reject stale/empty orderbook quotes
        if yes_mid < 0.05 or yes_mid > 0.95:
            logger.debug(f"SKIP stale quote: yes_mid={yes_mid:.3f} out of [0.05, 0.95]")
            return
        if abs(yes_mid - fv.p_yes) > 0.50:
            logger.debug(f"SKIP bad quote: market={yes_mid:.3f} vs fv={fv.p_yes:.3f} diff={abs(yes_mid-fv.p_yes):.3f}")
            return

        # 5b. Moneyness filter — skip if BTC already moved too far from strike
        moneyness = abs(spot - strike) / strike
        if moneyness > MAX_MONEYNESS:
            logger.debug(f"SKIP moneyness={moneyness:.4%} > {MAX_MONEYNESS:.4%}")
            return

        # 5c. Check for edge
        trade_side = None
        entry_price = None
        our_p = None
        reason_parts = []

        if fv.edge_yes >= EDGE_THRESHOLD:
            trade_side = "YES"
            entry_price = yes_mid + SLIPPAGE
            our_p = fv.p_yes
            reason_parts.append(f"BSM_speed edge={fv.edge_yes:+.3f}")
        elif fv.edge_no >= EDGE_THRESHOLD:
            trade_side = "NO"
            entry_price = no_mid + SLIPPAGE
            our_p = 1 - fv.p_yes
            reason_parts.append(f"BSM_speed edge={fv.edge_no:+.3f}")

        # Certainty-compression boost: near expiry, upgrade edge bar
        if t_rem <= LATE_WINDOW_MIN and trade_side:
            reason_parts.append(f"late_window t={t_rem:.1f}m")

        if not trade_side:
            return

        # 6. Don't stack on same ticker while already in a position
        if any(p.ticker == ticker for p in self.positions):
            return

        # 7. Size — use reduced Kelly for high entry prices (less room to run)
        kf = KELLY_FRACTION_HIGH if entry_price > HIGH_ENTRY_THRESHOLD else KELLY_FRACTION
        size_usd = min(kelly_size(our_p, entry_price, kelly_frac=kf), MAX_POSITION_USD)
        if size_usd < 1.0:
            return

        contracts = size_usd / entry_price

        pos = Position(
            ticker=ticker,
            side=trade_side,
            entry_price=entry_price,
            size_usd=size_usd,
            size_contracts=contracts,
            entry_time=datetime.now(tz=timezone.utc),
            window_close=current_window_close(),
            strike=strike,
            entry_reason=" | ".join(reason_parts),
        )
        self.positions.append(pos)
        self.trade_count += 1

        tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        moneyness = (spot - strike) / strike * 100
        logger.info(
            f"{tag} OPEN #{self.trade_count} {trade_side} {ticker} | "
            f"spot=${spot:,.0f} strike=${strike:,.0f} ({moneyness:+.2f}%) | "
            f"entry={entry_price:.3f} fv={fv.p_yes:.3f} tilt={fv.tilt:+.3f} | "
            f"${size_usd:.2f} ({contracts:.1f} contracts) | {pos.entry_reason}"
        )

    async def _check_exits(self, kalshi: KalshiClient, t_rem: float) -> None:
        now = datetime.now(tz=timezone.utc)
        remaining_positions = []

        for pos in self.positions:
            raw = await kalshi._get(f"/markets/{pos.ticker}")
            market_raw = raw.get("market", {})
            if not market_raw:
                remaining_positions.append(pos)
                continue

            status = market_raw.get("status", "")

            # Settled — record final PnL
            if status == "settled":
                result = market_raw.get("result", "")
                won = result.lower() == pos.side.lower()
                pnl = (1.0 - pos.entry_price) * pos.size_contracts if won else -pos.entry_price * pos.size_contracts
                self.pnl += pnl
                tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
                logger.info(
                    f"{tag} SETTLED {pos.side} {pos.ticker} | "
                    f"result={result} won={won} pnl=${pnl:+.2f} | "
                    f"session_pnl=${self.pnl:+.2f} trades={self.trade_count}"
                )
                continue

            yes_mid, no_mid = parse_market_prices(market_raw)
            current_price = yes_mid if pos.side == "YES" else no_mid

            # Exit: price moved our way significantly
            profit_moved = (current_price - pos.entry_price) / pos.entry_price
            profit_exit = profit_moved >= 0.08  # 8% gain on our entry price

            # Exit: stop-loss
            stop_exit = profit_moved <= -STOP_LOSS_FRAC  # 25% loss on entry price

            # Exit: time limit
            elapsed_frac = (now - pos.entry_time).total_seconds() / (15 * 60)
            time_exit = elapsed_frac >= MAX_HOLD_FRAC

            if profit_exit or stop_exit or time_exit:
                import time as _time
                pnl = (current_price - pos.entry_price) * pos.size_contracts
                self.pnl += pnl
                reason = "profit" if profit_exit else ("stop" if stop_exit else "time")
                if stop_exit:
                    self._last_stop_time = _time.monotonic()
                tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
                logger.info(
                    f"{tag} CLOSE {pos.side} {pos.ticker} | "
                    f"entry={pos.entry_price:.3f} exit={current_price:.3f} "
                    f"pnl=${pnl:+.2f} reason={reason} | session_pnl=${self.pnl:+.2f}"
                )
            else:
                remaining_positions.append(pos)

        self.positions = remaining_positions


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC 15-Min Momentum → Kalshi")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    dry_run = not args.live
    _setup_logging(args.verbose)

    if not dry_run:
        logger.warning("LIVE TRADING ENABLED — real money at risk!")
        if not os.environ.get("KALSHI_KEY_ID"):
            logger.error("KALSHI_KEY_ID env var required for live trading")
            sys.exit(1)

    bot = MomentumBot(dry_run=dry_run)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        logger.info(
            f"Stopped. Trades: {bot.trade_count} | Session PnL: ${bot.pnl:+.2f}"
        )


if __name__ == "__main__":
    main()
