"""Perp to spot matching. No network."""

from dataflow.feeds.spot_trades.spot_map import build_spot_of, match_base, perp_base


SPOT = {
    "BTC": "BTCUSDT",
    "PEPE": "PEPEUSDT",
    "1MBABYDOGE": "1MBABYDOGEUSDT",
    "1000SATS": "1000SATSUSDT",
    "SHIB": "SHIBUSDT",
}


def test_exact_match_beats_prefix():
    assert match_base("1MBABYDOGE", SPOT) == ("1MBABYDOGEUSDT", 1)
    assert match_base("1000SATS", SPOT) == ("1000SATSUSDT", 1)
    assert match_base("BTC", SPOT) == ("BTCUSDT", 1)


def test_prefix_match_only_when_exact_base_is_missing():
    assert match_base("1000PEPE", SPOT) == ("PEPEUSDT", 1000)
    assert match_base("1000SHIB", SPOT) == ("SHIBUSDT", 1000)


def test_unmatched_index_and_unknown_prefix():
    assert match_base("BTCDOM", SPOT) is None
    assert match_base("1000RATS", SPOT) is None


def test_build_spot_of_keeps_engine_symbol_as_key():
    spot_of = build_spot_of(
        ["BTC-USDT", "1000PEPE-USDT", "BTCDOM-USDT"],
        SPOT,
    )
    assert spot_of == {
        "BTC-USDT": ("BTCUSDT", 1),
        "1000PEPE-USDT": ("PEPEUSDT", 1000),
    }
    assert perp_base("BTC-USDT-SWAP") == "BTC"
