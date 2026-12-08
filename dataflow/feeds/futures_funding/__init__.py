"""Binance USD-M Futures funding rate stream (``!markPrice@arr@1s``)."""

from .collector import BinanceFundingCollector
from .worker import (
    DEFAULT_FUNDING_INTERVAL_HOURS,
    BinanceFundingWorker,
    fetch_funding_intervals,
    fetch_premium_index,
)

__all__ = [
    "BinanceFundingCollector",
    "BinanceFundingWorker",
    "DEFAULT_FUNDING_INTERVAL_HOURS",
    "fetch_funding_intervals",
    "fetch_premium_index",
]
