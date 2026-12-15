"""
Factor Registry — auto-discovers and registers factor builder functions.

Factor builders live in platform-specific subpackages:
    factorengine/factors/
    ├── binance_perp/         # Binance perpetual kline factors
    ├── binance_perp_trades/  # Binance perpetual trades factors
    └── stock_cn/             # (future) A-share stock factors

Usage:
    from factorengine.factors import FactorRegistry

    reg = FactorRegistry()
    reg.load_all()                              # load all platforms
    reg.load_group("binance_perp")              # or just one platform

    graphs = reg.build_group("binance_perp")    # {factor_id: FactorGraph}
    g = reg.build("0001", group="binance_perp") # single factor
"""

from .registry import FactorRegistry, register_factor

__all__ = ["FactorRegistry", "register_factor"]
