"""Binance spot aggTrade collector.

Subscriptions use the precomputed spot symbol. Each callback is emitted
under the futures unified symbol, so the accumulator key matches the
factor-engine symbol.
"""

from __future__ import annotations

import json
import logging
from typing import Callable

import aiohttp

from dataflow.base_collector import BaseCollector

logger = logging.getLogger(__name__)

BINANCE_SPOT_WS = "wss://stream.binance.com:9443/ws"
MAX_STREAMS_PER_CONN = 200
SUBS_BATCH_SIZE = 50

OnTradeCallback = Callable[[str, float, float, str, int], None]


class BinanceSpotTradesCollector(BaseCollector):
    """Stream spot ``@aggTrade`` and report trades under the perp symbol."""

    def __init__(
        self,
        perp_by_stream: dict[str, str],
        on_trade: OnTradeCallback,
    ):
        self._perp_by_stream = {stream.lower(): perp for stream, perp in perp_by_stream.items()}
        super().__init__(list(self._perp_by_stream), max_per_conn=MAX_STREAMS_PER_CONN)
        self.on_trade = on_trade
        self._trade_count = 0
        self._msg_count = 0

    @property
    def trade_count(self) -> int:
        return self._trade_count

    @property
    def msg_count(self) -> int:
        return self._msg_count

    async def _connect_and_listen(
        self, session: aiohttp.ClientSession, symbols: list[str]
    ) -> None:
        async with session.ws_connect(BINANCE_SPOT_WS, heartbeat=20) as ws:
            logger.info("Binance spot aggTrade WS connected (%d symbols)", len(symbols))
            streams = [f"{symbol}@aggTrade" for symbol in symbols]
            for batch_id, batch in enumerate(self._chunk(streams, SUBS_BATCH_SIZE), start=1):
                await ws.send_json({
                    "method": "SUBSCRIBE",
                    "params": list(batch),
                    "id": batch_id,
                })

            async for msg in ws:
                if not self._running:
                    break
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch(msg.data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break

    def _dispatch(self, raw_text: str) -> None:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            return

        if "result" in payload:
            return

        data = payload.get("data")
        if data is None:
            data = payload
        if data.get("e") != "aggTrade":
            return

        self._msg_count += 1
        try:
            spot_symbol = str(data["s"]).lower()
            px = float(data["p"])
            sz = float(data["q"])
            ts_ms = int(data["T"])
            is_buyer_maker = data["m"]
        except (KeyError, ValueError, TypeError) as exc:
            logger.debug("Malformed spot aggTrade: %s — %s", data, exc)
            return

        perp = self._perp_by_stream.get(spot_symbol)
        if perp is None:
            return

        side = "sell" if is_buyer_maker else "buy"
        self._trade_count += 1
        self.on_trade(perp, px, sz, side, ts_ms)
