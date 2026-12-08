"""Tests for Engine with exchange='binance'.

Covers:
  - exchange parameter validation
  - Binance kline below 1m raises ValueError
  - Binance trades mode wires up BinanceTradesWorker
  - End-to-end factor output via queue injection
"""

import math
import threading
import time

import numpy as np
import pytest

from factorengine.engine import Engine


class TestEngineExchangeParam:
    """Test exchange parameter validation and defaults."""

    def test_default_exchange_is_binance(self):
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
        )
        assert engine.exchange == "binance"
        engine.stop()

    def test_valid_exchanges(self):
        for ex in ("binance",):
            engine = Engine(
                symbols=["BTC-USDT"],
                mode="live",
                exchange=ex,
                data_source="trades",
                data_freq="1s",
            )
            assert engine.exchange == ex
            engine.stop()

    def test_invalid_exchange_raises(self):
        with pytest.raises(ValueError, match="Invalid exchange"):
            Engine(
                symbols=["BTC-USDT"],
                mode="live",
                exchange="bybit",
            )


class TestBinanceKlineValidation:
    """Binance Futures does not support kline below 1m."""

    def test_binance_kline_1s_raises(self):
        with pytest.raises(ValueError, match="does not support kline below 1m"):
            Engine(
                symbols=["BTC-USDT"],
                mode="live",
                exchange="binance",
                data_source="kline",
                data_freq="1s",
            )

    def test_binance_kline_trades_5s_raises(self):
        with pytest.raises(ValueError, match="does not support kline below 1m"):
            Engine(
                symbols=["BTC-USDT"],
                mode="live",
                exchange="binance",
                data_source="kline_trades",
                data_freq="5s",
            )

    def test_binance_trades_1s_ok(self):
        """trades-only mode should work at 1s for Binance."""
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
        )
        assert engine.exchange == "binance"
        assert engine.data_source == "trades"
        engine.stop()

    def test_binance_trades_exchange_time_wires_worker_config(self):
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
            trade_time_mode="exchange_time",
            allowed_lateness_ms=750,
        )

        try:
            assert engine.exchange == "binance"
            assert engine.data_source == "trades"
            assert engine._trades_worker._trade_time_mode == "exchange_time"
            assert engine._trades_worker._allowed_lateness_ms == 750
            assert engine._trades_worker._freq_ms == pytest.approx(1000.0)
        finally:
            engine.stop()

    def test_binance_kline_1m_ok(self):
        """kline mode at 1m should work for Binance."""
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
            exchange="binance",
            data_source="kline",
            data_freq="1min",
            factor_group="binance_perp",
            num_threads=1,
        )
        assert engine.exchange == "binance"
        assert engine.data_source == "kline"
        engine.stop()

    def test_binance_kline_trades_1m_ok(self):
        """kline_trades mode at 1m should work for Binance."""
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
            exchange="binance",
            data_source="kline_trades",
            data_freq="1min",
            factor_group=["binance_perp", "binance_perp_trades"],
            num_threads=1,
        )
        assert engine.exchange == "binance"
        assert engine.data_source == "kline_trades"
        engine.stop()


class TestBinanceTradesRuntimeLoop:
    """Test Engine._runtime_loop with Binance-style (round_bars, round_trades) payloads."""

    def test_binance_trades_factor_output(self):
        """Simulate Binance trades-only: inject payloads via queue, verify factors."""
        engine = Engine(
            symbols=["BTC-USDT"],
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
        )
        sym = "BTC-USDT"

        engine._stop_event.clear()
        t = threading.Thread(target=engine._runtime_loop, daemon=True)
        t.start()

        try:
            for i in range(120):
                bar = np.array([
                    float(i * 1000),
                    97500.0 + i * 0.5,
                    97510.0 + i * 0.5,
                    97490.0 + i * 0.5,
                    97505.0 + i * 0.5,
                    0.5 + i * 0.01,
                    float("nan"),
                    float("nan"),
                ])
                trades = {
                    "vwap": 97502.0 + i * 0.5,
                    "buy_vol": 0.3 + (i % 10) * 0.01,
                    "sell_vol": 0.2 + (i % 8) * 0.01,
                    "trade_count": 15 + i,
                }
                engine._bar_queue.put(({sym: bar}, {sym: trades}))
                time.sleep(0.003)

            time.sleep(0.5)
        finally:
            engine._stop_event.set()
            t.join(timeout=3)

        assert engine.bars_pushed == 120
        factors = engine.get_factor_outputs()
        assert sym in factors
        fvals = factors[sym]
        assert len(fvals) > 0

        non_nan_count = sum(1 for v in fvals.values() if not math.isnan(v))
        assert non_nan_count > 0

    def test_binance_multi_symbol(self):
        """Multiple Binance symbols through the runtime loop."""
        symbols = ["BTC-USDT", "ETH-USDT", "SOL-USDT"]
        engine = Engine(
            symbols=symbols,
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
        )

        engine._stop_event.clear()
        t = threading.Thread(target=engine._runtime_loop, daemon=True)
        t.start()

        try:
            for i in range(60):
                round_bars = {}
                round_trades = {}
                for sym in symbols:
                    base_px = {"BTC-USDT": 97500, "ETH-USDT": 3800, "SOL-USDT": 170}[sym]
                    bar = np.array([
                        float(i * 1000),
                        base_px + i * 0.1,
                        base_px + i * 0.1 + 5,
                        base_px + i * 0.1 - 5,
                        base_px + i * 0.1 + 2,
                        1.0 + i * 0.01,
                        float("nan"),
                        float("nan"),
                    ])
                    trades = {
                        "vwap": base_px + i * 0.1 + 1,
                        "buy_vol": 0.5,
                        "sell_vol": 0.3,
                        "trade_count": 10,
                    }
                    round_bars[sym] = bar
                    round_trades[sym] = trades
                engine._bar_queue.put((round_bars, round_trades))
                time.sleep(0.005)

            time.sleep(0.5)
        finally:
            engine._stop_event.set()
            t.join(timeout=3)

        factors = engine.get_factor_outputs()
        for sym in symbols:
            assert sym in factors

    def test_spot_aggtrade_fields_reach_bar_data(self):
        engine = Engine(
            symbols=["1000PEPE-USDT"],
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
        )
        sym = "1000PEPE-USDT"
        engine._stop_event.clear()
        thread = threading.Thread(target=engine._runtime_loop, daemon=True)
        thread.start()
        try:
            bar = np.array([1000.0, 0.01, 0.02, 0.009, 0.015, 100.0, float("nan"), float("nan")])
            spot = {
                "open": 0.00001,
                "high": 0.00002,
                "low": 0.000009,
                "close": 0.000015,
                "volume": 1000.0,
                "quote_volume": 0.015,
                "trade_count": 4,
                "buy_vol": 600.0,
                "taker_buy_quote_volume": 0.009,
                "spot_px_scale": 1000,
            }
            engine._bar_queue.put(({sym: bar}, None, {sym: spot}))
            engine._bar_queue.put(({sym: bar}, None, {sym: dict(spot, close=0.000016)}))
            time.sleep(0.4)
        finally:
            engine._stop_event.set()
            thread.join(timeout=3)

        debug = engine.last_bar_debug["bars"][sym]
        assert debug["spot_close"] == pytest.approx(0.000016)
        assert debug["spot_quote_volume"] == pytest.approx(0.015)
        assert debug["spot_taker_buy_volume"] == pytest.approx(600.0)
        assert debug["spot_taker_buy_quote_volume"] == pytest.approx(0.009)
        assert debug["spot_px_scale"] == pytest.approx(1000.0)
        assert debug["spot_ret"] == pytest.approx(0.000016 / 0.000015 - 1.0)

    def test_funding_fields_reach_bar_data_tuple_and_structured(self):
        engine = Engine(
            symbols=["BTC-USDT", "SOL-USDT"],
            mode="live",
            exchange="binance",
            data_source="trades",
            data_freq="1s",
            factor_group="binance_perp_trades",
            num_threads=1,
        )
        assert engine._funding_worker is not None
        assert engine.funding_stats["symbols"] == 2

        engine._stop_event.clear()
        thread = threading.Thread(target=engine._runtime_loop, daemon=True)
        thread.start()
        try:
            bars = {
                "BTC-USDT": np.array([1000.0, 97000, 97100, 96900, 97050, 10.0, float("nan"), float("nan")]),
                "SOL-USDT": np.array([1000.0, 170, 171, 169, 170.5, 50.0, float("nan"), float("nan")]),
            }
            funding_tuple = {
                "BTC-USDT": {
                    "funding_rate": 0.0001,
                    "funding_interval_hours": 8.0,
                    "funding_rate_8h": 0.0001,
                },
                "SOL-USDT": {
                    "funding_rate": 0.00015,
                    "funding_interval_hours": 4.0,
                    "funding_rate_8h": 0.0003,
                },
            }
            # 1) 4-tuple payload
            engine._bar_queue.put((bars, None, None, funding_tuple))
            time.sleep(0.25)

            debug1 = engine.last_bar_debug["bars"]
            assert debug1["BTC-USDT"]["funding_rate"] == pytest.approx(0.0001, rel=1e-5)
            assert debug1["BTC-USDT"]["funding_interval_hours"] == pytest.approx(8.0)
            assert debug1["BTC-USDT"]["funding_rate_8h"] == pytest.approx(0.0001, rel=1e-5)
            assert debug1["SOL-USDT"]["funding_rate"] == pytest.approx(0.00015, rel=1e-5)
            assert debug1["SOL-USDT"]["funding_interval_hours"] == pytest.approx(4.0)
            assert debug1["SOL-USDT"]["funding_rate_8h"] == pytest.approx(0.0003, rel=1e-5)

            # 2) Structured dict payload
            engine._bar_queue.put({
                "type": "bars",
                "bars": bars,
                "trades": None,
                "spot": None,
                "funding": {
                    "BTC-USDT": {
                        "funding_rate": -0.0002,
                        "funding_interval_hours": 8.0,
                        "funding_rate_8h": -0.0002,
                    },
                },
                "bucket_ts_ms": 2000,
                "symbol_version": "v1",
                "active_symbols": {"BTC-USDT", "SOL-USDT"},
            })
            time.sleep(0.25)
        finally:
            engine._stop_event.set()
            thread.join(timeout=3)

        debug2 = engine.last_bar_debug["bars"]
        assert debug2["BTC-USDT"]["funding_rate"] == pytest.approx(-0.0002, rel=1e-5)
        assert debug2["BTC-USDT"]["funding_rate_8h"] == pytest.approx(-0.0002, rel=1e-5)
        assert math.isnan(debug2["SOL-USDT"]["funding_rate"])
