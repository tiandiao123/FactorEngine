# Dataflow 架构分层与目录整理方案

> 日期：2026-12-08
> 状态：已完成（代码、测试与文档均已同步，1084 项测试全部通过）
> 范围：`dataflow/` 及对应 `tests/` 的目录分层、文件归位与 import 整理
> 约束：**不改变任何运行时逻辑**——采集、聚合、时钟对齐、现货配对、动态合约提交、审计写入、热路径行为与 `BarData` 字段全部保持不变

---

## 1. 先看清现状：现在到底乱在哪里

删掉 OKX 和 simulation 之后，整个 `dataflow/` 只有 **~3750 行、24 个实质 Python 文件**，但现在的目录是历史上边加需求边长出来的，存在 4 个结构性问题：

1. **分类维度混杂，没有体现数据流向**
   根目录同时躺着调度中枢（`clock_driver.py`）、WS 基类（`base_collector.py`）、调试缓存（`cache.py`）、单文件包装壳（`kline/`、`trades/`）、交易所目录（`binance/`）、控制面（`symbols/`）和旁路（`audit/`）。打开目录看不出数据怎么从 WS 走到 `bar_queue`。
2. **为单文件建了空壳子包**
   `dataflow/kline/` 只有 `publisher.py` 一个文件，`dataflow/trades/` 只有 `accumulator.py` 一个文件。名字看起来像完整业务管线，实际只是两个聚合状态机。
3. **已经只聚焦 Binance，却还按“多交易所”套深层目录**
   `binance/` 里既有合约（`kline/`、`trades/`、`common.py`），又塞了现货（`spot/` + 散在外面的 `spot_map.py`），且现货 WS/REST 端点散落在 `spot/collector.py` 和 `spot_map.py` 里，没有和合约端点收口。
4. **“symbols” 概念分裂 + 孤儿文件**
   - `dataflow/symbols/` 管的是动态合约宇宙（拉取、过滤、diff 暂存与提交）。
   - `dataflow/binance/symbols.py`（46 行，`fetch_all_perp_symbols`）全仓**没有任何代码或测试引用它**，能力已被 `BinanceExchangeSymbolSource` 覆盖。
   - `dataflow/binance/spot_map.py` 管的是 perp → spot 映射，却放在 `spot/` 外面。

---

## 2. 按数据流向立出五层结构

读 `dataflow/` 时，一个工程师脑子里只关心五个问题：
- **谁是总控？** → `clock_driver.py`
- **数据怎么进来？** → `feeds/`
- **原始消息怎么攒成 bar？** → `aggregators/`
- **盯哪些合约、怎么热更新？** → `universe/`
- **聚合结果怎么落盘对账？** → `audit/`

沿着这个心智模型，整个 `dataflow/` 只有 **1 个顶层中枢文件 + 4 个职责对称的子包**，全包深度恒定 **≤ 3 层**：

```text
           [universe]  合约名单刷新 / 过滤 / diff 暂存
               │ (SymbolDiff)
               v
Binance WS ─▶ [feeds]  WS 采集、解析、按流运行 daemon 线程
               │ (on_trade / on_candle)
               v
         [aggregators] 协议无关的内存状态机（累加 / 合轮 / 调试缓存）
               │ (flush)
               v
        clock_driver.py 定时收割、多源合并、触发明细提交
          │         │
          │         └─▶ [audit] 异步 JSONL 落盘
          v
       bar_queue ─▶ Engine._runtime_loop ─▶ C++ InferenceEngine
```

为什么这样划分比 `shared/ + binance/futures/kline/` 更合理：

- **没有 `shared/` 垃圾抽屉**：`ClockDriver`、`BaseCollector`、`TradesAccumulator`、`BarCache` 根本不是同一层。放进 `shared/` 只是把根目录扫干净了，却抹平了架构层次。
- **`clock_driver.py` 独居根目录**：打开 `dataflow/` 第一眼就能看见唯一的总控入口，也避免为了单文件再建一个 `clock/driver.py` 空目录。
- **顶层全部按“架构职责”命名**：不再出现一边是功能名（`universe`、`audit`）、一边是交易所名（`binance`）的混搭；同时砍掉了只剩 Binance 时多余的第 4 层嵌套。
- **按“流（feed）”平铺，扩展平滑**：`feeds/` 下每个子目录对应一个独立线程 + 一个 `ClockDriver` 注册单元（`futures_kline` / `futures_trades` / `spot_trades`）。以后新增 `futures_book`、`futures_funding`、`spot_kline`，直接在 `feeds/` 下平级增加即可，结构不变形。

---

## 3. 目标目录树

```text
dataflow/
├── __init__.py                    # 精简包说明，导出 BarCache / BAR_NUM_FIELDS（按需）
├── README.md                      # 同步更新后的架构图与目录说明
├── clock_driver.py                # [中枢编排] ClockDriver：墙钟对齐、统一 flush、多源合并、推 bar_queue
│
├── aggregators/                   # [聚合与状态层] 纯内存状态机，完全不知道 Binance 协议
│   ├── __init__.py
│   ├── kline.py                   # 原 kline/publisher.py (KlinePublisher)
│   ├── trades.py                  # 原 trades/accumulator.py (TradesAccumulator, EventTimeTradesAccumulator)
│   └── cache.py                   # 原 cache.py (BarCache, BAR_NUM_FIELDS — 仅调试快照用)
│
├── feeds/                         # [行情接入层] Binance WS 采集、协议解析、worker 线程
│   ├── __init__.py                # 保持轻量，不 eager import worker（避免循环依赖）
│   ├── base.py                    # 原 base_collector.py (BaseCollector: 分片 + 自动重连)
│   ├── binance.py                 # 原 binance/common.py + 现货端点常量 (WS/REST/interval/符号转换)
│   ├── futures_kline/             # USD-M 合约 K 线流 (≥1m)
│   │   ├── __init__.py
│   │   ├── collector.py           # BinanceKlineCollector
│   │   ├── adapter.py             # BinanceKlineAdapter (只放行 k.x == True)
│   │   └── worker.py              # BinanceKlineWorker
│   ├── futures_trades/            # USD-M 合约 aggTrade 流
│   │   ├── __init__.py
│   │   ├── collector.py           # BinanceTradesCollector
│   │   └── worker.py              # BinanceTradesWorker
│   └── spot_trades/               # Binance 现货 aggTrade 流（按合约 symbol 键累加）
│       ├── __init__.py
│       ├── spot_map.py            # 原 binance/spot_map.py (perp → (spot_symbol, scale))
│       ├── collector.py           # BinanceSpotTradesCollector
│       └── worker.py              # BinanceSpotTradesWorker
│
├── universe/                      # [合约宇宙控制面] 原 dataflow/symbols/
│   ├── __init__.py
│   ├── models.py                  # SymbolRecord, SymbolUniverse, SymbolDiff
│   ├── filters.py                 # Allow/Deny/Quote/ContractType/Status/TopQuoteVolume
│   ├── sources.py                 # Static / LocalText / BinanceExchange + SymbolProvider
│   └── manager.py                 # SymbolManager (校验、算 diff、暂存与提交)
│
└── audit/                         # [审计旁路] 保持原样
    ├── __init__.py
    ├── config.py                  # AuditConfig
    ├── schema.py                  # AggregateBarEvent, SymbolDiffEvent
    └── writer.py                  # AuditWriter
```

### 关于两个具体细节的处理

1. **`dataflow/feeds/binance.py` 收口全部 Binance 协议常量**
   现在合约端点在 `binance/common.py`，现货 WS 在 `spot/collector.py`，现货 `exchangeInfo` 在 `spot_map.py`。收口到 `feeds/binance.py` 后，生产/测试网合约 URL、现货 WS/REST URL、连接流数上限、interval 映射、`to_binance_symbol` / `from_binance_symbol` 都在同一个地方，且该文件保持**纯常量 + 纯函数、零内部依赖**。
2. **孤儿文件 `dataflow/binance/symbols.py`**
   全仓无任何引用，且 `universe/sources.py` 的 `BinanceExchangeSymbolSource` 已经实现了完整的合约列表 + 24h 成交额拉取。建议在实施时**直接删除**（如果外部有未入仓脚本依赖它，再保留到 `universe/sources.py` 里作为辅助函数）。

---

## 4. 严格的模块依赖 DAG（防止循环引用）

整理目录最容易踩的坑是 `universe` 和 `feeds` 互相 import。明确以下单向依赖约束：

```text
Layer 0 — 纯模型 & 协议常量（零内部依赖）
  ├── universe/models.py          (SymbolRecord, SymbolUniverse, SymbolDiff)
  ├── feeds/binance.py            (URLs, intervals, symbol 转换)
  └── audit/config.py, schema.py

Layer 1 — 内存聚合 & 基础组件（仅依赖 Layer 0）
  ├── aggregators/kline.py        (KlinePublisher)
  ├── aggregators/trades.py       (TradesAccumulator, EventTimeTradesAccumulator)
  ├── aggregators/cache.py        (BarCache)
  ├── feeds/base.py               (BaseCollector)
  ├── universe/filters.py         → universe.models
  ├── universe/manager.py         → universe.models
  ├── universe/sources.py         → universe.models, feeds.binance
  └── audit/writer.py             → audit.config, audit.schema

Layer 2 — 具体流实现（仅依赖 Layer 0~1，流之间互不依赖）
  ├── feeds/futures_kline/*       → feeds.base, feeds.binance, aggregators.kline
  ├── feeds/futures_trades/*      → feeds.base, feeds.binance, aggregators.trades, universe.models
  └── feeds/spot_trades/*         → feeds.base, feeds.binance, aggregators.trades, universe.models

Layer 3 — 中枢编排（通过 FlushableWorker 协议解耦，不 import 任何具体 feed）
  └── clock_driver.py             → 协议 + 回调 + audit duck-type

Layer 4 — 顶层装配
  └── factorengine/engine.py      → 按配置组装 Layer 1~3
```

三条硬规则：
1. `aggregators/` 不得 import `feeds/`、`universe/`、`audit/`、`clock_driver.py`。
2. `feeds/__init__.py` 保持轻量（不 eager import 三个子包的 worker），`feeds/*/worker.py` 只从 `universe.models` 引入 `SymbolDiff`。
3. 三个 feed 子包（`futures_kline`、`futures_trades`、`spot_trades`）之间**互相零 import**。

---

## 5. 文件搬迁对照表

| 现路径 | 新路径 | 变动类型 |
|--------|--------|----------|
| `dataflow/clock_driver.py` | `dataflow/clock_driver.py` | 保持不动 |
| `dataflow/kline/publisher.py` | `dataflow/aggregators/kline.py` | 移动 + 删空包 `kline/` |
| `dataflow/trades/accumulator.py` | `dataflow/aggregators/trades.py` | 移动 + 删空包 `trades/` |
| `dataflow/cache.py` | `dataflow/aggregators/cache.py` | 移动 |
| `dataflow/base_collector.py` | `dataflow/feeds/base.py` | 移动 |
| `dataflow/binance/common.py` | `dataflow/feeds/binance.py` | 移动 + 收口现货 URL 常量 |
| `dataflow/binance/kline/*` | `dataflow/feeds/futures_kline/*` | 移动 |
| `dataflow/binance/trades/*` | `dataflow/feeds/futures_trades/*` | 移动 |
| `dataflow/binance/spot/*` | `dataflow/feeds/spot_trades/*` | 移动 |
| `dataflow/binance/spot_map.py` | `dataflow/feeds/spot_trades/spot_map.py` | 归入现货流包内 |
| `dataflow/binance/symbols.py` | *待确认删除* | 全仓无引用 |
| `dataflow/symbols/*` | `dataflow/universe/*` | 目录重命名 |
| `dataflow/audit/*` | `dataflow/audit/*` | 保持不动 |

所有对外类名、方法名、参数名、ClockDriver worker 注册名（`"kline"` / `"trades"` / `"spot"`）保持原样，不留历史 re-export 兼容壳，仓库内所有 import 一次性改齐。

---

## 6. 测试目录与源码 1:1 镜像

现在测试散在 `tests/dataflow/`、`tests/dataflow/binance/`、`tests/trades/`、`tests/symbols/`、`tests/audit/` 五处，改完之后与 `dataflow/` 一一对应：

```text
tests/
├── dataflow/
│   ├── test_clock_driver.py
│   ├── aggregators/
│   │   ├── test_kline_publisher.py          # 原 tests/dataflow/test_kline_publisher.py
│   │   ├── test_trades_accumulator.py       # 原 tests/trades/test_accumulator.py
│   │   └── test_event_time_accumulator.py   # 原 tests/trades/test_event_time_accumulator.py
│   ├── feeds/
│   │   ├── test_binance_common.py           # 原 tests/dataflow/binance/test_binance_common.py
│   │   ├── test_futures_kline_adapter.py    # 原 tests/dataflow/binance/test_binance_kline_adapter.py
│   │   ├── test_futures_kline_collector.py  # 原 tests/dataflow/binance/test_binance_kline_collector.py
│   │   ├── test_futures_kline_worker.py     # 原 tests/dataflow/binance/test_binance_kline_worker.py
│   │   ├── test_futures_trades_collector.py # 原 tests/dataflow/binance/test_binance_trades_collector.py
│   │   ├── test_futures_trades_worker.py    # 原 tests/dataflow/binance/test_binance_trades_worker.py
│   │   ├── test_spot_map.py                 # 原 tests/dataflow/binance/test_spot_map.py
│   │   └── test_spot_trades.py              # 原 tests/dataflow/binance/test_spot_trades.py
│   └── universe/                            # 原 tests/symbols/
│       ├── test_exchange_sources.py
│       └── test_symbol_manager.py
├── audit/                                   # 保持原位（或并入 tests/dataflow/audit/）
├── runtime_engine/
│   ├── test_engine_binance.py               # 原 tests/dataflow/binance/test_engine_binance.py（测的是 Engine 装配）
│   ├── test_engine_trades_integration.py
│   └── test_engine_dynamic_symbols.py
└── factors/
    └── test_trades_factors.py               # 原 tests/trades/test_trades_factors.py（测的是因子组，与 dataflow 无关）
```

这样做之后，原本零散的 `tests/trades/` 和 `tests/symbols/` 可以彻底消掉。

---

## 7. 实施步骤与验收

纯搬移 + 改 import，分 5 步推进，每步跑全量相关测试确认绿灯：

1. **建 `dataflow/aggregators/`**：迁入 `kline.py`、`trades.py`、`cache.py`，同步改完仓库内 import，删旧 `kline/`、`trades/`、`cache.py`。
2. **建 `dataflow/feeds/`**：迁入 `base.py`、`binance.py` 及 `futures_kline/`、`futures_trades/`、`spot_trades/`（含 `spot_map.py`），确认删除 `dataflow/binance/symbols.py` 与空目录 `dataflow/binance/`。
3. **重命名 `dataflow/symbols/` → `dataflow/universe/`**：更新 `sources.py`、`engine.py` 和 worker 中的 import。
4. **同步整理 `tests/` 目录与 import**：镜像源码结构，把 `test_engine_binance.py` 归位到 `tests/runtime_engine/`。
5. **更新文档**：同步 `dataflow/README.md`、`README.md`、`docs/TUTORIAL.md` 中的目录树与路径引用。

### 明确不碰的范围

- `ClockDriver` 墙钟对齐、`_aggregate` 合并优先级、exchange-time 模式下 spot flush 等待 trades 桶成熟。
- 现货配对规则（精确 base 优先，再 `1000000` / `1M` / `1000`；热路径只查 `spot_of`）。
- `Engine._runtime_loop`、`BarData` 字段、C++ 运行时、因子组名称。
- `AuditWriter` JSONL 格式与轮转策略。
- `examples/` 的运行参数与启动逻辑（仅调整必要的 import 路径）。
