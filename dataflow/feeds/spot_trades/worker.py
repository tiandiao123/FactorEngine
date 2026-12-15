"""Binance spot aggTrade worker, keyed by the futures symbol.

``prepare()`` builds ``spot_of`` before the socket starts. ``flush()`` only
reads accumulators. The aggTrade callback never searches for a spot name.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from dataflow.aggregators.trades import TradesAccumulator
from dataflow.universe.models import SymbolDiff

from .collector import BinanceSpotTradesCollector
from .spot_map import build_spot_of, fetch_spot_by_base

logger = logging.getLogger(__name__)


class BinanceSpotTradesWorker:
    """Daemon thread: spot aggTrade → per-perp accumulators."""

    def __init__(self, symbols: list[str]):
        self.symbols = list(symbols)
        self._symbol_lock = threading.RLock()
        self._active_symbols: set[str] = set(self.symbols)
        self._target_symbols: set[str] = set(self.symbols)
        self._spot_by_base: dict[str, str] = {}
        self._spot_of: dict[str, tuple[str, int]] = {}
        self._accumulators: dict[str, TradesAccumulator] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._collector: BinanceSpotTradesCollector | None = None
        self._rebuild_requested = threading.Event()
        self._prepared = False
        self._trade_count = 0
        self._flush_count = 0
        self._rebuild_count = 0

    def prepare(self) -> dict[str, tuple[str, int]]:
        """Load spot exchangeInfo and match the current perp list.

        Safe to call again. A failed fetch keeps the previous index.
        """
        try:
            self._spot_by_base = fetch_spot_by_base()
        except Exception:
            logger.exception("Binance spot exchangeInfo fetch failed; spot map unchanged")
        self._apply_map(self.symbols)
        self._prepared = True
        matched = len(self._spot_of)
        logger.info(
            "Binance spot map ready: %d/%d perps matched",
            matched, len(self.symbols),
        )
        return dict(self._spot_of)

    def set_spot_index(self, spot_by_base: dict[str, str]) -> None:
        """Install a preloaded spot index. Used by tests and offline startup."""
        self._spot_by_base = dict(spot_by_base)
        self._apply_map(self.symbols)
        self._prepared = True

    @property
    def spot_of(self) -> dict[str, tuple[str, int]]:
        with self._symbol_lock:
            return dict(self._spot_of)

    def active_symbols(self) -> set[str]:
        with self._symbol_lock:
            return set(self._active_symbols)

    def flush(self, now_ms: int | None = None) -> dict[str, dict]:
        """Snapshot matched perps. Unmatched perps are omitted."""
        del now_ms
        with self._symbol_lock:
            items = [
                (sym, self._accumulators.get(sym), self._spot_of.get(sym))
                for sym in sorted(self._active_symbols)
            ]

        snaps: dict[str, dict] = {}
        for sym, acc, matched in items:
            if acc is None or matched is None:
                continue
            snap = acc.snapshot_and_reset()
            snap["spot_symbol"] = matched[0]
            snap["spot_px_scale"] = matched[1]
            snaps[sym] = snap
        self._flush_count += 1
        return snaps

    def apply_symbol_diff(self, diff: SymbolDiff) -> None:
        """Match added perps against the already loaded spot index, then resubscribe."""
        with self._symbol_lock:
            self._active_symbols = set(diff.target)
            self._target_symbols = set(diff.target)
            self.symbols = sorted(diff.target)
            for sym in diff.removed:
                self._accumulators.pop(sym, None)
                self._spot_of.pop(sym, None)
            self._apply_map(list(diff.added))
        self._request_collector_rebuild()

    def start(self) -> None:
        if not self._prepared:
            self.prepare()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="binance-spot-trades",
        )
        self._thread.start()
        logger.info(
            "BinanceSpotTradesWorker started: %d matched / %d perps",
            len(self._spot_of), len(self.symbols),
        )

    def stop(self) -> None:
        if self._collector is not None:
            self._collector.stop()
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_loop)
        if self._thread is not None:
            self._thread.join(timeout=5)
        logger.info(
            "BinanceSpotTradesWorker stopped (trades=%d, flushes=%d)",
            self._trade_count, self._flush_count,
        )

    def stats(self) -> dict[str, int]:
        return {
            "trade_count": self._trade_count,
            "flush_count": self._flush_count,
            "matched": len(self.spot_of),
            "symbols": len(self.active_symbols()),
            "ws_msg_count": self._collector.msg_count if self._collector else 0,
            "rebuild_count": self._rebuild_count,
        }

    def _apply_map(self, perps: list[str]) -> None:
        found = build_spot_of(perps, self._spot_by_base)
        for perp, matched in found.items():
            self._spot_of[perp] = matched
            self._accumulators.setdefault(perp, TradesAccumulator())
        unmatched = [perp for perp in perps if perp not in found]
        if unmatched:
            logger.info(
                "Binance spot unmatched (%d): %s",
                len(unmatched), ", ".join(unmatched[:8]),
            )

    def _on_trade(self, symbol: str, px: float, sz: float, side: str, ts_ms: int) -> None:
        del ts_ms
        with self._symbol_lock:
            acc = self._accumulators.get(symbol)
        if acc is None:
            return
        acc.update(px, sz, side)
        self._trade_count += 1

    def _perp_by_stream(self) -> dict[str, str]:
        with self._symbol_lock:
            return {
                spot_symbol.lower(): perp
                for perp, (spot_symbol, _scale) in self._spot_of.items()
                if perp in self._target_symbols
            }

    def _request_collector_rebuild(self) -> None:
        self._rebuild_requested.set()
        if self._collector is not None:
            self._collector.stop()
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: None)

    def _cancel_loop(self) -> None:
        if self._loop is None:
            return
        for task in asyncio.all_tasks(self._loop):
            task.cancel()
        self._loop.stop()

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._run())
        except RuntimeError as exc:
            logger.debug("BinanceSpotTradesWorker loop exited: %s", exc)
        finally:
            pending = asyncio.all_tasks(self._loop)
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    async def _run(self) -> None:
        while True:
            self._rebuild_requested.clear()
            perp_by_stream = self._perp_by_stream()
            if self._rebuild_requested.is_set():
                continue
            if not perp_by_stream:
                try:
                    await asyncio.sleep(0.2)
                except asyncio.CancelledError:
                    break
                continue
            collector = BinanceSpotTradesCollector(
                perp_by_stream=perp_by_stream,
                on_trade=self._on_trade,
            )
            self._collector = collector
            try:
                await collector.run()
            except asyncio.CancelledError:
                break
            if not self._rebuild_requested.is_set():
                break
            self._rebuild_count += 1
            logger.info("BinanceSpotTradesWorker rebuilding collector")
