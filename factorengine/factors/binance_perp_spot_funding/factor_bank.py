"""
Binance Perpetual cross-market (spot + funding rate) streaming factor builders.

50 factors (SF0001–SF0050). Every factor reads at least one of the 14 inputs
added for Binance spot aggTrade and USD-M funding:

  spot_open, spot_high, spot_low, spot_close,
  spot_volume, spot_quote_volume, spot_trade_count,
  spot_taker_buy_volume, spot_taker_buy_quote_volume,
  spot_ret, spot_px_scale,
  funding_rate, funding_interval_hours, funding_rate_8h

Expressions are the source of truth: ``FactorRegistry`` compiles them into
``FactorGraph``s, and the alignment tests evaluate the same trees in pandas.
"""

from __future__ import annotations

from factorengine.factors.registry import register_factor
import fe_runtime as rt

GROUP = "binance_perp_spot_funding"
Op = rt.Op


def _in(name: str):
    return ("in", name)


def _bin(op: str, a, b):
    return ("bin", op, a, b)


def _un(op: str, a):
    return ("un", op, a)


def _sc(op: str, a, k: float):
    return ("sc", op, a, float(k))


def _roll(op: str, a, w: int):
    return ("roll", op, a, int(w))


def _bv(op: str, a, b, w: int):
    return ("bv", op, a, b, int(w))


# Shared sub-expressions. Tuple identity is reused on purpose.
_CLOSE = _in("close")
_RET = _in("ret")
_SO = _in("spot_open")
_SH = _in("spot_high")
_SL = _in("spot_low")
_SC = _in("spot_close")
_SV = _in("spot_volume")
_SQ = _in("spot_quote_volume")
_ST = _in("spot_trade_count")
_SBV = _in("spot_taker_buy_volume")
_SBQ = _in("spot_taker_buy_quote_volume")
_SR = _in("spot_ret")
_SCALE = _in("spot_px_scale")
_FR = _in("funding_rate")
_FI = _in("funding_interval_hours")
_FR8 = _in("funding_rate_8h")

_SCALED = _bin("MUL", _SC, _SCALE)
_BASIS = _bin("DIV", _bin("SUB", _CLOSE, _SCALED), _SCALED)
_CARRY = _bin("DIV", _sc("MUL_SCALAR", _FR, 8.0), _FI)
_BUY_RATIO = _bin("DIV", _SBV, _SV)
_RANGE = _bin("SUB", _SH, _SL)
_BODY = _bin("SUB", _SC, _SO)
_RET_SPREAD = _bin("SUB", _RET, _SR)


# (factor_id, one-line meaning, expression). Order is registration order.
FACTOR_SPECS: list[tuple[str, str, tuple]] = [
    ("SF0001", "scale-adjusted perp-spot basis z-score", _roll("TS_ZSCORE", _BASIS, 60)),
    ("SF0002", "spot body/range z-score", _roll("TS_ZSCORE", _bin("DIV", _BODY, _sc("ADD_SCALAR", _RANGE, 1e-8)), 60)),
    ("SF0003", "spot taker-buy volume ratio z-score", _roll("TS_ZSCORE", _BUY_RATIO, 60)),
    ("SF0004", "spot taker-buy quote imbalance z-score", _roll("TS_ZSCORE", _bin("DIV", _bin("SUB", _sc("MUL_SCALAR", _SBQ, 2.0), _SQ), _SQ), 60)),
    ("SF0005", "spot average trade quote size z-score", _roll("TS_ZSCORE", _un("SLOG1P", _bin("DIV", _SQ, _ST)), 60)),
    ("SF0006", "perp-spot return spread EMA", _roll("EMA", _RET_SPREAD, 20)),
    ("SF0007", "perp vs spot return correlation", _bv("CORR", _RET, _SR, 60)),
    ("SF0008", "8h-normalized funding z-score", _roll("TS_ZSCORE", _FR8, 60)),
    ("SF0009", "funding rate deviation from MA", _bin("SUB", _FR, _roll("MA", _FR, 30))),
    ("SF0010", "funding carry minus basis, smoothed", _roll("MA", _bin("SUB", _CARRY, _BASIS), 20)),
    ("SF0011", "spot return z-score", _roll("TS_ZSCORE", _SR, 30)),
    ("SF0012", "log spot volume z-score", _roll("TS_ZSCORE", _un("SLOG1P", _SV), 60)),
    ("SF0013", "spot trade-count z-score", _roll("TS_ZSCORE", _ST, 40)),
    ("SF0014", "spot high-low range z-score", _roll("TS_ZSCORE", _RANGE, 30)),
    ("SF0015", "spot relative range z-score", _roll("TS_ZSCORE", _bin("DIV", _RANGE, _SC), 60)),
    ("SF0016", "spot return EMA", _roll("EMA", _SR, 12)),
    ("SF0017", "spot return minus its MA", _bin("SUB", _SR, _roll("MA", _SR, 20))),
    ("SF0018", "spot return vs 8h funding correlation", _bv("CORR", _SR, _FR8, 40)),
    ("SF0019", "perp return vs raw funding correlation", _bv("CORR", _RET, _FR, 50)),
    ("SF0020", "raw funding rate z-score", _roll("TS_ZSCORE", _FR, 20)),
    ("SF0021", "8h funding EMA", _roll("EMA", _FR8, 20)),
    ("SF0022", "8h funding deviation from EMA", _bin("SUB", _FR8, _roll("EMA", _FR8, 30))),
    ("SF0023", "smoothed interval-adjusted funding carry", _roll("MA", _CARRY, 15)),
    ("SF0024", "spot net taker-buy base size z-score", _roll("TS_ZSCORE", _bin("SUB", _SBV, _bin("SUB", _SV, _SBV)), 60)),
    ("SF0025", "spot taker-buy quote ratio z-score", _roll("TS_ZSCORE", _bin("DIV", _SBQ, _SQ), 30)),
    ("SF0026", "short-window perp/spot return correlation", _bv("CORR", _RET, _SR, 30)),
    ("SF0027", "short-window basis z-score", _roll("TS_ZSCORE", _BASIS, 20)),
    ("SF0028", "basis EMA", _roll("EMA", _BASIS, 15)),
    ("SF0029", "basis deviation from EMA", _bin("SUB", _BASIS, _roll("EMA", _BASIS, 20))),
    ("SF0030", "log spot quote volume z-score", _roll("TS_ZSCORE", _un("SLOG1P", _SQ), 60)),
    ("SF0031", "spot quote/base price z-score", _roll("TS_ZSCORE", _bin("DIV", _SQ, _SV), 40)),
    ("SF0032", "spot vwap/close premium z-score", _roll("TS_ZSCORE", _bin("DIV", _bin("DIV", _SQ, _SV), _SC), 40)),
    ("SF0033", "spot close-open body z-score", _roll("TS_ZSCORE", _BODY, 30)),
    ("SF0034", "spot volume vs trade-count correlation", _bv("CORR", _SV, _ST, 40)),
    ("SF0035", "spot average trade base size z-score", _roll("TS_ZSCORE", _bin("DIV", _SV, _ST), 40)),
    ("SF0036", "log spot taker-buy volume z-score", _roll("TS_ZSCORE", _un("SLOG1P", _SBV), 60)),
    ("SF0037", "spot taker-buy ratio EMA", _roll("EMA", _BUY_RATIO, 20)),
    ("SF0038", "spot return realized volatility", _roll("TS_STD", _SR, 30)),
    ("SF0039", "8h funding realized volatility", _roll("TS_STD", _FR8, 40)),
    ("SF0040", "basis realized volatility", _roll("TS_STD", _BASIS, 30)),
    ("SF0041", "spot-minus-perp return z-score", _roll("TS_ZSCORE", _bin("SUB", _SR, _RET), 40)),
    ("SF0042", "mean absolute spot return", _roll("MA", _un("ABS", _SR), 20)),
    ("SF0043", "absolute perp-spot return gap z-score", _roll("TS_ZSCORE", _un("ABS", _RET_SPREAD), 40)),
    ("SF0044", "per-hour funding EMA", _roll("EMA", _bin("DIV", _FR, _FI), 20)),
    ("SF0045", "8h funding MA spread", _bin("SUB", _roll("MA", _FR8, 10), _roll("MA", _FR8, 40))),
    ("SF0046", "spot return EMA spread", _bin("SUB", _roll("EMA", _SR, 8), _roll("EMA", _SR, 30))),
    ("SF0047", "spot close location in bar range", _roll("MA", _bin("DIV", _bin("SUB", _SC, _SL), _sc("ADD_SCALAR", _RANGE, 1e-8)), 20)),
    ("SF0048", "taker-buy ratio vs spot return correlation", _bv("CORR", _BUY_RATIO, _SR, 40)),
    ("SF0049", "signed-log 8h funding z-score", _roll("TS_ZSCORE", _un("SLOG1P", _FR8), 60)),
    ("SF0050", "average taker-buy quote per trade z-score", _roll("TS_ZSCORE", _bin("DIV", _SBQ, _ST), 40)),
]


def expr_inputs(expr) -> set[str]:
    """Return input field names referenced by an expression tree."""
    kind = expr[0]
    if kind == "in":
        return {expr[1]}
    if kind in ("un", "sc", "roll"):
        return expr_inputs(expr[2])
    if kind == "bin":
        return expr_inputs(expr[2]) | expr_inputs(expr[3])
    if kind == "bv":
        return expr_inputs(expr[2]) | expr_inputs(expr[3])
    raise ValueError(f"unknown expr kind: {kind}")


def compile_expr(expr) -> rt.FactorGraph:
    """Compile one expression tree. The root is the graph output."""
    g = rt.FactorGraph()
    inputs: dict[str, int] = {}
    memo: dict[int, int] = {}

    def rec(node) -> int:
        cached = memo.get(id(node))
        if cached is not None:
            return cached
        kind = node[0]
        if kind == "in":
            name = node[1]
            idx = inputs.get(name)
            if idx is None:
                idx = g.add_input(name)
                inputs[name] = idx
        elif kind == "un":
            idx = g.add_unary(getattr(Op, node[1]), rec(node[2]))
        elif kind == "bin":
            idx = g.add_binary(getattr(Op, node[1]), rec(node[2]), rec(node[3]))
        elif kind == "sc":
            idx = g.add_scalar_op(getattr(Op, node[1]), rec(node[2]), node[3])
        elif kind == "roll":
            idx = g.add_rolling(getattr(Op, node[1]), rec(node[2]), node[3])
        elif kind == "bv":
            idx = g.add_bivariate(getattr(Op, node[1]), rec(node[2]), rec(node[3]), node[4])
        else:
            raise ValueError(f"unknown expr kind: {kind}")
        memo[id(node)] = idx
        return idx

    rec(expr)
    g.compile()
    return g


def _make_builder(expr):
    def build() -> rt.FactorGraph:
        return compile_expr(expr)
    return build


for _fid, _desc, _expr in FACTOR_SPECS:
    _builder = _make_builder(_expr)
    _builder.__name__ = f"build_{_fid.lower()}"
    _builder.__doc__ = _desc
    register_factor(GROUP, _fid)(_builder)

FACTOR_IDS = [fid for fid, _, _ in FACTOR_SPECS]
FACTOR_EXPRS = {fid: expr for fid, _, expr in FACTOR_SPECS}
