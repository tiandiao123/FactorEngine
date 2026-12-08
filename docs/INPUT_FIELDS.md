# 因子输入字段

> 日期：2026-12-08
> 这些名字可以直接写进 `FactorGraph.add_input(...)`。数值在每根 bar 推进 `BarData` 时确定。

因子图只看见下面这 23 个输入。合约量价字段没有前缀，现货字段以 `spot_` 开头，资金费率字段以 `funding_` 开头。现货和资金费率只在 Binance 实盘上有值。

一根 bar 里的成交记为 $(p_i, q_i, s_i)$：$p_i$ 是成交价，$q_i$ 是成交量，$s_i$ 是主动方向（`buy` 或 `sell`）。Binance `aggTrade` 里 `m = false` 记成 buy，`m = true` 记成 sell。桶内成交笔数为 $N$。

---

## 1. 合约字段

来源取决于 `data_source`：

| 模式 | `open` `high` `low` `close` `volume` | `vwap` `buy_vol` `sell_vol` |
|------|--------------------------------------|-----------------------------|
| `kline` | 交易所已收盘 K 线 | NaN |
| `trades` | 本桶逐笔聚合 | 本桶逐笔聚合 |
| `kline_trades` | K 线优先，没有 K 线才用逐笔 | 逐笔聚合 |

`ret` 不在交易所消息里，由引擎用上一根有效 `close` 计算。

### `open`

这一桶第一笔价。

$$
\mathrm{open} = p_1
$$

K 线模式下直接取 `k.o`，不再从逐笔重算。

### `high`

这一桶最高价。

$$
\mathrm{high} = \max_i p_i
$$

K 线模式下取 `k.h`。

### `low`

这一桶最低价。

$$
\mathrm{low} = \min_i p_i
$$

K 线模式下取 `k.l`。

### `close`

这一桶最后一笔价。

$$
\mathrm{close} = p_N
$$

K 线模式下取 `k.c`。

### `volume`

这一桶成交量，Binance 合约和现货都是基础币数量。

$$
\mathrm{volume} = \sum_{i=1}^{N} q_i
$$

K 线模式下取 `k.v`。它不是报价币成交额。

### `ret`

相对上一根有效收盘价的简单收益。第一根 bar 没有上一根价格时，用本根 `close` 当上一根，所以收益是 0。`close` 或上一根价格不是有限数时也记 0。

$$
\mathrm{ret}_t = \frac{\mathrm{close}_t}{\mathrm{close}_{t-1}} - 1
$$

### `vwap`

成交量加权价。只在有逐笔快照时写入。纯 K 线是 NaN。

$$
\mathrm{vwap} = \frac{\sum_{i=1}^{N} p_i q_i}{\sum_{i=1}^{N} q_i}
$$

本桶没有成交、但以前见过价格时，`vwap` 被填成上一根有效 `close`，避免滚动窗口吃到 NaN。从未见过成交时是 NaN。

### `buy_vol`

主动买数量。纯 K 线是 NaN。

$$
\mathrm{buy\_vol} = \sum_{i:\, s_i = \mathrm{buy}} q_i
$$

### `sell_vol`

主动卖数量。纯 K 线是 NaN。

$$
\mathrm{sell\_vol} = \sum_{i:\, s_i = \mathrm{sell}} q_i
$$

有成交时 $\mathrm{volume} = \mathrm{buy\_vol} + \mathrm{sell\_vol}$。

---

## 2. 现货字段

只在 Binance 实盘上有值。每个合约在开流前配好现货符号，现货 `@aggTrade` 按同一根 ClockDriver bar 累加，键仍然是合约 symbol。配不上现货、或这一拍没有现货快照时，整组是 NaN。

`1000PEPE` 这类合约的现货价是原始 `PEPE` 价，不在采集时乘倍数。比价用 `spot_px_scale`。

空桶：以前见过现货价时，OHLC 和内部 VWAP 填上一根有效 `spot_close`，`spot_volume` 为 0。`spot_ret` 这时是 0。

### `spot_open` `spot_high` `spot_low` `spot_close`

现货桶内第一笔、最高、最低、最后一笔价。定义与合约逐笔 OHLC 相同，只是 $p_i$ 来自现货 `aggTrade`。

$$
\begin{aligned}
\mathrm{spot\_open} &= p_1 \\
\mathrm{spot\_high} &= \max_i p_i \\
\mathrm{spot\_low} &= \min_i p_i \\
\mathrm{spot\_close} &= p_N
\end{aligned}
$$

### `spot_volume`

现货基础币成交量。

$$
\mathrm{spot\_volume} = \sum_{i=1}^{N} q_i
$$

### `spot_quote_volume`

现货报价币成交额。Binance 现货 USDT 交易对上就是 USDT 金额。

$$
\mathrm{spot\_quote\_volume} = \sum_{i=1}^{N} p_i q_i
$$

### `spot_trade_count`

本桶现货 `aggTrade` 条数，不是交易所 K 线 CSV 的原始 `count`。一条 `aggTrade` 已经按同价、同主动方向、大约 100ms 合成过。

$$
\mathrm{spot\_trade\_count} = N
$$

### `spot_taker_buy_volume`

现货主动买数量。

$$
\mathrm{spot\_taker\_buy\_volume} = \sum_{i:\, s_i = \mathrm{buy}} q_i
$$

### `spot_taker_buy_quote_volume`

现货主动买金额。

$$
\mathrm{spot\_taker\_buy\_quote\_volume} = \sum_{i:\, s_i = \mathrm{buy}} p_i q_i
$$

主动卖金额是 $\mathrm{spot\_quote\_volume} - \mathrm{spot\_taker\_buy\_quote\_volume}$，没有单独的输入。

### `spot_ret`

现货自己的收盘价收益，算法和合约 `ret` 相同。倍数在分子分母里约掉，所以 `1000PEPE` 不用先乘 `spot_px_scale`。

$$
\mathrm{spot\_ret}_t = \frac{\mathrm{spot\_close}_t}{\mathrm{spot\_close}_{t-1}} - 1
$$

### `spot_px_scale`

不是聚合量。它是合约 base 和现货 base 的数量倍数，整根序列是常数。

$$
\mathrm{spot\_px\_scale} =
\begin{cases}
1 & \text{同名，例如 BTC、1MBABYDOGE、1000SATS} \\
1000 & \text{去掉 1000 前缀才配上，例如 1000PEPE} \\
1000000 & \text{去掉 1000000 或 1M 前缀才配上}
\end{cases}
$$

把现货价换成合约计价：

$$
\mathrm{spot\_close} \times \mathrm{spot\_px\_scale}
$$

---

## 3. 资金费率字段

只在 Binance 实盘上有值。来源是 Binance USD-M 永续全市场 `!markPrice@arr@1s` WebSocket（1 秒推送一次实时预测资金费率 `r`），启动时用 REST `/fapi/v1/premiumIndex` 预热初值、用 `/fapi/v1/fundingInfo` 拉取结算周期并在后台每 15 分钟刷新一次。

资金费率是**状态量**（非流量）：每次 `ClockDriver` flush 时取本 bar 结束前的**最后可用值**，不做桶内平均，也不在 flush 时清空缓存；没有新推送时继续沿用上一拍的值。从未收到过该品种费率时，整组为 NaN。

### `funding_rate`

交易所发布的当前周期实时预测资金费率（无量纲小数，如 `0.0001` 表示 $0.01\%$）。直接取自 `!markPrice@arr@1s` 的 `r` 字段（启动预热阶段取 `/fapi/v1/premiumIndex` 的 `lastFundingRate`）。

### `funding_interval_hours`

该永续合约当前的资金费率结算周期（单位：小时，典型值为 `1`、`4` 或 `8`）。取自 `/fapi/v1/fundingInfo` 的 `fundingIntervalHours` 字段；尚未在 `fundingInfo` 中命中的新上市品种回退为默认值 `8.0`。

### `funding_rate_8h`

统一折算到 8 小时基准的资金费率，用于跨品种横截面因子比较（消除 1h / 4h / 8h 结算周期差异）：

$$
\mathrm{funding\_rate\_8h} = \mathrm{funding\_rate} \times \frac{8}{\mathrm{funding\_interval\_hours}}
$$

---

## 4. 现在还不是因子输入的量

这些在行情里算过，或交易所 K 线里有，但 `add_input` 还不认。

| 量 | 现在在哪 | 公式 |
|----|----------|------|
| 合约报价币成交额 | Binance K 线适配器放在 bar 第 7 列，推进因子图时丢掉 | $\sum p_i q_i$，K 线上是 `k.q` |
| 合约主动买金额 | 逐笔累加器里有 `taker_buy_quote_volume`，没有写进 `BarData` | $\sum_{s_i=\mathrm{buy}} p_i q_i$ |
| 合约 `aggTrade` 条数 | 逐笔快照的 `trade_count`，没有写进 `BarData` | $N$ |
| K 线原始笔数、主动买量、主动买额 | Binance `k.n`、`k.V`、`k.Q`，适配器没读 | 交易所对那根 K 线的计数 |
