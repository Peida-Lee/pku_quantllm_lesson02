# 小牛量化积木内核说明 (`ENGINE.md`)

本文档定义 `cow_blocks/engine.py` 与 `cow_blocks/server.py` 的数学公式、状态迁移、守恒不变量、积木适配器映射与安全边界，所有中间量均可按本规范手工复算至人民币分（`0.01` 元）。

## 1. 数值体系与守恒不变量

- **股数**：严格整数 `int`，参与率上限与整股缩放均向下取整（`ROUND_DOWN`）。
- **金额与参考价**：严格 `Decimal`（人民币元），逐笔成交额、各项费用与残仓估值均按分 `0.01` 四舍五入（`ROUND_HALF_UP`）。
- **参考价分精度约束**：`parse_holdings_csv` 强制 `0 < ref_price <= 1,000,000.00` 且最多两位小数至分。因此对任意整数股数 `q`，`q * ref_price` 天然精确至分，无尾差累积，确保三大守恒式恒成立：
  1. **库存守恒**：$\text{remaining} = \text{sellable} + \text{locked}$，且 $\sum_d \text{exec\_shares}_d + \text{ending\_remaining\_shares} = \text{total\_shares}$。
  2. **估值守恒**：$\sum_d \text{gross\_amount}_d + \text{ending\_residual\_value} = \text{initial\_value}$（`value_rounding_diff == 0.00`）。
  3. **现金核对**：$\text{net\_proceeds} = \text{gross\_amount} - \text{total\_cost}$。
- **情景严格隔离**：每个压力情景均从同一初始持仓快照独立仿真，绝不继承其他情景的残仓。

## 2. 逐日仿真规则

对交易日 $d = 1, \dots, T$，按 `sell_order`（默认 `symbol_asc`）依次处理每只证券：

1. **开盘前解锁**：若 `locked > 0` 且 `d >= unlock_day`，将全部 `locked` 转入 `sellable`（仅触发一次）。
2. **可行性判定（按以下优先级短路）**：
   - `start_remaining == 0` -> `COMPLETED`
   - `start_sellable == 0` -> `LOCKED_INVENTORY`
   - `(d, symbol)` 无行情记录（留空或超出日历）-> `MISSING_MARKET_DATA`（显式计数并输出告警）
   - `bar.tradable == False` -> `SELL_RESTRICTED`
   - `d in scenario.restricted_days` 或 `symbol in scenario.restricted_symbols` -> `SCENARIO_RESTRICTED`
   - `eff_vol = floor(bar.ref_volume * scenario.liquidity_multiplier) <= 0` -> `ZERO_MARKET_VOLUME`
3. **参与率上限与整手/最后零股规则**：
   - 有效参与率 $p_{\text{eff}} = \min(1,\ \frac{\text{max\_participation\_pct}}{100} \times \text{participation\_multiplier})$
   - 原始股数上限 $\text{raw\_cap} = \lfloor \text{eff\_vol} \times p_{\text{eff}} \rfloor$，$\text{max\_possible} = \min(\text{start\_sellable}, \text{raw\_cap})$
   - 启用整手（`enforce_lot_size=True`）时：若 `allow_final_odd_lot=True` 且 `max_possible == start_remaining`（可一次清零），则 `exec_shares = start_remaining`；否则 `exec_shares = (max_possible // lot_size) * lot_size`。

## 3. 单笔费用与冲击成本公式

- 若 `exec_shares == 0`：毛成交额、佣金、税费、滑点、冲击与总费用严格为 `0.00` 元（**不触发最低佣金**）。
- 若 `exec_shares > 0`：令 $G = \text{q\_cent}(\text{exec\_shares} \times \text{ref\_price})$，实现参与率 $r = \text{exec\_shares} / \text{eff\_vol}$，冲击因子 $f(r) = r$（`linear`）或 $\sqrt{r}$（`sqrt`）：
  - $\text{commission} = \max\left(\text{q\_cent}(\text{min\_fee} \cdot m_{\min}),\ \text{q\_cent}\left(G \cdot \frac{\text{commission\_bps} \cdot m_c}{10000}\right)\right)$
  - $\text{stamp\_duty} = \text{q\_cent}\left(G \cdot \frac{\text{levy\_bps} \cdot m_s}{10000}\right)$
  - $\text{slippage} = \text{q\_cent}\left(G \cdot \frac{\text{slippage\_bps} \cdot m_{sl}}{10000}\right)$
  - $\text{impact} = \text{q\_cent}\left(G \cdot \frac{\text{impact\_bps} \cdot m_i}{10000} \cdot f(r)\right)$
  - $\text{total\_cost} = \text{commission} + \text{stamp\_duty} + \text{slippage} + \text{impact}$，$\text{net\_proceeds} = G - \text{total\_cost}$。

## 4. 积木编排规则与适配器映射

`engine.compile_blocks` 校验 4 阶段顺序：**组合(1) -> 期限(2) -> 参与率 ‖ 费用(3) -> 压力情景轨道(4)**。`server.adapt_blocks` 将前端精简契约映射如下：

| 前端积木 | 前端字段（默认值） | `engine.compile_blocks` 映射 |
|---|---|---|
| `portfolio` | `lot: 100`, `max_residual_pct: 5`, `max_cost_pct: 2` | `lot` 作为 CSV 缺省 `lot_size`；`max_residual_pct` 与 `max_cost_bps = max_cost_pct × 100` 注入 `horizon.params` |
| `horizon` | `days: 8` | `horizon_days: 8`；默认网格 `0.25..3.00` 步长 `0.25`（12 点） |
| `participation` | `pct: 10` | `max_participation_pct: 10` |
| `fees` | `commission_bps: 3`, `min_fee: 5`, `levy_bps: 5`, `impact_bps: 4` | 映射为 `type: "fee"`，`min_commission_cny=min_fee`，`stamp_duty_bps=levy_bps`，`slippage_bps=0`，`impact_coeff_bps=impact_bps` |
| `scenario` | `name: base \| thin \| blocked \| cost` | 映射为 4 个默认隔离情景（见下表），支持附加字段覆盖 |

四个默认情景预设：
- `base`（基准情景）：所有乘数 `1.0`，无额外禁卖。
- `thin`（流动性下降）：`liquidity_multiplier = 0.5`（有效成交量减半）。
- `blocked`（受限卖出）：`restricted_days = [1, 2]`（前 2 个交易日组合禁卖）。
- `cost`（费用上升）：佣金、最低佣金、税费、滑点、冲击乘数均为 `2.0`。

## 5. 有界离散网格容量搜索

- **禁用二分查找**：由于最低佣金摊薄与整手取整，`passed(scale)` 对规模倍数并不保证单调（小规模可能因最低佣金推高费用率而失败，放大后反而通过）。引擎对网格点 `[min_scale, ..., max_scale]` 全量穷举并记录 `non_monotonic_detected`。
- **缩放规则（`floor_share`）**：对每只股票 $\text{new\_total} = \lfloor \text{total} \cdot m \rfloor$，$\text{new\_sellable} = \lfloor \text{sellable} \cdot m \rfloor$，$\text{new\_locked} = \text{new\_total} - \text{new\_sellable}$。
- **通过判定**：期末残仓占比 $\le \text{max\_residual\_pct}$，且存在成交且成交费用率（bps of `gross_traded_value`）$\le \text{max\_cost\_bps}$。
- `NO_MARKET_DATA` 表示无匹配行情，`ALL_FAILED` 表示网格全败，`HIT_UPPER_BOUND` 表示最大的网格点通过所有情景，更大规模尚待测试，`OK_FOUND` 表示已在网格内确定最大可行倍数。网格按设定步长列点，最后一个点可能低于设定的扫描上限。
- 如果全部网格都未达标，只比较在所有情景中均可计算成交费用率的网格。按超限项数从少到多排序，其次按超限总百分点从低到高，前两项相同选规模较大的网格。残仓差距按初始估值百分比计算，成本差距按毛成交额百分比计算，比较使用未舍入的计算值。报告列出选中网格的超限情景、实际百分比、阈值和百分点差距。零成交或零估值的网格不参与这项排序，原容量判定保持以全部情景联合通过为准。

## 6. 安全边界与资源限额

| 检查项 | 限制 / 行为 |
|---|---|
| HTTP JSON / CSV 体积 | 均限制 `<= 2 MB`（超限返回 HTTP `413` / 校验错误） |
| 网络绑定 | 仅允许回环地址 `127.0.0.1` / `localhost` / `::1`，拒绝非回环绑定 |
| 持仓 / 行情行数 | 持仓 `<= 500` 只；行情 `<= 50,000` 行；期限 `1..250` 日；情景 `<= 16`；网格点 `<= 200` |
| 数值上下限与精度 | `0 < ref_price <= 1,000,000.00` 且至分（2 位小数）；`total_shares <= 10^10`；`ref_volume <= 10^11`；`lot_size <= 10^6` |
| 运行前计算量上限 | `total_work = 股票数 × 期限 × 情景数 × 网格点 <= 200,000`，超限在仿真前直接拒绝 |
| 日历与缺数据 | `trade_date` / `unlock_day` 须通过 `datetime.date.fromisoformat` 真实公历日校验；缺行情在 `missing_data_report`、`warnings` 与 `ledger` 中显式报告 |
| CSV 导出与响应安全 | 导出单元防公式注入（`= + - @ \t \r` 前置单引号）；HTTP 统一 `X-Content-Type-Options: nosniff` 且不泄露堆栈 |
