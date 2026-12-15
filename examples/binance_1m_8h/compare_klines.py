"""Compare this run's 1-minute audit bars with official Binance klines.

Only full minutes are compared, and only while that perp was in the active
universe. Prices and base volume are the matchable fields. aggTrade aggregates
and exchange klines are not expected to be identical.

Writes ``data/compare_report.json`` and ``data/compare_summary.txt``.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path


ONE_MINUTE_MS = 60_000
FUTURES_KLINE_URL = "https://fapi.binance.com/fapi/v1/klines"
SPOT_KLINE_URL = "https://api.binance.com/api/v3/klines"
PRICE_RTOL = 0.002
VOLUME_RTOL = 0.02
FIELDS = ("open", "high", "low", "close", "volume")


def compare(data_dir: Path) -> Path:
    data_dir = Path(data_dir)
    audit_rows, diff_events = _read_audit(data_dir / "audit")
    if not audit_rows:
        raise RuntimeError(f"No aggregate bars under {data_dir / 'audit'}")

    meta = json.loads((data_dir / "run_meta.json").read_text(encoding="utf-8"))
    spot_of = json.loads((data_dir / "spot_of.json").read_text(encoding="utf-8"))
    initial = set(meta["symbol_lists"][0])
    timeline = _timeline(initial, diff_events)

    by_minute: dict[tuple[str, int], dict] = {}
    for row in audit_rows:
        if row.get("event_type") not in (None, "aggregate_bar"):
            continue
        freq_ms = int(float(row.get("freq_seconds") or 60) * 1000)
        minute_open = int(row["bucket_ts_ms"]) - freq_ms
        minute_open -= minute_open % ONE_MINUTE_MS
        key = (row["symbol"], minute_open)
        previous = by_minute.get(key)
        if previous is None or int(row.get("flush_ts_ms") or 0) >= int(previous.get("flush_ts_ms") or 0):
            by_minute[key] = row

    minutes = sorted({minute for _, minute in by_minute})
    first_minute = minutes[0]
    last_minute = minutes[-1]
    symbols = sorted({symbol for symbol, _ in by_minute})

    reference_dir = data_dir / "reference"
    reference_dir.mkdir(parents=True, exist_ok=True)
    futures_ref = {
        symbol: _fetch_klines(FUTURES_KLINE_URL, symbol, first_minute, last_minute + ONE_MINUTE_MS)
        for symbol in symbols
    }
    spot_symbols = {
        symbol: spot_of[symbol]["spot_symbol"]
        for symbol in symbols
        if symbol in spot_of
    }
    spot_ref = {
        perp: _fetch_klines(SPOT_KLINE_URL, spot_name, first_minute, last_minute + ONE_MINUTE_MS)
        for perp, spot_name in spot_symbols.items()
    }
    (reference_dir / "futures_klines.json").write_text(
        json.dumps(futures_ref) + "\n", encoding="utf-8"
    )
    (reference_dir / "spot_klines.json").write_text(
        json.dumps(spot_ref) + "\n", encoding="utf-8"
    )

    futures_report = {}
    spot_report = {}
    for symbol in symbols:
        futures_report[symbol] = _compare_symbol(
            symbol,
            by_minute,
            futures_ref.get(symbol, {}),
            timeline,
            diff_events,
            first_minute,
            last_minute,
            prefix="",
        )
        if symbol not in spot_symbols:
            spot_report[symbol] = {"status": "no_spot_match"}
            continue
        spot_report[symbol] = _compare_symbol(
            symbol,
            by_minute,
            spot_ref.get(symbol, {}),
            timeline,
            diff_events,
            first_minute,
            last_minute,
            prefix="spot_",
            extra={
                "spot_symbol": spot_symbols[symbol],
                "spot_px_scale": spot_of[symbol]["spot_px_scale"],
            },
        )

    report = {
        "price_rtol": PRICE_RTOL,
        "volume_rtol": VOLUME_RTOL,
        "compared_fields": list(FIELDS),
        "futures": futures_report,
        "spot": spot_report,
    }
    report_path = data_dir / "compare_report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = _summary(report)
    (data_dir / "compare_summary.txt").write_text(summary, encoding="utf-8")
    return report_path


def _compare_symbol(
    symbol: str,
    audit: dict[tuple[str, int], dict],
    official: dict[str, list],
    timeline,
    diff_events: list[dict],
    first_minute: int,
    last_minute: int,
    *,
    prefix: str,
    extra: dict | None = None,
) -> dict:
    compared = 0
    matched = 0
    skipped_partial = 0
    skipped_empty = 0
    missing_official = 0
    max_rel = {field: 0.0 for field in FIELDS}
    mismatches = []
    for (sym, minute), row in sorted(audit.items()):
        if sym != symbol:
            continue
        if not _full_active_minute(symbol, minute, timeline, diff_events, first_minute, last_minute):
            skipped_partial += 1
            continue
        volume = _num(row.get(f"{prefix}volume"))
        if volume is None or volume <= 0:
            skipped_empty += 1
            continue
        kline = official.get(str(minute))
        if kline is None:
            missing_official += 1
            continue
        compared += 1
        bad = []
        for idx, field in enumerate(FIELDS):
            audit_value = _num(row.get(f"{prefix}{field}"))
            official_value = float(kline[idx])
            rel = _rel(audit_value, official_value)
            if rel is not None:
                max_rel[field] = max(max_rel[field], rel)
            limit = VOLUME_RTOL if field == "volume" else PRICE_RTOL
            if rel is None or rel > limit:
                bad.append({
                    "field": field,
                    "audit": audit_value,
                    "kline": official_value,
                    "rel": rel,
                })
        if bad:
            if len(mismatches) < 20:
                mismatches.append({"minute_open_ms": minute, "fields": bad})
        else:
            matched += 1
    result = {
        "compared": compared,
        "matched": matched,
        "match_rate": (matched / compared) if compared else None,
        "skipped_partial_or_inactive": skipped_partial,
        "skipped_empty": skipped_empty,
        "missing_official": missing_official,
        "max_rel": max_rel,
        "mismatches": mismatches,
    }
    if extra:
        result.update(extra)
    return result


def _full_active_minute(symbol, minute, timeline, diff_events, first_minute, last_minute) -> bool:
    if minute <= first_minute or minute >= last_minute:
        return False
    minute_end = minute + ONE_MINUTE_MS
    for event in diff_events:
        ts = event.get("effective_from_ts_ms")
        if ts is None:
            ts = event.get("commit_ts_ms")
        if ts is None:
            continue
        ts = int(ts)
        if minute < ts < minute_end and (
            symbol in event.get("added", []) or symbol in event.get("removed", [])
        ):
            return False
    return timeline.is_active(symbol, minute + 1)


class _Timeline:
    def __init__(self, initial: set[str], events: list[dict]):
        self.initial = set(initial)
        self.events = events

    def is_active(self, symbol: str, ts_ms: int) -> bool:
        active = set(self.initial)
        for event in self.events:
            effective = event.get("effective_from_ts_ms")
            if effective is None:
                effective = event.get("commit_ts_ms")
            if effective is None or int(effective) > ts_ms:
                break
            active.update(event.get("added", []))
            active.difference_update(event.get("removed", []))
        return symbol in active


def _timeline(initial: set[str], events: list[dict]) -> _Timeline:
    # A symbol listed in a later "added" set was not active at the start.
    start = set(initial)
    for event in events:
        start.difference_update(event.get("added", []))
    return _Timeline(start, events)


def _read_audit(audit_dir: Path) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    diffs: list[dict] = []
    for path in sorted(audit_dir.glob("aggregate_bars_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("event_type") == "symbol_diff":
                diffs.append(item)
            elif item.get("event_type") == "aggregate_bar":
                rows.append(item)
    diffs.sort(key=lambda event: int(event.get("effective_from_ts_ms") or event.get("commit_ts_ms") or 0))
    return rows, diffs


def _fetch_klines(url: str, symbol: str, start_ms: int, end_ms: int) -> dict[str, list]:
    binance_symbol = symbol.replace("-", "").upper()
    current = start_ms
    bars: dict[str, list] = {}
    while current < end_ms:
        params = {
            "symbol": binance_symbol,
            "interval": "1m",
            "startTime": current,
            "endTime": end_ms - 1,
            "limit": 1500,
        }
        request = urllib.request.Request(
            url + "?" + urllib.parse.urlencode(params),
            headers={"User-Agent": "factorengine-1m-audit"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.load(response)
        if not payload:
            break
        last_open = current
        for item in payload:
            open_time = int(item[0])
            if start_ms <= open_time < end_ms:
                bars[str(open_time)] = [
                    float(item[1]),
                    float(item[2]),
                    float(item[3]),
                    float(item[4]),
                    float(item[5]),
                ]
                last_open = open_time
        nxt = last_open + ONE_MINUTE_MS
        if nxt <= current:
            break
        current = nxt
    return bars


def _num(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _rel(audit_value, official_value) -> float | None:
    if audit_value is None:
        return None
    base = max(abs(official_value), 1e-12)
    return abs(audit_value - official_value) / base


def _summary(report: dict) -> str:
    lines = [
        "1-minute audit vs official kline",
        f"price tolerance: {report['price_rtol']:.2%} relative",
        f"volume tolerance: {report['volume_rtol']:.2%} relative",
        "Fields: open high low close volume. Empty minutes and rotation minutes are skipped.",
        "",
    ]
    for market in ("futures", "spot"):
        lines.append(f"[{market}]")
        for symbol, item in report[market].items():
            if item.get("status") == "no_spot_match":
                lines.append(f"  {symbol}: no spot match")
                continue
            rate = item["match_rate"]
            rate_text = "n/a" if rate is None else f"{rate:.1%}"
            close_rel = item["max_rel"]["close"]
            volume_rel = item["max_rel"]["volume"]
            extra = ""
            if "spot_symbol" in item:
                extra = f" spot={item['spot_symbol']} scale={item['spot_px_scale']}"
            lines.append(
                f"  {symbol}: matched {item['matched']}/{item['compared']} ({rate_text})"
                f" max_close={close_rel:.4%} max_volume={volume_rel:.4%}"
                f" empty={item['skipped_empty']} partial={item['skipped_partial_or_inactive']}"
                f"{extra}"
            )
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    print(compare(Path(__file__).resolve().parent / "data"))
