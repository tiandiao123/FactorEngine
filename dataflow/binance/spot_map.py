"""Perp → spot symbol map, built before any Binance spot stream starts.

The live path only reads ``spot_of[perp]``. Prefix rules run here, not in
the aggTrade callback.
"""

from __future__ import annotations

import json
import logging
import urllib.request

logger = logging.getLogger(__name__)

SPOT_EXCHANGE_INFO_URL = "https://api.binance.com/api/v3/exchangeInfo"

# Longer prefixes first so 1000000 is not parsed as 1000.
_PREFIXES: tuple[tuple[str, int], ...] = (
    ("1000000", 1_000_000),
    ("1M", 1_000_000),
    ("1000", 1000),
)


def perp_base(unified: str) -> str:
    """``BTC-USDT`` / ``BTC-USDT-SWAP`` / ``1000PEPE-USDT`` → base asset."""
    symbol = unified.upper().replace("-SWAP", "")
    if symbol.endswith("-USDT"):
        return symbol[: -len("-USDT")]
    return symbol


def match_base(base: str, spot_by_base: dict[str, str]) -> tuple[str, int] | None:
    """Match one futures base asset against a spot ``base → symbol`` index.

    Exact base wins. Prefix stripping runs only after that, so ``1MBABYDOGE``
    and ``1000SATS`` stay scale 1 when spot lists those names.
    """
    hit = spot_by_base.get(base)
    if hit is not None:
        return hit, 1
    for prefix, scale in _PREFIXES:
        if base.startswith(prefix):
            rest = base[len(prefix):]
            hit = spot_by_base.get(rest)
            if hit is not None:
                return hit, scale
    return None


def build_spot_of(
    perp_symbols: list[str],
    spot_by_base: dict[str, str],
) -> dict[str, tuple[str, int]]:
    """Return ``{perp_unified: (spot_symbol, price_scale)}`` for matched perps."""
    spot_of: dict[str, tuple[str, int]] = {}
    for perp in perp_symbols:
        matched = match_base(perp_base(perp), spot_by_base)
        if matched is not None:
            spot_of[perp] = matched
    return spot_of


def spot_index_from_exchange_info(payload: dict) -> dict[str, str]:
    """Index TRADING USDT spot symbols by ``baseAsset``."""
    index: dict[str, str] = {}
    for info in payload.get("symbols", []):
        if info.get("quoteAsset") != "USDT" or info.get("status") != "TRADING":
            continue
        base = info.get("baseAsset")
        symbol = info.get("symbol")
        if not base or not symbol:
            continue
        if base in index and index[base] != symbol:
            logger.warning(
                "Duplicate spot base %s: keeping %s, ignoring %s",
                base, index[base], symbol,
            )
            continue
        index[base] = symbol
    return index


def fetch_spot_by_base(timeout: float = 20.0) -> dict[str, str]:
    """Load the spot base index once. Call this before subscribing."""
    request = urllib.request.Request(
        SPOT_EXCHANGE_INFO_URL,
        headers={"User-Agent": "factorengine-spot-map"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    index = spot_index_from_exchange_info(payload)
    logger.info("Loaded %d Binance spot USDT bases", len(index))
    return index
