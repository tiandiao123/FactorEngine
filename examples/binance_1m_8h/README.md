# Binance 1-minute, 8-hour audit

Live run for checking the aggregated futures and spot bars against official 1-minute klines.

```bash
cd /home/ubuntu/workspace/FactorEngine
python examples/binance_1m_8h/run.py
```

`run.py` collects for 8 hours at `1m`, rotates the symbol list every 2 hours, then writes the comparison itself. To repeat only the comparison:

```bash
python examples/binance_1m_8h/compare_klines.py
```

Everything lands in `examples/binance_1m_8h/data/`:

| Path | What it is |
|---|---|
| `audit/` | Aggregate audit JSONL, including spot and funding fields |
| `spot_of.json` | Perp → spot symbol and price scale actually used by the engine |
| `run_meta.json` | Start time, frequency, and the four symbol lists |
| `heartbeat.json` | Latest cycle, so a running process can be checked without reading the log |
| `run.log` | Engine log |
| `reference/` | Official futures and spot 1m klines pulled after the run |
| `compare_summary.txt` | Short match rates and the worst relative error |
| `compare_report.json` | Per-symbol mismatches |

Compared fields are `open`, `high`, `low`, `close`, and `volume`. A field matches when the relative difference is within 0.2% for price and 2% for volume. The first minute, the last minute, minutes with no trades, and the minute a symbol is added or removed are skipped.
