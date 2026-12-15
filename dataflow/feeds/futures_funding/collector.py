"""Binance USD-M Futures WebSocket collector for all-market funding rates.

Subscribes to ``!markPrice@arr@1s`` (or ``!markPrice@arr`` for 3s updates) on
a single WebSocket connection. Every ``markPriceUpdate`` item with a numeric
``r`` (predicted funding rate) fires::

    on_funding(unified_symbol, funding_rate, next_funding_time_ms, event_ts_ms)
"""

from __future__ import annotations

import json
import logging
from typing import Callable

import aiohttp

from ..base import BaseCollector
from ..binance import (
    BINANCE_FUNDING_STREAM_1S,
    BINANCE_FUNDING_STREAM_3S,
    from_binance_symbol,
    get_ws_single_url,
)

logger = logging.getLogger(__name__)

OnFundingCallback = Callable[[str, float, int, int], None]


class BinanceFundingCollector(BaseCollector):
    """Stream real-time predicted funding rates for all Binance USD-M futures.

    Parameters
    ----------
    on_funding : callable
        ``on_funding(symbol, funding_rate, next_funding_time_ms, event_ts_ms)``
        where ``symbol`` is in unified format (e.g. ``"BTC-USDT"``).
    update_speed : str
        ``"1s"`` (default, ``!markPrice@arr@1s``) or ``"3s"`` (``!markPrice@arr``).
    testnet : bool
        If True, connect to Binance Futures testnet instead of production.
    """

    def __init__(
        self,
        on_funding: OnFundingCallback,
        *,
        update_speed: str = "1s",
        testnet: bool = False,
    ):
        if update_speed == "1s":
            stream = BINANCE_FUNDING_STREAM_1S
        elif update_speed == "3s":
            stream = BINANCE_FUNDING_STREAM_3S
        else:
            raise ValueError("update_speed must be '1s' or '3s'")

        super().__init__([stream], max_per_conn=1)
        self._stream = stream
        self._update_speed = update_speed
        self._testnet = testnet
        self.on_funding = on_funding
        self._sym_cache: dict[str, str] = {}
        self._msg_count = 0
        self._update_count = 0

    @property
    def stream(self) -> str:
        return self._stream

    @property
    def msg_count(self) -> int:
        return self._msg_count

    @property
    def update_count(self) -> int:
        return self._update_count

    async def _connect_and_listen(
        self, session: aiohttp.ClientSession, symbols: list[str]
    ) -> None:
        url = get_ws_single_url(testnet=self._testnet)
        stream = symbols[0]

        async with session.ws_connect(url, heartbeat=20) as ws:
            logger.info(
                "Binance funding WS connected (stream=%s, testnet=%s)",
                stream,
                self._testnet,
            )
            await ws.send_json({
                "method": "SUBSCRIBE",
                "params": [stream],
                "id": 1,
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

        if isinstance(payload, dict):
            if "result" in payload:
                return
            data = payload.get("data")
            if data is None:
                items = [payload]
            elif isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                items = [data]
            else:
                return
        elif isinstance(payload, list):
            items = payload
        else:
            return

        self._msg_count += 1

        for item in items:
            if not isinstance(item, dict) or item.get("e") != "markPriceUpdate":
                continue

            raw_sym = item.get("s")
            raw_rate = item.get("r")
            if not raw_sym or raw_rate in (None, ""):
                continue
            if "_" in raw_sym:
                # Skip delivery contracts (e.g. BTCUSDT_260626).
                continue

            try:
                rate = float(raw_rate)
                next_funding_time_ms = int(item.get("T") or 0)
                event_ts_ms = int(item.get("E") or 0)
            except (ValueError, TypeError) as exc:
                logger.debug("Malformed markPriceUpdate record: %s — %s", item, exc)
                continue

            unified = self._sym_cache.get(raw_sym)
            if unified is None:
                unified = from_binance_symbol(raw_sym)
                self._sym_cache[raw_sym] = unified

            self._update_count += 1
            self.on_funding(unified, rate, next_funding_time_ms, event_ts_ms)
