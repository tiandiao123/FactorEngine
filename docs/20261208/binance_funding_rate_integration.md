# Binance USD-M 永续资金费率（Funding Rate）集成完成文档

> 日期：2026-12-08
> 分支：`feature/batch_graph`
> 状态：**已完成并通过全量单测与 Binance 实盘冒烟验证**

---

## 1. 背景与目标

为 FactorEngine 实盘引擎接入 Binance USD-M 永续合约实时预测资金费率（Funding Rate）数据，并将其无缝打通至 `ClockDriver → Engine → C++ InferenceEngine / FactorGraph`，使因子表达式可直接消费以下 3 个新输入字段（总因子输入字段由 20 个扩展为 **23 个**）：

| 输入字段名 | 含义 | 单位 / 范围 | 说明 |
|---|---|---|---|
| `funding_rate` | 当前结算周期的实时预测资金费率 | 无量纲小数（如 `0.0001` = $0.01\%$） | 来自 `!markPrice@arr@1s` 的 `r` 字段 |
| `funding_interval_hours` | 该合约当前资金费率结算周期 | 小时（`1.0` / `4.0` / `8.0`） | 来自 `/fapi/v1/fundingInfo`，未命中时默认 `8.0` |
| `funding_rate_8h` | 折算至 8 小时基准的标准化资金费率 | 无量纲小数 | 用于跨品种横截面因子比较 |

横截面归一化公式：

$$
\mathrm{funding\_rate\_8h} = \mathrm{funding\_rate} \times \frac{8}{\mathrm{funding\_interval\_hours}}
$$

---

## 2. 数据源与核心语义设计

### 2.1 Binance 接口选型（已实盘验证）

| 用途 | 接口 | 特性 |
|---|---|---|
| 实时费率流 | WS `wss://fstream.binance.com/market/ws` 订阅 `!markPrice@arr@1s`（可选 `3s` 即 `!markPrice@arr`） | **单连接全市场推送**约 1000 个合约的 `markPriceUpdate`，含实时预测费率 `r`、`nextFundingTime` (`T`)、`event_ts_ms` (`E`) |
| 启动初值预热 | REST `GET https://fapi.binance.com/fapi/v1/premiumIndex` | 单次请求返回全市场合约的 `lastFundingRate`（实测返回 ~969 个合约），启动首根 bar 即可有值 |
| 结算周期元数据 | REST `GET https://fapi.binance.com/fapi/v1/fundingInfo` | 覆盖全部 522/522 (100%) TRADING 状态 USDT 永续合约（1h / 4h / 8h 分布）；启动拉取 + 后台每 15 分钟定期刷新，自动跟随 Binance 盘中周期调整 |

### 2.2 关键语义设计

1. **状态量语义（Last-Value，不做平均，不清空缓存）**
   - 资金费率属于连续状态量，而非成交量之类的流量。
   - 在任意 bar 周期（如 1s / 5s / 1m）内收到多次 WS 更新时，仅覆盖保留最新一次值；`ClockDriver` flush 时直接输出 bar 结束前的**最后可用值**，且 **不清空 `_latest_rates`**。
   - 若某根 bar 期间没有新的 WS 推送，继续沿用上一拍的值；若从未观测到该品种费率，则跳过该品种，进入 C++ `BarData` 时默认填充 `NaN`。

2. **动态合约池零重建（O(1) 切换）**
   - 由于 `!markPrice@arr@1s` 本身就是单连接全市场流，`BinanceFundingWorker` 在内存中维护全市场所有合约的 `_latest_rates` 与 `_intervals`。
   - 当 `Engine.commit_pending_symbol_diff()` 触发 `apply_symbol_diff(diff)` 时，仅在锁下更新 `_active_symbols`，**无需断开或重建 WebSocket**，新加入的品种在下一拍即可立即输出非 NaN 资金费率。

3. **与 `exchange_time` 逐笔模式严格对齐**
   - 在 `ClockDriver._flush_and_aggregate()` 中，`"funding"` 与 `"spot"` 采用一致的同步门控规则：当 `trade_time_mode="exchange_time"` 的 trades worker 因桶未就绪返回 `None` 时，跳过本轮 `"funding"` flush，避免提前消费或错位。

4. **过滤非永续与脏数据**
   - 自动忽略含 `_` 的季度交割合约（如 `BTCUSDT_260626`）、空 `r` 字段、订阅 ACK (`{"result": null}`) 以及异常格式消息。

---

## 3. 端到端数据链路与代码改动清单

### 3.1 完整数据流

```text
REST /fapi/v1/premiumIndex + /fapi/v1/fundingInfo (启动预热 + 每 15m 后台刷新)
                    │
                    v
WS !markPrice@arr@1s → BinanceFundingCollector → BinanceFundingWorker
                                                      │
                                                      │ flush() [状态量，不清空]
                                                      v
                                                ClockDriver
                                      (与 kline / trades / spot 同拍对齐)
                                                      │
                                                      │ bar_queue (4-tuple 或 structured dict["funding"])
                                                      v
                                            Engine._runtime_loop
                                                      │
                                                      │ rt.BarData(..., funding_rate,
                                                      │            funding_interval_hours,
                                                      │            funding_rate_8h)
                                                      v
                                       C++ InferenceEngine / FactorGraph
                                  (INPUT_FUNDING_RATE / INTERVAL_HOURS / RATE_8H)
```

### 3.2 新增与修改文件清单

| 层级 | 文件路径 | 主要改动 |
|---|---|---|
| **C++ Runtime** | `native/include/fe/runtime/factor_graph.hpp` | 新增 `Op::INPUT_FUNDING_RATE`、`Op::INPUT_FUNDING_INTERVAL_HOURS`、`Op::INPUT_FUNDING_RATE_8H`；扩展 `add_input()`、`push_bar()`、`op_name()` |
| **C++ Runtime** | `native/include/fe/runtime/symbol_runner.hpp` | 扩展 `SymbolRunner::push_bar()` 并透传 3 个新字段 |
| **C++ Runtime** | `native/include/fe/runtime/inference_engine.hpp` | `BarData` 新增 `funding_rate`、`funding_interval_hours`、`funding_rate_8h`（默认 `NaN`）；扩展 `push_bar()` / `push_bars()` |
| **C++ Pybind** | `native/pybind/fe_runtime_bind.cpp` | 暴露 3 个 `Op` 枚举值、扩展 `FactorGraph::push_bar` / `SymbolRunner::push_bar` / `InferenceEngine::push_bar`、`BarData` 构造函数与读写属性；已重新编译 `fe_runtime.cpython-314-x86_64-linux-gnu.so` |
| **Binance 常量** | `dataflow/feeds/binance.py` | 新增 `BINANCE_FUNDING_STREAM_1S`、`BINANCE_FUNDING_STREAM_3S`、`get_rest_url(testnet=...)` |
| **Funding Feed** | `dataflow/feeds/futures_funding/__init__.py` | 导出 `BinanceFundingCollector`、`BinanceFundingWorker`、`DEFAULT_FUNDING_INTERVAL_HOURS`、`fetch_premium_index`、`fetch_funding_intervals` |
| **Funding Feed** | `dataflow/feeds/futures_funding/collector.py` | 实现 `BinanceFundingCollector`（继承 `BaseCollector`，单连接订阅 `!markPrice@arr@1s` / `!markPrice@arr`，自动重连与解析） |
| **Funding Feed** | `dataflow/feeds/futures_funding/worker.py` | 实现 `BinanceFundingWorker`（REST 预热、WS 全市场缓存、后台 15m 周期刷新、`flush()` 状态量语义与 8h 归一化、O(1) `apply_symbol_diff()`） |
| **ClockDriver** | `dataflow/clock_driver.py` | 注册与同步 flush `"funding"`；tuple payload 向后兼容 2/3/4 元组，structured payload 新增 `"funding"` 键 |
| **Engine** | `factorengine/engine.py` | `_init_live()` 创建并注册 `BinanceFundingWorker`；管理 `start()`/`stop()`、`commit_pending_symbol_diff()`、`_parse_runtime_payload()`、`_runtime_loop()` 组装 `BarData` 及 `last_bar_debug`；新增 `funding_stats` 与 `spot_stats` 属性 |
| **测试** | `tests/dataflow/feeds/test_futures_funding.py` | 新增 10 个单元测试，覆盖 collector 解析、REST parser、状态量保持、1h/4h/8h 归一化与默认回退、动态 symbol diff、C++ `FactorGraph` / `InferenceEngine` 端到端验证 |
| **测试** | `tests/dataflow/test_clock_driver.py` | 新增 2 个测试，覆盖 ClockDriver 4-tuple / structured payload 及 `exchange_time` trades 未就绪时的门控行为 |
| **测试** | `tests/runtime_engine/test_engine_binance.py` | 新增 1 个端到端队列注入测试，验证 4-tuple 与 structured dict payload 中 3 个资金费率字段直达 `BarData` 与 `last_bar_debug` |
| **文档** | `docs/INPUT_FIELDS.md`、`dataflow/README.md`、`README.md` | 更新因子输入字段总览（20 → 23）与 dataflow 架构说明 |

---

## 4. 使用示例

### 4.1 在自定义因子图中使用资金费率输入

```python
import fe_runtime as rt

g = rt.FactorGraph()
rate_8h = g.add_input("funding_rate_8h")
# 示例：计算 8h 标准化资金费率的 60-bar 移动平均偏离度
ma60 = g.add_rolling(rt.Op.MA, rate_8h, 60)
g.add_binary(rt.Op.SUB, rate_8h, ma60)
g.compile()
```

### 4.2 实盘 Engine 启动与监控

`Engine(mode="live")` 默认自动启动 `BinanceFundingWorker`，无需额外开关：

```python
from factorengine import Engine

engine = Engine(
    symbols=["BTC-USDT", "ETH-USDT", "SOL-USDT"],
    mode="live",
    data_freq="1m",
    data_source="kline",
    factor_group="binance_perp",
)
engine.start()

# 查看资金费率采集统计
print(engine.funding_stats)
# {'update_count': ..., 'flush_count': ..., 'ws_msg_count': ...,
#  'symbols': 3, 'cached_rates': 969, 'known_intervals': 822, 'interval_refresh_count': 0}

# 查看最近一拍喂入 C++ 的 BarData 调试快照（含 funding_rate / funding_interval_hours / funding_rate_8h）
print(engine.last_bar_debug["bars"]["BTC-USDT"])
```

---

## 5. 验证结果

### 5.1 自动化测试

- **C++ 扩展编译**：`cmake --build native/build -j --target fe_runtime_py` 编译通过，无报错。
- **专项测试**（`tests/dataflow/feeds/test_futures_funding.py` + `test_clock_driver.py` + `test_engine_binance.py`）：**43 / 43 passed**。
- **全量测试**（`python -m pytest tests/ --ignore=tests/kernels/benchmark -q --tb=short`）：**1097 passed, 0 failed**（原有 1084 + 新增 13）。

### 5.2 Binance 生产环境实盘冒烟测试

运行 `BinanceFundingWorker(symbols=["BTC-USDT", "ETH-USDT", "SOL-USDT", "1000PEPE-USDT"], update_speed="1s")` 实盘采集 5 秒：

- REST 预热：`cached_rates = 969`，`known_intervals = 822`
- WS `!markPrice@arr@1s` 实时流：`ws_msg_count = 9`，`update_count = 4589`
- `flush()` 输出样本（均完整包含 `funding_rate`、`funding_interval_hours`、`funding_rate_8h`、`next_funding_time_ms`、`event_ts_ms`）：

```text
BTC-USDT      funding_rate=-1.676e-05  interval=8.0h  funding_rate_8h=-1.676e-05
ETH-USDT      funding_rate= 4.335e-05  interval=8.0h  funding_rate_8h= 4.335e-05
SOL-USDT      funding_rate= 5.785e-05  interval=8.0h  funding_rate_8h= 5.785e-05
1000PEPE-USDT funding_rate=-2.106e-04  interval=8.0h  funding_rate_8h=-2.106e-04
```
