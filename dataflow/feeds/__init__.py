"""Market data feeds (Binance USD-M futures and spot).

Kept intentionally lightweight: do not eagerly import worker modules here so
layer-0 protocol constants in ``dataflow.feeds.binance`` can be imported
without creating circular dependencies with ``dataflow.universe``.
"""
