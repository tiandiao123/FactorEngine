"""Unit tests for Binance USD-M Futures funding rate feed and C++ inputs."""

from __future__ import annotations

import json
import math

import pytest

import fe_runtime as rt
from dataflow.feeds.binance import (
    BINANCE_FUNDING_STREAM_1S,
    BINANCE_FUNDING_STREAM_3S,
)
from dataflow.feeds.futures_funding import (
    DEFAULT_FUNDING_INTERVAL_HOURS,
    BinanceFundingCollector,
    BinanceFundingWorker,
)
from dataflow.feeds.futures_funding.worker import (
    parse_funding_intervals,
    parse_premium_index,
)
from dataflow.universe.models import SymbolDiff


class TestBinanceFundingCollector:
    def test_update_speed_streams(self):
        c1 = BinanceFundingCollector(lambda *_: None, update_speed="1s")
        c3 = BinanceFundingCollector(lambda *_: None, update_speed="3s")
        assert c1.stream == BINANCE_FUNDING_STREAM_1S
        assert c3.stream == BINANCE_FUNDING_STREAM_3S

        with pytest.raises(ValueError, match="update_speed"):
            BinanceFundingCollector(lambda *_: None, update_speed="5s")

    def test_dispatch_array_payload(self):
        events = []
        collector = BinanceFundingCollector(
            lambda sym, rate, nxt, ts: events.append((sym, rate, nxt, ts))
        )

        raw = json.dumps([
            {
                "e": "markPriceUpdate",
                "E": 1700000001000,
                "s": "BTCUSDT",
                "p": "97500.0",
                "r": "0.00010000",
                "T": 1700006400000,
            },
            {
                "e": "markPriceUpdate",
                "E": 1700000001000,
                "s": "ETHUSDT",
                "p": "3800.0",
                "r": "-0.00025000",
                "T": 1700006400000,
            },
            # Delivery contract must be ignored
            {
                "e": "markPriceUpdate",
                "E": 1700000001000,
                "s": "BTCUSDT_260626",
                "p": "98000.0",
                "r": "0.00000000",
                "T": 0,
            },
            # Empty rate must be ignored
            {
                "e": "markPriceUpdate",
                "E": 1700000001000,
                "s": "SOLUSDT",
                "p": "170.0",
                "r": "",
                "T": 1700006400000,
            },
        ])
        collector._dispatch(raw)

        assert collector.msg_count == 1
        assert collector.update_count == 2
        assert events == [
            ("BTC-USDT", pytest.approx(0.0001), 1700006400000, 1700000001000),
            ("ETH-USDT", pytest.approx(-0.00025), 1700006400000, 1700000001000),
        ]

    def test_dispatch_combined_and_ack(self):
        events = []
        collector = BinanceFundingCollector(
            lambda sym, rate, nxt, ts: events.append((sym, rate, nxt, ts))
        )

        collector._dispatch(json.dumps({"result": None, "id": 1}))
        assert collector.msg_count == 0
        assert events == []

        collector._dispatch(json.dumps({
            "stream": "!markPrice@arr@1s",
            "data": [{
                "e": "markPriceUpdate",
                "E": 1700000002000,
                "s": "1000PEPEUSDT",
                "r": "0.00030000",
                "T": 1700006400000,
            }],
        }))
        assert collector.msg_count == 1
        assert events == [
            ("1000PEPE-USDT", pytest.approx(0.0003), 1700006400000, 1700000002000),
        ]


class TestFundingRestParsers:
    def test_parse_premium_index(self):
        parsed = parse_premium_index([
            {
                "symbol": "BTCUSDT",
                "lastFundingRate": "0.00010000",
                "nextFundingTime": 1700006400000,
                "time": 1700000000000,
            },
            {
                "symbol": "BTCUSDT_260626",
                "lastFundingRate": "0.0",
                "nextFundingTime": 0,
                "time": 1700000000000,
            },
            {
                "symbol": "BADUSDT",
                "lastFundingRate": "",
            },
        ])
        assert parsed == {
            "BTC-USDT": (pytest.approx(0.0001), 1700006400000, 1700000000000),
        }

    def test_parse_funding_intervals(self):
        parsed = parse_funding_intervals([
            {"symbol": "BTCUSDT", "fundingIntervalHours": 8},
            {"symbol": "SOLUSDT", "fundingIntervalHours": 4},
            {"symbol": "RAREUSDT", "fundingIntervalHours": 1},
            {"symbol": "BADUSDT", "fundingIntervalHours": 0},
        ])
        assert parsed == {
            "BTC-USDT": 8.0,
            "SOL-USDT": 4.0,
            "RARE-USDT": 1.0,
        }


class TestBinanceFundingWorker:
    def test_state_retention_and_last_value_semantics(self):
        worker = BinanceFundingWorker(symbols=["BTC-USDT"])
        worker.set_funding_snapshot(
            rates={"BTC-USDT": (0.0001, 1700006400000, 1700000000000)},
            intervals={"BTC-USDT": 8.0},
        )

        # Multiple updates within one bar: last value wins (no averaging).
        worker._on_funding("BTC-USDT", 0.0002, 1700006400000, 1700000010000)
        worker._on_funding("BTC-USDT", 0.0005, 1700006400000, 1700000020000)

        snap1 = worker.flush()
        assert snap1["BTC-USDT"]["funding_rate"] == pytest.approx(0.0005)
        assert snap1["BTC-USDT"]["funding_interval_hours"] == pytest.approx(8.0)
        assert snap1["BTC-USDT"]["funding_rate_8h"] == pytest.approx(0.0005)

        # State variable: next flush without new WS ticks retains last value.
        snap2 = worker.flush()
        assert snap2["BTC-USDT"]["funding_rate"] == pytest.approx(0.0005)
        assert snap2["BTC-USDT"]["funding_rate_8h"] == pytest.approx(0.0005)

    def test_8h_normalization_across_intervals_and_default_fallback(self):
        worker = BinanceFundingWorker(
            symbols=["BTC-USDT", "SOL-USDT", "RARE-USDT", "NEW-USDT"]
        )
        worker.set_funding_snapshot(
            rates={
                "BTC-USDT": 0.0001,
                "SOL-USDT": 0.0001,
                "RARE-USDT": 0.0001,
                "NEW-USDT": -0.0002,
            },
            intervals={
                "BTC-USDT": 8.0,
                "SOL-USDT": 4.0,
                "RARE-USDT": 1.0,
                # NEW-USDT intentionally omitted -> fallback 8h
            },
        )

        snap = worker.flush()
        assert snap["BTC-USDT"]["funding_interval_hours"] == pytest.approx(8.0)
        assert snap["BTC-USDT"]["funding_rate_8h"] == pytest.approx(0.0001)

        assert snap["SOL-USDT"]["funding_interval_hours"] == pytest.approx(4.0)
        assert snap["SOL-USDT"]["funding_rate_8h"] == pytest.approx(0.0002)

        assert snap["RARE-USDT"]["funding_interval_hours"] == pytest.approx(1.0)
        assert snap["RARE-USDT"]["funding_rate_8h"] == pytest.approx(0.0008)

        assert snap["NEW-USDT"]["funding_interval_hours"] == pytest.approx(
            DEFAULT_FUNDING_INTERVAL_HOURS
        )
        assert snap["NEW-USDT"]["funding_rate_8h"] == pytest.approx(-0.0002)

    def test_dynamic_symbol_diff_uses_all_market_cache_immediately(self):
        worker = BinanceFundingWorker(symbols=["BTC-USDT"])
        # All-market WS stream caches ETH-USDT even before it becomes active.
        worker._on_funding("BTC-USDT", 0.0001, 1000, 100)
        worker._on_funding("ETH-USDT", 0.0003, 1000, 100)
        worker.set_funding_snapshot({}, intervals={"BTC-USDT": 8.0, "ETH-USDT": 4.0})

        snap_before = worker.flush()
        assert set(snap_before.keys()) == {"BTC-USDT"}

        diff = SymbolDiff(
            version="v2",
            added=frozenset({"ETH-USDT"}),
            removed=frozenset({"BTC-USDT"}),
            unchanged=frozenset(),
            target=frozenset({"ETH-USDT"}),
            reason="refresh",
        )
        worker.apply_symbol_diff(diff)

        snap_after = worker.flush()
        assert set(snap_after.keys()) == {"ETH-USDT"}
        assert snap_after["ETH-USDT"]["funding_rate"] == pytest.approx(0.0003)
        assert snap_after["ETH-USDT"]["funding_rate_8h"] == pytest.approx(0.0006)
        assert worker.stats()["cached_rates"] == 2
        assert worker.stats()["symbols"] == 1


class TestFundingCppRuntimeInputs:
    def test_factor_graph_funding_inputs(self):
        g = rt.FactorGraph()
        r = g.add_input("funding_rate")
        ih = g.add_input("funding_interval_hours")
        r8 = g.add_input("funding_rate_8h")
        # funding_rate * 8 / funding_interval_hours - funding_rate_8h == 0
        prod = g.add_scalar_op(rt.Op.MUL_SCALAR, r, 8.0)
        calc = g.add_binary(rt.Op.DIV, prod, ih)
        g.add_binary(rt.Op.SUB, calc, r8)
        g.compile()

        g.push_bar(
            100.0,
            funding_rate=0.00025,
            funding_interval_hours=4.0,
            funding_rate_8h=0.0005,
        )
        assert g.output() == pytest.approx(0.0, abs=1e-7)

        # Omitted funding fields default to NaN on raw_output().
        g_raw = rt.FactorGraph()
        g_raw.add_input("funding_rate")
        g_raw.compile()
        g_raw.push_bar(100.0)
        assert math.isnan(g_raw.raw_output())

    def test_inference_engine_bardata_funding_fields(self):
        eng = rt.InferenceEngine(num_threads=1)
        eng.add_symbol("BTC-USDT")
        eng.add_symbol("SOL-USDT")

        for sym in ("BTC-USDT", "SOL-USDT"):
            g = rt.FactorGraph()
            g.add_input("funding_rate_8h")
            g.compile()
            eng.add_factor(sym, "f_rate_8h", g)

        eng.push_bars({
            "BTC-USDT": rt.BarData(
                97500.0,
                funding_rate=0.0001,
                funding_interval_hours=8.0,
                funding_rate_8h=0.0001,
            ),
            "SOL-USDT": rt.BarData(
                170.0,
                funding_rate=0.00015,
                funding_interval_hours=4.0,
                funding_rate_8h=0.0003,
            ),
        })
        out = eng.get_all_outputs()
        assert out["BTC-USDT"]["f_rate_8h"] == pytest.approx(0.0001, rel=1e-5)
        assert out["SOL-USDT"]["f_rate_8h"] == pytest.approx(0.0003, rel=1e-5)

        # Default BarData funding fields are NaN when omitted.
        empty_bar = rt.BarData(97501.0)
        assert math.isnan(empty_bar.funding_rate)
        assert math.isnan(empty_bar.funding_interval_hours)
        assert math.isnan(empty_bar.funding_rate_8h)
