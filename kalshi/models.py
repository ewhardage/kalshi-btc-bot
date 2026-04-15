"""
Data models for the Kalshi API client.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class PriceLevel:
    price: float
    size: float


@dataclass
class KalshiMarket:
    ticker: str
    event_ticker: str
    series_ticker: str
    title: str
    subtitle: str = ""

    yes_price: float = 0.0
    no_price: float = 0.0

    status: str = "open"
    result: Optional[str] = None

    volume: int = 0
    open_interest: int = 0

    close_time: Optional[datetime] = None
    expiration_time: Optional[datetime] = None
    category: str = ""
    floor_strike: Optional[float] = None

    @property
    def is_active(self) -> bool:
        return self.status in ("open", "active")


@dataclass
class KalshiOrderBook:
    ticker: str
    yes_bids: list[PriceLevel] = field(default_factory=list)
    no_bids: list[PriceLevel] = field(default_factory=list)
    timestamp: datetime = field(default_factory=datetime.utcnow)

    @property
    def best_bid_yes(self) -> Optional[float]:
        return self.yes_bids[0].price if self.yes_bids else None

    @property
    def best_bid_no(self) -> Optional[float]:
        return self.no_bids[0].price if self.no_bids else None

    @property
    def best_ask_yes(self) -> Optional[float]:
        return (1.0 - self.no_bids[0].price) if self.no_bids else None

    @property
    def best_ask_no(self) -> Optional[float]:
        return (1.0 - self.yes_bids[0].price) if self.yes_bids else None


@dataclass
class KalshiSeries:
    ticker: str
    title: str
    frequency: str
    category: str
