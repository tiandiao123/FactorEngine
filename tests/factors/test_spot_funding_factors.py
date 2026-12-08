"""Alignment tests for the 50 spot + funding streaming factors (SF0001–SF0050).

The factor bank and this file share one expression tree. Pandas evaluates that
tree in batch; the C++ graph evaluates it bar by bar. Every one of the 14 new
inputs is required to appear, and every factor is checked against pandas.
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pandas as pd
import pytest

import fe_runtime as rt
from factorengine.engine import Engine
from factorengine.factors import FactorRegistry
from factorengine.factors.binance_perp_spot_funding.factor_bank import (
    FACTOR_EXPRS,
    FACTOR_IDS,
    expr_inputs,
)

EPS = 1e-8
N = 300
SEEDS = [7, 42, 123]
SCALES = [1.0, 1000.0]
ATOL = 5e-4
RTOL = 5e-4

ALL_14_NEW_INPUTS = {
    "spot_open",
    "spot_high",
    "spot_low",
    "spot_close",
    "spot_volume",
    "spot_quote_volume",
    "spot_trade_count",
    "spot_taker_buy_volume",
    "spot_taker_buy_quote_volume",
    "spot_ret",
    "spot_px_scale",
    "funding_rate",
    "funding_interval_hours",
    "funding_rate_8h",
}


def make_cross_market_data(
    seed: int,
    n: int = N,
    *,
    spot_px_scale: float = 1.0,
    funding_interval_schedule: tuple[float, ...] = (8.0, 4.0, 1.0),
) -> dict[str, np.ndarray]:
    """Correlated perp, spot, and funding series. Interval changes mid-sample."""
    rng = np.random.RandomState(seed)
    base_px = np.maximum(100.0 + np.cumsum(rng.randn(n) * 0.4), 10.0)

    spot_close = (base_px / spot_px_scale).astype(np.float32)
    spot_high = (spot_close + (np.abs(rng.randn(n) * 0.25) + 0.05) / spot_px_scale).astype(np.float32)
    spot_low = np.maximum(spot_close - (np.abs(rng.randn(n) * 0.25) + 0.05) / spot_px_scale, 1e-6).astype(np.float32)
    spot_open = (spot_low + rng.rand(n) * (spot_high - spot_low)).astype(np.float32)

    spot_volume = (500.0 + rng.rand(n) * 3000.0).astype(np.float32)
    spot_quote_volume = (spot_volume * spot_close * (0.995 + rng.rand(n) * 0.01)).astype(np.float32)
    spot_trade_count = rng.randint(5, 250, size=n).astype(np.float32)
    spot_taker_buy_volume = (spot_volume * (0.25 + rng.rand(n) * 0.5)).astype(np.float32)
    spot_taker_buy_quote_volume = (spot_quote_volume * (0.25 + rng.rand(n) * 0.5)).astype(np.float32)

    spot_ret = np.zeros(n, dtype=np.float32)
    spot_ret[1:] = spot_close[1:] / spot_close[:-1] - 1.0

    basis_bps = np.cumsum(rng.randn(n) * 0.0002) * 0.3 + rng.randn(n) * 0.0008
    close = (spot_close.astype(np.float64) * spot_px_scale * (1.0 + basis_bps)).astype(np.float32)
    high = (close + np.abs(rng.randn(n) * 0.2)).astype(np.float32)
    low = np.maximum(close - np.abs(rng.randn(n) * 0.2), 1.0).astype(np.float32)
    open_ = (low + rng.rand(n) * (high - low)).astype(np.float32)
    volume = (800.0 + rng.rand(n) * 4000.0).astype(np.float32)
    ret = np.zeros(n, dtype=np.float32)
    ret[1:] = close[1:] / close[:-1] - 1.0
    vwap = ((open_ + high + low + close) * 0.25).astype(np.float32)
    buy_vol = (volume * (0.3 + rng.rand(n) * 0.4)).astype(np.float32)

    interval = np.empty(n, dtype=np.float32)
    chunk = max(1, n // len(funding_interval_schedule))
    for idx, hours in enumerate(funding_interval_schedule):
        start = idx * chunk
        end = n if idx == len(funding_interval_schedule) - 1 else (idx + 1) * chunk
        interval[start:end] = hours
    funding_rate = (0.0001 + np.cumsum(rng.randn(n) * 0.00002) + rng.randn(n) * 0.00003).astype(np.float32)

    return {
        "close": close,
        "volume": volume,
        "open": open_,
        "high": high,
        "low": low,
        "ret": ret,
        "vwap": vwap,
        "buy_vol": buy_vol,
        "sell_vol": (volume - buy_vol).astype(np.float32),
        "spot_open": spot_open,
        "spot_high": spot_high,
        "spot_low": spot_low,
        "spot_close": spot_close,
        "spot_volume": spot_volume,
        "spot_quote_volume": spot_quote_volume,
        "spot_trade_count": spot_trade_count,
        "spot_taker_buy_volume": spot_taker_buy_volume,
        "spot_taker_buy_quote_volume": spot_taker_buy_quote_volume,
        "spot_ret": spot_ret,
        "spot_px_scale": np.full(n, spot_px_scale, dtype=np.float32),
        "funding_rate": funding_rate,
        "funding_interval_hours": interval,
        "funding_rate_8h": (funding_rate * (8.0 / interval)).astype(np.float32),
    }


def push_graph_series(g: rt.FactorGraph, data: dict[str, np.ndarray]) -> np.ndarray:
    n = len(data["close"])
    out = np.full(n, np.nan, dtype=np.float32)
    for i in range(n):
        g.push_bar(
            float(data["close"][i]), float(data["volume"][i]),
            float(data["open"][i]), float(data["high"][i]), float(data["low"][i]),
            float(data["ret"][i]), float(data["vwap"][i]),
            float(data["buy_vol"][i]), float(data["sell_vol"][i]),
            float(data["spot_open"][i]), float(data["spot_high"][i]),
            float(data["spot_low"][i]), float(data["spot_close"][i]),
            float(data["spot_volume"][i]), float(data["spot_quote_volume"][i]),
            float(data["spot_trade_count"][i]),
            float(data["spot_taker_buy_volume"][i]),
            float(data["spot_taker_buy_quote_volume"][i]),
            float(data["spot_ret"][i]), float(data["spot_px_scale"][i]),
            float(data["funding_rate"][i]),
            float(data["funding_interval_hours"][i]),
            float(data["funding_rate_8h"][i]),
        )
        out[i] = g.raw_output()
    return out


def _as_frame(data: dict[str, np.ndarray]) -> dict[str, pd.Series]:
    return {k: pd.Series(v.astype(np.float64)) for k, v in data.items()}


def _zscore(s: pd.Series, w: int) -> pd.Series:
    mu = s.rolling(w, min_periods=w).mean()
    sd = s.rolling(w, min_periods=w).std(ddof=0)
    out = (s - mu) / (sd + EPS)
    return out.where(sd >= EPS)


def eval_expr(expr, frame: dict[str, pd.Series], memo: dict[int, pd.Series]) -> pd.Series:
    """Batch evaluation. DIV matches the C++ kernel: a / (b + 1e-8)."""
    cached = memo.get(id(expr))
    if cached is not None:
        return cached
    kind = expr[0]
    if kind == "in":
        out = frame[expr[1]]
    elif kind == "un":
        src = eval_expr(expr[2], frame, memo)
        if expr[1] == "SLOG1P":
            out = np.sign(src) * np.log1p(np.abs(src))
        elif expr[1] == "ABS":
            out = src.abs()
        else:
            raise ValueError(expr[1])
    elif kind == "bin":
        a = eval_expr(expr[2], frame, memo)
        b = eval_expr(expr[3], frame, memo)
        op = expr[1]
        if op == "ADD":
            out = a + b
        elif op == "SUB":
            out = a - b
        elif op == "MUL":
            out = a * b
        elif op == "DIV":
            out = a / (b + EPS)
        else:
            raise ValueError(op)
    elif kind == "sc":
        src = eval_expr(expr[2], frame, memo)
        if expr[1] == "MUL_SCALAR":
            out = src * expr[3]
        elif expr[1] == "ADD_SCALAR":
            out = src + expr[3]
        else:
            raise ValueError(expr[1])
    elif kind == "roll":
        src = eval_expr(expr[2], frame, memo)
        w = expr[3]
        op = expr[1]
        if op == "MA":
            out = src.rolling(w, min_periods=w).mean()
        elif op == "EMA":
            out = src.ewm(span=w, adjust=False, min_periods=w).mean()
        elif op == "TS_STD":
            out = src.rolling(w, min_periods=w).std(ddof=0)
        elif op == "TS_ZSCORE":
            out = _zscore(src, w)
        else:
            raise ValueError(op)
    elif kind == "bv":
        a = eval_expr(expr[2], frame, memo)
        b = eval_expr(expr[3], frame, memo)
        if expr[1] != "CORR":
            raise ValueError(expr[1])
        out = a.rolling(expr[4], min_periods=expr[4]).corr(b)
    else:
        raise ValueError(kind)
    memo[id(expr)] = out
    return out


def pandas_factor(fid: str, data: dict[str, np.ndarray]) -> np.ndarray:
    series = eval_expr(FACTOR_EXPRS[fid], _as_frame(data), {})
    return series.to_numpy(dtype=np.float32)


def _assert_aligned(cpp_arr: np.ndarray, py_arr: np.ndarray, label: str) -> None:
    cpp_ok = np.isfinite(cpp_arr)
    py_ok = np.isfinite(py_arr)
    np.testing.assert_array_equal(cpp_ok, py_ok, err_msg=f"{label}: warmup mask mismatch")
    assert int(cpp_ok.sum()) > 80, f"{label}: too few finite outputs"
    np.testing.assert_allclose(
        cpp_arr[cpp_ok], py_arr[py_ok], atol=ATOL, rtol=RTOL,
        err_msg=f"{label}: streaming output diverges from pandas",
    )


def _bar(data: dict[str, np.ndarray], i: int) -> rt.BarData:
    d = data
    return rt.BarData(
        float(d["close"][i]), float(d["volume"][i]),
        float(d["open"][i]), float(d["high"][i]), float(d["low"][i]),
        float(d["ret"][i]), float(d["vwap"][i]),
        float(d["buy_vol"][i]), float(d["sell_vol"][i]),
        float(d["spot_open"][i]), float(d["spot_high"][i]),
        float(d["spot_low"][i]), float(d["spot_close"][i]),
        float(d["spot_volume"][i]), float(d["spot_quote_volume"][i]),
        float(d["spot_trade_count"][i]),
        float(d["spot_taker_buy_volume"][i]),
        float(d["spot_taker_buy_quote_volume"][i]),
        float(d["spot_ret"][i]), float(d["spot_px_scale"][i]),
        float(d["funding_rate"][i]),
        float(d["funding_interval_hours"][i]),
        float(d["funding_rate_8h"][i]),
    )


class TestSpotFundingFactorCoverage:
    def test_fifty_factors_cover_every_new_input(self):
        assert len(FACTOR_IDS) >= 50
        reg = FactorRegistry()
        reg.load_group("binance_perp_spot_funding")
        assert reg.factor_ids_by_group("binance_perp_spot_funding") == FACTOR_IDS

        seen: set[str] = set()
        graphs = reg.build_group("binance_perp_spot_funding")
        for fid in FACTOR_IDS:
            g = graphs[fid]
            assert g.num_nodes() > 0
            assert g.warmup_bars() > 0
            seen |= expr_inputs(FACTOR_EXPRS[fid])
        missing = ALL_14_NEW_INPUTS - seen
        assert not missing, f"uncovered inputs: {sorted(missing)}"


class TestSpotFundingPandasAlignment:
    @pytest.mark.parametrize("fid", FACTOR_IDS)
    @pytest.mark.parametrize("seed", SEEDS)
    @pytest.mark.parametrize("spot_px_scale", SCALES)
    def test_streaming_matches_pandas(self, fid: str, seed: int, spot_px_scale: float):
        data = make_cross_market_data(seed, spot_px_scale=spot_px_scale)
        reg = FactorRegistry()
        reg.load_group("binance_perp_spot_funding")
        cpp = push_graph_series(reg.build(fid, group="binance_perp_spot_funding"), data)
        _assert_aligned(cpp, pandas_factor(fid, data), f"{fid} seed={seed} scale={spot_px_scale}")


class TestSpotFundingInferenceEngineAlignment:
    def test_three_symbols_match_pandas(self):
        configs = {
            "BTC-USDT": (11, 1.0, (8.0,)),
            "SOL-USDT": (22, 1.0, (4.0, 8.0)),
            "1000PEPE-USDT": (33, 1000.0, (1.0, 4.0)),
        }
        n = 200
        datasets = {
            sym: make_cross_market_data(seed, n=n, spot_px_scale=scale, funding_interval_schedule=sched)
            for sym, (seed, scale, sched) in configs.items()
        }
        reg = FactorRegistry()
        reg.load_group("binance_perp_spot_funding")
        eng = rt.InferenceEngine(num_threads=2)
        for sym in configs:
            eng.add_symbol(sym)
            for fid, graph in reg.build_group("binance_perp_spot_funding").items():
                eng.add_factor(sym, fid, graph)

        for i in range(n):
            eng.push_bars({sym: _bar(data, i) for sym, data in datasets.items()})

        outputs = eng.get_all_outputs()
        for sym, data in datasets.items():
            for fid in FACTOR_IDS:
                expected = float(pandas_factor(fid, data)[-1])
                assert outputs[sym][fid] == pytest.approx(expected, abs=ATOL, rel=RTOL)


class TestSpotFundingEngineEndToEnd:
    def test_runtime_loop_matches_pandas_for_every_factor(self):
        sym = "1000PEPE-USDT"
        n_bars = 160
        data = make_cross_market_data(99, n=n_bars, spot_px_scale=1000.0, funding_interval_schedule=(4.0, 1.0))
        engine = Engine(
            symbols=[sym], mode="live", exchange="binance", data_source="trades",
            data_freq="1s", factor_group="binance_perp_spot_funding",
            num_threads=1, bar_queue_size=512,
        )
        engine._stop_event.clear()
        thread = threading.Thread(target=engine._runtime_loop, daemon=True)
        thread.start()
        try:
            for i in range(n_bars):
                bar = np.array([
                    float((i + 1) * 1000), float(data["open"][i]), float(data["high"][i]),
                    float(data["low"][i]), float(data["close"][i]), float(data["volume"][i]),
                    np.nan, np.nan,
                ], dtype=np.float64)
                payload_body = (
                    {sym: bar},
                    {sym: {"vwap": float(data["vwap"][i]), "buy_vol": float(data["buy_vol"][i]),
                           "sell_vol": float(data["sell_vol"][i]), "trade_count": 20}},
                    {sym: {
                        "open": float(data["spot_open"][i]), "high": float(data["spot_high"][i]),
                        "low": float(data["spot_low"][i]), "close": float(data["spot_close"][i]),
                        "volume": float(data["spot_volume"][i]),
                        "quote_volume": float(data["spot_quote_volume"][i]),
                        "trade_count": float(data["spot_trade_count"][i]),
                        "buy_vol": float(data["spot_taker_buy_volume"][i]),
                        "taker_buy_quote_volume": float(data["spot_taker_buy_quote_volume"][i]),
                        "spot_px_scale": float(data["spot_px_scale"][i]),
                    }},
                    {sym: {
                        "funding_rate": float(data["funding_rate"][i]),
                        "funding_interval_hours": float(data["funding_interval_hours"][i]),
                        "funding_rate_8h": float(data["funding_rate_8h"][i]),
                    }},
                )
                if i % 2 == 0:
                    engine._bar_queue.put(payload_body)
                else:
                    engine._bar_queue.put({
                        "type": "bars", "bars": payload_body[0], "trades": payload_body[1],
                        "spot": payload_body[2], "funding": payload_body[3],
                        "bucket_ts_ms": (i + 1) * 1000, "symbol_version": "v1",
                        "active_symbols": {sym},
                    })
            deadline = time.time() + 8.0
            while engine.bars_pushed < n_bars and time.time() < deadline:
                time.sleep(0.02)
        finally:
            engine._stop_event.set()
            thread.join(timeout=3)

        assert engine.bars_pushed == n_bars
        got = engine.get_factor_outputs()[sym]
        for fid in FACTOR_IDS:
            expected = float(pandas_factor(fid, data)[-1])
            assert got[fid] == pytest.approx(expected, abs=ATOL, rel=RTOL), fid
