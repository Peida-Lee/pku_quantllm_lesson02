"""Catalog, declarative block packs, and compilation for the workbench."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
import re

from . import engine

PACK_FORMAT = "cow-block-pack"
PACK_VERSION = 1
MAX_DEFINITIONS = 40
MAX_STEPS = 16
MAX_WORKSPACE = 96
MAX_OPERATIONS = 192
KEY = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
CATEGORIES = {
    "starter": "入门流程", "data": "持仓与数据", "time": "期限与成交", "cost": "费用与冲击",
    "liquidity": "流动性情景", "restrictions": "交易限制情景", "stress": "费用与组合情景",
    "capacity": "规模与验收", "custom": "我的积木",
}
CATALOG = {}


def number(label, default, minimum, maximum, unit="", *, integer=False):
    return {"label": label, "kind": "integer" if integer else "number", "default": default,
            "min": minimum, "max": maximum, "unit": unit}


def choice(label, default, **options):
    return {"label": label, "kind": "choice", "default": default, "options": options}


def string(label, default="", kind="text", required=False):
    return {"label": label, "kind": kind, "default": default, "required": required}


def boolean(label, default):
    return {"label": label, "kind": "boolean", "default": default}


def register(key, category, title, description, kind, fields=None, *, target=None, fixed=None):
    CATALOG[key] = {"key": key, "category": category, "title": title, "description": description,
                    "kind": kind, "fields": fields or {}, "target": target, "fixed": fixed or {}}


def setting(key, category, title, description, target, name, spec):
    register(key, category, title, description, "setting", {name: spec}, target=target)


def preset(key, category, title, description, **parameters):
    register(key, category, title, description, "scenario", fixed=parameters)


for code, title, desc, spec in (
    ("keep_symbols", "只保留指定证券", "按完整证券代码选择，保留前导零", string("证券代码", "000001", "symbols", True)),
    ("exclude_symbols", "排除指定证券", "从本次组合移除指定证券", string("证券代码", "000001", "symbols", True)),
    ("symbol_prefix", "保留代码前缀", "按证券代码开头筛选", string("前缀", "00", required=True)),
    ("min_price", "最低参考价", "保留参考价达到下限的证券", number("最低价格", 5, .01, 1_000_000, "元")),
    ("max_price", "最高参考价", "保留参考价未超过上限的证券", number("最高价格", 100, .01, 1_000_000, "元")),
    ("min_shares", "最少持仓股数", "剔除低于股数门槛的持仓", number("最少股数", 1000, 1, engine.MAX_SHARES, "股", integer=True)),
    ("max_shares", "最多持仓股数", "剔除高于股数门槛的持仓", number("最多股数", 100000, 1, engine.MAX_SHARES, "股", integer=True)),
    ("min_value", "最低持仓市值", "按固定参考价计算单只证券初始市值", number("最低市值", 10000, 0, 10**16, "元")),
    ("max_value", "最高持仓市值", "保留初始市值未超过上限的证券", number("最高市值", 1000000, .01, 10**16, "元")),
    ("top_value", "保留市值最大的 N 只", "先按初始持仓市值降序，再按证券代码排序", number("证券数", 3, 1, 500, "只", integer=True)),
    ("minimum_volume", "首日参考量下限", "按首日已提供的参考成交量筛选，缺量的证券不入选", number("参考量", 1000, 0, engine.MAX_REF_VOLUME, "股", integer=True)),
    ("scale_portfolio", "缩放初始组合", "同比例调整总股数和初始可卖量，按整股向下取整", number("持仓倍数", .5, .01, 100, "倍")),
):
    register(code, "data", title, desc, "filter", {"value": spec})
register("exclude_locked", "data", "排除含锁定股的证券", "只保留初始全部可卖的证券", "filter")
register("only_locked", "data", "只保留含锁定股的证券", "查看当前存在锁定库存的证券", "filter")

for args in (
    ("set_days", "time", "设定退出期限", "覆盖主流程中的交易日期限", "horizon", "days", number("交易日", 8, 1, 250, "天", integer=True)),
    ("set_participation", "time", "设定参与率上限", "用参考成交量估算每只证券的每日可卖上限", "participation", "pct", number("参与率", 10, .01, 100, "%")),
    ("default_lot", "time", "设定默认每手股数", "只填补 CSV 中缺失的每手股数", "portfolio", "lot", number("每手股数", 100, 1, engine.MAX_LOT_SIZE, "股", integer=True)),
    ("enforce_lot", "time", "切换整手交易", "启用每只证券的整手卖出规则", "portfolio", "enforce_lot_size", boolean("按整手", True)),
    ("final_odd_lot", "time", "切换尾仓零股清算", "允许在单笔可清完时卖出尾仓零股", "portfolio", "allow_final_odd_lot", boolean("允许尾仓零股", True)),
    ("sell_order", "time", "选择逐日记账顺序", "各证券的成交容量独立，顺序用于组织计算和明细", "portfolio", "sell_order", choice("顺序", "symbol_asc", symbol_asc="代码升序", value_desc="市值优先", illiquid_first="难卖优先")),
    ("commission", "cost", "设定佣金率", "成交额乘以佣金率，再与最低佣金比较", "fees", "commission_bps", number("佣金", 3, 0, 1000, "bps")),
    ("minimum_fee", "cost", "设定最低佣金", "每只有成交的证券每日应用最低佣金", "fees", "min_fee", number("最低佣金", 5, 0, 10000, "元")),
    ("levy", "cost", "设定卖出税费", "设置按成交金额计入的税费", "fees", "levy_bps", number("税费", 5, 0, 1000, "bps")),
    ("slippage", "cost", "设定固定滑点", "按成交额与固定基点计算", "fees", "slippage_bps", number("滑点", 5, 0, 2000, "bps")),
    ("impact", "cost", "设定冲击系数", "与实际成交参与率共同决定冲击费用", "fees", "impact_bps", number("冲击系数", 100, 0, 5000, "bps")),
    ("impact_model", "cost", "选择冲击模型", "按实际成交参与率或其平方根计算冲击", "fees", "impact_model", choice("模型", "linear", linear="线性", sqrt="平方根")),
    ("residual_limit", "capacity", "设定期末残仓上限", "残仓率以初始组合估值为分母", "horizon", "max_residual_pct", number("残仓上限", 5, 0, 100, "%")),
    ("cost_limit", "capacity", "设定执行费用上限", "费用率以毛成交额为分母", "horizon", "max_cost_pct", number("费用上限", 2, 0, 100, "%")),
    ("grid_min", "capacity", "设定扫描起点", "以原始组合规模倍数表示", "horizon", "grid_min_scale", number("起点", .25, .01, 100, "倍")),
    ("grid_max", "capacity", "设定扫描上限", "以原始组合规模倍数表示", "horizon", "grid_max_scale", number("上限", 3, .01, 100, "倍")),
    ("grid_step", "capacity", "设定规模步长", "逐个穷举网格点，最多 200 点", "horizon", "grid_step_scale", number("步长", .25, .01, 50, "倍")),
):
    setting(*args)

register("fee_bundle", "cost", "佣金、税费与滑点", "集中设置固定交易费用", "setting", {
    "commission_bps": number("佣金", 3, 0, 1000, "bps"), "min_fee": number("最低佣金", 5, 0, 10000, "元"),
    "levy_bps": number("税费", 5, 0, 1000, "bps"), "slippage_bps": number("滑点", 2, 0, 2000, "bps"),
}, target="fees")
register("grid_range", "capacity", "规模扫描区间", "同时设置起点、上限和步长", "setting", {
    "grid_min_scale": number("起点", .25, .01, 100, "倍"), "grid_max_scale": number("上限", 3, .01, 100, "倍"),
    "grid_step_scale": number("步长", .25, .01, 50, "倍"),
}, target="horizon")
for key, title, label, default, maximum, desc in (
    ("min_coverage", "行情覆盖率门槛", "最低覆盖", 95, 100, "缺行情单元计入分母，覆盖不足时暂停计算"),
    ("max_concentration", "单只证券集中度门槛", "最高占比", 50, 100, "单只证券占初始组合市值超过门槛时暂停计算"),
    ("max_locked", "锁定库存市值门槛", "锁定上限", 30, 100, "初始锁定股的市值占比超过门槛时暂停计算"),
):
    register(key, "capacity", title, desc, "guard", {"value": number(label, default, 0, maximum, "%")})
register("min_assets", "capacity", "最少证券数门槛", "组合筛选后证券数不足时暂停计算", "guard",
         {"value": number("证券数", 2, 1, 500, "只", integer=True)})

for pct in (90, 75, 60, 50, 35, 25, 10):
    preset(f"volume_{pct}", "liquidity", f"参考成交量降至 {pct}%", f"所有证券的参考成交量按原来的 {pct}% 估算",
           liquidity_multiplier=pct / 100)
for pct in (75, 50, 25):
    preset(f"participation_{pct}", "liquidity", f"参与率上限降至 {pct}%", f"当前参与率上限乘以 {pct}%",
           participation_multiplier=pct / 100)
for n in (1, 2, 3, 5):
    preset(f"freeze_first_{n}", "restrictions", f"前 {n} 个交易日禁卖", "用连续禁卖日模拟退出受阻",
           restricted_days=list(range(1, n + 1)))
for multiple in (1.5, 2, 3):
    preset(f"commission_{str(multiple).replace('.', '_')}x", "stress", f"佣金及最低佣金 {multiple} 倍", "同比提高佣金和最低收费",
           commission_multiplier=multiple, min_commission_multiplier=multiple)
for multiple in (2, 3, 5):
    preset(f"impact_{multiple}x", "stress", f"冲击成本 {multiple} 倍", "只增加成交冲击系数", impact_multiplier=multiple)
for multiple in (2, 3):
    preset(f"slippage_{multiple}x", "stress", f"固定滑点 {multiple} 倍", "按设定的固定滑点乘以指定倍数", slippage_multiplier=multiple)
    preset(f"levy_{multiple}x", "stress", f"卖出税费 {multiple} 倍", "只改变卖出税费", stamp_duty_multiplier=multiple)
preset("zero_fees", "stress", "零费用教学对照", "各项执行费用均为零，便于对照成交进度",
       commission_multiplier=0, min_commission_multiplier=0, stamp_duty_multiplier=0, slippage_multiplier=0, impact_multiplier=0)
preset("combined_tight", "stress", "缩量与高费叠加", "参考量减半、参与率上限减半、佣金和冲击翻倍",
       liquidity_multiplier=.5, participation_multiplier=.5, commission_multiplier=2, min_commission_multiplier=2, impact_multiplier=2)
preset("combined_freeze", "stress", "停卖后缩量", "前两日禁卖，允许卖出后参考量为原来的 35%",
       liquidity_multiplier=.35, restricted_days=[1, 2])

MULTIPLIERS = {
    "liquidity_multiplier": number("参考量倍数", 1, 0, 10, "倍"),
    "participation_multiplier": number("参与率倍数", 1, 0, 10, "倍"),
    "commission_multiplier": number("佣金倍数", 1, 0, 50, "倍"),
    "min_commission_multiplier": number("最低佣金倍数", 1, 0, 50, "倍"),
    "stamp_duty_multiplier": number("税费倍数", 1, 0, 50, "倍"),
    "slippage_multiplier": number("滑点倍数", 1, 0, 50, "倍"),
    "impact_multiplier": number("冲击倍数", 1, 0, 50, "倍"),
}
for key, category, title, names in (
    ("volume_custom", "liquidity", "自定参考量和参与率", ("liquidity_multiplier", "participation_multiplier")),
    ("fee_stress_custom", "stress", "自定费用压力", tuple(MULTIPLIERS)[2:]),
    ("restriction_custom", "restrictions", "自定禁卖日和证券", ("restricted_days", "restricted_symbols")),
    ("scenario_custom", "stress", "自定联合压力情景", (*MULTIPLIERS, "restricted_days", "restricted_symbols")),
):
    fields = {"label": string("情景名称", title, required=True)}
    templates = {**MULTIPLIERS, "restricted_days": string("禁卖交易日", "", "days"),
                 "restricted_symbols": string("全期禁卖代码", "", "symbols")}
    fields.update({name: templates[name] for name in names})
    register(key, category, title, "新增一个独立情景，各字段只作用于本情景", "scenario", fields)


def catalog_response():
    return {"version": PACK_VERSION, "categories": CATEGORIES, "blocks": list(CATALOG.values()),
            "limits": {"definitions": MAX_DEFINITIONS, "workspace": MAX_WORKSPACE, "steps": MAX_STEPS}}


def text_value(raw, label, limit, required=True):
    if not isinstance(raw, str) or len(raw) > limit or engine.CONTROL_CHAR_RE.search(raw):
        raise ValueError(f"{label}须为不超过 {limit} 字的文本")
    value = raw.strip()
    if required and not value:
        raise ValueError(f"{label}不能为空")
    return value


def identifier(raw, label):
    if not isinstance(raw, str) or not KEY.fullmatch(raw):
        raise ValueError(f"{label}须以小写英文字母开头，仅包含小写字母、数字、短横线或下划线")
    return raw


def read_value(raw, spec):
    label, kind = spec["label"], spec["kind"]
    if kind == "boolean":
        if type(raw) is not bool:
            raise ValueError(f"{label}须为开或关")
        return raw
    if kind == "choice":
        if not isinstance(raw, str) or raw not in spec["options"]:
            raise ValueError(f"{label}不是可用选项")
        return raw
    if kind in {"number", "integer"}:
        value = engine.parse_int_strict(raw, label) if kind == "integer" else engine.parse_decimal(raw, label)
        if not Decimal(str(spec["min"])) <= value <= Decimal(str(spec["max"])):
            raise ValueError(f"{label}须在 {spec['min']} 至 {spec['max']} 之间")
        if kind == "number" and value != value.quantize(Decimal("0.0001")):
            raise ValueError(f"{label}最多保留四位小数")
        if kind == "integer":
            return value
        converted = float(value)
        return converted if Decimal(str(converted)) == value else str(value)
    text = text_value(raw, label, 1000 if kind in {"symbols", "days"} else 80, spec.get("required", False))
    if kind == "days":
        engine._parse_int_list(text, label)
    elif kind == "symbols":
        parts = [part for part in re.split(r"[,，\s]+", text) if part]
        if any(len(part) > 32 for part in parts) or (spec.get("required") and not parts):
            raise ValueError(f"{label}须填写有效的证券代码，每个代码最多 32 字")
    return text


def primitive_values(entry, overrides):
    fields = entry["fields"]
    if not isinstance(overrides, dict) or overrides.keys() - fields.keys():
        raise ValueError(f"“{entry['title']}”包含未知参数")
    return {key: read_value(overrides.get(key, spec["default"]), spec) for key, spec in fields.items()}


def validate_definition(raw):
    allowed = {"id", "title", "description", "inputs", "steps"}
    if not isinstance(raw, dict) or raw.keys() - allowed:
        raise ValueError("积木定义只能包含 id、title、description、inputs 和 steps")
    key = identifier(raw.get("id"), "积木标识")
    title = text_value(raw.get("title"), "积木名称", 48)
    description = text_value(raw.get("description", ""), "说明", 180, False)
    inputs = raw.get("inputs", [])
    steps = raw.get("steps")
    if not isinstance(inputs, list) or len(inputs) > 24:
        raise ValueError("每个自定义积木最多开放 24 个参数")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"每个自定义积木需要 1 至 {MAX_STEPS} 个动作")
    names = {}
    for item in inputs:
        if not isinstance(item, dict) or item.keys() != {"id", "label", "default"}:
            raise ValueError("开放参数须包含 id、label 和 default")
        name = identifier(item["id"], "参数标识")
        if name in names:
            raise ValueError(f"参数标识 {name} 重复")
        names[name] = {"id": name, "label": text_value(item["label"], "参数名称", 32), "default": item["default"]}
    specs = {}
    output_steps = []
    for step in steps:
        if not isinstance(step, dict) or step.keys() - {"block", "values"}:
            raise ValueError("动作须包含预制积木 block 与可选的 values")
        code = identifier(step.get("block"), "动作积木")
        if code not in CATALOG:
            raise ValueError(f"未知动作 {code}。自定义积木使用预制动作组成")
        fields = CATALOG[code]["fields"]
        values = step.get("values", {})
        if not isinstance(values, dict) or values.keys() - fields.keys():
            raise ValueError(f"{code} 包含未知参数")
        normalized = {}
        for label, value in values.items():
            spec = fields[label]
            if isinstance(value, dict):
                if value.keys() != {"input"} or not isinstance(value["input"], str) or value["input"] not in names:
                    raise ValueError(f"{code}.{label} 引用了不存在的开放参数")
                name = value["input"]
                names[name]["default"] = read_value(names[name]["default"], spec)
                previous = specs.get(name)
                shape = {k: v for k, v in spec.items() if k not in {"label", "default"}}
                if previous is not None and previous != shape:
                    raise ValueError(f"开放参数 {name} 引用的字段类型或范围不同")
                specs[name] = shape
                normalized[label] = {"input": name}
            else:
                normalized[label] = read_value(value, spec)
        output_steps.append({"block": code, "values": normalized})
    if names.keys() - specs.keys():
        raise ValueError("所有开放参数必须至少用于一个动作")
    definition = {"id": key, "title": title, "description": description, "inputs": list(names.values()), "steps": output_steps}
    fields = {name: {**specs[name], "label": row["label"], "default": row["default"]} for name, row in names.items()}
    return definition, fields


def validate_pack(document):
    if not isinstance(document, dict) or document.keys() - {"format", "version", "blocks"}:
        raise ValueError("积木包须包含 format、version 和 blocks")
    if document.get("format") != PACK_FORMAT or type(document.get("version")) is not int or document["version"] != PACK_VERSION:
        raise ValueError("积木包格式或版本不受支持")
    rows = document.get("blocks")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_DEFINITIONS:
        raise ValueError(f"每个积木包须包含 1 至 {MAX_DEFINITIONS} 个定义")
    known = {}
    for position, row in enumerate(rows, 1):
        try:
            item, fields = validate_definition(row)
            if item["id"] in known:
                raise ValueError(f"积木标识 {item['id']} 重复")
            known[item["id"]] = {"definition": item, "fields": fields}
        except ValueError as exc:
            raise ValueError(f"积木包第 {position} 项：{exc}") from exc
    return list(known.values())


def expand_custom(block):
    definition, fields = validate_definition(block.get("definition"))
    overrides = block.get("values", {})
    if not isinstance(overrides, dict) or overrides.keys() - fields.keys():
        raise ValueError(f"“{definition['title']}”包含未知参数")
    values = {key: read_value(overrides.get(key, spec["default"]), spec) for key, spec in fields.items()}
    return [(step["block"], {
        key: values[val["input"]] if isinstance(val, dict) else val
        for key, val in step["values"].items()
    }) for step in definition["steps"]]


@dataclass
class ExpandedPlan:
    blocks: list = field(default_factory=list)
    transforms: list = field(default_factory=list)
    guards: list = field(default_factory=list)
    trace: list = field(default_factory=list)


SETTING_ALIASES = {"days": "horizon_days", "pct": "max_participation_pct",
                   "min_fee": "min_commission_cny", "levy_bps": "stamp_duty_bps",
                   "impact_bps": "impact_coeff_bps", "max_cost_pct": "max_cost_bps"}


def expand_workspace(blocks):
    """Apply settings in workspace order. Standard structural blocks retain their existing order."""
    if not isinstance(blocks, list) or len(blocks) > MAX_WORKSPACE:
        raise ValueError(f"工作台须为积木列表，最多 {MAX_WORKSPACE} 块")
    plan = ExpandedPlan()
    new_scenarios, overrides = [], {}
    for offset, block in enumerate(blocks, 1):
        if not isinstance(block, dict):
            raise ValueError(f"第 {offset} 块积木不是对象")
        block_type = block.get("type")
        if not isinstance(block_type, str):
            raise ValueError(f"第 {offset} 块积木缺少类型")
        if block_type not in {"catalog", "custom"}:
            plan.blocks.append(deepcopy(block))
            continue
        try:
            if block_type == "catalog":
                if block.keys() - {"type", "key", "values"}:
                    raise ValueError("预制积木只接受 type、key 和 values")
                operations = [(identifier(block.get("key"), "预制积木"), block.get("values", {}))]
            else:
                if block.keys() - {"type", "definition", "values"}:
                    raise ValueError("自定义积木只接受 type、definition 和 values")
                operations = expand_custom(block)
            if len(plan.trace) + len(operations) > MAX_OPERATIONS:
                raise ValueError(f"展开后最多 {MAX_OPERATIONS} 个动作")
            for code, raw in operations:
                if code not in CATALOG:
                    raise ValueError(f"未找到预制积木 {code}")
                entry = CATALOG[code]
                values = {**entry["fixed"], **primitive_values(entry, raw)}
                kind = entry["kind"]
                plan.trace.append({"source_block": offset, "key": code, "title": entry["title"], "values": values})
                if kind == "setting":
                    params = overrides.setdefault(entry["target"], {})
                    for key, value in values.items():
                        params[SETTING_ALIASES.get(key, key)] = (
                            str(Decimal(str(value)) * 100) if key == "max_cost_pct" else value
                        )
                elif kind == "scenario":
                    scenario_id = f"lib_{offset}_{len(plan.trace)}"
                    new_scenarios.append({"type": "scenario", "id": scenario_id, "params": {
                        "scenario_id": scenario_id, "label": entry["title"], "kind": "custom", **values,
                    }})
                elif kind == "filter":
                    plan.transforms.append((code, values.get("value")))
                else:
                    plan.guards.append((code, values["value"]))
        except ValueError as exc:
            raise ValueError(f"第 {offset} 块积木：{exc}") from exc
    for block in plan.blocks:
        target = block["type"].strip().lower()
        target = "fees" if target == "fee" else target
        if target in overrides:
            params = block.get("params")
            block["params"] = {**(params if isinstance(params, dict) else {}), **overrides[target]}
    plan.blocks.extend(new_scenarios)
    return plan


def apply_holding_rules(holdings, schedule, plan, horizon):
    current = holdings
    data_trace = []
    for code, value in plan.transforms:
        before = len(current)
        if code == "scale_portfolio":
            current = engine.scale_holdings(current, Decimal(str(value)))
            if any(item.total_shares > engine.MAX_SHARES for item in current):
                raise ValueError("缩放后单只证券持仓超出股数上限")
        elif code == "top_value":
            current = sorted(current, key=lambda item: (-item.initial_value, item.symbol))[:value]
        else:
            keys = set(engine._parse_symbol_list(value)) if code in {"keep_symbols", "exclude_symbols"} else set()
            threshold = Decimal(str(value)) if code in {"min_price", "max_price", "min_value", "max_value"} else value
            predicates = {
                "keep_symbols": lambda h: h.symbol in keys, "exclude_symbols": lambda h: h.symbol not in keys,
                "symbol_prefix": lambda h: h.symbol.startswith(value),
                "min_price": lambda h: h.ref_price >= threshold, "max_price": lambda h: h.ref_price <= threshold,
                "min_shares": lambda h: h.total_shares >= threshold, "max_shares": lambda h: h.total_shares <= threshold,
                "min_value": lambda h: h.initial_value >= threshold, "max_value": lambda h: h.initial_value <= threshold,
                "exclude_locked": lambda h: not h.locked_shares, "only_locked": lambda h: bool(h.locked_shares),
                "minimum_volume": lambda h: (bar := schedule.bars.get((1, h.symbol))) is not None and bar.ref_volume >= threshold,
            }
            current = [item for item in current if predicates[code](item)]
        data_trace.append({"title": CATALOG[code]["title"], "before": before, "after": len(current)})
        if not current:
            raise ValueError(f"“{CATALOG[code]['title']}”执行后组合为空，请调整积木参数")
    for code, value in plan.guards:
        total = sum(item.initial_value for item in current)
        if code == "min_assets":
            if len(current) < value:
                raise ValueError(f"组合证券数为 {len(current)}，低于要求的 {value} 只")
            continue
        if code == "min_coverage":
            covered = sum((day, holding.symbol) in schedule.bars
                          for holding in current for day in range(1, horizon + 1))
            actual = Decimal(covered * 100) / (len(current) * horizon)
            exceeds = actual < Decimal(str(value))
        else:
            if code == "max_concentration":
                numerator = max(item.initial_value for item in current)
            else:
                numerator = sum(item.locked_shares * item.ref_price for item in current)
            actual = numerator * 100 / total
            exceeds = actual > Decimal(str(value))
        if exceeds:
            raise ValueError(f"{CATALOG[code]['title']}未通过，实际为 {actual:.2f}%，门槛为 {value}%")
    return current, data_trace
