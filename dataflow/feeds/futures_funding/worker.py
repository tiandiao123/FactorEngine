"""BinanceFundingWorker — real-time funding rate state & 8h normalization.

Architecture:
  - Startup warm-up (REST):
      * ``GET /fapi/v1/premiumIndex`` → initial ``funding_rate`` for all contracts
      * ``GET /fapi/v1/fundingInfo``  → per-symbol ``fundingIntervalHours`` (1h / 4h / 8h)
  - Real-time stream (WS):
      * Single connection to ``!markPrice@arr@1s`` updating an in-memory map of
        all Binance USD-M perpetuals.
  - Periodic metadata refresh (REST):
      * Refreshes ``/fapi/v1/fundingInfo`` every 15 minutes in the background so
        mid-day settlement interval changes by Binance are picked up automatically.
  - State-variable flush semantics:
      * ``flush()`` returns the **last available value** before bar end for each
        active symbol and **does not clear** the cache.
      * Cross-sectional normalization:
        ``funding_rate_8h = funding_rate * (8.0 / funding_interval_hours)``
  - Dynamic symbol universe:
      * Because all market symbols are tracked in memory over one WS connection,
        ``apply_symbol_diff(diff)`` updates ``_active_symbols`` in O(1) without
        rebuilding the WebSocket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import urllib.request

from dataflow.universe.models import SymbolDiff

from ..binance import from_binance_symbol, get_rest_url
from .collector import BinanceFundingCollector

logger = logging.getLogger(__name__)

DEFAULT_FUNDING_INTERVAL_HOURS = 8.0


def parse_premium_index(payload: object) -> dict[str, tuple[float, int, int]]:
    """Parse ``/fapi/v1/premiumIndex`` JSON into ``{sym: (rate, next_ts, ts)}``."""
    items = [payload] if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return {}

    out: dict[str, tuple[float, int, int]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_sym = item.get("symbol")
        raw_rate = item.get("lastFundingRate")
        if not raw_sym or "_" in raw_sym or raw_rate in (None, ""):
            continue
        try:
            rate = float(raw_rate)
            next_funding_time_ms = int(item.get("nextFundingTime") or 0)
            event_ts_ms = int(item.get("time") or 0)
        except (ValueError, TypeError):
            continue
        out[from_binance_symbol(raw_sym)] = (rate, next_funding_time_ms, event_ts_ms)
    return out


def parse_funding_intervals(payload: object) -> dict[str, float]:
    """Parse ``/fapi/v1/fundingInfo`` JSON into ``{sym: interval_hours}``."""
    if not isinstance(payload, list):
        return {}

    out: dict[str, float] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_sym = item.get("symbol")
        raw_hours = item.get("fundingIntervalHours")
        if not raw_sym or "_" in raw_sym or raw_hours in (None, ""):
            continue
        try:
            hours = float(raw_hours)
        except (ValueError, TypeError):
            continue
        if hours > 0:
            out[from_binance_symbol(raw_sym)] = hours
    return out


def fetch_premium_index(
    *,
    rest_base: str | None = None,
    testnet: bool = False,
    timeout: float = 20.0,
) -> dict[str, tuple[float, int, int]]:
    """Fetch initial funding rates for all contracts via ``/fapi/v1/premiumIndex``."""
    base = rest_base or get_rest_url(testnet=testnet)
    url = f"{base.rstrip('/')}/fapi/v1/premiumIndex"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "factorengine-funding"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    rates = parse_premium_index(payload)
    logger.info("Loaded %d Binance futures funding rates from premiumIndex", len(rates))
    return rates


def fetch_funding_intervals(
    *,
    rest_base: str | None = None,
    testnet: bool = False,
    timeout: float = 20.0,
) -> dict[str, float]:
    """Fetch settlement intervals (hours) via ``/fapi/v1/fundingInfo``."""
    base = rest_base or get_rest_url(testnet=testnet)
    url = f"{base.rstrip('/')}/fapi/v1/fundingInfo"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "factorengine-funding"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    intervals = parse_funding_intervals(payload)
    logger.info(
        "Loaded %d Binance futures funding intervals from fundingInfo",
        len(intervals),
    )
    return intervals


class BinanceFundingWorker:
    """Daemon thread: Binance ``!markPrice@arr@1s`` → per-symbol funding state.

    Parameters
    ----------
    symbols : list[str]
        Unified instrument IDs, e.g. ``["BTC-USDT", "ETH-USDT"]``.
    testnet : bool
        If True, use Binance Futures testnet endpoints.
    update_speed : str
        ``"1s"`` (default) or ``"3s"``.
    interval_refresh_seconds : float
        Background refresh cadence for ``/fapi/v1/fundingInfo`` in seconds.
        Set to ``0`` or negative to disable periodic refresh.
    """

    def __init__(
        self,
        symbols: list[str],
        *,
        testnet: bool = False,
        update_speed: str = "1s",
        interval_refresh_seconds: float = 900.0,
    ):
        self.symbols = list(symbols)
        self._testnet = testnet
        self._update_speed = update_speed
        self._interval_refresh_seconds = float(interval_refresh_seconds)
        self._lock = threading.RLock()
        self._active_symbols: set[str] = set(self.symbols)
        # All-market caches: sym -> (funding_rate, next_funding_time_ms, event_ts_ms)
        self._latest_rates: dict[str, tuple[float, int, int]] = {}
        # All-market settlement interval cache: sym -> hours (1.0 / 4.0 / 8.0)
        self._intervals: dict[str, float] = {}
        self._prepared = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._collector: BinanceFundingCollector | None = None
        self._update_count = 0
        self._flush_count = 0
        self._interval_refresh_count = 0

    def prepare(self) -> None:
        """Warm up initial funding rates and settlement intervals via REST.

        Safe to call repeatedly. Network failures are logged and never fatal.
        """
        try:
            rates = fetch_premium_index(testnet=self._testnet)
            with self._lock:
                for sym, entry in rates.items():
                    existing = self._latest_rates.get(sym)
                    # Do not overwrite a newer WS update with an older REST snapshot.
                    if existing is None or entry[2] >= existing[2]:
                        self._latest_rates[sym] = entry
        except Exception:
            logger.exception(
                "Binance premiumIndex fetch failed; funding warm-up skipped"
            )

        try:
            intervals = fetch_funding_intervals(testnet=self._testnet)
            if intervals:
                with self._lock:
                    self._intervals.update(intervals)
        except Exception:
            logger.exception(
                "Binance fundingInfo fetch failed; keeping previous intervals (default=%.1fh)",
                DEFAULT_FUNDING_INTERVAL_HOURS,
            )

        self._prepared = True

    def set_funding_snapshot(
        self,
        rates: dict[str, float | tuple[float, int, int]],
        intervals: dict[str, float] | None = None,
    ) -> None:
        """Install preloaded funding data. Used by tests and offline startup."""
        with self._lock:
            for sym, val in rates.items():
                if isinstance(val, tuple):
                    rate, next_ts, event_ts = val
                    self._latest_rates[sym] = (float(rate), int(next_ts), int(event_ts))
                else:
                    self._latest_rates[sym] = (float(val), 0, 0)
            if intervals is not None:
                for sym, hours in intervals.items():
                    h = float(hours)
                    if h > 0:
                        self._intervals[sym] = h
        self._prepared = True

    def active_symbols(self) -> set[str]:
        """Return the currently active symbol set."""
        with self._lock:
            return set(self._active_symbols)

    def flush(self, now_ms: int | None = None) -> dict[str, dict]:
        """Return latest funding state for active symbols without resetting cache.

        Each symbol entry contains::

            {
                "funding_rate": float,
                "funding_interval_hours": float,
                "funding_rate_8h": float,
                "next_funding_time_ms": int,
                "event_ts_ms": int,
            }

        Active symbols without any observed rate yet are omitted.
        """
        del now_ms
        with self._lock:
            active = sorted(self._active_symbols)
            snaps: dict[str, dict] = {}
            for sym in active:
                entry = self._latest_rates.get(sym)
                if entry is None:
                    continue
                rate, next_ts, event_ts = entry
                interval_hours = self._intervals.get(sym, DEFAULT_FUNDING_INTERVAL_HOURS)
                rate_8h = rate * (8.0 / interval_hours)
                snaps[sym] = {
                    "funding_rate": rate,
                    "funding_interval_hours": interval_hours,
                    "funding_rate_8h": rate_8h,
                    "next_funding_time_ms": next_ts,
                    "event_ts_ms": event_ts,
                }
            self._flush_count += 1
        return snaps

    def apply_symbol_diff(self, diff: SymbolDiff) -> None:
        """Update active symbols in O(1) without rebuilding the WebSocket."""
        with self._lock:
            self._active_symbols = set(diff.target)
            self.symbols = sorted(diff.target)

    # ── lifecycle ──────────────────────────────────────────────

    def start(self) -> None:
        """Warm up REST snapshots (if needed) and start the WS daemon thread."""
        if not self._prepared:
            self.prepare()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="binance-funding",
        )
        self._thread.start()
        with self._lock:
            cached = len(self._latest_rates)
            intervals = len(self._intervals)
        logger.info(
            "BinanceFundingWorker started: %d active symbols (cached_rates=%d, intervals=%d, speed=%s)",
            len(self.symbols),
            cached,
            intervals,
            self._update_speed,
        )

    def stop(self) -> None:
        """Stop the worker thread gracefully."""
        if self._collector is not None:
            self._collector.stop()
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_loop)
        if self._thread is not None:
            self._thread.join(timeout=5)
        logger.info(
            "BinanceFundingWorker stopped (updates=%d, flushes=%d, ws_msgs=%d)",
            self._update_count,
            self._flush_count,
            self._collector.msg_count if self._collector else 0,
        )

    # ── stats ─────────────────────────────────────────────────

    def stats(self) -> dict[str, int]:
        with self._lock:
            cached_rates = len(self._latest_rates)
            known_intervals = len(self._intervals)
            active_count = len(self._active_symbols)
        return {
            "update_count": self._update_count,
            "flush_count": self._flush_count,
            "ws_msg_count": self._collector.msg_count if self._collector else 0,
            "symbols": active_count,
            "cached_rates": cached_rates,
            "known_intervals": known_intervals,
            "interval_refresh_count": self._interval_refresh_count,
        }

    # ── internal ──────────────────────────────────────────────

    def _on_funding(
        self,
        symbol: str,
        rate: float,
        next_funding_time_ms: int,
        event_ts_ms: int,
    ) -> None:
        with self._lock:
            self._latest_rates[symbol] = (rate, next_funding_time_ms, event_ts_ms)
            self._update_count += 1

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
            logger.debug("BinanceFundingWorker loop exited: %s", exc)
        finally:
            pending = asyncio.all_tasks(self._loop)
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    async def _run(self) -> None:
        collector = BinanceFundingCollector(
            on_funding=self._on_funding,
            update_speed=self._update_speed,
            testnet=self._testnet,
        )
        self._collector = collector

        refresh_task: asyncio.Task | None = None
        if self._interval_refresh_seconds > 0:
            refresh_task = asyncio.create_task(self._interval_refresh_loop())

        try:
            await collector.run()
        except asyncio.CancelledError:
            pass
        finally:
            if refresh_task is not None:
                refresh_task.cancel()
                await asyncio.gather(refresh_task, return_exceptions=True)

    async def _interval_refresh_loop(self) -> None:
        """Periodically refresh ``fundingIntervalHours`` in the background."""
        while True:
            await asyncio.sleep(self._interval_refresh_seconds)
            try:
                intervals = await asyncio.to_thread(
                    fetch_funding_intervals, testnet=self._testnet
                )
                if intervals:
                    with self._lock:
                        self._intervals.update(intervals)
                        self._interval_refresh_count += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Periodic Binance fundingInfo refresh failed; keeping previous intervals"
                )
