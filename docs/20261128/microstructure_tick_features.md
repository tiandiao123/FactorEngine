# Dataflow 微观结构特征：只能在逐笔侧统计的量

> 日期：2026-11-28
> 状态：设计备忘，待实现
> 范围：Binance `aggTrade` / OKX `trades` → `TradesAccumulator` 在 **ClockDriver 切 bar 之前** 增量维护的字段
> 原则：只列出 **现有因子图输入算不出来** 的量。能从 `buy_vol` / `sell_vol` / `vwap` / OHLC 还原的（TFI、CVD、`close-vwap`）不在此列。

---

## 1. 为什么必须放在 dataflow，而不是因子图

当前成交 bar 交给 `InferenceEngine` 的字段是：

```text
open, high, low, close, volume, ret, vwap, buy_vol, sell_vol
```

审计快照里另外有 `trade_count`。这些都是 **线性或极值统计**：先逐笔再求和，和先求和再组合，结果一样。

因此下面这些 **因子侧已经能做，不必改累加器**：

```text
TFI           = buy_vol - sell_vol
TFI_norm      = (buy_vol - sell_vol) / (buy_vol + sell_vol)
quote_volume  = vwap * volume          # 仅当本桶 volume > 0 且 vwap 不是前向填充
close - vwap,  high - low,  ret
滚动 z-score / rank / RSI / MACD      # 现有 binance_perp_trades 因子
```

Silantyev (2019) 的 TFI、以及 T0001 的失衡 z-score，都属于这一类。

**不能交换顺序的量** 必须在每笔 `update(px, sz, side, ts)` 时更新。一分钟（或 5 秒）里价格来回震荡，OHLC 可以相同，实现波动和路径长度可以差一倍以上。Andersen & Bollerslev 的实现波动、Barndorff-Nielsen 的 bipower、López de Prado 的 information bar，前提都是切 bar **之前** 还能看见逐笔路径。

实现约束：下面第一档全部可以在现有 `TradesAccumulator.update()` 里 O(1) 维护，**不必把这一桶的 ticks 传给因子引擎**。flush 时多写几个标量到 `BarData` / 审计即可。

---

## 2. 建议新增的微观特征

分成三档。第一档与现有热路径同构，优先做。第二档仍是 O(1)，但语义更重。第三档要直方图或桶内再切小桶，成本明显更高。

### 2.1 第一档：路径与到达（优先）

#### F1. 实现方差 / 实现波动 `rv` / `rvol`

```text
每笔：  r = log(px) - log(px_last)
        rv += r * r
flush： rvol = sqrt(rv)
```

- **因子侧为何算不出：** `ret` 只有这一桶的 close-to-close。Parkinson / Garman-Klass 用 H/L 做代理，路径多次折返时远小于真实二次变差。
- **为什么有用：** 短周期波动、跳跃、拥挤；后续 Amihud、波动调整后的资金流都要用它当分母。高频计量的标准起点。
- **出处：** Andersen, Bollerslev, Diebold, Labys (2001, 2003)；加密货币逐笔实现波动见 Catania & Grassi (2019)、以及用 Binance `aggTrade` 对比 tick 波动 vs 分钟 close-to-close 的 Zhang (2026)。

#### F2. 路径长度 `path_len` 与路径压缩 `path_comp`

```text
每笔：  path_len += |px - px_last|
flush： path_comp = path_len / max(|close - open|, high - low, ε)
```

- **因子侧为何算不出：** `high-low` 和 `|close-open|` 是路径的下界，相等当且仅当桶内价格单调。
- **为什么有用：** 衡量这一桶是「直着走」还是「来回扫」。压缩比高说明微观噪声 / 吸收，低说明单边推进。有报告在 CME tick 上测到 K 线路径长度只有真实 tick 路径的几十分之一。
- **出处：** 路径长度 vs OHLC 的不等式是三角不等式的直接推论；应用见 VectraQuant (2026) 对 CME tick 的 path compression；加密货币 information bar 对照见 Zhang (2026)。

#### F3. 成交间隔 `dur_mean` / `dur_std`

```text
每笔：  dt = ts - ts_last
        n += 1;  sum_dt += dt;  sum_dt2 += dt * dt
flush： dur_mean = sum_dt / max(n-1, 1)
        dur_std  = ...
```

- **因子侧为何算不出：** 只有 `trade_count`。100 笔可以均匀铺满 5 秒，也可以堆在最后 200ms。
- **为什么有用：** 到达强度、成簇、短时拥挤。Hawkes 微观结构模型的可观测对应物；trade intensity 在分钟级 Binance 研究里能进稳定筛选。
- **出处：** Engle & Russell (1998) ACD；Bacry, Delattre, Hoffmann, Muzy (2013) 用 Hawkes 刻画成交与价格跳跃的成簇；分钟级筛选见 Microstructure alpha (Frontiers, 2026)。

#### F4. 同向 run `run_max` / `run_last`

```text
每笔：  若 side == last_side: run += 1
        否则重置为 1
        run_max = max(run_max, run)
flush： 输出 run_max, run_last
```

- **因子侧为何算不出：** `buy_vol` 与 `sell_vol` 相同，既可以买卖交替，也可以先连续买再连续卖。
- **为什么有用：** 连续吃单 vs 来回成交。和「一笔 taker 扫过多层」相关；Binance `aggTrade` 已按同价同向合并，run 是在合成成交之上再看方向持续性。
- **出处：** 微观结构里 trade runs / continuation 是订单流自相关的离散形式，见 Bouchaud et al. (2018) 对 order flow 自相关与冲击的综述。

### 2.2 第二档：分边价格、规模、冲击

#### F5. 分边 VWAP `buy_vwap` / `sell_vwap` 与分边成交额

```text
每笔：  若 buy:  buy_pv += px * sz
        若 sell: sell_pv += px * sz
flush： buy_vwap  = buy_pv / buy_vol
        sell_vwap = sell_pv / sell_vol
        spread_proxy = buy_vwap - sell_vwap
```

- **因子侧为何算不出：** 现有 `vwap` 是双侧混合。`buy_vol` 没有对应的 `Σ px·sz`。`quote_volume = vwap * volume` 在有成交时成立，但分边均价不行。
- **为什么有用：** 没有盘口时的有效价差代理；buy/sell VWAP 相对中间价（或相对 close）是 1 秒级 Binance 永续研究里跨币稳定的预测特征。
- **出处：** Explainable Patterns in Cryptocurrency Microstructure (2026)，Binance 永续 1 秒，特征库明确包含 buy/sell VWAP 相对 mid 的偏离。

#### F6. 最大单与大单占比 `max_sz` / `large_share`

```text
每笔：  max_sz = max(max_sz, sz)
        若 sz >= k * ema_avg_sz: large_vol += sz
flush： large_share = large_vol / volume
```

阈值用上一桶均笔或慢速 EMA，不要用本桶均笔（本桶结束才知道）。

- **因子侧为何算不出：** `volume` 与 `trade_count` 只有均值 `volume/count`，没有最大单，也没有超过阈值的那部分量。
- **为什么有用：** 大单冲击 vs 算法拆单。注意加密货币 tick 研究里知情交易更常走中小单（stealth trading），所以不要只做 max，至少同时留均笔和大单占比。
- **出处：** Natashekara & Sampath (2024) *Finance Research Letters*，加密货币逐笔按大/中/小单分解价格贡献；实践盘口 footprint 也把 large prints 单独画出来。

#### F7. 原始成交笔数 `n_raw_trades`（仅 Binance `aggTrade`）

```text
每笔 aggTrade：  n_raw_trades += (l - f + 1)
```

- **因子侧为何算不出：** 当前 collector 丢掉 `f`/`l`。`trade_count` 数的是合成条数。
- **为什么有用：** `n_raw / trade_count` 衡量撮合有多密（一笔 taker 连续吃多少笔）。官方字段是 First/Last trade ID；`l-f+1` 是闭区间推论，应用实盘相邻 `aggTrade` 校验 `prev.l+1 == next.f`。
- **出处：** Binance 现货 WS 文档 `f`/`l` = First/Last trade ID，示例 `f=100, l=105`；Coin-M 永续同样注释；U 本位 connector 说明 `@aggTrade` 按同 taker、100ms 聚合。详见文末「交易所文档」。

#### F8. 桶内 Kyle λ / 简易冲击 `lambda_kyle`

```text
每笔：  r = log(px) - log(px_last)
        用 Welford 更新 (r, signed_q) 的协方差与方差
flush： lambda = cov(r, signed_q) / var(signed_q)
        或更粗： |close/open - 1| / quote_volume   # 这个因子侧能做，不算新微观量
```

这里要的是 **逐笔回归**，不是整桶 `|ret|/volume`。整桶版本因子侧用现有字段就能做。

- **因子侧为何算不出：** 回归需要桶内每一对 `(Δp, q)`，不能从两个总和还原。
- **为什么有用：** 单位主动成交的价格弹性；流动性差时变大。经典微观结构可交易性指标。分钟级 Binance 研究里 Kyle λ 能进筛选，但单独显著性弱于波动和价差代理。
- **出处：** Kyle (1985)；Hasbrouck (2009) 经验实现；加密货币分钟级比较见 Microstructure alpha (2026)。

#### F9. 成交量时钟小统计 `vpin_partial`（可选，仍可 O(1) 近似）

完整 VPIN 要按等成交量切桶，和墙钟 5 秒不对齐。折中：在本日历桶内按固定量子切若干等量小桶，输出这些小桶 `|buy-sell|/volume` 的平均。小桶数少（例如 10）时，用环形缓冲即可，仍不必把 ticks 送进因子图。

- **因子侧为何算不出：** 因子图只有一根 5 秒的 `buy_vol`/`sell_vol`，等价于 **一个** 量桶。VPIN 要的是 **多个等量桶** 的平均单边程度。
- **为什么有用：** 毒性 / 单边拥挤的早期信号；和日历 TFI_norm 相关但不相同（量快的时候日历 TFI 会被稀疏段稀释）。
- **出处：** Easley, López de Prado, O’Hara (2012) VPIN；加密货币用 taker buy/sell 做代理见 Shunya (Bitcoin spot)、Frontiers (2026)、SSRN 毒性检测（Binance BTC 永续，500ms）。

### 2.3 第三档：暂不作为第一期

这些有用，但会明显改变累加器内存或要新数据源。

| 特征 | 原因 | 出处 |
|------|------|------|
| 桶内 footprint（每个价位买卖量） | 要价位直方图，200 币 × 5s 峰值内存和 flush 成本都上去 | 业界 footprint / volume profile |
| 完整 Hawkes 强度估计 | 要拟合核，不是 O(1) 充分统计 | Bacry et al. (2013) |
| L1 mid / spread / microprice / queue imbalance | **不是 trades 能算的**，要 `bookTicker` | Cont et al. (2014) OFI；1s Binance 永续 SHAP 研究；SSRN 毒性四特征 |
| 信息 bar（dollar/volume/imbalance bar） | 切 bar 规则不再是 ClockDriver 墙钟 | López de Prado (2018) *Advances in Financial Machine Learning* |

第一期仍用墙钟 bar，只把 F1–F8（及可选 F9）作为 **同一根 bar 上的附加列**。

---

## 3. 和现有字段的对照

```text
现有 flush 快照
  open high low close volume vwap buy_vol sell_vol trade_count

建议增加（第一期）
  rv, path_len, path_comp
  dur_mean, dur_std
  run_max
  buy_vwap, sell_vwap, buy_notional, sell_notional
  max_sz, large_share
  n_raw_trades              # Binance
  lambda_kyle               # 逐笔回归，可选

因子图仍按 bar 推一次
  新列作为新的 INPUT_* ，用现有 TS_ZSCORE / TS_RANK / TS_STD 做第二层
```

空桶：路径类、间隔类、Kyle 记 NaN 或 0（与现有 volume=0、OHLC 前向填充一致）。不要用上一桶的 `rv` 去前向填充，否则波动会被假的零变化污染。

OKX 逐笔：`n_raw_trades == trade_count`。其余字段两边共用同一套累加器逻辑。

---

## 4. 落地顺序

1. Collector 把 Binance 的 `f`/`l` 传进 `update()`（现在丢掉了）。
2. `TradesAccumulator` / `EventTimeTradesAccumulator` 增加 F1–F7 的标量状态；flush 写进 snapshot。
3. `BarData` 与 C++ `INPUT_*` 增加对应输入；先不加 1000 个新因子，用 8–10 个 builder 验证（`rvol` z-score、`path_comp`、`dur_std`、`buy_vwap-sell_vwap`、`large_share`、`lambda_kyle`）。
4. 审计 JSONL 同步这些列，便于和交易所逐笔离线对账。
5. F8/F9 作为第二期；`bookTicker` 作为独立 worker，不塞进 trades 累加器。

---

## 5. 文献与资料

### 高频计量与实现波动

1. Andersen, T. G., Bollerslev, T., Diebold, F. X., & Labys, P. (2001). The distribution of realized exchange rate volatility. *Journal of the American Statistical Association*, 96(453), 42–55.
2. Andersen, T. G., Bollerslev, T., Diebold, F. X., & Labys, P. (2003). Modeling and forecasting realized volatility. *Econometrica*, 71(2), 579–625.
3. Barndorff-Nielsen, O. E., & Shephard, N. (2004). Power and bipower variation with stochastic volatility and jumps. *Journal of Financial Econometrics*, 2(1), 1–37.
4. Catania, L., & Grassi, S. (2019). Bitcoin at high frequency. *Journal of Risk and Financial Management*, 12(1), 36. https://www.mdpi.com/1911-8074/12/1/36

### 订单流、TFI、冲击

5. Kyle, A. S. (1985). Continuous auctions and insider trading. *Econometrica*, 53(6), 1315–1335.
6. Hasbrouck, J. (2009). Trading costs and returns for U.S. equities: Estimating effective costs from daily data. *Journal of Finance*, 64(3), 1445–1477.
7. Cont, R., Kukanov, A., & Stoikov, S. (2014). The price impact of order book events. *Journal of Financial Econometrics*, 12(1), 47–88.
8. Silantyev, E. (2019). Order flow analysis of cryptocurrency markets. *Digital Finance*, 1, 191–218. https://doi.org/10.1007/s42521-019-00007-w
9. Bouchaud, J.-P., Bonart, J., Donier, J., & Gould, M. (2018). *Trades, Quotes and Prices: Financial Markets under the Microscope*. Cambridge University Press.

### 毒性、VPIN、到达过程

10. Easley, D., López de Prado, M., & O’Hara, M. (2012). Flow toxicity and liquidity in a high-frequency world. *Review of Financial Studies*, 25(5), 1457–1493.
11. Engle, R. F., & Russell, J. R. (1998). Autoregressive conditional duration: A new model for irregularly spaced transaction data. *Econometrica*, 66(5), 1127–1162.
12. Bacry, E., Delattre, S., Hoffmann, M., & Muzy, J. F. (2013). Modelling microstructure noise with mutually exciting point processes. *Quantitative Finance*, 13(1), 65–77. https://arxiv.org/abs/1101.3422

### 加密货币 / Binance 实证

13. Zhang, Y. (2026). A frequency-controlled comparison of tick- and minute-based information bars for cryptocurrency markets. arXiv:2608.26158. https://arxiv.org/html/2608.26158  
    （Binance USDT 永续 `aggTrade` vs 1 分钟 OHLCV：tick 实现波动与分钟 close-to-close 不是同一信号。）
14. Explainable Patterns in Cryptocurrency Microstructure (2026). arXiv:2602.00776. https://arxiv.org/html/2602.00776  
    （Binance 永续 1 秒，trades + top-of-book；buy/sell VWAP 相对 mid、资金流跨币 SHAP 稳定。）
15. Microstructure alpha: hierarchical learning and cross-asset transfer in cryptocurrency markets. *Frontiers in Blockchain* (2026). https://www.frontiersin.org/articles/10.3389/fbloc.2026.1811716  
    （Binance spot/perp 分钟级：VPIN、Kyle λ、trade intensity、OFI；扣费后策略往往不成立，但特征筛选成立。）
16. Natashekara, K., & Sampath, A. (2024). Informed trading and cryptocurrencies. New evidence using tick-by-tick data. *Finance Research Letters*, 61, 104909.  
    （知情交易更多体现在中小单，而不是特大单。）
17. Skvortsov, A. Detecting order flow toxicity in cryptocurrency perpetual futures. SSRN 7704859. https://papers.ssrn.com/sol3/papers.cfm?abstract_id=7704859  
    （Binance BTCUSDT 永续，`aggTrade` + `bookTicker`，500ms 毒性：OFI、microprice、queue imbalance、VPIN。）

### 采样时钟与「K 线毁掉微观 alpha」

18. López de Prado, M. (2018). *Advances in Financial Machine Learning*. Wiley. 第 2 章 information bars（dollar / volume / imbalance bars 必须在 tick 上切）。
19. VectraQuant (2026). Beyond chronological charts: Why OHLCV candlesticks destroy microstructure alpha. https://www.vectraquant.com/papers/WP-2026-04C-QuantX-Beyond-OHLCV-Microstructure-Primitives-SSRN.pdf  
    （路径长度 vs `|C-O|`、`H-L`；K 线压缩 tick 路径。）

### 交易所文档（`f` / `l`）

20. Binance Spot WebSocket Streams, Aggregate Trade Streams.  
    https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md  
    `f` = First trade ID，`l` = Last trade ID；示例 `f=100, l=105`。
21. Binance Coin-M Futures, Aggregate Trade Streams.  
    https://developers.binance.com/docs/derivatives/coin-margined-futures/websocket-market-streams/Aggregate-Trade-Streams  
    同价、同主动方向、每 100ms 聚合；字段注释同样是 First/Last trade ID。
22. Binance USD-M Futures connector 说明：`@aggTrade` 按单一 taker 订单、100ms 聚合；insurance / ADL 不进入该流。  
    https://github.com/binance/binance-futures-connector-python/blob/main/binance/websocket/um_futures/websocket_client.py
