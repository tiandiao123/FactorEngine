"""8-hour Binance 1-minute audit run.

Collects futures aggTrade, the matched spot aggTrade, and funding state.
ClockDriver flushes a 1-minute bar. Audit JSONL, the resolved perp→spot map,
and the run log all stay under this folder's ``data/`` directory.

After the process stops, ``compare_klines.py`` pulls official 1m klines and
writes a report next to the audit files.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = Path(__file__).resolve().parent
DATA_DIR = EXAMPLE_DIR / "data"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import fe_runtime
from dataflow.audit import AuditConfig
from factorengine.engine import Engine

from compare_klines import compare


DATA_FREQ = "1m"
NUM_THREADS = 4
BAR_WINDOW = 200
UPDATE_EVERY_SECONDS = 2 * 3600
RUN_SECONDS = 8 * 3600
PRINT_TOP_K = 3
AUDIT_ROOT = DATA_DIR / "audit"
LOG_FILE = DATA_DIR / "run.log"
SPOT_MAP_PATH = DATA_DIR / "spot_of.json"
RUN_META_PATH = DATA_DIR / "run_meta.json"
HEARTBEAT_PATH = DATA_DIR / "heartbeat.json"

# Four batches, one every two hours. Prefixed names exercise the live spot map.
SYMBOL_LISTS = [
    [
        "BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT", "XRP-USDT", "DOGE-USDT",
        "ADA-USDT", "AVAX-USDT", "LINK-USDT", "DOT-USDT",
        "1000PEPE-USDT", "1000SHIB-USDT",
    ],
    [
        "BTC-USDT", "ETH-USDT", "LTC-USDT", "BCH-USDT", "ETC-USDT", "ATOM-USDT",
        "FIL-USDT", "NEAR-USDT", "APT-USDT", "ARB-USDT", "OP-USDT",
        "1000PEPE-USDT",
    ],
    [
        "ETH-USDT", "SOL-USDT", "BNB-USDT", "XRP-USDT", "SUI-USDT", "INJ-USDT",
        "TIA-USDT", "WLD-USDT", "SEI-USDT",
        "1000SHIB-USDT", "1000BONK-USDT", "1000FLOKI-USDT",
    ],
    [
        "BTC-USDT", "ETH-USDT", "SOL-USDT", "DOGE-USDT", "XRP-USDT", "ADA-USDT",
        "LINK-USDT", "AVAX-USDT", "BNB-USDT", "ARB-USDT",
        "1000PEPE-USDT", "1000SHIB-USDT",
    ],
]


def _configure_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    return logging.getLogger("binance_1m_8h")


logger = _configure_logging(LOG_FILE)


def _version(list_idx: int) -> str:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    return f"manual-rotate:{ts}:{list_idx}"


def _format_diff(diff) -> str:
    if diff is None:
        return "None"
    return (
        f"version={diff.version} "
        f"added={sorted(diff.added)} "
        f"removed={sorted(diff.removed)} "
        f"unchanged={len(diff.unchanged)} "
        f"target={sorted(diff.target)}"
    )


def _remember_spot_map(engine: Engine, known: dict[str, dict]) -> None:
    worker = getattr(engine, "_spot_worker", None)
    if worker is None:
        return
    for perp, (spot_symbol, scale) in worker.spot_of.items():
        known[perp] = {
            "spot_symbol": spot_symbol,
            "spot_px_scale": int(scale),
        }
    SPOT_MAP_PATH.write_text(
        json.dumps(known, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_heartbeat(engine: Engine, *, cycle: int, list_idx: int) -> None:
    payload = {
        "ts": datetime.now(UTC).isoformat(),
        "cycle": cycle,
        "list_idx": list_idx,
        "bars_pushed": engine.bars_pushed,
        "active_symbols": sorted(engine.active_symbols),
        "symbol_version": engine.symbol_version,
        "audit": engine.audit_stats,
        "spot": engine.spot_stats,
        "funding": engine.funding_stats,
    }
    HEARTBEAT_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _log_state(engine: Engine, *, cycle: int, list_idx: int, next_update_in: float) -> None:
    factors = engine.get_factor_outputs()
    logger.info(
        "cycle=%d list=%d bars_pushed=%d next_update_in=%.0fs active=%s",
        cycle,
        list_idx,
        engine.bars_pushed,
        next_update_in,
        sorted(engine.active_symbols),
    )
    logger.info(
        "stats trades=%s spot=%s funding=%s clock=%s audit=%s",
        engine.trades_stats,
        engine.spot_stats,
        engine.funding_stats,
        engine.clock_stats,
        engine.audit_stats,
    )
    ranked = sorted(
        engine.active_symbols,
        key=lambda sym: sum(
            1 for value in factors.get(sym, {}).values() if value == value and value != 0.0
        ),
        reverse=True,
    )
    for sym in ranked[:PRINT_TOP_K]:
        shown = []
        for fid, value in sorted(factors.get(sym, {}).items()):
            if value == value and value != 0.0:
                shown.append(f"{fid}={value:+.4f}")
            if len(shown) >= 6:
                break
        logger.info("  %s %s", sym, " ".join(shown) if shown else "(warmup)")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_ROOT.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC).isoformat()
    RUN_META_PATH.write_text(
        json.dumps(
            {
                "started_at": started_at,
                "data_freq": DATA_FREQ,
                "run_seconds": RUN_SECONDS,
                "update_every_seconds": UPDATE_EVERY_SECONDS,
                "symbol_lists": SYMBOL_LISTS,
                "audit_root": str(AUDIT_ROOT),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    engine = Engine(
        symbols=SYMBOL_LISTS[0],
        mode="live",
        exchange="binance",
        data_freq=DATA_FREQ,
        factor_group=["binance_perp_spot_funding"],
        num_threads=NUM_THREADS,
        bar_window_length=BAR_WINDOW,
        data_source="trades",
        enable_dynamic_symbols=True,
        audit_config=AuditConfig(
            enabled=True,
            root_dir=str(AUDIT_ROOT),
            flush_interval_seconds=5.0,
            flush_max_records=10_000,
            flush_max_bytes=4 * 1024 * 1024,
            rotate_interval_seconds=3600,
            rotate_max_bytes=512 * 1024 * 1024,
        ),
    )
    logger.info("fe_runtime=%s", getattr(fe_runtime, "__file__", "<builtin>"))
    logger.info("data_dir=%s", DATA_DIR)
    logger.info("freq=%s run=%ss rotate=%ss", DATA_FREQ, RUN_SECONDS, UPDATE_EVERY_SECONDS)
    for idx, symbols in enumerate(SYMBOL_LISTS):
        logger.info("list[%d] (%d): %s", idx, len(symbols), symbols)

    known_spot: dict[str, dict] = {}
    engine.start()
    _remember_spot_map(engine, known_spot)
    logger.info("spot map matched %d perps -> %s", len(known_spot), SPOT_MAP_PATH)

    current_list_idx = 0
    end_ts = time.monotonic() + RUN_SECONDS
    next_update_ts = time.monotonic() + UPDATE_EVERY_SECONDS
    cycle = 0
    try:
        while time.monotonic() < end_ts:
            cycle += 1
            time.sleep(engine.data_freq_seconds)
            now = time.monotonic()
            if now >= end_ts:
                break
            if now >= next_update_ts:
                current_list_idx = (current_list_idx + 1) % len(SYMBOL_LISTS)
                target = SYMBOL_LISTS[current_list_idx]
                diff = engine.update_symbols(
                    target,
                    version=_version(current_list_idx),
                    metadata={
                        "reason": "manual_rotation_experiment",
                        "list_idx": current_list_idx,
                        "update_every_seconds": UPDATE_EVERY_SECONDS,
                    },
                )
                logger.info("staged list[%d]: %s", current_list_idx, _format_diff(diff))
                next_update_ts += UPDATE_EVERY_SECONDS
            _remember_spot_map(engine, known_spot)
            _write_heartbeat(engine, cycle=cycle, list_idx=current_list_idx)
            _log_state(
                engine,
                cycle=cycle,
                list_idx=current_list_idx,
                next_update_in=max(0.0, next_update_ts - now),
            )
    except KeyboardInterrupt:
        logger.info("Interrupted by user.")
    finally:
        logger.info("Stopping engine.")
        engine.stop()
        _remember_spot_map(engine, known_spot)
        logger.info("Comparing audit bars with official 1m klines.")
        try:
            report_path = compare(DATA_DIR)
            logger.info("Compare report: %s", report_path)
        except Exception:
            logger.exception("Kline comparison failed. Re-run compare_klines.py later.")
        logger.info("Done.")


if __name__ == "__main__":
    main()
