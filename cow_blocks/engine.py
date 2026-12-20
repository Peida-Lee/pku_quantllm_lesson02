"""小牛量化积木 — 确定性组合容量与退出压力测试内核及积木编译器。

设计原则：
1. 纯函数、不可变数据模型、无全局可变状态，保证并发与重复运行严格确定性。
2. 金额与价格统一采用 Decimal（元为单位，成交金额/费用/净回款按分 0.01 ROUND_HALF_UP 舍入），
   股数统一采用整数 int（向下取整 ROUND_DOWN 计算成交上限与整手）。
3. 严格区分：初始可卖 vs 未解锁持仓（按交易日序解锁）、零市场量 vs 缺市场数据 vs 禁止卖出。
4. 情景严格隔离：基准、流动性下降、受限卖出、费用上升等情景均基于初始快照独立仿真，绝不继承残仓。
5. 有界离散网格穷举规模倍数，严禁二分假设单调性，自动检测并标记非单调区间与边界状态。
6. 安全 CSV 解析（保留证券代码前导零、逐行诊断全部错误、限制规模）与防公式注入导出。
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量与安全限额
# ---------------------------------------------------------------------------

CENT = Decimal("0.01")
BPS_DIVISOR = Decimal("10000")
PCT_DIVISOR = Decimal("100")
ZERO = Decimal("0")
ONE = Decimal("1")

MAX_CSV_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_HOLDINGS_ROWS = 500
MAX_MARKET_ROWS = 50000
MAX_HORIZON_DAYS = 250
MAX_GRID_POINTS = 200
MAX_SCENARIOS = 16
MAX_REPORTED_ERRORS = 50
MAX_SHARES = 10_000_000_000          # 单只证券持仓上限（100 亿股）
MAX_REF_VOLUME = 100_000_000_000     # 单日参考成交量上限（1000 亿股）
MAX_LOT_SIZE = 1_000_000             # 整手单位上限
MAX_REF_PRICE = Decimal("1000000.00")  # 单股参考价上限（100 万元/股，精确至分）
MAX_TOTAL_WORK = 200_000             # 股票数 × 期限 × 情景数 × 网格点 运行前工作量上限

VALID_SELL_ORDERS = ("symbol_asc", "value_desc", "illiquid_first")
VALID_IMPACT_MODELS = ("linear", "sqrt")

# CSV 公式注入危险首字符（OWASP 建议）
FORMULA_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# 控制字符检测（不含常见换行/制表）
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REASON_LABELS_ZH: Dict[str, str] = {
    "COMPLETED": "已清仓完成",
    "TRADED_FULL": "当日清仓完成",
    "LOCKED_INVENTORY": "未到解锁日（库存锁定）",
    "MISSING_MARKET_DATA": "缺少当日市场行情数据",
    "SELL_RESTRICTED": "基础行情禁止卖出（停牌/跌停受限）",
    "SCENARIO_RESTRICTED": "压力情景禁止卖出",
    "ZERO_MARKET_VOLUME": "有效市场成交量为零",
    "PARTICIPATION_CAP_BELOW_LOT": "参与上限不足一手且非最终清仓零股",
    "PARTIAL_PARTICIPATION_CAP": "受单日参与率/流动性上限约束部分成交",
    "PARTIAL_LOCKED_REMAINING": "当日可卖部分已清，余仓尚未解锁",
    "PARTIAL_LOT_REMAINDER": "受严格整手规则限制，剩余零股无法卖出",
    "NO_LIQUIDATION_CAPACITY": "当日无可执行卖出额度",
}


# ---------------------------------------------------------------------------
# Decimal 与安全工具函数
# ---------------------------------------------------------------------------

def q_cent(value: Decimal) -> Decimal:
    """按人民币分（0.01 元）四舍五入（ROUND_HALF_UP）。"""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def is_valid_iso_date(text: str) -> bool:
    """校验 YYYY-MM-DD 格式且为真实存在的公历日历日。"""
    if not DATE_ISO_RE.match(text):
        return False
    try:
        dt.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def q_4(value: Decimal) -> Decimal:
    """保留 4 位小数（用于比率、价格或 bps 展示）。"""
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def floor_int(value: Decimal) -> int:
    """将非负 Decimal 严格向下取整为 int。"""
    if value <= ZERO:
        return 0
    return int(value.to_integral_value(rounding=ROUND_DOWN))


def parse_decimal(raw: Any, field_name: str = "") -> Decimal:
    """将字符串或数字严格解析为有限 Decimal。"""
    if isinstance(raw, bool):
        raise ValueError(f"{field_name}不能为布尔值")
    if isinstance(raw, Decimal):
        d = raw
    else:
        text = str(raw).strip()
        if not text:
            raise ValueError(f"{field_name}不能为空")
        try:
            d = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name}不是有效数值: {text!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{field_name}必须为有限数值")
    return d


def parse_int_strict(raw: Any, field_name: str = "") -> int:
    """严格解析整数（拒绝小数、科学计数法浮点或布尔值）。"""
    if isinstance(raw, bool):
        raise ValueError(f"{field_name}不能为布尔值")
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not text:
        raise ValueError(f"{field_name}不能为空")
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError(f"{field_name}必须为整数: {text!r}")
    return int(text)


def parse_bool_flag(raw: Any, field_name: str = "") -> bool:
    """解析布尔标记（支持 1/0, true/false, yes/no, Y/N, 是/否）。"""
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "t", "yes", "y", "是", "可卖"):
        return True
    if text in ("0", "false", "f", "no", "n", "否", "禁止", "禁卖"):
        return False
    raise ValueError(f"{field_name}布尔值无效（应为 1/0 或 true/false）: {raw!r}")


def sanitize_text(raw: Any, max_len: int = 120) -> str:
    """清理控制字符并截断长度，保持前导零与原始可读文本。"""
    text = "" if raw is None else str(raw).strip()
    text = CONTROL_CHAR_RE.sub("", text)
    if len(text) > max_len:
        text = text[:max_len]
    return text


def neutralize_csv_cell(value: Any, *, numeric: bool = False) -> str:
    """防 CSV 公式注入转义。

    对非数值文本单元格，若以 =, +, -, @, \\t, \\r 开头，则前置单引号 '。
    对数值单元格，仅允许纯数字/正负号/小数点输出，拒绝公式串。
    """
    if value is None:
        return ""
    text = str(value)
    if numeric:
        return text
    if text and text[0] in FORMULA_DANGEROUS_PREFIXES:
        return "'" + text
    return text


def format_decimal_str(value: Optional[Decimal], places: int = 2) -> Optional[str]:
    """将 Decimal 格式化为定点字符串，避免科学计数法。"""
    if value is None:
        return None
    quant = Decimal("1") if places == 0 else Decimal("1." + "0" * places)
    return str(value.quantize(quant, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# 核心不可变数据模型
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ValidationIssue:
    """结构化校验错误或冲突报告。"""
    source: str          # "holdings_csv" | "market_csv" | "blocks" | "config"
    code: str            # 机器可读错误码
    message: str         # 中文错误说明
    line: Optional[int] = None
    column: Optional[str] = None
    block_id: Optional[str] = None
    slot_index: Optional[int] = None
    field: Optional[str] = None
    severity: str = "error"  # "error" | "warning"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "code": self.code,
            "message": self.message,
            "line": self.line,
            "column": self.column,
            "block_id": self.block_id,
            "slot_index": self.slot_index,
            "field": self.field,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class Holding:
    """单只证券的初始持仓与解锁结构（严格保留证券代码前导零）。"""
    symbol: str
    name: str
    total_shares: int
    initial_sellable_shares: int
    locked_shares: int
    unlock_day: Optional[int]      # 1-indexed 交易日序号；None 表示无未解锁股
    unlock_date: Optional[str]     # 若原始输入使用日期，则保留对应日期串
    ref_price: Decimal             # 固定参考估值价格（元/股）
    lot_size: int = 100            # 整手单位（股/手）

    @property
    def initial_value(self) -> Decimal:
        return q_cent(Decimal(self.total_shares) * self.ref_price)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "total_shares": self.total_shares,
            "initial_sellable_shares": self.initial_sellable_shares,
            "locked_shares": self.locked_shares,
            "unlock_day": self.unlock_day,
            "unlock_date": self.unlock_date,
            "ref_price": str(self.ref_price),
            "lot_size": self.lot_size,
            "initial_value": format_decimal_str(self.initial_value, 2),
        }


@dataclass(frozen=True)
class MarketDayBar:
    """单只证券在某一交易日的固定参考流动性与可卖状态。"""
    day_index: int                 # 1-indexed 交易日序号
    trade_date: str                # YYYY-MM-DD 或 D01 显式交易日标签
    symbol: str                    # 严格保留前导零
    ref_volume: int                # 当日固定参考市场成交量（股）
    tradable: bool                 # 当日基础行情是否允许卖出
    restriction_note: str = ""     # 可选说明（如停牌、跌停）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day_index": self.day_index,
            "trade_date": self.trade_date,
            "symbol": self.symbol,
            "ref_volume": self.ref_volume,
            "tradable": self.tradable,
            "restriction_note": self.restriction_note,
        }


@dataclass(frozen=True)
class FeeSchedule:
    """费用与冲击成本参数（均带显式单位）。"""
    commission_bps: Decimal = Decimal("3.0")        # 佣金率 (bps)
    min_commission_cny: Decimal = Decimal("5.00")   # 单笔最低佣金 (元)
    stamp_duty_bps: Decimal = Decimal("5.0")        # 卖出印花税与过户费 (bps)
    slippage_bps: Decimal = Decimal("5.0")          # 固定价差滑点 (bps)
    impact_coeff_bps: Decimal = Decimal("100.0")    # 冲击系数 (bps @ 100% 参与率)
    impact_model: str = "linear"                    # "linear" | "sqrt"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "commission_bps": str(self.commission_bps),
            "min_commission_cny": format_decimal_str(self.min_commission_cny, 2),
            "stamp_duty_bps": str(self.stamp_duty_bps),
            "slippage_bps": str(self.slippage_bps),
            "impact_coeff_bps": str(self.impact_coeff_bps),
            "impact_model": self.impact_model,
        }


@dataclass(frozen=True)
class ScenarioSpec:
    """单个压力测试情景配置（各情景严格隔离运行）。"""
    scenario_id: str
    label: str
    kind: str = "custom"  # "baseline" | "liquidity_drop" | "restricted_sell" | "fee_spike" | "custom"
    enabled: bool = True
    liquidity_multiplier: Decimal = Decimal("1.0")
    participation_multiplier: Decimal = Decimal("1.0")
    commission_multiplier: Decimal = Decimal("1.0")
    min_commission_multiplier: Decimal = Decimal("1.0")
    stamp_duty_multiplier: Decimal = Decimal("1.0")
    slippage_multiplier: Decimal = Decimal("1.0")
    impact_multiplier: Decimal = Decimal("1.0")
    restricted_days: Tuple[int, ...] = ()
    restricted_symbols: Tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "label": self.label,
            "kind": self.kind,
            "enabled": self.enabled,
            "liquidity_multiplier": str(self.liquidity_multiplier),
            "participation_multiplier": str(self.participation_multiplier),
            "commission_multiplier": str(self.commission_multiplier),
            "min_commission_multiplier": str(self.min_commission_multiplier),
            "stamp_duty_multiplier": str(self.stamp_duty_multiplier),
            "slippage_multiplier": str(self.slippage_multiplier),
            "impact_multiplier": str(self.impact_multiplier),
            "restricted_days": list(self.restricted_days),
            "restricted_symbols": list(self.restricted_symbols),
            "description": self.description,
        }


@dataclass(frozen=True)
class CapacityGridConfig:
    """有界离散规模网格与约束阈值配置。"""
    max_residual_pct: Decimal = Decimal("5.0")      # 期末残仓上限 (% of initial value)
    max_cost_bps: Decimal = Decimal("50.0")         # 总执行成本上限 (bps of gross traded value)
    min_scale: Decimal = Decimal("0.25")            # 网格下限倍数
    max_scale: Decimal = Decimal("3.00")            # 网格上限倍数
    step_scale: Decimal = Decimal("0.25")           # 离散步长倍数
    scaling_rule: str = "floor_share"               # 整股向下取整缩放规则

    def grid_scales(self) -> List[Decimal]:
        scales: List[Decimal] = []
        idx = 0
        while idx < MAX_GRID_POINTS:
            val = self.min_scale + self.step_scale * Decimal(idx)
            if val > self.max_scale:
                break
            scales.append(val)
            idx += 1
        return scales

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_residual_pct": str(self.max_residual_pct),
            "max_cost_bps": str(self.max_cost_bps),
            "min_scale": str(self.min_scale),
            "max_scale": str(self.max_scale),
            "step_scale": str(self.step_scale),
            "scaling_rule": self.scaling_rule,
            "grid_points": [str(s) for s in self.grid_scales()],
        }


@dataclass(frozen=True)
class EngineConfig:
    """由积木编排编译得到的规范化引擎配置。"""
    horizon_days: int
    max_participation_pct: Decimal
    sell_order: str
    enforce_lot_size: bool
    allow_final_odd_lot: bool
    fee_schedule: FeeSchedule
    capacity_grid: CapacityGridConfig
    scenarios: Tuple[ScenarioSpec, ...]
    dataset_source: str = "default_demo"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset_source": self.dataset_source,
            "horizon_days": self.horizon_days,
            "max_participation_pct": str(self.max_participation_pct),
            "sell_order": self.sell_order,
            "enforce_lot_size": self.enforce_lot_size,
            "allow_final_odd_lot": self.allow_final_odd_lot,
            "fee_schedule": self.fee_schedule.to_dict(),
            "capacity_grid": self.capacity_grid.to_dict(),
            "scenarios": [s.to_dict() for s in self.scenarios],
        }


@dataclass(frozen=True)
class ParsedMarketSchedule:
    """解析后的市场流动性排程表。"""
    bars: Dict[Tuple[int, str], MarketDayBar]       # (day_index, symbol) -> bar
    day_dates: Dict[int, str]                       # day_index -> trade_date
    date_to_day: Dict[str, int]                     # trade_date -> day_index
    max_day_index: int


# ---------------------------------------------------------------------------
# 安全 CSV 解析（先解析行情日历，再结合日历解析持仓，支持日期与交易日序解锁）
# ---------------------------------------------------------------------------

def _check_csv_size(csv_text: str, source: str) -> Optional[ValidationIssue]:
    if not isinstance(csv_text, str):
        return ValidationIssue(source=source, code="INVALID_TYPE", message="CSV 输入必须为文本字符串")
    encoded_len = len(csv_text.encode("utf-8", errors="replace"))
    if encoded_len > MAX_CSV_BYTES:
        return ValidationIssue(
            source=source,
            code="CSV_TOO_LARGE",
            message=f"CSV 文件大小 ({encoded_len} 字节) 超过上限 {MAX_CSV_BYTES} 字节",
        )
    if not csv_text.strip():
        return ValidationIssue(source=source, code="CSV_EMPTY", message="CSV 内容为空")
    return None


def _normalize_header(headers: Sequence[str]) -> List[str]:
    return [sanitize_text(h).lstrip("\ufeff").strip().lower() for h in headers]


def parse_market_csv(csv_text: str) -> Tuple[Optional[ParsedMarketSchedule], List[ValidationIssue]]:
    """安全解析市场流动性与可卖状态 CSV。

    支持字段：
    - trade_date (YYYY-MM-DD，可选；若无 day_index 则必填，按日期升序映射为交易日 1..T)
    - day_index (正整数 1..T，可选；若无 trade_date 则必填)
    - symbol (必填，保留前导零字符串)
    - ref_volume 或 market_volume (必填，非负整数股数)
    - tradable (可选，默认 1/true；支持 1/0, true/false, 是/否)
    - restriction_note (可选，受限说明纯文本)
    """
    issues: List[ValidationIssue] = []
    size_issue = _check_csv_size(csv_text, "market_csv")
    if size_issue:
        return None, [size_issue]

    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    try:
        raw_header = next(reader)
    except StopIteration:
        return None, [ValidationIssue(source="market_csv", code="CSV_EMPTY", message="行情 CSV 缺少表头")]

    headers = _normalize_header(raw_header)
    header_map = {name: idx for idx, name in enumerate(headers)}

    has_date = "trade_date" in header_map
    has_day = "day_index" in header_map
    vol_col = "ref_volume" if "ref_volume" in header_map else (
        "market_volume" if "market_volume" in header_map else None
    )

    if not has_date and not has_day:
        issues.append(ValidationIssue(
            source="market_csv",
            code="MISSING_TIME_COLUMN",
            column="trade_date/day_index",
            line=1,
            message="行情 CSV 必须包含 trade_date 或 day_index 列",
        ))
    if "symbol" not in header_map:
        issues.append(ValidationIssue(
            source="market_csv",
            code="MISSING_COLUMN",
            column="symbol",
            line=1,
            message="行情 CSV 缺少必填列 symbol",
        ))
    if vol_col is None:
        issues.append(ValidationIssue(
            source="market_csv",
            code="MISSING_COLUMN",
            column="ref_volume",
            line=1,
            message="行情 CSV 缺少必填列 ref_volume（或 market_volume）",
        ))
    if issues:
        return None, issues

    # 先收集原始行以验证并构建交易日序列
    raw_rows: List[Tuple[int, Optional[int], Optional[str], str, int, bool, str]] = []
    row_count = 0

    for line_no, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue
        row_count += 1
        if row_count > MAX_MARKET_ROWS:
            issues.append(ValidationIssue(
                source="market_csv",
                code="TOO_MANY_ROWS",
                line=line_no,
                message=f"行情 CSV 行数超过上限 {MAX_MARKET_ROWS}",
            ))
            break

        def get_cell(col: str) -> str:
            idx = header_map.get(col)
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        row_ok = True
        sym_raw = get_cell("symbol")
        if CONTROL_CHAR_RE.search(sym_raw):
            issues.append(ValidationIssue(
                source="market_csv",
                code="INVALID_CONTROL_CHAR",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行 symbol 包含非法控制字符",
            ))
            row_ok = False
        symbol = sanitize_text(sym_raw, max_len=32)
        if not symbol:
            issues.append(ValidationIssue(
                source="market_csv",
                code="EMPTY_SYMBOL",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行 symbol 不能为空",
            ))
            row_ok = False

        day_idx: Optional[int] = None
        if has_day:
            day_text = get_cell("day_index")
            if day_text:
                try:
                    day_idx = parse_int_strict(day_text, "day_index")
                    if day_idx < 1 or day_idx > MAX_HORIZON_DAYS * 4:
                        issues.append(ValidationIssue(
                            source="market_csv",
                            code="OUT_OF_RANGE",
                            line=line_no,
                            column="day_index",
                            message=f"第 {line_no} 行 day_index={day_idx} 超出允许范围 (1..{MAX_HORIZON_DAYS * 4})",
                        ))
                        row_ok = False
                except ValueError as exc:
                    issues.append(ValidationIssue(
                        source="market_csv",
                        code="INVALID_INT",
                        line=line_no,
                        column="day_index",
                        message=f"第 {line_no} 行 {exc}",
                    ))
                    row_ok = False
            elif not has_date:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="MISSING_VALUE",
                    line=line_no,
                    column="day_index",
                    message=f"第 {line_no} 行 day_index 不能为空",
                ))
                row_ok = False

        trade_date: Optional[str] = None
        if has_date:
            date_text = sanitize_text(get_cell("trade_date"), max_len=32)
            if date_text:
                if not is_valid_iso_date(date_text):
                    issues.append(ValidationIssue(
                        source="market_csv",
                        code="INVALID_DATE",
                        line=line_no,
                        column="trade_date",
                        message=f"第 {line_no} 行 trade_date={date_text!r} 必须为真实日历日 YYYY-MM-DD",
                    ))
                    row_ok = False
                else:
                    trade_date = date_text
            elif day_idx is None:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="MISSING_VALUE",
                    line=line_no,
                    column="trade_date",
                    message=f"第 {line_no} 行 trade_date 与 day_index 不能同时为空",
                ))
                row_ok = False

        vol_val = 0
        vol_text = get_cell(vol_col)
        try:
            vol_val = parse_int_strict(vol_text, vol_col)
            if vol_val < 0:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="NEGATIVE_VOLUME",
                    line=line_no,
                    column=vol_col,
                    message=f"第 {line_no} 行 {vol_col}={vol_val} 不能为负数",
                ))
                row_ok = False
            elif vol_val > MAX_REF_VOLUME:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="VOLUME_OUT_OF_RANGE",
                    line=line_no,
                    column=vol_col,
                    message=f"第 {line_no} 行 {vol_col}={vol_val} 超过上限 {MAX_REF_VOLUME}",
                ))
                row_ok = False
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="market_csv",
                code="INVALID_INT",
                line=line_no,
                column=vol_col,
                message=f"第 {line_no} 行 {exc}",
            ))
            row_ok = False

        tradable_val = True
        if "tradable" in header_map:
            t_text = get_cell("tradable")
            if t_text:
                try:
                    tradable_val = parse_bool_flag(t_text, "tradable")
                except ValueError as exc:
                    issues.append(ValidationIssue(
                        source="market_csv",
                        code="INVALID_BOOL",
                        line=line_no,
                        column="tradable",
                        message=f"第 {line_no} 行 {exc}",
                    ))
                    row_ok = False

        note = sanitize_text(get_cell("restriction_note"), max_len=80) if "restriction_note" in header_map else ""

        if row_ok:
            raw_rows.append((line_no, day_idx, trade_date, symbol, vol_val, tradable_val, note))

        if len(issues) >= MAX_REPORTED_ERRORS:
            break

    if not raw_rows and not issues:
        issues.append(ValidationIssue(
            source="market_csv",
            code="NO_DATA_ROWS",
            message="行情 CSV 不包含有效数据行",
        ))

    if issues:
        return None, issues

    # 建立 day_index <-> trade_date 双向一致性映射
    day_dates: Dict[int, str] = {}
    date_to_day: Dict[str, int] = {}

    if all(r[1] is None for r in raw_rows):
        # 纯日期模式：按唯一日期升序编排 day_index = 1..T
        unique_dates = sorted({r[2] for r in raw_rows if r[2] is not None})
        for idx, dt in enumerate(unique_dates, start=1):
            day_dates[idx] = dt
            date_to_day[dt] = idx
    else:
        for line_no, d_idx, dt, _, _, _, _ in raw_rows:
            if d_idx is None:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="INCONSISTENT_DAY_INDEX",
                    line=line_no,
                    column="day_index",
                    message=f"第 {line_no} 行缺少 day_index（同一文件中不能混用缺失的 day_index）",
                ))
                continue
            label = dt if dt else f"D{d_idx:02d}"
            if d_idx in day_dates and day_dates[d_idx] != label:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="DAY_DATE_CONFLICT",
                    line=line_no,
                    column="trade_date",
                    message=f"第 {line_no} 行 day_index={d_idx} 对应多个日期 ({day_dates[d_idx]} vs {label})",
                ))
            else:
                day_dates[d_idx] = label
            if dt:
                if dt in date_to_day and date_to_day[dt] != d_idx:
                    issues.append(ValidationIssue(
                        source="market_csv",
                        code="DATE_DAY_CONFLICT",
                        line=line_no,
                        column="day_index",
                        message=f"第 {line_no} 行 trade_date={dt} 对应多个 day_index ({date_to_day[dt]} vs {d_idx})",
                    ))
                else:
                    date_to_day[dt] = d_idx

        # 校验日期随 day_index 严格递增（当所有日期均为 YYYY-MM-DD 时）
        iso_pairs = sorted((d, dt) for d, dt in day_dates.items() if DATE_ISO_RE.match(dt))
        for prev, curr in zip(iso_pairs, iso_pairs[1:]):
            if curr[1] <= prev[1]:
                issues.append(ValidationIssue(
                    source="market_csv",
                    code="NON_INCREASING_DATES",
                    column="trade_date",
                    message=f"交易日日期未严格递增：day {prev[0]} ({prev[1]}) -> day {curr[0]} ({curr[1]})",
                ))
                break

    if issues:
        return None, issues

    bars: Dict[Tuple[int, str], MarketDayBar] = {}
    for line_no, d_idx, dt, symbol, vol_val, tradable_val, note in raw_rows:
        resolved_day = d_idx if d_idx is not None else date_to_day[dt]  # type: ignore[index]
        resolved_date = day_dates[resolved_day]
        key = (resolved_day, symbol)
        if key in bars:
            issues.append(ValidationIssue(
                source="market_csv",
                code="DUPLICATE_MARKET_KEY",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行存在重复行情记录：day_index={resolved_day} ({resolved_date}), symbol={symbol}",
            ))
            if len(issues) >= MAX_REPORTED_ERRORS:
                break
            continue
        bars[key] = MarketDayBar(
            day_index=resolved_day,
            trade_date=resolved_date,
            symbol=symbol,
            ref_volume=vol_val,
            tradable=tradable_val,
            restriction_note=note,
        )

    if issues:
        return None, issues

    max_day = max(day_dates.keys()) if day_dates else 0
    return ParsedMarketSchedule(
        bars=bars,
        day_dates=day_dates,
        date_to_day=date_to_day,
        max_day_index=max_day,
    ), []


def parse_holdings_csv(
    csv_text: str,
    market_schedule: Optional[ParsedMarketSchedule] = None,
) -> Tuple[Optional[List[Holding]], List[ValidationIssue]]:
    """安全解析组合持仓 CSV，严格保留证券代码前导零并逐行报全部错误。

    字段定义：
    - symbol (必填，字符串，保留前导零，组合内不可重复)
    - name (可选，证券名称，默认等于 symbol)
    - total_shares (必填，正整数股数 > 0)
    - initial_sellable_shares (必填，非负整数，<= total_shares)
    - locked_shares (可选；若提供则必须满足 initial_sellable_shares + locked_shares == total_shares)
    - unlock_day (若存在未解锁股则必填；支持 1-indexed 整数交易日或 YYYY-MM-DD 日期)
    - ref_price (必填，正数 Decimal，单位：元/股)
    - lot_size (可选，正整数，默认 100 股/手)
    """
    issues: List[ValidationIssue] = []
    size_issue = _check_csv_size(csv_text, "holdings_csv")
    if size_issue:
        return None, [size_issue]

    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    try:
        raw_header = next(reader)
    except StopIteration:
        return None, [ValidationIssue(source="holdings_csv", code="CSV_EMPTY", message="持仓 CSV 缺少表头")]

    headers = _normalize_header(raw_header)
    header_map = {name: idx for idx, name in enumerate(headers)}

    required_cols = ("symbol", "total_shares", "initial_sellable_shares", "ref_price")
    for col in required_cols:
        if col not in header_map:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="MISSING_COLUMN",
                column=col,
                line=1,
                message=f"持仓 CSV 缺少必填列 {col}",
            ))
    if issues:
        return None, issues

    holdings: List[Holding] = []
    seen_symbols: Dict[str, int] = {}
    row_count = 0

    for line_no, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue
        row_count += 1
        if row_count > MAX_HOLDINGS_ROWS:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="TOO_MANY_ROWS",
                line=line_no,
                message=f"持仓 CSV 证券数超过上限 {MAX_HOLDINGS_ROWS}",
            ))
            break

        def get_cell(col: str) -> str:
            idx = header_map.get(col)
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        row_ok = True

        sym_raw = get_cell("symbol")
        if CONTROL_CHAR_RE.search(sym_raw):
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="INVALID_CONTROL_CHAR",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行 symbol 包含非法控制字符",
            ))
            row_ok = False
        symbol = sanitize_text(sym_raw, max_len=32)
        if not symbol:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="EMPTY_SYMBOL",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行 symbol 不能为空",
            ))
            row_ok = False
        elif symbol in seen_symbols:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="DUPLICATE_SYMBOL",
                line=line_no,
                column="symbol",
                message=f"第 {line_no} 行证券代码 {symbol} 与第 {seen_symbols[symbol]} 行重复",
            ))
            row_ok = False
        else:
            seen_symbols[symbol] = line_no

        name = sanitize_text(get_cell("name"), max_len=64) if "name" in header_map else ""
        if not name:
            name = symbol

        total_shares = 0
        try:
            total_shares = parse_int_strict(get_cell("total_shares"), "total_shares")
            if total_shares <= 0:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="NON_POSITIVE_SHARES",
                    line=line_no,
                    column="total_shares",
                    message=f"第 {line_no} 行 total_shares={total_shares} 必须大于 0",
                ))
                row_ok = False
            elif total_shares > MAX_SHARES:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="SHARES_OUT_OF_RANGE",
                    line=line_no,
                    column="total_shares",
                    message=f"第 {line_no} 行 total_shares={total_shares} 超过上限 {MAX_SHARES}",
                ))
                row_ok = False
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="INVALID_INT",
                line=line_no,
                column="total_shares",
                message=f"第 {line_no} 行 {exc}",
            ))
            row_ok = False

        init_sellable = 0
        try:
            init_sellable = parse_int_strict(get_cell("initial_sellable_shares"), "initial_sellable_shares")
            if init_sellable < 0:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="NEGATIVE_SELLABLE",
                    line=line_no,
                    column="initial_sellable_shares",
                    message=f"第 {line_no} 行 initial_sellable_shares={init_sellable} 不能为负数",
                ))
                row_ok = False
            elif total_shares > 0 and init_sellable > total_shares:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="SELLABLE_EXCEEDS_TOTAL",
                    line=line_no,
                    column="initial_sellable_shares",
                    message=f"第 {line_no} 行初始可卖股数 ({init_sellable}) 超过总持仓 ({total_shares})",
                ))
                row_ok = False
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="INVALID_INT",
                line=line_no,
                column="initial_sellable_shares",
                message=f"第 {line_no} 行 {exc}",
            ))
            row_ok = False

        locked_shares = max(0, total_shares - init_sellable) if row_ok else 0
        if "locked_shares" in header_map and get_cell("locked_shares"):
            try:
                explicit_locked = parse_int_strict(get_cell("locked_shares"), "locked_shares")
                if explicit_locked < 0:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="NEGATIVE_LOCKED",
                        line=line_no,
                        column="locked_shares",
                        message=f"第 {line_no} 行 locked_shares={explicit_locked} 不能为负数",
                    ))
                    row_ok = False
                elif row_ok and init_sellable + explicit_locked != total_shares:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="LOCKED_MISMATCH",
                        line=line_no,
                        column="locked_shares",
                        message=(
                            f"第 {line_no} 行 initial_sellable_shares ({init_sellable}) + "
                            f"locked_shares ({explicit_locked}) != total_shares ({total_shares})"
                        ),
                    ))
                    row_ok = False
            except ValueError as exc:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="INVALID_INT",
                    line=line_no,
                    column="locked_shares",
                    message=f"第 {line_no} 行 {exc}",
                ))
                row_ok = False

        unlock_day: Optional[int] = None
        unlock_date: Optional[str] = None
        unlock_raw = ""
        if "unlock_day" in header_map:
            unlock_raw = get_cell("unlock_day")
        elif "unlock_date" in header_map:
            unlock_raw = get_cell("unlock_date")

        if locked_shares > 0:
            if not unlock_raw:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="MISSING_UNLOCK_DAY",
                    line=line_no,
                    column="unlock_day",
                    message=f"第 {line_no} 行存在未解锁持仓 ({locked_shares} 股)，必须提供明确的 unlock_day",
                ))
                row_ok = False
            elif DATE_ISO_RE.match(unlock_raw):
                if not is_valid_iso_date(unlock_raw):
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="INVALID_DATE",
                        line=line_no,
                        column="unlock_day",
                        message=f"第 {line_no} 行 unlock_day={unlock_raw!r} 不是真实日历日",
                    ))
                    row_ok = False
                else:
                    unlock_date = unlock_raw
                    if market_schedule is not None and market_schedule.date_to_day:
                        if unlock_raw in market_schedule.date_to_day:
                            unlock_day = market_schedule.date_to_day[unlock_raw]
                        else:
                            # 按日期位置推断：找到首个 >= unlock_raw 的交易日；若晚于全部交易日则记为 max_day + 1
                            later_days = [
                                d for d, day_str in sorted(market_schedule.day_dates.items())
                                if DATE_ISO_RE.match(day_str) and day_str >= unlock_raw
                            ]
                            unlock_day = later_days[0] if later_days else (market_schedule.max_day_index + 1)
                        if unlock_day < 2:
                            issues.append(ValidationIssue(
                                source="holdings_csv",
                                code="UNLOCK_DAY_TOO_EARLY",
                                line=line_no,
                                column="unlock_day",
                                message=(
                                    f"第 {line_no} 行未解锁股的解锁日期 {unlock_raw} 落在第 1 交易日（或更早），"
                                    "应计入 initial_sellable_shares 或设置 >= 第 2 交易日"
                                ),
                            ))
                            row_ok = False
                    else:
                        issues.append(ValidationIssue(
                            source="holdings_csv",
                            code="UNLOCK_DATE_NO_CALENDAR",
                            line=line_no,
                            column="unlock_day",
                            message=f"第 {line_no} 行使用日期格式 unlock_day={unlock_raw}，但行情表缺少日期日历映射",
                        ))
                        row_ok = False
            else:
                try:
                    unlock_day = parse_int_strict(unlock_raw, "unlock_day")
                    if unlock_day < 2:
                        issues.append(ValidationIssue(
                            source="holdings_csv",
                            code="UNLOCK_DAY_TOO_EARLY",
                            line=line_no,
                            column="unlock_day",
                            message=(
                                f"第 {line_no} 行未解锁股的 unlock_day={unlock_day} 必须 >= 2"
                                "（第 1 日即可卖请直接填入 initial_sellable_shares）"
                            ),
                        ))
                        row_ok = False
                    elif market_schedule is not None and unlock_day in market_schedule.day_dates:
                        unlock_date = market_schedule.day_dates[unlock_day]
                except ValueError as exc:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="INVALID_UNLOCK_DAY",
                        line=line_no,
                        column="unlock_day",
                        message=f"第 {line_no} 行 unlock_day 无效（应为 >=2 整数交易日或 YYYY-MM-DD）: {exc}",
                    ))
                    row_ok = False
        elif unlock_raw:
            # 无锁定股时如果填了 unlock_day，允许填 1 或空；否则仅记录解析但无锁定股需解锁
            if DATE_ISO_RE.match(unlock_raw):
                if not is_valid_iso_date(unlock_raw):
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="INVALID_DATE",
                        line=line_no,
                        column="unlock_day",
                        message=f"第 {line_no} 行 unlock_day={unlock_raw!r} 不是真实日历日",
                    ))
                    row_ok = False
                else:
                    unlock_date = unlock_raw
            else:
                try:
                    val = parse_int_strict(unlock_raw, "unlock_day")
                    if val < 1:
                        issues.append(ValidationIssue(
                            source="holdings_csv",
                            code="INVALID_UNLOCK_DAY",
                            line=line_no,
                            column="unlock_day",
                            message=f"第 {line_no} 行 unlock_day={val} 不能小于 1",
                        ))
                        row_ok = False
                except ValueError as exc:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="INVALID_UNLOCK_DAY",
                        line=line_no,
                        column="unlock_day",
                        message=f"第 {line_no} 行 {exc}",
                    ))
                    row_ok = False

        ref_price = ZERO
        try:
            ref_price = parse_decimal(get_cell("ref_price"), "ref_price")
            if ref_price <= ZERO:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="NON_POSITIVE_PRICE",
                    line=line_no,
                    column="ref_price",
                    message=f"第 {line_no} 行 ref_price={ref_price} 必须大于 0",
                ))
                row_ok = False
            elif ref_price > MAX_REF_PRICE:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="PRICE_OUT_OF_RANGE",
                    line=line_no,
                    column="ref_price",
                    message=f"第 {line_no} 行 ref_price={ref_price} 超过合理上限 {MAX_REF_PRICE} 元",
                ))
                row_ok = False
            elif ref_price != q_cent(ref_price):
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="PRICE_PRECISION_EXCEEDED",
                    line=line_no,
                    column="ref_price",
                    message=f"第 {line_no} 行 ref_price={ref_price} 精度超过两位小数（分 0.01 元），无法保证逐笔与残仓估值守恒",
                ))
                row_ok = False
            else:
                ref_price = q_cent(ref_price)
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="holdings_csv",
                code="INVALID_DECIMAL",
                line=line_no,
                column="ref_price",
                message=f"第 {line_no} 行 {exc}",
            ))
            row_ok = False

        lot_size = 100
        if "lot_size" in header_map and get_cell("lot_size"):
            try:
                lot_size = parse_int_strict(get_cell("lot_size"), "lot_size")
                if lot_size <= 0:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="NON_POSITIVE_LOT_SIZE",
                        line=line_no,
                        column="lot_size",
                        message=f"第 {line_no} 行 lot_size={lot_size} 必须为正整数",
                    ))
                    row_ok = False
                elif lot_size > MAX_LOT_SIZE:
                    issues.append(ValidationIssue(
                        source="holdings_csv",
                        code="LOT_SIZE_OUT_OF_RANGE",
                        line=line_no,
                        column="lot_size",
                        message=f"第 {line_no} 行 lot_size={lot_size} 超过上限 {MAX_LOT_SIZE}",
                    ))
                    row_ok = False
            except ValueError as exc:
                issues.append(ValidationIssue(
                    source="holdings_csv",
                    code="INVALID_INT",
                    line=line_no,
                    column="lot_size",
                    message=f"第 {line_no} 行 {exc}",
                ))
                row_ok = False

        if row_ok:
            holdings.append(Holding(
                symbol=symbol,
                name=name,
                total_shares=total_shares,
                initial_sellable_shares=init_sellable,
                locked_shares=locked_shares,
                unlock_day=unlock_day if locked_shares > 0 else None,
                unlock_date=unlock_date if locked_shares > 0 else None,
                ref_price=ref_price,
                lot_size=lot_size,
            ))

        if len(issues) >= MAX_REPORTED_ERRORS:
            break

    if not holdings and not issues:
        issues.append(ValidationIssue(
            source="holdings_csv",
            code="NO_DATA_ROWS",
            message="持仓 CSV 不包含有效持仓行",
        ))

    if issues:
        return None, issues

    return holdings, []


# ---------------------------------------------------------------------------
# 积木编译器（5 类积木的顺序规则、并列规则、单位范围与冲突检测）
# ---------------------------------------------------------------------------

# 阶段编号定义：
# Stage 1: portfolio      (必须首位，唯一)
# Stage 2: horizon        (必须接在组合之后，唯一)
# Stage 3: participation & fee (执行规则阶段，二者可并列/互换顺序，各唯一，必须在期限之后、情景之前)
# Stage 4: scenario       (压力情景轨道，可多个并列、彼此隔离，必须在所有主干积木之后)
BLOCK_STAGE_MAP: Dict[str, int] = {
    "portfolio": 1,
    "horizon": 2,
    "participation": 3,
    "fee": 3,
    "scenario": 4,
}

BLOCK_TYPE_LABELS: Dict[str, str] = {
    "portfolio": "组合积木",
    "horizon": "期限与目标积木",
    "participation": "参与率积木",
    "fee": "费用与冲击积木",
    "scenario": "压力情景积木",
}


def _parse_int_list(raw: Any, field_name: str, min_val: int = 1, max_val: int = MAX_HORIZON_DAYS) -> Tuple[int, ...]:
    """解析整数列表（支持 list[int] 或逗号分隔字符串，如 '1, 2'）。"""
    if raw is None or raw == "" or raw == []:
        return ()
    items: List[Any]
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,，\s]+", raw.strip()) if p.strip()]
        items = parts
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError(f"{field_name}必须为整数列表或逗号分隔字符串")
    result: List[int] = []
    for item in items:
        v = parse_int_strict(item, field_name)
        if v < min_val or v > max_val:
            raise ValueError(f"{field_name}中的交易日 {v} 超出范围 ({min_val}..{max_val})")
        if v not in result:
            result.append(v)
    return tuple(sorted(result))


def _parse_symbol_list(raw: Any) -> Tuple[str, ...]:
    """解析受限证券代码列表（保留前导零）。"""
    if raw is None or raw == "" or raw == []:
        return ()
    if isinstance(raw, str):
        parts = [sanitize_text(p, max_len=32) for p in re.split(r"[,，\s]+", raw.strip()) if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = [sanitize_text(p, max_len=32) for p in raw if str(p).strip()]
    else:
        raise ValueError("restricted_symbols 必须为字符串或列表")
    dedup: List[str] = []
    for sym in parts:
        if sym and sym not in dedup:
            dedup.append(sym)
    return tuple(dedup)


def compile_blocks(blocks: Sequence[Dict[str, Any]]) -> Tuple[Optional[EngineConfig], List[ValidationIssue]]:
    """将工作台积木序列编译为规范化 EngineConfig，并返回详尽的位置与冲突诊断。

    编排规则：
    - 顺序主干：组合(阶段1) -> 期限与目标(阶段2) -> 执行规则(阶段3) -> 压力情景(阶段4)。
    - 并列规则：
      1. 参与率积木 与 费用积木 同属阶段3，二者可并列/互换顺序；
      2. 多个压力情景积木同属阶段4，可任意并列（上限 16 个），彼此隔离对比。
    """
    issues: List[ValidationIssue] = []
    if not isinstance(blocks, (list, tuple)):
        return None, [ValidationIssue(
            source="blocks",
            code="INVALID_BLOCKS_TYPE",
            message="积木方案必须为列表",
        )]

    if len(blocks) == 0:
        return None, [ValidationIssue(
            source="blocks",
            code="EMPTY_BLOCKS",
            message="画布为空，请至少放入组合、期限、参与率、费用和压力情景五类积木",
        )]

    by_type: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {k: [] for k in BLOCK_STAGE_MAP}
    highest_stage_seen = 0
    seen_block_ids: Dict[str, int] = {}

    for slot_idx, blk in enumerate(blocks):
        if not isinstance(blk, dict):
            issues.append(ValidationIssue(
                source="blocks",
                code="INVALID_BLOCK_OBJECT",
                slot_index=slot_idx,
                message=f"第 {slot_idx + 1} 号槽位的积木格式无效",
            ))
            continue

        b_id = sanitize_text(blk.get("id", f"slot_{slot_idx + 1}"), max_len=64)
        b_type = sanitize_text(blk.get("type", ""), max_len=32).lower()
        enabled = bool(blk.get("enabled", True))

        if b_id in seen_block_ids:
            issues.append(ValidationIssue(
                source="blocks",
                code="DUPLICATE_BLOCK_ID",
                block_id=b_id,
                slot_index=slot_idx,
                message=f"第 {slot_idx + 1} 号槽位积木 ID {b_id!r} 与第 {seen_block_ids[b_id] + 1} 号槽位重复",
            ))
        else:
            seen_block_ids[b_id] = slot_idx

        if b_type not in BLOCK_STAGE_MAP:
            issues.append(ValidationIssue(
                source="blocks",
                code="UNKNOWN_BLOCK_TYPE",
                block_id=b_id,
                slot_index=slot_idx,
                message=f"第 {slot_idx + 1} 号槽位包含未识别积木类型: {b_type!r}",
            ))
            continue

        stage = BLOCK_STAGE_MAP[b_type]
        if enabled:
            if stage < highest_stage_seen:
                issues.append(ValidationIssue(
                    source="blocks",
                    code="INVALID_STAGE_ORDER",
                    block_id=b_id,
                    slot_index=slot_idx,
                    message=(
                        f"第 {slot_idx + 1} 号槽位的「{BLOCK_TYPE_LABELS[b_type]}」(阶段 {stage}) "
                        f"排在了阶段 {highest_stage_seen} 积木之后。请按顺序连接："
                        "组合(1) → 期限(2) → 参与率‖费用(3) → 压力情景轨道(4)"
                    ),
                ))
            else:
                highest_stage_seen = stage
            by_type[b_type].append((slot_idx, blk))

    # 唯一性 & 必填性检查
    for singleton in ("portfolio", "horizon", "participation", "fee"):
        items = by_type[singleton]
        if len(items) == 0:
            issues.append(ValidationIssue(
                source="blocks",
                code=f"MISSING_{singleton.upper()}_BLOCK",
                message=f"缺少已启用的「{BLOCK_TYPE_LABELS[singleton]}」，无法运行模拟",
            ))
        elif len(items) > 1:
            slots_str = "、".join(f"第 {s + 1} 槽位" for s, _ in items)
            for s, blk in items[1:]:
                issues.append(ValidationIssue(
                    source="blocks",
                    code=f"CONFLICT_DUPLICATE_{singleton.upper()}",
                    block_id=str(blk.get("id", "")),
                    slot_index=s,
                    message=(
                        f"检测到多块已启用的「{BLOCK_TYPE_LABELS[singleton]}」({slots_str})，"
                        "该类积木在同一流程中只能启用 1 块，请删除或停用多余积木"
                    ),
                ))

    if len(by_type["scenario"]) == 0:
        issues.append(ValidationIssue(
            source="blocks",
            code="MISSING_SCENARIO_BLOCK",
            message="至少需要启用 1 块「压力情景积木」（建议包含基准、流动性下降、受限卖出、费用上升 4 类情景）",
        ))
    elif len(by_type["scenario"]) > MAX_SCENARIOS:
        issues.append(ValidationIssue(
            source="blocks",
            code="TOO_MANY_SCENARIOS",
            message=f"已启用的压力情景积木数量 ({len(by_type['scenario'])}) 超过上限 {MAX_SCENARIOS}",
        ))

    if issues:
        return None, issues

    # 解析 1. 组合积木
    p_slot, p_blk = by_type["portfolio"][0]
    p_id = str(p_blk.get("id", "portfolio"))
    p_params = p_blk.get("params") if isinstance(p_blk.get("params"), dict) else {}
    dataset_source = sanitize_text(p_params.get("dataset_source", "default_demo"), max_len=64) or "default_demo"
    sell_order = sanitize_text(p_params.get("sell_order", "symbol_asc"), max_len=32) or "symbol_asc"
    if sell_order not in VALID_SELL_ORDERS:
        issues.append(ValidationIssue(
            source="blocks",
            code="INVALID_SELL_ORDER",
            block_id=p_id,
            slot_index=p_slot,
            field="sell_order",
            message=f"组合积木卖出顺序 {sell_order!r} 无效，可选：{', '.join(VALID_SELL_ORDERS)}",
        ))
    try:
        enforce_lot_size = parse_bool_flag(p_params.get("enforce_lot_size", True), "enforce_lot_size")
    except ValueError as exc:
        enforce_lot_size = True
        issues.append(ValidationIssue(
            source="blocks", code="INVALID_BOOL", block_id=p_id, slot_index=p_slot,
            field="enforce_lot_size", message=str(exc),
        ))
    try:
        allow_final_odd_lot = parse_bool_flag(p_params.get("allow_final_odd_lot", True), "allow_final_odd_lot")
    except ValueError as exc:
        allow_final_odd_lot = True
        issues.append(ValidationIssue(
            source="blocks", code="INVALID_BOOL", block_id=p_id, slot_index=p_slot,
            field="allow_final_odd_lot", message=str(exc),
        ))

    # 解析 2. 期限与目标积木
    h_slot, h_blk = by_type["horizon"][0]
    h_id = str(h_blk.get("id", "horizon"))
    h_params = h_blk.get("params") if isinstance(h_blk.get("params"), dict) else {}

    horizon_days = 10
    try:
        horizon_days = parse_int_strict(h_params.get("horizon_days", 10), "horizon_days")
        if horizon_days < 1 or horizon_days > MAX_HORIZON_DAYS:
            issues.append(ValidationIssue(
                source="blocks", code="OUT_OF_RANGE", block_id=h_id, slot_index=h_slot,
                field="horizon_days",
                message=f"退出期限 horizon_days={horizon_days} 超出范围（应为 1..{MAX_HORIZON_DAYS} 交易日）",
            ))
    except ValueError as exc:
        issues.append(ValidationIssue(
            source="blocks", code="INVALID_INT", block_id=h_id, slot_index=h_slot,
            field="horizon_days", message=str(exc),
        ))

    def _dec_field(
        params: Dict[str, Any],
        key: str,
        default: str,
        b_id_cur: str,
        slot_cur: int,
        min_v: Optional[Decimal] = None,
        max_v: Optional[Decimal] = None,
        strict_min: bool = False,
        unit: str = "",
    ) -> Decimal:
        raw = params.get(key, default)
        try:
            val = parse_decimal(raw, key)
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="blocks", code="INVALID_DECIMAL", block_id=b_id_cur, slot_index=slot_cur,
                field=key, message=f"{exc}（单位：{unit}）" if unit else str(exc),
            ))
            return Decimal(default)
        if min_v is not None:
            if (strict_min and val <= min_v) or (not strict_min and val < min_v):
                op = ">" if strict_min else ">="
                issues.append(ValidationIssue(
                    source="blocks", code="OUT_OF_RANGE", block_id=b_id_cur, slot_index=slot_cur,
                    field=key, message=f"{key}={val}{unit} 必须 {op} {min_v}{unit}",
                ))
        if max_v is not None and val > max_v:
            issues.append(ValidationIssue(
                source="blocks", code="OUT_OF_RANGE", block_id=b_id_cur, slot_index=slot_cur,
                field=key, message=f"{key}={val}{unit} 不能超过 {max_v}{unit}",
            ))
        return val

    max_residual_pct = _dec_field(
        h_params, "max_residual_pct", "5.0", h_id, h_slot, min_v=ZERO, max_v=PCT_DIVISOR, unit="%"
    )
    max_cost_bps = _dec_field(
        h_params, "max_cost_bps", "50.0", h_id, h_slot, min_v=ZERO, max_v=Decimal("10000"), unit="bps"
    )
    grid_min_scale = _dec_field(
        h_params, "grid_min_scale", "0.25", h_id, h_slot, min_v=ZERO, strict_min=True, max_v=Decimal("100"), unit="倍"
    )
    grid_max_scale = _dec_field(
        h_params, "grid_max_scale", "3.00", h_id, h_slot, min_v=ZERO, strict_min=True, max_v=Decimal("100"), unit="倍"
    )
    grid_step_scale = _dec_field(
        h_params, "grid_step_scale", "0.25", h_id, h_slot, min_v=ZERO, strict_min=True, max_v=Decimal("50"), unit="倍"
    )

    if grid_min_scale > grid_max_scale:
        issues.append(ValidationIssue(
            source="blocks", code="INVALID_GRID_BOUNDS", block_id=h_id, slot_index=h_slot,
            field="grid_min_scale",
            message=f"规模网格下限 ({grid_min_scale} 倍) 不能大于上限 ({grid_max_scale} 倍)",
        ))
    elif grid_step_scale > ZERO:
        estimated_points = int(((grid_max_scale - grid_min_scale) / grid_step_scale).to_integral_value(rounding=ROUND_DOWN)) + 1
        if estimated_points > MAX_GRID_POINTS:
            issues.append(ValidationIssue(
                source="blocks", code="GRID_TOO_LARGE", block_id=h_id, slot_index=h_slot,
                field="grid_step_scale",
                message=f"离散规模网格点数 ({estimated_points}) 超过上限 {MAX_GRID_POINTS}，请调大步长或缩小区间",
            ))

    # 解析 3a. 参与率积木
    part_slot, part_blk = by_type["participation"][0]
    part_id = str(part_blk.get("id", "participation"))
    part_params = part_blk.get("params") if isinstance(part_blk.get("params"), dict) else {}
    max_participation_pct = _dec_field(
        part_params, "max_participation_pct", "5.0", part_id, part_slot,
        min_v=ZERO, strict_min=True, max_v=PCT_DIVISOR, unit="%",
    )

    # 解析 3b. 费用与冲击积木
    fee_slot, fee_blk = by_type["fee"][0]
    fee_id = str(fee_blk.get("id", "fee"))
    fee_params = fee_blk.get("params") if isinstance(fee_blk.get("params"), dict) else {}
    commission_bps = _dec_field(
        fee_params, "commission_bps", "3.0", fee_id, fee_slot, min_v=ZERO, max_v=Decimal("1000"), unit="bps"
    )
    min_commission_cny = _dec_field(
        fee_params, "min_commission_cny", "5.00", fee_id, fee_slot, min_v=ZERO, max_v=Decimal("10000"), unit="元"
    )
    stamp_duty_bps = _dec_field(
        fee_params, "stamp_duty_bps", "5.0", fee_id, fee_slot, min_v=ZERO, max_v=Decimal("1000"), unit="bps"
    )
    slippage_bps = _dec_field(
        fee_params, "slippage_bps", "5.0", fee_id, fee_slot, min_v=ZERO, max_v=Decimal("2000"), unit="bps"
    )
    impact_coeff_bps = _dec_field(
        fee_params, "impact_coeff_bps", "100.0", fee_id, fee_slot, min_v=ZERO, max_v=Decimal("5000"), unit="bps"
    )
    impact_model = sanitize_text(fee_params.get("impact_model", "linear"), max_len=16).lower() or "linear"
    if impact_model not in VALID_IMPACT_MODELS:
        issues.append(ValidationIssue(
            source="blocks", code="INVALID_IMPACT_MODEL", block_id=fee_id, slot_index=fee_slot,
            field="impact_model", message=f"冲击模型 {impact_model!r} 无效，可选：{', '.join(VALID_IMPACT_MODELS)}",
        ))

    # 解析 4. 压力情景积木（可多个并列）
    scenarios: List[ScenarioSpec] = []
    seen_scenario_ids: Dict[str, int] = {}
    for sc_slot, sc_blk in by_type["scenario"]:
        sc_block_id = str(sc_blk.get("id", f"scenario_{sc_slot + 1}"))
        sc_params = sc_blk.get("params") if isinstance(sc_blk.get("params"), dict) else {}
        sc_id = sanitize_text(sc_params.get("scenario_id") or sc_block_id, max_len=48)
        if not sc_id:
            sc_id = f"scenario_{sc_slot + 1}"
        if sc_id in seen_scenario_ids:
            issues.append(ValidationIssue(
                source="blocks", code="DUPLICATE_SCENARIO_ID", block_id=sc_block_id, slot_index=sc_slot,
                field="scenario_id",
                message=f"情景标识 {sc_id!r} 与第 {seen_scenario_ids[sc_id] + 1} 号槽位情景冲突，请修改 scenario_id",
            ))
        else:
            seen_scenario_ids[sc_id] = sc_slot

        label = sanitize_text(sc_params.get("label") or sc_blk.get("title") or sc_id, max_len=48)
        kind = sanitize_text(sc_params.get("kind", "custom"), max_len=32) or "custom"
        desc = sanitize_text(sc_params.get("description", ""), max_len=160)

        liq_mult = _dec_field(
            sc_params, "liquidity_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("10.0"), unit="倍",
        )
        part_mult = _dec_field(
            sc_params, "participation_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("10.0"), unit="倍",
        )
        comm_mult = _dec_field(
            sc_params, "commission_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("50.0"), unit="倍",
        )
        min_comm_mult = _dec_field(
            sc_params, "min_commission_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("50.0"), unit="倍",
        )
        stamp_mult = _dec_field(
            sc_params, "stamp_duty_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("50.0"), unit="倍",
        )
        slip_mult = _dec_field(
            sc_params, "slippage_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("50.0"), unit="倍",
        )
        imp_mult = _dec_field(
            sc_params, "impact_multiplier", "1.0", sc_block_id, sc_slot,
            min_v=ZERO, max_v=Decimal("50.0"), unit="倍",
        )

        restricted_days: Tuple[int, ...] = ()
        try:
            restricted_days = _parse_int_list(sc_params.get("restricted_days", []), "restricted_days")
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="blocks", code="INVALID_RESTRICTED_DAYS", block_id=sc_block_id, slot_index=sc_slot,
                field="restricted_days", message=str(exc),
            ))

        restricted_symbols: Tuple[str, ...] = ()
        try:
            restricted_symbols = _parse_symbol_list(sc_params.get("restricted_symbols", []))
        except ValueError as exc:
            issues.append(ValidationIssue(
                source="blocks", code="INVALID_RESTRICTED_SYMBOLS", block_id=sc_block_id, slot_index=sc_slot,
                field="restricted_symbols", message=str(exc),
            ))

        scenarios.append(ScenarioSpec(
            scenario_id=sc_id,
            label=label,
            kind=kind,
            enabled=True,
            liquidity_multiplier=liq_mult,
            participation_multiplier=part_mult,
            commission_multiplier=comm_mult,
            min_commission_multiplier=min_comm_mult,
            stamp_duty_multiplier=stamp_mult,
            slippage_multiplier=slip_mult,
            impact_multiplier=imp_mult,
            restricted_days=restricted_days,
            restricted_symbols=restricted_symbols,
            description=desc,
        ))

    if issues:
        return None, issues

    config = EngineConfig(
        horizon_days=horizon_days,
        max_participation_pct=max_participation_pct,
        sell_order=sell_order,
        enforce_lot_size=enforce_lot_size,
        allow_final_odd_lot=allow_final_odd_lot,
        fee_schedule=FeeSchedule(
            commission_bps=commission_bps,
            min_commission_cny=q_cent(min_commission_cny),
            stamp_duty_bps=stamp_duty_bps,
            slippage_bps=slippage_bps,
            impact_coeff_bps=impact_coeff_bps,
            impact_model=impact_model,
        ),
        capacity_grid=CapacityGridConfig(
            max_residual_pct=max_residual_pct,
            max_cost_bps=max_cost_bps,
            min_scale=grid_min_scale,
            max_scale=grid_max_scale,
            step_scale=grid_step_scale,
            scaling_rule="floor_share",
        ),
        scenarios=tuple(scenarios),
        dataset_source=dataset_source,
    )
    return config, []


# ---------------------------------------------------------------------------
# 核心纯函数：卖出顺序、单笔成本、单情景仿真、缩放与离散规模网格搜索
# ---------------------------------------------------------------------------

def order_holdings(
    holdings: Sequence[Holding],
    market_schedule: ParsedMarketSchedule,
    horizon_days: int,
    sell_order: str,
) -> List[Holding]:
    """按确定的卖出顺序排列持仓列表（绝不依赖哈希/随机顺序）。"""
    if sell_order == "value_desc":
        return sorted(holdings, key=lambda h: (-h.initial_value, h.symbol))
    if sell_order == "illiquid_first":
        def avg_vol_days_ratio(h: Holding) -> Tuple[Decimal, str]:
            total_vol = 0
            for d in range(1, horizon_days + 1):
                bar = market_schedule.bars.get((d, h.symbol))
                if bar is not None and bar.tradable:
                    total_vol += bar.ref_volume
            if total_vol <= 0:
                return (Decimal("999999999"), h.symbol)
            return (Decimal(h.total_shares) / Decimal(total_vol), h.symbol)
        # 需卖出股数 / 期间可交易市场量 越大越难卖，排在前面
        return sorted(holdings, key=lambda h: (-avg_vol_days_ratio(h)[0], h.symbol))
    # 默认 symbol_asc
    return sorted(holdings, key=lambda h: h.symbol)


def compute_trade_costs(
    exec_shares: int,
    ref_price: Decimal,
    eff_market_volume: int,
    fee_schedule: FeeSchedule,
    scenario: ScenarioSpec,
) -> Dict[str, Decimal]:
    """计算单只证券单日成交的毛成交额、各项费用与净回款（全部按分 ROUND_HALF_UP 舍入）。

    守恒关系：
    - 当 exec_shares == 0 时，毛成交额与所有费用严格为 0.00 元（不收取最低佣金）。
    - 当 exec_shares > 0 时：
        gross_amount = q_cent(exec_shares * ref_price)
        commission   = max(eff_min_commission, q_cent(gross_amount * eff_comm_bps / 10000))
        stamp_duty   = q_cent(gross_amount * eff_stamp_bps / 10000)
        slippage     = q_cent(gross_amount * eff_slip_bps / 10000)
        impact       = q_cent(gross_amount * eff_impact_bps * part_factor / 10000)
        total_cost   = commission + stamp_duty + slippage + impact
        net_proceeds = gross_amount - total_cost
    """
    if exec_shares <= 0:
        return {
            "gross_amount": ZERO.quantize(CENT),
            "commission": ZERO.quantize(CENT),
            "stamp_duty": ZERO.quantize(CENT),
            "slippage_cost": ZERO.quantize(CENT),
            "impact_cost": ZERO.quantize(CENT),
            "total_cost": ZERO.quantize(CENT),
            "net_proceeds": ZERO.quantize(CENT),
            "realized_participation": ZERO,
        }

    gross_amount = q_cent(Decimal(exec_shares) * ref_price)

    eff_comm_rate = (fee_schedule.commission_bps * scenario.commission_multiplier) / BPS_DIVISOR
    eff_min_comm = q_cent(fee_schedule.min_commission_cny * scenario.min_commission_multiplier)
    eff_stamp_rate = (fee_schedule.stamp_duty_bps * scenario.stamp_duty_multiplier) / BPS_DIVISOR
    eff_slip_rate = (fee_schedule.slippage_bps * scenario.slippage_multiplier) / BPS_DIVISOR
    eff_impact_coeff = (fee_schedule.impact_coeff_bps * scenario.impact_multiplier) / BPS_DIVISOR

    realized_part = (
        Decimal(exec_shares) / Decimal(eff_market_volume)
        if eff_market_volume > 0 else ZERO
    )
    if fee_schedule.impact_model == "sqrt":
        part_factor = realized_part.sqrt() if realized_part > ZERO else ZERO
    else:
        part_factor = realized_part

    raw_commission = q_cent(gross_amount * eff_comm_rate)
    commission = max(eff_min_comm, raw_commission) if eff_min_comm > ZERO else raw_commission
    stamp_duty = q_cent(gross_amount * eff_stamp_rate)
    slippage_cost = q_cent(gross_amount * eff_slip_rate)
    impact_cost = q_cent(gross_amount * eff_impact_coeff * part_factor)

    total_cost = commission + stamp_duty + slippage_cost + impact_cost
    net_proceeds = gross_amount - total_cost

    return {
        "gross_amount": gross_amount,
        "commission": commission,
        "stamp_duty": stamp_duty,
        "slippage_cost": slippage_cost,
        "impact_cost": impact_cost,
        "total_cost": total_cost,
        "net_proceeds": net_proceeds,
        "realized_participation": realized_part,
    }


def apply_lot_rule(
    remaining_shares: int,
    sellable_shares: int,
    raw_cap: int,
    lot_size: int,
    enforce_lot_size: bool,
    allow_final_odd_lot: bool,
) -> Tuple[int, str]:
    """根据整手与最后零股规则计算当日实际可成交股数与细化原因码。

    规则（严格可手工核对）：
    1. max_possible = min(sellable_shares, raw_cap)。
    2. 若不启用整手限制 (enforce_lot_size=False)：exec_shares = max_possible。
    3. 若启用整手限制 (enforce_lot_size=True)：
       - 若 allow_final_odd_lot=True 且 max_possible == remaining_shares（即本笔能一次清完该证券全部剩余持仓，
         包含最后零股）：exec_shares = remaining_shares。
       - 否则必须按整手卖出：exec_shares = (max_possible // lot_size) * lot_size。
    """
    max_possible = min(sellable_shares, raw_cap)
    if max_possible <= 0:
        return 0, "NO_LIQUIDATION_CAPACITY"

    if not enforce_lot_size or lot_size <= 1:
        exec_shares = max_possible
    else:
        if allow_final_odd_lot and max_possible == remaining_shares:
            exec_shares = remaining_shares
        else:
            exec_shares = (max_possible // lot_size) * lot_size

    if exec_shares == remaining_shares:
        return exec_shares, "TRADED_FULL"
    if exec_shares == 0:
        if raw_cap >= sellable_shares and sellable_shares < lot_size:
            if remaining_shares > sellable_shares:
                return 0, "PARTIAL_LOCKED_REMAINING"
            return 0, "PARTIAL_LOT_REMAINDER"
        return 0, "PARTICIPATION_CAP_BELOW_LOT"

    # 部分成交（exec_shares > 0 且仍有剩余）
    left_sellable = sellable_shares - exec_shares
    left_locked = remaining_shares - sellable_shares
    if left_sellable == 0 and left_locked > 0:
        return exec_shares, "PARTIAL_LOCKED_REMAINING"
    if enforce_lot_size and left_sellable < lot_size and raw_cap >= sellable_shares:
        if left_locked > 0:
            return exec_shares, "PARTIAL_LOCKED_REMAINING"
        if not allow_final_odd_lot:
            return exec_shares, "PARTIAL_LOT_REMAINDER"
    return exec_shares, "PARTIAL_PARTICIPATION_CAP"


def simulate_scenario(
    holdings: Sequence[Holding],
    market_schedule: ParsedMarketSchedule,
    config: EngineConfig,
    scenario: ScenarioSpec,
    *,
    include_details: bool = True,
) -> Dict[str, Any]:
    """在单一隔离情景下执行逐日退出仿真（纯函数，不修改任何入参）。"""
    ordered = order_holdings(holdings, market_schedule, config.horizon_days, config.sell_order)
    base_part_rate = config.max_participation_pct / PCT_DIVISOR
    eff_part_rate = min(ONE, base_part_rate * scenario.participation_multiplier)

    restricted_days_set = set(scenario.restricted_days)
    restricted_symbols_set = set(scenario.restricted_symbols)

    # 每只证券独立状态（绝不跨情景共享）
    state: Dict[str, Dict[str, int]] = {}
    for h in ordered:
        state[h.symbol] = {
            "remaining": h.total_shares,
            "sellable": h.initial_sellable_shares,
            "locked": h.locked_shares,
            "traded_shares": 0,
            "gross_cents": 0,  # 仅用于辅助，真实累加均用 Decimal
        }

    # 证券级精确 Decimal 累计器
    sec_acc: Dict[str, Dict[str, Any]] = {}
    for h in ordered:
        sec_acc[h.symbol] = {
            "symbol": h.symbol,
            "name": h.name,
            "ref_price": h.ref_price,
            "lot_size": h.lot_size,
            "initial_shares": h.total_shares,
            "initial_sellable_shares": h.initial_sellable_shares,
            "initial_locked_shares": h.locked_shares,
            "unlock_day": h.unlock_day,
            "initial_value": h.initial_value,
            "traded_shares": 0,
            "gross_amount": ZERO.quantize(CENT),
            "commission": ZERO.quantize(CENT),
            "stamp_duty": ZERO.quantize(CENT),
            "slippage_cost": ZERO.quantize(CENT),
            "impact_cost": ZERO.quantize(CENT),
            "total_cost": ZERO.quantize(CENT),
            "net_proceeds": ZERO.quantize(CENT),
            "last_blocking_reason": "COMPLETED",
            "reason_days": {},
        }

    initial_total_shares = sum(h.total_shares for h in ordered)
    initial_total_value = sum((h.initial_value for h in ordered), ZERO.quantize(CENT))

    daily_summary: List[Dict[str, Any]] = []
    daily_details: List[Dict[str, Any]] = []

    reason_counts: Dict[str, int] = {}
    missing_data_events = 0
    market_bar_hits = 0

    cum_traded_shares = 0
    cum_gross_amount = ZERO.quantize(CENT)
    cum_commission = ZERO.quantize(CENT)
    cum_stamp_duty = ZERO.quantize(CENT)
    cum_slippage = ZERO.quantize(CENT)
    cum_impact = ZERO.quantize(CENT)
    cum_total_cost = ZERO.quantize(CENT)
    cum_net_proceeds = ZERO.quantize(CENT)

    for day in range(1, config.horizon_days + 1):
        trade_date = market_schedule.day_dates.get(day, f"D{day:02d}")
        day_traded_shares = 0
        day_gross = ZERO.quantize(CENT)
        day_comm = ZERO.quantize(CENT)
        day_stamp = ZERO.quantize(CENT)
        day_slip = ZERO.quantize(CENT)
        day_imp = ZERO.quantize(CENT)
        day_cost = ZERO.quantize(CENT)
        day_net = ZERO.quantize(CENT)
        day_unlocked_shares = 0
        day_remaining_shares = 0
        day_remaining_value = ZERO.quantize(CENT)

        for h in ordered:
            st = state[h.symbol]
            acc = sec_acc[h.symbol]

            # 第 1 步：开盘前解锁处理（仅在 day >= unlock_day 且尚有锁定股时触发一次）
            unlocked_today = 0
            if st["locked"] > 0 and h.unlock_day is not None and day >= h.unlock_day:
                unlocked_today = st["locked"]
                st["sellable"] += unlocked_today
                st["locked"] = 0
                day_unlocked_shares += unlocked_today

            start_remaining = st["remaining"]
            start_sellable = st["sellable"]
            start_locked = st["locked"]

            bar = market_schedule.bars.get((day, h.symbol))
            if bar is not None:
                market_bar_hits += 1

            ref_vol = bar.ref_volume if bar is not None else None
            eff_vol = 0
            raw_cap = 0
            exec_shares = 0
            reason_code = "COMPLETED"

            if start_remaining == 0:
                reason_code = "COMPLETED"
            elif start_sellable == 0:
                # 仍有未解锁持仓，当日无可用库存
                reason_code = "LOCKED_INVENTORY"
            elif bar is None:
                reason_code = "MISSING_MARKET_DATA"
                missing_data_events += 1
            elif not bar.tradable:
                reason_code = "SELL_RESTRICTED"
            elif day in restricted_days_set or h.symbol in restricted_symbols_set:
                reason_code = "SCENARIO_RESTRICTED"
            else:
                eff_vol = floor_int(Decimal(bar.ref_volume) * scenario.liquidity_multiplier)
                if eff_vol <= 0:
                    reason_code = "ZERO_MARKET_VOLUME"
                else:
                    raw_cap = floor_int(Decimal(eff_vol) * eff_part_rate)
                    if raw_cap <= 0:
                        reason_code = "PARTICIPATION_CAP_BELOW_LOT"
                    else:
                        exec_shares, reason_code = apply_lot_rule(
                            remaining_shares=start_remaining,
                            sellable_shares=start_sellable,
                            raw_cap=raw_cap,
                            lot_size=h.lot_size,
                            enforce_lot_size=config.enforce_lot_size,
                            allow_final_odd_lot=config.allow_final_odd_lot,
                        )

            # 第 2 步：更新库存与精确核算费用/现金
            st["sellable"] -= exec_shares
            st["remaining"] -= exec_shares
            assert st["remaining"] == st["sellable"] + st["locked"], "库存守恒断言失败"

            costs = compute_trade_costs(
                exec_shares=exec_shares,
                ref_price=h.ref_price,
                eff_market_volume=eff_vol,
                fee_schedule=config.fee_schedule,
                scenario=scenario,
            )

            ending_remaining = st["remaining"]
            ending_value = q_cent(Decimal(ending_remaining) * h.ref_price)

            # 统计累计值
            day_traded_shares += exec_shares
            day_gross += costs["gross_amount"]
            day_comm += costs["commission"]
            day_stamp += costs["stamp_duty"]
            day_slip += costs["slippage_cost"]
            day_imp += costs["impact_cost"]
            day_cost += costs["total_cost"]
            day_net += costs["net_proceeds"]
            day_remaining_shares += ending_remaining
            day_remaining_value += ending_value

            acc["traded_shares"] += exec_shares
            acc["gross_amount"] += costs["gross_amount"]
            acc["commission"] += costs["commission"]
            acc["stamp_duty"] += costs["stamp_duty"]
            acc["slippage_cost"] += costs["slippage_cost"]
            acc["impact_cost"] += costs["impact_cost"]
            acc["total_cost"] += costs["total_cost"]
            acc["net_proceeds"] += costs["net_proceeds"]

            if reason_code != "COMPLETED":
                reason_counts[reason_code] = reason_counts.get(reason_code, 0) + 1
                acc["reason_days"][reason_code] = acc["reason_days"].get(reason_code, 0) + 1
                if ending_remaining > 0:
                    acc["last_blocking_reason"] = reason_code
                else:
                    acc["last_blocking_reason"] = "COMPLETED"

            if include_details:
                daily_details.append({
                    "scenario_id": scenario.scenario_id,
                    "day_index": day,
                    "trade_date": trade_date,
                    "symbol": h.symbol,
                    "name": h.name,
                    "ref_price": str(h.ref_price),
                    "start_remaining_shares": start_remaining,
                    "unlocked_today_shares": unlocked_today,
                    "start_sellable_shares": start_sellable,
                    "start_locked_shares": start_locked,
                    "ref_volume": ref_vol,
                    "eff_volume": eff_vol,
                    "raw_cap_shares": raw_cap,
                    "exec_shares": exec_shares,
                    "gross_amount": format_decimal_str(costs["gross_amount"], 2),
                    "commission": format_decimal_str(costs["commission"], 2),
                    "stamp_duty": format_decimal_str(costs["stamp_duty"], 2),
                    "slippage_cost": format_decimal_str(costs["slippage_cost"], 2),
                    "impact_cost": format_decimal_str(costs["impact_cost"], 2),
                    "total_cost": format_decimal_str(costs["total_cost"], 2),
                    "net_proceeds": format_decimal_str(costs["net_proceeds"], 2),
                    "realized_participation_pct": format_decimal_str(costs["realized_participation"] * PCT_DIVISOR, 2),
                    "ending_remaining_shares": ending_remaining,
                    "ending_sellable_shares": st["sellable"],
                    "ending_locked_shares": st["locked"],
                    "ending_remaining_value": format_decimal_str(ending_value, 2),
                    "reason_code": reason_code,
                    "reason_zh": REASON_LABELS_ZH.get(reason_code, reason_code),
                    "market_note": bar.restriction_note if bar is not None else "",
                })

        cum_traded_shares += day_traded_shares
        cum_gross_amount += day_gross
        cum_commission += day_comm
        cum_stamp_duty += day_stamp
        cum_slippage += day_slip
        cum_impact += day_imp
        cum_total_cost += day_cost
        cum_net_proceeds += day_net

        progress_pct = (
            (cum_gross_amount / initial_total_value) * PCT_DIVISOR
            if initial_total_value > ZERO else ZERO
        )
        rem_pct = (
            (day_remaining_value / initial_total_value) * PCT_DIVISOR
            if initial_total_value > ZERO else ZERO
        )

        daily_summary.append({
            "day_index": day,
            "trade_date": trade_date,
            "unlocked_shares": day_unlocked_shares,
            "traded_shares": day_traded_shares,
            "cum_traded_shares": cum_traded_shares,
            "gross_amount": format_decimal_str(day_gross, 2),
            "cum_gross_amount": format_decimal_str(cum_gross_amount, 2),
            "total_cost": format_decimal_str(day_cost, 2),
            "cum_total_cost": format_decimal_str(cum_total_cost, 2),
            "net_proceeds": format_decimal_str(day_net, 2),
            "cum_net_proceeds": format_decimal_str(cum_net_proceeds, 2),
            "remaining_shares": day_remaining_shares,
            "remaining_value": format_decimal_str(day_remaining_value, 2),
            "remaining_pct": format_decimal_str(rem_pct, 2),
            "progress_pct": format_decimal_str(progress_pct, 2),
        })

    # 期末汇总与严格守恒核验
    ending_residual_shares = sum(state[h.symbol]["remaining"] for h in ordered)
    ending_residual_value = sum(
        (q_cent(Decimal(state[h.symbol]["remaining"]) * h.ref_price) for h in ordered),
        ZERO.quantize(CENT),
    )

    residual_ratio = (
        ending_residual_value / initial_total_value
        if initial_total_value > ZERO else ONE
    )
    residual_pct = residual_ratio * PCT_DIVISOR

    if cum_gross_amount > ZERO:
        cost_ratio_vs_traded: Optional[Decimal] = cum_total_cost / cum_gross_amount
        cost_bps_vs_traded: Optional[Decimal] = cost_ratio_vs_traded * BPS_DIVISOR
    else:
        cost_ratio_vs_traded = None
        cost_bps_vs_traded = None

    cost_ratio_vs_initial = (
        cum_total_cost / initial_total_value
        if initial_total_value > ZERO else ZERO
    )
    cost_bps_vs_initial = cost_ratio_vs_initial * BPS_DIVISOR

    # 识别主要瓶颈原因
    blocking_priority = (
        "MISSING_MARKET_DATA",
        "SELL_RESTRICTED",
        "SCENARIO_RESTRICTED",
        "LOCKED_INVENTORY",
        "ZERO_MARKET_VOLUME",
        "PARTICIPATION_CAP_BELOW_LOT",
        "PARTIAL_PARTICIPATION_CAP",
        "PARTIAL_LOCKED_REMAINING",
        "PARTIAL_LOT_REMAINDER",
    )
    if ending_residual_shares == 0:
        primary_bottleneck_code = "COMPLETED"
        primary_bottleneck_zh = "期限内已完全清仓"
    else:
        # 选出对残仓证券出现频次最高的阻滞原因
        blocking_counts = {
            k: v for k, v in reason_counts.items()
            if k in blocking_priority and v > 0
        }
        if blocking_counts:
            primary_bottleneck_code = max(
                blocking_counts.items(),
                key=lambda kv: (kv[1], -blocking_priority.index(kv[0])),
            )[0]
            primary_bottleneck_zh = REASON_LABELS_ZH.get(primary_bottleneck_code, primary_bottleneck_code)
        else:
            primary_bottleneck_code = "NO_LIQUIDATION_CAPACITY"
            primary_bottleneck_zh = REASON_LABELS_ZH["NO_LIQUIDATION_CAPACITY"]

    # 判断当前规模是否通过阈值约束
    fail_reasons: List[str] = []
    if initial_total_value <= ZERO:
        fail_reasons.append("初始组合估值为零")
    if residual_pct > config.capacity_grid.max_residual_pct:
        fail_reasons.append(
            f"期末残仓占比 {format_decimal_str(residual_pct, 2)}% 超过阈值 {config.capacity_grid.max_residual_pct}%"
        )
    if cum_gross_amount == ZERO and initial_total_value > ZERO:
        fail_reasons.append("期限内零成交（无法验证成交费用率）")
    elif cost_bps_vs_traded is not None and cost_bps_vs_traded > config.capacity_grid.max_cost_bps:
        fail_reasons.append(
            f"成交执行成本率 {format_decimal_str(cost_bps_vs_traded, 2)} bps 超过阈值 {config.capacity_grid.max_cost_bps} bps"
        )

    passed = len(fail_reasons) == 0

    # 证券级期末摘要
    per_security: List[Dict[str, Any]] = []
    for h in ordered:
        acc = sec_acc[h.symbol]
        st = state[h.symbol]
        end_val = q_cent(Decimal(st["remaining"]) * h.ref_price)
        per_security.append({
            "symbol": h.symbol,
            "name": h.name,
            "ref_price": str(h.ref_price),
            "lot_size": h.lot_size,
            "initial_shares": h.total_shares,
            "initial_value": format_decimal_str(h.initial_value, 2),
            "traded_shares": acc["traded_shares"],
            "gross_amount": format_decimal_str(acc["gross_amount"], 2),
            "total_cost": format_decimal_str(acc["total_cost"], 2),
            "net_proceeds": format_decimal_str(acc["net_proceeds"], 2),
            "ending_shares": st["remaining"],
            "ending_sellable_shares": st["sellable"],
            "ending_locked_shares": st["locked"],
            "ending_value": format_decimal_str(end_val, 2),
            "ending_residual_pct": format_decimal_str(
                (end_val / h.initial_value * PCT_DIVISOR) if h.initial_value > ZERO else ZERO, 2
            ),
            "last_blocking_reason": acc["last_blocking_reason"],
            "last_blocking_reason_zh": REASON_LABELS_ZH.get(acc["last_blocking_reason"], acc["last_blocking_reason"]),
        })

    # 守恒核对（显式随结果输出供审计）
    share_conservation_ok = (cum_traded_shares + ending_residual_shares == initial_total_shares)
    value_rounding_diff = (cum_gross_amount + ending_residual_value) - initial_total_value
    value_conservation_ok = (value_rounding_diff == ZERO)
    cash_reconciliation_ok = (cum_net_proceeds == cum_gross_amount - cum_total_cost)

    summary = {
        "scenario_id": scenario.scenario_id,
        "label": scenario.label,
        "kind": scenario.kind,
        "description": scenario.description,
        "parameters": scenario.to_dict(),
        "initial_shares": initial_total_shares,
        "initial_value": format_decimal_str(initial_total_value, 2),
        "traded_shares": cum_traded_shares,
        "gross_traded_value": format_decimal_str(cum_gross_amount, 2),
        "progress_pct": format_decimal_str(
            (cum_gross_amount / initial_total_value * PCT_DIVISOR) if initial_total_value > ZERO else ZERO, 2
        ),
        "commission": format_decimal_str(cum_commission, 2),
        "stamp_duty": format_decimal_str(cum_stamp_duty, 2),
        "slippage_cost": format_decimal_str(cum_slippage, 2),
        "impact_cost": format_decimal_str(cum_impact, 2),
        "total_cost": format_decimal_str(cum_total_cost, 2),
        "net_proceeds": format_decimal_str(cum_net_proceeds, 2),
        "ending_residual_shares": ending_residual_shares,
        "ending_residual_value": format_decimal_str(ending_residual_value, 2),
        "residual_pct": format_decimal_str(residual_pct, 2),
        "cost_bps_vs_traded": format_decimal_str(cost_bps_vs_traded, 2) if cost_bps_vs_traded is not None else None,
        "cost_bps_vs_initial": format_decimal_str(cost_bps_vs_initial, 2),
        "primary_bottleneck_code": primary_bottleneck_code,
        "primary_bottleneck_zh": primary_bottleneck_zh,
        "reason_counts": reason_counts,
        "missing_data_events": missing_data_events,
        "market_bar_hits": market_bar_hits,
        "passed": passed,
        "fail_reasons": fail_reasons,
        "conservation": {
            "share_conservation_ok": share_conservation_ok,
            "value_conservation_ok": value_conservation_ok,
            "value_rounding_diff": format_decimal_str(value_rounding_diff, 2),
            "cash_reconciliation_ok": cash_reconciliation_ok,
        },
        # 内部精确 Decimal 值（仅在引擎内使用，不直接序列化）
        "_decimal": {
            "initial_value": initial_total_value,
            "gross_traded_value": cum_gross_amount,
            "total_cost": cum_total_cost,
            "net_proceeds": cum_net_proceeds,
            "ending_residual_value": ending_residual_value,
            "residual_pct": residual_pct,
            "cost_bps_vs_traded": cost_bps_vs_traded,
        },
    }

    return {
        "summary": summary,
        "daily_summary": daily_summary,
        "per_security": per_security,
        "daily_details": daily_details if include_details else [],
    }


def scale_holdings(holdings: Sequence[Holding], scale_multiplier: Decimal) -> List[Holding]:
    """按显式整股向下取整规则（floor_share）缩放持仓。

    规则保证：
    - scaled_total = floor(total_shares * m)
    - scaled_sellable = floor(initial_sellable_shares * m)
    - scaled_locked = scaled_total - scaled_sellable >= 0
    - 若原持仓无锁定股，则缩放后仍无锁定股；若原持仓全锁定，则缩放后仍全锁定。
    - 缩放后 total_shares == 0 的证券被剔除（避免 0 股持仓干扰）。
    """
    scaled: List[Holding] = []
    for h in holdings:
        new_total = floor_int(Decimal(h.total_shares) * scale_multiplier)
        if new_total <= 0:
            continue
        new_sellable = floor_int(Decimal(h.initial_sellable_shares) * scale_multiplier)
        if new_sellable > new_total:
            new_sellable = new_total
        new_locked = new_total - new_sellable
        scaled.append(Holding(
            symbol=h.symbol,
            name=h.name,
            total_shares=new_total,
            initial_sellable_shares=new_sellable,
            locked_shares=new_locked,
            unlock_day=h.unlock_day if new_locked > 0 else None,
            unlock_date=h.unlock_date if new_locked > 0 else None,
            ref_price=h.ref_price,
            lot_size=h.lot_size,
        ))
    return scaled


def _strip_internal_decimals(scenario_result: Dict[str, Any]) -> Dict[str, Any]:
    """移除仅供内部比较的 _decimal 字段，确保结果完全 JSON 可序列化。"""
    cleaned = dict(scenario_result)
    summary = dict(scenario_result["summary"])
    summary.pop("_decimal", None)
    cleaned["summary"] = summary
    return cleaned


def search_capacity_grid(
    holdings: Sequence[Holding],
    market_schedule: ParsedMarketSchedule,
    config: EngineConfig,
) -> Dict[str, Any]:
    """有界离散网格穷举规模倍数搜索（禁止二分假设单调性）。

    逐点检验所有已启用情景（基准 + 全部压力情景），记录：
    - 联合最大可接受规模（同时通过全部已启用情景的最大网格倍数与对应实际初始估值）
    - 各单情景各自的最大可接受规模
    - 非单调跳跃检测（若存在 m1 < m2 且 m1 失败而 m2 通过，则明确标记！）
    - 明确状态：NO_MARKET_DATA / ALL_FAILED / HIT_UPPER_BOUND / OK_FOUND
    """
    grid_cfg = config.capacity_grid
    scales = grid_cfg.grid_scales()
    base_initial_value = sum((h.initial_value for h in holdings), ZERO.quantize(CENT))

    # 检查是否存在任何有效行情数据覆盖当前持仓与期限
    any_market_bar = False
    for day in range(1, config.horizon_days + 1):
        for h in holdings:
            if (day, h.symbol) in market_schedule.bars:
                any_market_bar = True
                break
        if any_market_bar:
            break

    grid_rows: List[Dict[str, Any]] = []
    joint_pass_flags: List[Tuple[Decimal, bool, Decimal]] = []
    per_sc_pass: Dict[str, List[Tuple[Decimal, bool, Decimal]]] = {
        sc.scenario_id: [] for sc in config.scenarios
    }
    total_missing_data_cells = 0
    comparable_grid_points = 0
    closest_failed = None
    closest_rank = None

    for scale in scales:
        scaled_h = scale_holdings(holdings, scale)
        actual_init_val = sum((h.initial_value for h in scaled_h), ZERO.quantize(CENT))
        actual_init_shares = sum(h.total_shares for h in scaled_h)
        effective_ratio = (
            actual_init_val / base_initial_value if base_initial_value > ZERO else ZERO
        )

        sc_evals: Dict[str, Dict[str, Any]] = {}
        all_passed = len(scaled_h) > 0 and actual_init_val > ZERO
        comparable = all_passed
        breaches: List[Dict[str, Any]] = []

        for sc in config.scenarios:
            if not scaled_h:
                sc_passed = False
                sc_evals[sc.scenario_id] = {
                    "passed": False,
                    "residual_pct": "100.00",
                    "cost_bps_vs_traded": None,
                    "net_proceeds": "0.00",
                    "fail_reasons": ["整股缩放后组合股数为 0"],
                    "missing_data_events": 0,
                }
            else:
                res = simulate_scenario(
                    scaled_h, market_schedule, config, sc, include_details=False
                )
                s = res["summary"]
                sc_passed = bool(s["passed"])
                precise = s["_decimal"]
                cost_bps = precise["cost_bps_vs_traded"]
                if cost_bps is None:
                    comparable = False
                else:
                    for metric, value, limit in (
                        ("residual", precise["residual_pct"], grid_cfg.max_residual_pct),
                        ("cost", cost_bps / PCT_DIVISOR, grid_cfg.max_cost_bps / PCT_DIVISOR),
                    ):
                        if value > limit:
                            breaches.append({"scenario": sc.scenario_id, "metric": metric,
                                             "actual_pct": value, "limit_pct": limit, "gap_pp": value - limit})
                total_missing_data_cells += int(s["missing_data_events"])
                sc_evals[sc.scenario_id] = {
                    "passed": sc_passed,
                    "residual_pct": s["residual_pct"],
                    "cost_bps_vs_traded": s["cost_bps_vs_traded"],
                    "net_proceeds": s["net_proceeds"],
                    "fail_reasons": list(s["fail_reasons"]),
                    "missing_data_events": s["missing_data_events"],
                }

            per_sc_pass[sc.scenario_id].append((scale, sc_passed, actual_init_val))
            if not sc_passed:
                all_passed = False

        if comparable:
            comparable_grid_points += 1
            if not all_passed and breaches:
                rank = (len(breaches), sum(b["gap_pp"] for b in breaches), -scale)
                if closest_rank is None or rank < closest_rank:
                    closest_rank = rank
                    closest_failed = {
                        "multiplier": str(scale),
                        "actual_initial_value": format_decimal_str(actual_init_val, 2),
                        "breaches": [
                            {"scenario": b["scenario"], "metric": b["metric"],
                             **{key: format_decimal_str(b[key], 4) for key in ("actual_pct", "limit_pct", "gap_pp")}}
                            for b in sorted(breaches, key=lambda item: -item["gap_pp"])
                        ],
                    }

        joint_pass_flags.append((scale, all_passed, actual_init_val))
        grid_rows.append({
            "scale_multiplier": str(scale),
            "effective_value_multiplier": format_decimal_str(effective_ratio, 4),
            "actual_initial_shares": actual_init_shares,
            "actual_initial_value": format_decimal_str(actual_init_val, 2),
            "all_scenarios_passed": all_passed,
            "scenarios": sc_evals,
        })

    # 检测非单调性（联合与各单情景）
    non_monotonic_transitions: List[Dict[str, Any]] = []
    for idx in range(len(joint_pass_flags) - 1):
        s_prev, ok_prev, _ = joint_pass_flags[idx]
        s_next, ok_next, _ = joint_pass_flags[idx + 1]
        if (not ok_prev) and ok_next:
            non_monotonic_transitions.append({
                "scope": "joint",
                "from_scale": str(s_prev),
                "to_scale": str(s_next),
                "explanation": f"联合检验在 {s_prev} 倍未通过，但放大到 {s_next} 倍反而通过（常见原因：最低佣金摊薄或整手零股结构变化）",
            })

    per_scenario_max: Dict[str, Dict[str, Any]] = {}
    for sc in config.scenarios:
        flags = per_sc_pass[sc.scenario_id]
        sc_non_mono = False
        for idx in range(len(flags) - 1):
            if (not flags[idx][1]) and flags[idx + 1][1]:
                sc_non_mono = True
                non_monotonic_transitions.append({
                    "scope": sc.scenario_id,
                    "from_scale": str(flags[idx][0]),
                    "to_scale": str(flags[idx + 1][0]),
                    "explanation": f"情景「{sc.label}」在 {flags[idx][0]} 倍未通过，在 {flags[idx + 1][0]} 倍通过",
                })
        passing = [item for item in flags if item[1]]
        if not any_market_bar:
            sc_status = "NO_MARKET_DATA"
            best = None
        elif not passing:
            sc_status = "ALL_FAILED"
            best = None
        else:
            best = passing[-1]  # 网格严格升序，最后一个通过即最大可接受规模
            sc_status = "HIT_UPPER_BOUND" if best[0] == scales[-1] else "OK_FOUND"

        per_scenario_max[sc.scenario_id] = {
            "scenario_id": sc.scenario_id,
            "label": sc.label,
            "status": sc_status,
            "max_scale_multiplier": str(best[0]) if best else None,
            "actual_initial_value": format_decimal_str(best[2], 2) if best else None,
            "effective_value_multiplier": (
                format_decimal_str(best[2] / base_initial_value, 4)
                if (best and base_initial_value > ZERO) else None
            ),
            "hit_upper_bound": bool(best and best[0] == scales[-1]),
            "hit_lower_bound_only": bool(best and len(passing) == 1 and best[0] == scales[0]),
            "non_monotonic_detected": sc_non_mono,
        }

    # 联合最大规模与全局状态判定
    joint_passing = [item for item in joint_pass_flags if item[1]]
    if not any_market_bar:
        capacity_status = "NO_MARKET_DATA"
        status_zh = "缺市场数据：所选期限内未匹配到任何持仓行情，无法测算有效容量"
        joint_best = None
    elif not joint_passing:
        capacity_status = "ALL_FAILED"
        status_zh = f"全候选失败：在 {grid_cfg.min_scale}~{grid_cfg.max_scale} 倍网格内无规模同时满足所有情景阈值"
        joint_best = None
    else:
        joint_best = joint_passing[-1]
        if joint_best[0] == scales[-1]:
            capacity_status = "HIT_UPPER_BOUND"
            status_zh = (
                f"命中网格上限：最大可接受规模达到搜索上限 {joint_best[0]} 倍"
                f"（实际初始估值 {format_decimal_str(joint_best[2], 2)} 元），真实容量可能更高"
            )
        else:
            capacity_status = "OK_FOUND"
            status_zh = (
                f"网格内确定最大容量：{joint_best[0]} 倍"
                f"（实际初始估值 {format_decimal_str(joint_best[2], 2)} 元）"
            )

    hit_lower_bound_failed = bool(joint_pass_flags and not joint_pass_flags[0][1])
    hit_upper_bound = bool(joint_best and joint_best[0] == scales[-1])
    non_monotonic_detected = len(non_monotonic_transitions) > 0
    missing_data_warning = (not any_market_bar) or (total_missing_data_cells > 0)

    return {
        "method": "bounded_discrete_grid_exhaustive",
        "binary_search_used": False,
        "status": capacity_status,
        "status_zh": status_zh,
        "grid_config": grid_cfg.to_dict(),
        "base_initial_value": format_decimal_str(base_initial_value, 2),
        "joint_max_scale_multiplier": str(joint_best[0]) if joint_best else None,
        "joint_actual_initial_value": format_decimal_str(joint_best[2], 2) if joint_best else None,
        "joint_effective_value_multiplier": (
            format_decimal_str(joint_best[2] / base_initial_value, 4)
            if (joint_best and base_initial_value > ZERO) else None
        ),
        "hit_upper_bound": hit_upper_bound,
        "hit_lower_bound_failed": hit_lower_bound_failed,
        "non_monotonic_detected": non_monotonic_detected,
        "non_monotonic_transitions": non_monotonic_transitions,
        "missing_data_warning": missing_data_warning,
        "missing_data_total_events": total_missing_data_cells,
        "closest_failed_grid": closest_failed if capacity_status == "ALL_FAILED" else None,
        "comparable_grid_points": comparable_grid_points,
        "per_scenario": per_scenario_max,
        "grid_evaluations": grid_rows,
    }


def validate_workload(
    holdings: Sequence[Holding],
    config: EngineConfig,
) -> List[ValidationIssue]:
    """运行前校验总计算量（股票数 × 期限 × 情景数 × 网格点）不超过安全上限。"""
    grid_count = len(config.capacity_grid.grid_scales())
    total_work = len(holdings) * config.horizon_days * len(config.scenarios) * grid_count
    if total_work > MAX_TOTAL_WORK:
        return [ValidationIssue(
            source="config",
            code="WORKLOAD_TOO_LARGE",
            message=(
                f"运行前工作量校验失败：股票数({len(holdings)}) × 期限({config.horizon_days}) × "
                f"情景数({len(config.scenarios)}) × 网格点({grid_count}) = {total_work} > 上限 {MAX_TOTAL_WORK}"
            ),
        )]
    return []


def run_portfolio_stress_test(
    holdings: Sequence[Holding],
    market_schedule: ParsedMarketSchedule,
    config: EngineConfig,
    *,
    include_details: bool = True,
) -> Dict[str, Any]:
    """运行完整的多情景组合退出压力测试与离散网格容量评估（纯函数）。"""
    work_issues = validate_workload(holdings, config)
    if work_issues:
        raise ValueError(work_issues[0].message)

    scenario_results: List[Dict[str, Any]] = []
    for sc in config.scenarios:
        res = simulate_scenario(
            holdings=holdings,
            market_schedule=market_schedule,
            config=config,
            scenario=sc,
            include_details=include_details,
        )
        scenario_results.append(_strip_internal_decimals(res))

    capacity = search_capacity_grid(
        holdings=holdings,
        market_schedule=market_schedule,
        config=config,
    )

    ordered_holdings = order_holdings(holdings, market_schedule, config.horizon_days, config.sell_order)
    base_initial_value = sum((h.initial_value for h in ordered_holdings), ZERO.quantize(CENT))
    base_initial_shares = sum(h.total_shares for h in ordered_holdings)
    missing_cells = [
        {"day_index": d, "trade_date": market_schedule.day_dates.get(d, f"D{d:02d}"), "symbol": h.symbol}
        for d in range(1, config.horizon_days + 1)
        for h in ordered_holdings
        if (d, h.symbol) not in market_schedule.bars
    ]

    return {
        "engine_version": "1.0.0",
        "methodology": {
            "valuation_basis": "fixed_reference_price_at_t0",
            "valuation_note": "所有初始持仓、成交额与期末残仓均按固定参考价 ref_price（元）估值，剥离价格涨跌噪声以检验库存与现金守恒。",
            "residual_ratio_denominator": "initial_portfolio_value",
            "cost_ratio_constraint_denominator": "gross_traded_value",
            "cost_ratio_also_reported_against": "initial_portfolio_value",
            "currency_unit": "CNY (元，分位 0.01 ROUND_HALF_UP 舍入)",
            "share_rounding": "ROUND_DOWN（向下取整股）",
            "lot_rule": (
                "启用整手限制；允许最后清仓零股一次卖出"
                if (config.enforce_lot_size and config.allow_final_odd_lot)
                else ("启用严格整手限制；零股不予成交" if config.enforce_lot_size else "不启用整手限制（允许逐股卖出）")
            ),
            "scenario_isolation": "各压力情景严格独立基于初始持仓与行情快照运行，互不继承残仓。",
            "capacity_search": "有界离散网格穷举（禁用二分查找，防止最低佣金与整手导致的非单调漏解）。",
            "data_disclaimer": "模型为历史或合成假设情景下的退出估算，合成样例数值不代表真实市场成交结果。",
        },
        "portfolio_overview": {
            "security_count": len(ordered_holdings),
            "initial_total_shares": base_initial_shares,
            "initial_sellable_shares": sum(h.initial_sellable_shares for h in ordered_holdings),
            "initial_locked_shares": sum(h.locked_shares for h in ordered_holdings),
            "initial_value": format_decimal_str(base_initial_value, 2),
            "holdings": [h.to_dict() for h in ordered_holdings],
        },
        "normalized_config": config.to_dict(),
        "missing_data_report": {
            "has_missing_data": bool(missing_cells),
            "missing_count": len(missing_cells),
            "missing_cells": missing_cells[:50],
        },
        "scenarios": scenario_results,
        "capacity": capacity,
    }


# ---------------------------------------------------------------------------
# 规范化与防公式注入 CSV 导出
# ---------------------------------------------------------------------------

def _write_safe_csv(headers: Sequence[str], rows: Iterable[Sequence[Tuple[Any, bool]]]) -> str:
    """生成带防 CSV 公式注入转义的 UTF-8 CSV 文本。

    每个单元格为 (value, is_numeric) 元组；文本列经过 neutralize_csv_cell 防护。
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([neutralize_csv_cell(h, numeric=False) for h in headers])
    for row in rows:
        writer.writerow([neutralize_csv_cell(val, numeric=is_num) for val, is_num in row])
    return buf.getvalue()


def export_normalized_holdings_csv(holdings: Sequence[Holding]) -> str:
    headers = [
        "symbol", "name", "total_shares", "initial_sellable_shares",
        "locked_shares", "unlock_day", "ref_price", "lot_size",
    ]
    rows = []
    for h in sorted(holdings, key=lambda x: x.symbol):
        rows.append([
            (h.symbol, False),
            (h.name, False),
            (h.total_shares, True),
            (h.initial_sellable_shares, True),
            (h.locked_shares, True),
            ("" if h.unlock_day is None else h.unlock_day, True),
            (str(h.ref_price), True),
            (h.lot_size, True),
        ])
    return _write_safe_csv(headers, rows)


def export_normalized_market_csv(market_schedule: ParsedMarketSchedule) -> str:
    headers = ["day_index", "trade_date", "symbol", "ref_volume", "tradable", "restriction_note"]
    rows = []
    for key in sorted(market_schedule.bars.keys()):
        bar = market_schedule.bars[key]
        rows.append([
            (bar.day_index, True),
            (bar.trade_date, False),
            (bar.symbol, False),
            (bar.ref_volume, True),
            (1 if bar.tradable else 0, True),
            (bar.restriction_note, False),
        ])
    return _write_safe_csv(headers, rows)


def export_summary_csv(result: Dict[str, Any]) -> str:
    headers = [
        "scenario_id", "label", "initial_value_cny", "gross_traded_value_cny",
        "progress_pct", "commission_cny", "stamp_duty_cny", "slippage_cost_cny",
        "impact_cost_cny", "total_cost_cny", "net_proceeds_cny",
        "ending_residual_value_cny", "residual_pct", "cost_bps_vs_traded",
        "cost_bps_vs_initial", "primary_bottleneck", "passed_at_1x",
        "scenario_max_scale", "scenario_max_initial_value_cny",
    ]
    cap_per_sc = result.get("capacity", {}).get("per_scenario", {})
    rows = []
    for sc in result.get("scenarios", []):
        s = sc["summary"]
        c = cap_per_sc.get(s["scenario_id"], {})
        rows.append([
            (s["scenario_id"], False),
            (s["label"], False),
            (s["initial_value"], True),
            (s["gross_traded_value"], True),
            (s["progress_pct"], True),
            (s["commission"], True),
            (s["stamp_duty"], True),
            (s["slippage_cost"], True),
            (s["impact_cost"], True),
            (s["total_cost"], True),
            (s["net_proceeds"], True),
            (s["ending_residual_value"], True),
            (s["residual_pct"], True),
            ("" if s["cost_bps_vs_traded"] is None else s["cost_bps_vs_traded"], True),
            (s["cost_bps_vs_initial"], True),
            (s["primary_bottleneck_zh"], False),
            ("PASS" if s["passed"] else "FAIL", False),
            ("" if c.get("max_scale_multiplier") is None else c["max_scale_multiplier"], True),
            ("" if c.get("actual_initial_value") is None else c["actual_initial_value"], True),
        ])
    return _write_safe_csv(headers, rows)


def export_details_csv(result: Dict[str, Any], scenario_id: Optional[str] = None) -> str:
    headers = [
        "scenario_id", "day_index", "trade_date", "symbol", "name", "ref_price",
        "start_remaining_shares", "unlocked_today_shares", "start_sellable_shares",
        "start_locked_shares", "ref_volume", "eff_volume", "raw_cap_shares",
        "exec_shares", "gross_amount_cny", "commission_cny", "stamp_duty_cny",
        "slippage_cost_cny", "impact_cost_cny", "total_cost_cny", "net_proceeds_cny",
        "realized_participation_pct", "ending_remaining_shares", "ending_remaining_value_cny",
        "reason_code", "reason_zh", "market_note",
    ]
    rows = []
    for sc in result.get("scenarios", []):
        if scenario_id and sc["summary"]["scenario_id"] != scenario_id:
            continue
        for d in sc.get("daily_details", []):
            rows.append([
                (d["scenario_id"], False),
                (d["day_index"], True),
                (d["trade_date"], False),
                (d["symbol"], False),
                (d["name"], False),
                (d["ref_price"], True),
                (d["start_remaining_shares"], True),
                (d["unlocked_today_shares"], True),
                (d["start_sellable_shares"], True),
                (d["start_locked_shares"], True),
                ("" if d["ref_volume"] is None else d["ref_volume"], True),
                (d["eff_volume"], True),
                (d["raw_cap_shares"], True),
                (d["exec_shares"], True),
                (d["gross_amount"], True),
                (d["commission"], True),
                (d["stamp_duty"], True),
                (d["slippage_cost"], True),
                (d["impact_cost"], True),
                (d["total_cost"], True),
                (d["net_proceeds"], True),
                (d["realized_participation_pct"], True),
                (d["ending_remaining_shares"], True),
                (d["ending_remaining_value"], True),
                (d["reason_code"], False),
                (d["reason_zh"], False),
                (d["market_note"], False),
            ])
    return _write_safe_csv(headers, rows)


def canonical_json(data: Any) -> str:
    """生成键序稳定的规范化 JSON 文本（便于校验一致性与导出重算）。"""
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
