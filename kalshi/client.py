"""
Kalshi API Client
=================

Async client for Kalshi prediction market exchange.
Supports public market data and authenticated trading.

Auth: RSA-PSS, SHA-256. See https://docs.kalshi.com for API docs.
"""

import asyncio
import base64
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
import httpx

from kalshi.models import KalshiMarket, KalshiOrderBook, KalshiSeries, PriceLevel

logger = logging.getLogger(__name__)


class KalshiClient:
    """
    Async client for Kalshi prediction market API.
    Use as an async context manager:

        async with KalshiClient(api_key="...", private_key_path="...") as client:
            markets, _ = await client.list_markets(series_ticker="KXBTC15M")
    """

    BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"

    def __init__(
        self,
        api_key: str = "",
        private_key_path: str = "",
        timeout: float = 30.0,
        max_retries: int = 3,
        dry_run: bool = True,
    ):
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.dry_run = dry_run
        self._private_key = None
        self._client: Optional[httpx.AsyncClient] = None

        if private_key_path:
            self._load_private_key(private_key_path)

    def _load_private_key(self, path: str) -> None:
        try:
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
            pem = Path(path).read_bytes()
            self._private_key = load_pem_private_key(pem, password=None)
            logger.info(f"Private key loaded from {path}")
        except Exception as e:
            logger.error(f"Failed to load private key from {path}: {e}")

    def _sign(self, method: str, path: str) -> dict:
        """Build Kalshi auth headers."""
        if not self._private_key or not self.api_key:
            return {}
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding as crypto_padding

        ts = str(int(time.time() * 1000))
        path_no_query = path.split("?")[0]
        msg = (ts + method.upper() + path_no_query).encode()
        sig = self._private_key.sign(
            msg,
            crypto_padding.PSS(
                mgf=crypto_padding.MGF1(hashes.SHA256()),
                salt_length=crypto_padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY":       self.api_key,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "Content-Type":            "application/json",
        }

    async def __aenter__(self) -> "KalshiClient":
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            headers={"Accept": "application/json"},
        )
        return self

    async def __aexit__(self, *_) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _get(self, endpoint: str, params: Optional[dict] = None) -> dict:
        if not self._client:
            raise RuntimeError("Use 'async with KalshiClient() as client'")
        url = f"{self.BASE_URL}{endpoint}"
        for attempt in range(self.max_retries):
            try:
                response = await self._client.get(url, params=params)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    await asyncio.sleep(2 ** attempt)
                elif e.response.status_code == 404:
                    return {}
                else:
                    raise
            except httpx.RequestError as e:
                logger.warning(f"Request error (attempt {attempt + 1}): {e}")
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(1)
                else:
                    raise
        return {}

    async def _post(self, endpoint: str, body: dict) -> dict:
        """Authenticated POST for order placement."""
        if not self._client:
            raise RuntimeError("Use 'async with KalshiClient() as client'")
        if self.dry_run:
            logger.info(f"[DRY-RUN] POST {endpoint} {body}")
            return {"order": {"order_id": "dry-run", "status": "resting"}}
        url = f"{self.BASE_URL}{endpoint}"
        headers = self._sign("POST", endpoint)
        for attempt in range(self.max_retries):
            try:
                response = await self._client.post(url, json=body, headers=headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    await asyncio.sleep(2 ** attempt)
                else:
                    logger.error(f"POST failed {e.response.status_code}: {e.response.text}")
                    raise
            except httpx.RequestError as e:
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(1)
                else:
                    raise
        return {}

    # -------------------------------------------------------------------------
    # Markets
    # -------------------------------------------------------------------------

    async def list_markets(
        self,
        status: str = "open",
        series_ticker: Optional[str] = None,
        event_ticker: Optional[str] = None,
        limit: int = 1000,
        cursor: Optional[str] = None,
    ) -> tuple[list[KalshiMarket], Optional[str]]:
        params = {"status": status, "limit": min(limit, 1000)}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if event_ticker:
            params["event_ticker"] = event_ticker
        if cursor:
            params["cursor"] = cursor

        data = await self._get("/markets", params=params)
        if not data or "markets" not in data:
            return [], None

        markets = [m for raw in data["markets"] if (m := self._parse_market(raw))]
        return markets, data.get("cursor")

    async def list_events(self, **kwargs) -> dict:
        """Raw event listing — returns the full API response dict."""
        return await self._get("/events", params=kwargs)

    def _parse_market(self, data: dict) -> Optional[KalshiMarket]:
        try:
            yes_price = float(data.get("yes_ask_dollars") or data.get("yes_bid_dollars") or 0)
            no_price = float(data.get("no_ask_dollars") or data.get("no_bid_dollars") or 0)
            if no_price == 0 and yes_price > 0:
                no_price = 1.0 - yes_price

            close_time = None
            if data.get("close_time"):
                try:
                    close_time = datetime.fromisoformat(data["close_time"].replace("Z", "+00:00"))
                except Exception:
                    pass

            floor_strike = None
            if data.get("floor_strike"):
                try:
                    floor_strike = float(data["floor_strike"])
                except Exception:
                    pass

            return KalshiMarket(
                ticker=data.get("ticker", ""),
                event_ticker=data.get("event_ticker", ""),
                series_ticker=data.get("series_ticker", ""),
                title=data.get("title", ""),
                subtitle=data.get("subtitle", ""),
                yes_price=yes_price,
                no_price=no_price,
                status=data.get("status", ""),
                result=data.get("result"),
                volume=data.get("volume", 0),
                open_interest=data.get("open_interest", 0),
                close_time=close_time,
                category=data.get("category", ""),
                floor_strike=floor_strike,
            )
        except Exception as e:
            logger.warning(f"Failed to parse market: {e}")
            return None

    # -------------------------------------------------------------------------
    # Orders (live trading)
    # -------------------------------------------------------------------------

    async def place_order(
        self,
        ticker: str,
        side: str,
        action: str,
        count: int,
        order_type: str = "limit",
        price: Optional[int] = None,
    ) -> dict:
        """
        Place an order on Kalshi.

        Args:
            ticker:     Market ticker, e.g. "KXBTC15M-26APR151600-00"
            side:       "yes" or "no"
            action:     "buy" or "sell"
            count:      Number of contracts (each = $1 max payout)
            order_type: "limit" or "market"
            price:      Limit price in cents (e.g. 65 = $0.65)
        """
        body = {
            "ticker": ticker,
            "action": action,
            "side": side,
            "count": count,
            "type": order_type,
        }
        if order_type == "limit" and price is not None:
            body["yes_price"] = price if side == "yes" else (100 - price)
        return await self._post("/portfolio/orders", body)

    async def get_balance(self) -> float:
        """Return available balance in dollars."""
        if not self._client:
            raise RuntimeError("Use 'async with KalshiClient() as client'")
        headers = self._sign("GET", "/portfolio/balance")
        url = f"{self.BASE_URL}/portfolio/balance"
        resp = await self._client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return float(data.get("balance", 0)) / 100.0
