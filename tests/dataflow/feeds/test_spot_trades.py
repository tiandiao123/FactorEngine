"""Spot aggTrade dispatch and accumulator fields. No network."""

import json

import pytest

import fe_runtime as rt

from dataflow.aggregators.trades import TradesAccumulator
from dataflow.feeds.spot_trades.collector import BinanceSpotTradesCollector
from dataflow.feeds.spot_trades.worker import BinanceSpotTradesWorker


def test_dispatch_maps_spot_symbol_back_to_perp():
    trades = []
    collector = BinanceSpotTradesCollector(
        perp_by_stream={"pepeusdt": "1000PEPE-USDT"},
        on_trade=lambda *args: trades.append(args),
    )
    collector._dispatch(json.dumps({
        "data": {
            "e": "aggTrade",
            "s": "PEPEUSDT",
            "p": "0.00001",
            "q": "1000",
            "T": 1_700_000_000_000,
            "m": False,
        }
    }))
    assert trades == [("1000PEPE-USDT", 0.00001, 1000.0, "buy", 1_700_000_000_000)]


def test_unknown_spot_symbol_is_dropped():
    trades = []
    collector = BinanceSpotTradesCollector(
        perp_by_stream={"btcusdt": "BTC-USDT"},
        on_trade=lambda *args: trades.append(args),
    )
    collector._dispatch(json.dumps({
        "e": "aggTrade",
        "s": "ETHUSDT",
        "p": "1",
        "q": "1",
        "T": 1,
        "m": True,
    }))
    assert trades == []


def test_accumulator_quote_fields():
    acc = TradesAccumulator()
    acc.update(10.0, 2.0, "buy")
    acc.update(12.0, 1.0, "sell")
    snap = acc.snapshot_and_reset()
    assert snap["volume"] == 3.0
    assert snap["quote_volume"] == 32.0
    assert snap["buy_vol"] == 2.0
    assert snap["taker_buy_quote_volume"] == 20.0
    assert snap["trade_count"] == 2


def test_runtime_accepts_spot_close_input():
    graph = rt.FactorGraph()
    graph.add_input("spot_close")
    graph.compile()
    graph.push_bar(0.0, spot_close=0.000015)
    assert graph.output() == pytest.approx(0.000015)


def test_worker_flush_uses_preloaded_map():
    worker = BinanceSpotTradesWorker(["BTC-USDT", "1000PEPE-USDT", "BTCDOM-USDT"])
    worker.set_spot_index({
        "BTC": "BTCUSDT",
        "PEPE": "PEPEUSDT",
    })
    worker._on_trade("BTC-USDT", 100.0, 2.0, "buy", 1)
    worker._on_trade("1000PEPE-USDT", 0.01, 1000.0, "buy", 2)

    snaps = worker.flush()

    assert set(snaps) == {"BTC-USDT", "1000PEPE-USDT"}
    assert snaps["BTC-USDT"]["quote_volume"] == 200.0
    assert snaps["BTC-USDT"]["taker_buy_quote_volume"] == 200.0
    assert snaps["BTC-USDT"]["spot_px_scale"] == 1
    assert snaps["1000PEPE-USDT"]["spot_symbol"] == "PEPEUSDT"
    assert snaps["1000PEPE-USDT"]["spot_px_scale"] == 1000
    assert snaps["1000PEPE-USDT"]["volume"] == 1000.0
