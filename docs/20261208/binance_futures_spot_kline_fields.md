# Binance 合约 K 线字段 + 同名字段的现货对照

> 日期：2026-12-08
> 状态：现货侧已按 aggTrade 接入；官方 K 线对账仍未做
> 范围：只做 Binance。OKX 不接现货，新字段保持 NaN
> 目标：同一套 10 个字段先落在 U 本位永续上，再为每个合约配一个现货交易对，把现货的同一套字段对齐到同一根 bar
>
> 实现选择：现货不走 `@kline_1m`。`BinanceSpotTradesWorker` 在 `start()` 之前用 `spot_of[perp] = (spot_symbol, scale)` 订阅现货 `@aggTrade`，flush 时把 OHLCV、成交额、主动买额写进 `BarData` 的 `spot_*` 输入。`spot_trade_count` 是合成条数，不是 K 线 CSV 的 `count`。

---

## 1. 要统一的字段

下面这 10 个字段是合约侧的标准列。现货再复制一套，名字加 `spot_` 前缀。数值都来自官方 K 线，不从 `aggTrade` 反推。

| 语义 | 合约字段 | 现货字段 | Binance K 线 |
|------|----------|----------|--------------|
| 开盘价 | `open` | `spot_open` | `k.o` |
| 最高价 | `high` | `spot_high` | `k.h` |
| 最低价 | `low` | `spot_low` | `k.l` |
| 收盘价 | `close` | `spot_close` | `k.c` |
| 成交量（基础币） | `volume` | `spot_volume` | `k.v` |
| 成交额（报价币） | `quote_volume` | `spot_quote_volume` | `k.q` |
| 成交笔数 | `trade_count` | `spot_trade_count` | `k.n` |
| 主动买数量 | `taker_buy_volume` | `spot_taker_buy_volume` | `k.V` |
| 主动买金额 | `taker_buy_quote_volume` | `spot_taker_buy_quote_volume` | `k.Q` |
| 收益 | `ret` | `spot_ret` | 自己算，见第 5 节 |

主动卖不单列：`volume - taker_buy_volume`，`quote_volume - taker_buy_quote_volume`。

合约这 10 列里，引擎今天已经吃进去的只有 `open / high / low / close / volume / ret`。`quote_volume`、`trade_count`、两个主动买字段还没进 `BarData`。Binance K 线适配器读了 `k.q`，放在 8 列 bar 的第 7 槽，推进因子图时丢掉了。`k.n`、`k.V`、`k.Q` 根本没读。

现货 10 列全部没有。

`vwap / buy_vol / sell_vol` 是逐笔聚合字段，不属于这张表，这次不动。

---

## 2. 为什么用官方 K 线，而不是现有 5 秒 trades bar

Binance U 本位 K 线最短是 1 分钟，现货 K 线有 1 秒，但两边要同一根 bar。第一期只订阅同一个 interval，默认 `1m`。

`k.n`、`k.V`、`k.Q` 是交易所对这根 K 线的计数，和 REST K 线 CSV 的 `count`、主动买列一致。用 `aggTrade` 自己累加对不齐：合约 `@aggTrade` 已经按同价、同 taker、约 100ms 合成过，笔数小于 `k.n`。

因此这条链路只在 `exchange="binance"` 且 `data_source` 含 `kline` 时打开。现在的 5 秒 `data_source="trades"` demo 不挂这 20 列。子分钟如果以后要做，必须两边都改用逐笔，不能再声称等于官方 K 线。

---

## 3. 行情从哪来

合约沿用现有连接：

```text
wss://fstream.binance.com/market/ws
订阅  <symbol>@kline_1m
REST  https://fapi.binance.com/fapi/v1/exchangeInfo
```

现货是另一条连接，没有 `/market` 前缀：

```text
wss://stream.binance.com:9443/ws
订阅  <spotSymbol>@kline_1m
REST  https://api.binance.com/api/v3/exchangeInfo
```

两条流的 `k` 对象字段相同。只收 `k.x == true` 的已收盘 K 线，和现在的 `BinanceKlineAdapter` 一样。1 分钟流大约每 2 秒推一次未收盘更新，那些更新丢掉。

bar 的主键仍是**合约**的统一符号（现有 `BTC-USDT`）。现货符号只是这个合约的属性，不单独成为因子图里的一个 symbol。

---

## 4. 合约到现货怎么配

实时链路里不搜索。静态引擎和动态引擎都是先得到一张完成的表，再去订阅：

```text
spot_of[perp_name] = (spot_name, spot_px_scale)   # 配不上则没有这个键
```

键用引擎里的合约统一符号，例如 `BTC-USDT`。WebSocket 回调、ClockDriver、因子线程只做 `spot_of.get(perp)`。不读 `exchangeInfo`，不扫 `baseAsset`，不试前缀。

表在开流之前建好：

- **静态引擎：** `start()` 之前，对这份固定合约列表建一次表，然后合约流和现货流一起订阅。
- **动态引擎：** 币列表刷新线程算出要新增的合约之后，先只给这批新合约补表，再把现货订阅加进去。补表发生在订阅之前，不在 K 线回调里。已经在跑的币不重新配对。

建表本身仍然是一次离线计算：每个 U 本位永续（`contractType=PERPETUAL`，`quoteAsset=USDT`，`status=TRADING`）去现货 `TRADING` 且 `quoteAsset=USDT` 的表里找对手。这个计算不进入行情热路径。

按这个顺序，命中就停。同名必须先做：`1MBABYDOGE`、`1000SATS`、`1000CAT` 两边的 `baseAsset` 本来就一样，现货没有 `BABYDOGE` / `SATS` / `CAT`。先剥前缀会把它们配丢。

1. **同名。** `spot_by_base.get(futures.baseAsset)`。`BTC → BTC`，`1MBABYDOGE → 1MBABYDOGE`，`1000SATS → 1000SATS`，倍数 1。
2. **数量前缀。** 同名没有，再按前缀从长到短试：`1000000`、`1M`、`1000`。去掉前缀后的 base 在表里才算命中。2026-12-08 线上只有 6 个：`1000SHIB`、`1000XEC`、`1000LUNC`、`1000PEPE`、`1000FLOKI`、`1000BONK`，倍数都是 1000。
3. **配不上。** 现货 10 列全部 NaN，不订阅现货流。同一天 522 个永续里有 161 个走这里，包括 `BTCDOM`、`1000RATS`（现货没有 `RATS`）、`1000000MOG`（现货没有 `MOG`）。

配的时候用 `exchangeInfo` 的 `baseAsset` 做键，不要对 `BTC-USDT` 这种字符串做替换。

```text
spot_by_base = { baseAsset: symbol }   # 只收现货 TRADING、quote=USDT

match(base):
    if base in spot_by_base:                 return spot, scale=1
    for prefix, scale in (1000000, 1M, 1000):
        if base starts with prefix
           and base[len(prefix):] in spot_by_base:
                                             return spot, scale
    return unmatched
```

静态列表整表建一次。动态列表只给新增合约补条目，不整表重建，避免刷新时挡住已经在跑的流。表内容：

```text
futures_symbol   BTC-USDT
futures_stream   btcusdt
spot_symbol      BTCUSDT          # 没有则为空
spot_stream      btcusdt
spot_px_scale    1                 # 1000PEPE 为 1000
```

约束：

- 只配 USDT 对 USDT。不拿 BTC 计价现货凑。
- 杠杆代币（`BTCUP`、`BTCDOWN`）不会通过上面的规则被当成 `BTC` 的现货。
- 一个合约最多一个现货。现货重名时记 unmatched，打日志，现货列 NaN。
- 改名（例如 `MATIC` / `POL`）以当时的 `exchangeInfo` 为准，不写死别名表。

### 价格倍数

`1000PEPE` 的合约价大约是现货 `PEPE` 价的 1000 倍。字段里存交易所原始价，不在采集时乘除。

比较两边价格的因子必须用 `spot_px_scale`：

```text
spot_close_in_futures_units = spot_close * spot_px_scale
basis = close / (spot_close * spot_px_scale) - 1
```

`spot_px_scale` 是币的属性，不是每根 bar 一个新序列。可以每根 bar 重复带上，方便因子图当普通输入读。

成交额两边都是 USDT，直接可比，不用乘倍数。基础币成交量单位不同，比数量时要乘倍数；比金额时用 `quote_volume`。

收益不用乘倍数。`spot_ret` 是现货自己的 close 对 close，倍数约掉了。

---

## 5. 收益和缺 bar

`ret` 和 `spot_ret` 都在引擎里算，不从交易所拿：

```text
ret      = close / prev_close - 1
spot_ret = spot_close / prev_spot_close - 1
```

`prev_*` 是该币上一根有效收盘价。没有历史时收益记 0，和现在 `Engine._runtime_loop` 里合约 `ret` 的行为一致。

某一分钟：

| 情况 | 合约列 | 现货列 |
|------|--------|--------|
| 两边都有同一根 `k.t` | 正常写入 | 正常写入 |
| 合约有，现货这分钟没有成交 K 线 | 正常 | 价格沿用上一根有效 `spot_close`（OHLC 都等于它），量、额、笔数、主动买记 0，`spot_ret = 0` |
| 合约有，这个币从未配上现货 | 正常 | 全部 NaN，包括 `spot_ret` |
| 合约这分钟没有 K 线 | 沿用现有 K 线 publisher 的 forward-fill | 不单独出 bar |

空分钟不要把上一根的 `quote_volume` / `trade_count` / 主动买量填过来。那些是流量，填了会假造成交。

---

## 6. 怎么嵌进现在的链路

8 列 `BarPoint` 保持不动：

```text
[ts, open, high, low, close, volume, vol_ccy, vol_ccy_quote]
```

OKX 和现有 Binance 合约 K 线都靠这个顺序。这次不加第 9 列，避免和 `docs/20260524/bar_schema_alignment_design.md` 里的下标约定打架。

多出来的列走旁边的 dict，和现在 `round_trades` 带 `vwap / buy_vol / sell_vol` 的方式一样。ClockDriver 一轮消息变成：

```text
round_bars[symbol]      仍是 ndarray(8,)，合约 OHLC + volume
round_kline[symbol]     合约 K 线的附加列
round_spot[symbol]      现货 10 列 + spot_px_scale
```

`round_kline` 至少包括：

```text
quote_volume, trade_count, taker_buy_volume, taker_buy_quote_volume
```

`open / high / low / close / volume` 仍从 `round_bars` 读，避免两份价格。

对齐规则：

1. 现货 worker 是单独线程，断开不影响合约 K 线。
2. 现货 collector 只订阅 `spot_of` 里已经有的 `spot_stream`。回调用建表时写好的反向表 `spot_stream → perp_name` 归到合约，不再现配。
3. 两边都以 `k.t`（K 线开盘毫秒）为这根 bar 的时间戳。
4. ClockDriver 放出某根 `k.t` 之前，等现货侧同一个 `k.t`。等到 `batch_timeout`（沿用现有 publisher 超时）还没有，就按第 5 节的缺 bar 规则放行。
5. 因子图的 symbol 仍然是合约。200 个合约还是 200 个 runner，不会因为多了现货变成 400 个。

`BarData` 增加输入名，旧名字留着，现有 `binance_perp` 因子不用改：

```text
已有    open high low close volume ret vwap buy_vol sell_vol
新增    quote_volume trade_count taker_buy_volume taker_buy_quote_volume
        spot_open spot_high spot_low spot_close spot_volume
        spot_quote_volume spot_trade_count
        spot_taker_buy_volume spot_taker_buy_quote_volume
        spot_ret spot_px_scale
```

OKX 路径上，新增列全部 NaN。

---

## 7. 落地顺序

1. `dataflow/binance/spot_map.py`：开流前产出 `spot_of[perp] = (spot, scale)` 和反向表。静态列表建一次；动态列表只补新增合约。用固定 JSON fixture 测同名、`1000`、`1M`、配不上、非 USDT 四种情况。行情回调里不允许调用这个模块的搜索函数。
2. 扩展 `BinanceKlineAdapter`：已收盘 K 线额外吐出 `n / q / V / Q`。现有 8 列 bar 的单测保持通过。
3. `BinanceSpotKlineCollector` / `Worker`：复制合约 K 线 collector，换成现货 URL 和现货符号。不改 OKX。
4. ClockDriver 合并 `round_kline` 和 `round_spot`，按 `k.t` 对齐，超时放行。
5. `Engine._runtime_loop` 把新列写入 `BarData`。`ret` 逻辑不变；`spot_ret` 用现货自己的上一根有效 close。
6. C++ `INPUT_*` 和 `add_input("spot_close")` 接上这些名字。先做 3 个 builder 验证通路：`spot_ret` 的 z-score、`quote_volume` 占比、`close / (spot_close * spot_px_scale) - 1` 的基差。不在这一期铺开因子库。
7. 审计 JSONL 加上合约附加列和现货列，方便和交易所 REST K 线对账。

---

## 8. 不做

- OKX 现货、OKX 合约的这 10 列扩展。
- 币本位、USDC 本位、交割合约。
- 用 trades 流在 5 秒 bar 上模拟 `trade_count` 和主动买额。
- 采集时把 `1000PEPE` 的现货价乘成合约价。倍数只放在 `spot_px_scale`。
- 把现货符号注册成独立的因子 symbol。
