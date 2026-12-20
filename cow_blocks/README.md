# 小牛量化积木 (`cow_blocks`)

课程期末作业。首版界面与计算程序由 Gemini Neon 编写。Carbon 以首次使用者的视角走查，Neon 给出功能回归用例，Codex 负责修正、独立复算及 Edge 操作验收。[三轮走查记录](ITERATION.md) · [首版验证记录](verification.json)

内置合成组合使用 8 个交易日、10% 参与率、5% 残仓和 2% 成本约束。在 0.25 至 3.00 倍的 12 个网格点中，联合上限为 1.00 倍，对应 271 万元估值。基准情景第 6 日清仓，流动性减半情景第 8 日残仓 11.30 万元。参数解析使用本地规则，外部模型调用为 0。

纯 Python 标准库实现的**组合容量与退出压力测试积木式工作台**：零外部依赖、确定性核算、人民币元（分位 `0.01`）精确估值与现金守恒。核心算法与不变量详见 [ENGINE.md](ENGINE.md)。

## 适用人群与定位

- **课堂量化入门**：无需配置数据库或复杂回测框架，用可视化积木直观理解整手约束、参与率上限、锁定期解锁、最低佣金、冲击成本与情景隔离。
- **组合研究员 / 风控分析师**：导入单张长表 CSV 即可在本地快速完成四情景退出压力测试与离散规模网格容量估算，并导出可复算凭证。

## 原创设计与工程增量

- **原创小牛与积木交互**：将组合参数拆分为可组合积木（组合、期限、参与率、费用、情景），搭配小牛工作台反馈与**旧结果锁定机制**（参数改动后锁定旧结果并提示重跑，避免把旧图表误当新结论）。
- **本地规则解析（零模型 token）**：自然语言参数草稿（`POST /api/parse`）完全由本地中英文确定性规则解析完成，**不调用外部大模型 API，实际消耗 0 模型 token**；解析结果仅生成草稿，须用户确认后才应用到积木。
- **确定性工程增量**：人民币分位 `Decimal` 精确核算；严格区分留空行情 / 零成交量 / 禁止卖出三态；离散网格穷举规模倍数（不假设单调性）；Web 与 CLI 共用 `run_workbench` 同一复算入口；仅回环绑定、有界并发与严格 HTTP/CSV 边界校验。
- **价值验证**：工作台把四情景计算、逐日台账和复算输入放在一次操作中。已在合成样例上验证流程与对账，真实用户工时、付费意愿与实盘成交仍待实测。

## 现场 3 步演示

1. **跑一次示例**。启动服务后运行默认积木，以四只证券、八个交易日的合成数据查看基准、流动性下降、受限卖出和费用上升四种情景。也可以从页面下载 CSV 模板，填写后导入。
2. **改参数再跑**。修改退出天数或参与率，然后点击「按新参数重跑」。超过已有行情日期时，页面会列出缺失行情单元。网格全部未达标时，页面给出可比较网格中最接近阈值的一个，并列出各项差距。
3. **导出并复算**。从页面导出 JSON，再通过「打开方案或结果」恢复本次持仓与积木并重跑，也可以用下方 CLI 命令直接复算同一个文件。

## 快速开始（请从仓库根目录启动）

以下命令均需在**仓库根目录**执行：

### 1. 启动本地工作台（仅回环绑定，不暴露局域网/公网）

```bash
python -m cow_blocks.server --host 127.0.0.1 --port 8765
# 浏览器打开 http://127.0.0.1:8765/
```

> 若默认端口 `8765` 已被占用，可改用其他本机端口（例如 `8796`）：
> ```bash
> python -m cow_blocks.server --host 127.0.0.1 --port 8796
> ```

### 2. CLI 复算（与 `POST /api/run` 共用 `run_workbench`）

```bash
python -m cow_blocks.server --demo
python -m cow_blocks.server --input cow_blocks/sample.csv --json
python -m cow_blocks.server --input my_portfolio.csv --blocks my_blocks.json --json
python -m cow_blocks.server --replay xiaoniu-quant-result.json --json
```

### 3. 运行单元测试

```bash
python -B -m unittest cow_blocks.test_cow_blocks -v
```

---

## 文件结构与技术参考

| 文件 | 职责 |
|---|---|
| `engine.py` | 不可变数据模型、安全 CSV 解析、积木编译器、隔离情景仿真与离散网格穷举 |
| `server.py` | 回环有界并发 HTTP 服务、积木适配器、单一长表校验、本地规则解析与 CLI 入口 |
| `index.html` | 小牛工作台前端页面（由 `GET /` 与 `GET /index.html` 提供） |
| `sample.csv` | 4 只股票 × 8 交易日内置合成样例（含前导零、解锁、零量、禁卖、留空行情） |
| `test_cow_blocks.py` | 手算逐分核验、边界与安全校验、三态行情、规则解析与 HTTP/CLI 一致性测试 |
| [ENGINE.md](ENGINE.md) | 核心算法公式、守恒不变量、适配器映射、容量搜索与安全上限说明 |

### HTTP 接口摘要

所有金额单位均为**人民币元（CNY，精确至分）**；`POST` 请求须声明 `Content-Type: application/json` 与合法 `Content-Length`（上限 2 MB，读超时 15 秒，计算任务串行有界并发）。错误统一返回 `{"error": "...", ...}` 与规范状态码（`400`、`404`、`408`、`411`、`413`、`415`、`500`）。

- `GET /`、`GET /index.html`：工作台前端页面。
- `GET /api/sample`、`GET /sample.csv`：内置示例长表 CSV。
- `POST /api/parse`：输入 `{"text": "十天，参与率百分之十二点五"}` -> 返回 `{"days": 10, "pct": 12.5}`（纯本地规则，0 token；非法或负值返回空草稿 `{}`）。
- `POST /api/run` 接受持仓 CSV 字符串或 `null` 和积木列表。响应包括情景汇总、曲线、容量、账本、复算输入、数据提示和评价条件。`null` 使用内置示例，空白 CSV 返回校验错误。

### 单一长表 CSV 约定

列名：`trade_date,symbol,name,total_shares,initial_sellable_shares,unlock_day,ref_price,ref_volume,tradable,note`（`ref_volume` 可用 `market_volume` 替代，`trade_date` 与 `day_index` 至少提供其一）。

- **表头与主键校验**：拒绝重复表头、缺少成交量列、重复 `(symbol, 交易日)`（含留空行情行）以及 `trade_date` 与 `day_index` 映射不一致，并按原输入行号报错。
- **前导零与元数据**。`symbol` 严格按字符串保留前导零。同股跨行持仓元数据冲突时会报错。只提供 `day_index` 也可运行，输出用 `D01`、`D02` 等标签。省略初始可卖股数时用总持仓减去明确填写的锁定股数。
- **三态行情**：`ref_volume` 留空且未禁卖 -> `MISSING_MARKET_DATA`；`ref_volume=0, tradable=1` -> `ZERO_MARKET_VOLUME`；`tradable=0` -> `SELL_RESTRICTED`。
- **数值与规模限额**：日期须为真实公历日；`ref_price` 精确至人民币分（`0 < ref_price <= 1,000,000.00`）；运行前检查 `total_work <= 200,000`。

> 免责声明：本工具基于固定参考价与假设流动性做压力测试估算，仅供教学、风控与容量研究参考，不构成投资建议，亦不代表真实市场成交。
