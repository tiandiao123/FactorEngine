"""Dataflow top-level package.

Architecture (1 orchestrator + 4 sub-packages):
    dataflow.clock_driver — wall-clock aligned flush & multi-source aggregation
    dataflow.feeds        — Binance WS collectors, adapters, and worker threads
    dataflow.aggregators  — exchange-agnostic bar publishers, accumulators, cache
    dataflow.universe     — dynamic symbol universe fetching, filtering, diffs
    dataflow.audit        — async JSONL audit logging for aggregate bars
"""

from .aggregators.cache import BAR_NUM_FIELDS, BarCache

__all__ = [
    "BarCache",
    "BAR_NUM_FIELDS",
]
