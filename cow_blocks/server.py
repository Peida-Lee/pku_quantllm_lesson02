"""小牛量化积木 — 精简 HTTP 服务、积木适配器、规则解析与统一 CLI 入口（纯标准库）。"""
from __future__ import annotations

import argparse, csv, datetime as dt, io, json, re, socket, sys, threading
import webbrowser
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

try:
    from cow_blocks import block_library, engine
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from cow_blocks import block_library, engine

BASE_DIR = Path(__file__).resolve().parent
INDEX_PATH, SAMPLE_PATH = BASE_DIR / "index.html", BASE_DIR / "sample.csv"
MAX_JSON_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT_SEC = 15
MAX_HTTP_WORKERS = 4
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SCENARIO_KEYS = ("base", "thin", "blocked", "cost")
_RUN_LOCK = threading.Lock()

SCENARIO_PRESETS: Dict[str, Dict[str, Any]] = {
    "base": {"scenario_id": "base", "label": "基准情景", "kind": "baseline"},
    "thin": {"scenario_id": "thin", "label": "流动性下降", "kind": "liquidity_drop", "liquidity_multiplier": "0.5"},
    "blocked": {"scenario_id": "blocked", "label": "受限卖出", "kind": "restricted_sell", "restricted_days": [1, 2]},
    "cost": {"scenario_id": "cost", "label": "费用上升", "kind": "fee_spike", "commission_multiplier": "2.0",
             "min_commission_multiplier": "2.0", "stamp_duty_multiplier": "2.0", "slippage_multiplier": "2.0", "impact_multiplier": "2.0"},
}
DEFAULT_BLOCKS: List[Dict[str, Any]] = [
    {"type": "portfolio", "lot": 100, "max_residual_pct": 5, "max_cost_pct": 2},
    {"type": "horizon", "days": 8},
    {"type": "participation", "pct": 10},
    {"type": "fees", "commission_bps": 3, "min_fee": 5, "levy_bps": 5, "impact_bps": 4},
    *[{"type": "scenario", "name": k} for k in SCENARIO_KEYS],
]
FALLBACK_SAMPLE_CSV = (
    "trade_date,symbol,name,total_shares,initial_sellable_shares,unlock_day,ref_price,ref_volume,tradable,note\n"
    "2026-03-02,000001,平安银行,20000,20000,,11.50,80000,1,\n"
    "2026-03-03,000001,平安银行,20000,20000,,11.50,80000,1,\n"
    "2026-03-02,002594,比亚迪,6000,4000,2,250.00,12000,1,\n"
    "2026-03-03,002594,比亚迪,6000,4000,2,250.00,15000,0,跌停禁止卖出\n"
)

_CN_DIG = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_EN_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_W = "|".join([*_EN_NUM.keys(), "hundred", "point", "and"])
_NUM_PAT = rf"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百点]+|\b(?:{_EN_W})(?:[\s-]+(?:{_EN_W}))*\b)"
_SIGNED_NUM_PAT = rf"(?:[-−]|负|minus\s+)?{_NUM_PAT}"


def load_sample_csv() -> str:
    return SAMPLE_PATH.read_text(encoding="utf-8") if SAMPLE_PATH.is_file() else FALLBACK_SAMPLE_CSV


def _parse_num(raw: str) -> Optional[float]:
    s = raw.strip().lower()
    if not s:
        return None
    if s.startswith(("-", "−", "负")) or re.match(r"^minus\b", s):
        return None
    s = s.replace("-", " ")
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    if any(ch in _CN_DIG or ch in "十百点" for ch in s):
        ip, _, fp = s.partition("点")
        tot, cur = 0, 0
        for ch in ip:
            if ch in _CN_DIG: cur = _CN_DIG[ch]
            elif ch == "十": tot, cur = tot + (cur or 1) * 10, 0
            elif ch == "百": tot, cur = tot + (cur or 1) * 100, 0
            else: return None
        if fp and not all(c in _CN_DIG for c in fp):
            return None
        return float(tot + cur) + (float("0." + "".join(str(_CN_DIG[c]) for c in fp)) if fp else 0.0)
    words = [w for w in s.split() if w != "and"]
    if not words:
        return None
    if "point" in words:
        i = words.index("point")
        w0 = _parse_num(" ".join(words[:i])) if i > 0 else 0.0
        if w0 is None or i + 1 >= len(words) or not all(w in _EN_NUM and _EN_NUM[w] < 10 for w in words[i + 1:]):
            return None
        return w0 + float("0." + "".join(str(_EN_NUM[w]) for w in words[i + 1:]))
    tot, cur = 0, 0
    for w in words:
        if w == "hundred": cur = (cur or 1) * 100
        elif w in _EN_NUM: cur += _EN_NUM[w]
        else: return None
    return float(tot + cur)


def parse_nl_text(text: str) -> Dict[str, Any]:
    """规则解析中英文天数与百分比（0 token，前端供用户确认）。"""
    clean = engine.sanitize_text(text, max_len=400)
    out: Dict[str, Any] = {}
    pct_pattern = rf"(?:百分之\s*({_SIGNED_NUM_PAT})|({_SIGNED_NUM_PAT})\s*(?:%|percent|pct\b))"
    label = r"(?:成交参与率|参与率|participation(?:\s+rate)?)"
    qualifier = r"(?:\s*(?:上限|不超过|最多|限制在|控制在|降到|设成|设置为|设为|为|≤|<=|[:：=]|cap|at\s+most|at|to|of))*\s*"
    mp = re.search(rf"{label}{qualifier}{pct_pattern}", clean, re.I)
    if mp is None and re.search(label, clean, re.I):
        mp = re.search(rf"{label}{qualifier}({_SIGNED_NUM_PAT})(?!分之)", clean, re.I)
    if mp is None and not re.search(label, clean, re.I):
        percentages = list(re.finditer(pct_pattern, clean, re.I))
        if len(percentages) == 1:
            candidate = percentages[0]
            clause = re.split(r"[,，;；、。]", clean[:candidate.start()])[-1]
            if not re.search(r"持仓|残仓|费用|佣金|成本|positions?|residual|fees?|cost", clause, re.I):
                mp = candidate
    if mp:
        v = _parse_num(next(g for g in mp.groups() if g))
        if v is not None and 0 < v <= 100:
            out["pct"] = int(v) if v.is_integer() else round(v, 4)
    md = re.search(rf"({_SIGNED_NUM_PAT})\s*(?:个?交易日|天|日|trading\s+days?|days?|d\b)", clean, re.I)
    if md is None:
        md = re.search(rf"(?:期限|horizon)\s*[:：]?\s*({_SIGNED_NUM_PAT})", clean, re.I)
    if md:
        v = _parse_num(next(g for g in md.groups() if g))
        if v is not None and 1 <= v <= engine.MAX_HORIZON_DAYS and v.is_integer():
            out["days"] = int(v)
    return out


def adapt_blocks(raw_blocks: Any) -> Tuple[Optional[List[Dict[str, Any]]], int, List[str]]:
    """将前端积木契约映射为 engine.compile_blocks 的 params 格式与四个默认情景。"""
    if not isinstance(raw_blocks, list):
        return None, 100, ["blocks 必须为 JSON 数组"]
    errs, lot, max_res, max_cost_bps = [], 100, None, None
    for b in raw_blocks:
        if isinstance(b, dict) and str(b.get("type", "")).lower() == "portfolio" and b.get("enabled", True):
            p = {**b, **(b.get("params") if isinstance(b.get("params"), dict) else {})}
            if p.get("lot") not in (None, ""):
                try:
                    lot = engine.parse_int_strict(p["lot"], "lot")
                    if not (1 <= lot <= 1_000_000): errs.append(f"portfolio.lot={lot} 超出 1..1000000")
                except ValueError as e: errs.append(str(e))
            if p.get("max_residual_pct") not in (None, ""): max_res = p["max_residual_pct"]
            if p.get("max_cost_pct") not in (None, ""):
                try: max_cost_bps = str(engine.parse_decimal(p["max_cost_pct"], "max_cost_pct") * Decimal("100"))
                except ValueError as e: errs.append(str(e))
            elif p.get("max_cost_bps") not in (None, ""): max_cost_bps = p["max_cost_bps"]

    adapted: List[Dict[str, Any]] = []
    for idx, b in enumerate(raw_blocks):
        if not isinstance(b, dict):
            errs.append(f"第 {idx + 1} 块积木必须为对象"); continue
        t = "fee" if str(b.get("type", "")).strip().lower() == "fees" else str(b.get("type", "")).strip().lower()
        m = {k: v for k, v in b.items() if k not in ("id", "type", "enabled", "title", "params")}
        if isinstance(b.get("params"), dict): m.update(b["params"])
        bid = str(b.get("id") or f"{t}_{idx + 1}")
        if t == "portfolio":
            params = {k: m.get(k, d) for k, d in (("sell_order", "symbol_asc"), ("enforce_lot_size", True), ("allow_final_odd_lot", True))}
        elif t == "horizon":
            params = {
                "horizon_days": m.get("horizon_days", m.get("days", 8)),
                "max_residual_pct": m.get("max_residual_pct", max_res if max_res is not None else "5"),
                "max_cost_bps": m.get("max_cost_bps", max_cost_bps if max_cost_bps is not None else "200"),
                "grid_min_scale": m.get("grid_min_scale", "0.25"), "grid_max_scale": m.get("grid_max_scale", "3.00"),
                "grid_step_scale": m.get("grid_step_scale", "0.25"),
            }
        elif t == "participation":
            params = {"max_participation_pct": m.get("max_participation_pct", m.get("pct", "10"))}
        elif t == "fee":
            params = {
                "commission_bps": m.get("commission_bps", "3"), "min_commission_cny": m.get("min_commission_cny", m.get("min_fee", "5")),
                "stamp_duty_bps": m.get("stamp_duty_bps", m.get("levy_bps", "5")), "slippage_bps": m.get("slippage_bps", "0"),
                "impact_coeff_bps": m.get("impact_coeff_bps", m.get("impact_bps", "4")), "impact_model": m.get("impact_model", "linear"),
            }
        elif t == "scenario":
            name = str(m.get("scenario_id") or m.get("name") or bid).strip()
            params = dict(SCENARIO_PRESETS.get(name, {"scenario_id": name, "label": name, "kind": "custom"}))
            for k in ("label", "kind", "description", "liquidity_multiplier", "participation_multiplier", "commission_multiplier",
                      "min_commission_multiplier", "stamp_duty_multiplier", "slippage_multiplier", "impact_multiplier", "restricted_days", "restricted_symbols"):
                if m.get(k) not in (None, ""): params[k] = m[k]
            bid = str(b.get("id") or f"sc_{name}_{idx + 1}")
        else:
            params = m
        adapted.append({"id": bid, "type": t, "enabled": bool(b.get("enabled", True)), "params": params})
    return (None, lot, errs) if errs else (adapted, lot, [])


def _remap_issue_msg(issue: Any, row_map: Dict[int, int]) -> str:
    msg = issue.message
    r = getattr(issue, "row", None)
    if isinstance(r, int) and r in row_map:
        orig = row_map[r]
        if f"第 {r} 行" in msg:
            return msg.replace(f"第 {r} 行", f"第 {orig} 行", 1)
        if f"第{r}行" in msg:
            return msg.replace(f"第{r}行", f"第 {orig} 行", 1)
        return f"第 {orig} 行: {msg}"
    return msg


def parse_unified_csv(csv_text: str, default_lot: int = 100) -> Tuple[Optional[List[engine.Holding]], Optional[engine.ParsedMarketSchedule], List[str]]:
    """解析单一长表 CSV（持仓 + 多日行情），保留前导零并区分留空行情/零量/禁止卖出。"""
    if not isinstance(csv_text, str) or not csv_text.strip():
        return None, None, ["CSV 内容不能为空"]
    if len(csv_text.encode("utf-8", errors="replace")) > engine.MAX_CSV_BYTES:
        return None, None, [f"CSV 超过上限 {engine.MAX_CSV_BYTES} 字节"]
    try:
        raw_rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    except csv.Error as e:
        return None, None, [f"CSV 格式解析失败: {e}"]
    header = raw_rows[0] if raw_rows else []
    hmap: Dict[str, int] = {}
    dup_headers: List[str] = []
    for i, h in enumerate(header):
        key = engine.sanitize_text(h).lstrip("\ufeff").strip().lower()
        if not key:
            continue
        if key in hmap:
            dup_headers.append(key)
        else:
            hmap[key] = i
    errs: List[str] = []
    if dup_headers:
        errs.append(f"CSV 表头存在重复列: {', '.join(dict.fromkeys(dup_headers))}")
    if "ref_volume" in hmap and "market_volume" in hmap:
        errs.append("CSV 表头不能同时包含 ref_volume 与 market_volume 列")
    vol_col = "ref_volume" if "ref_volume" in hmap else ("market_volume" if "market_volume" in hmap else None)
    note_col = "note" if "note" in hmap else ("restriction_note" if "restriction_note" in hmap else None)
    errs.extend(f"CSV 缺少必填列 {r}" for r in ("symbol", "total_shares", "ref_price") if r not in hmap)
    if vol_col is None:
        errs.append("CSV 缺少必填列 ref_volume（或 market_volume）")
    if "trade_date" not in hmap and "day_index" not in hmap:
        errs.append("CSV 必须包含 trade_date 或 day_index 列")
    if errs:
        return None, None, errs

    rows, meta, meta_ln, dates = [], {}, {}, set()
    didx_seen: set = set()
    didx_to_date: Dict[int, str] = {}
    date_to_didx: Dict[str, int] = {}
    for ln, row in enumerate(raw_rows[1:], start=2):
        if not any(c.strip() for c in row): continue
        if len(rows) >= engine.MAX_MARKET_ROWS: errs.append(f"CSV 行数超过上限 {engine.MAX_MARKET_ROWS}"); break
        g = lambda c: row[hmap[c]].strip() if c and c in hmap and hmap[c] < len(row) else ""
        sym = engine.sanitize_text(g("symbol"), max_len=32)
        if not sym: errs.append(f"第 {ln} 行 symbol 不能为空"); continue
        tdate, didx_raw, didx = engine.sanitize_text(g("trade_date"), max_len=32), g("day_index"), None
        if tdate:
            if not engine.DATE_ISO_RE.match(tdate): errs.append(f"第 {ln} 行 trade_date={tdate!r} 格式应为 YYYY-MM-DD"); continue
            try: dt.date.fromisoformat(tdate)
            except ValueError: errs.append(f"第 {ln} 行 trade_date={tdate!r} 不是真实日历日"); continue
            dates.add(tdate)
        if didx_raw:
            try:
                didx = engine.parse_int_strict(didx_raw, "day_index")
                if not 1 <= didx <= engine.MAX_HORIZON_DAYS * 4:
                    errs.append(f"第 {ln} 行 day_index 必须在 1 至 {engine.MAX_HORIZON_DAYS * 4} 之间")
                    continue
                didx_seen.add(didx)
            except ValueError as e: errs.append(f"第 {ln} 行 {e}"); continue
        if not tdate and didx is None: errs.append(f"第 {ln} 行缺少 trade_date / day_index"); continue
        if didx is not None and tdate:
            if didx in didx_to_date and didx_to_date[didx] != tdate:
                errs.append(f"第 {ln} 行 day_index={didx} 与 trade_date={tdate!r} 映射不一致（前文为 {didx_to_date[didx]!r}）"); continue
            if tdate in date_to_didx and date_to_didx[tdate] != didx:
                errs.append(f"第 {ln} 行 trade_date={tdate!r} 与 day_index={didx} 映射不一致（前文为 day_index={date_to_didx[tdate]}）"); continue
            didx_to_date[didx] = tdate
            date_to_didx[tdate] = didx
        cm = {k: g(k) for k in ("name", "total_shares", "initial_sellable_shares", "locked_shares", "ref_price", "lot_size")}
        cm["unlock_day"] = g("unlock_day") or g("unlock_date")
        if sym not in meta:
            meta[sym] = cm
            meta_ln[sym] = ln
        else:
            for k, v in cm.items():
                if v and meta[sym][k] and v != meta[sym][k]: errs.append(f"第 {ln} 行 {sym} 的 {k}={v!r} 与前文 {meta[sym][k]!r} 冲突")
                elif v and not meta[sym][k]: meta[sym][k] = v
        rows.append((ln, didx, tdate, sym, g(vol_col), g("tradable"), g(note_col)))
        if len(errs) >= engine.MAX_REPORTED_ERRORS: break
    if not errs and len(didx_to_date) > 1:
        ordered = sorted(didx_to_date.items())
        for (d1, t1), (d2, t2) in zip(ordered, ordered[1:]):
            if t1 >= t2:
                errs.append(f"day_index={d1}({t1}) 与 day_index={d2}({t2}) 的 trade_date 顺序不一致")
                break
    if errs or not meta:
        return None, None, errs or ["CSV 不包含有效数据行"]

    day_dates = {d: didx_to_date.get(d, f"D{d:02d}") for d in sorted(didx_seen)} if didx_seen else {i: d for i, d in enumerate(sorted(dates), 1)}
    date_to_day = {d: i for i, d in day_dates.items() if engine.DATE_ISO_RE.match(d)}
    mbuf = io.StringIO(); mw = csv.writer(mbuf, lineterminator="\n")
    mw.writerow(["day_index", "trade_date", "symbol", "ref_volume", "tradable", "restriction_note"])
    m_cnt = 0
    seen_pair: Dict[Tuple[int, str], int] = {}
    mline_to_orig: Dict[int, int] = {}
    for ln, didx, tdate, sym, vol, trad, note in rows:
        rday = didx if didx is not None else date_to_day.get(tdate)
        if rday is None:
            errs.append(f"第 {ln} 行 day_index 与 trade_date 混用导致交易日映射缺失")
            if len(errs) >= engine.MAX_REPORTED_ERRORS: break
            continue
        pair = (rday, sym)
        if pair in seen_pair:
            errs.append(f"第 {ln} 行重复的(symbol={sym}, 交易日={tdate or day_dates.get(rday, rday)})，与第 {seen_pair[pair]} 行冲突")
            if len(errs) >= engine.MAX_REPORTED_ERRORS: break
            continue
        seen_pair[pair] = ln
        try:
            tradable = engine.parse_bool_flag(trad, "tradable") if trad else True
        except ValueError as exc:
            errs.append(f"第 {ln} 行 {exc}")
            if len(errs) >= engine.MAX_REPORTED_ERRORS: break
            continue
        if vol == "" and tradable: continue  # 留空行情 -> MISSING_MARKET_DATA
        m_cnt += 1
        mline_to_orig[m_cnt + 1] = ln
        mw.writerow([rday, tdate or didx_to_date.get(rday, ""), sym, vol or "0", int(tradable), note])
    if errs:
        return None, None, errs

    if m_cnt > 0:
        sched, mi = engine.parse_market_csv(mbuf.getvalue())
        if mi or sched is None: return None, None, [_remap_issue_msg(i, mline_to_orig) for i in mi]
        md, md2d = {**day_dates, **sched.day_dates}, {**date_to_day, **sched.date_to_day}
        sched = engine.ParsedMarketSchedule(bars=sched.bars, day_dates=md, date_to_day=md2d, max_day_index=max(md))
    else:
        sched = engine.ParsedMarketSchedule(bars={}, day_dates=day_dates, date_to_day=date_to_day, max_day_index=max(day_dates))

    hbuf = io.StringIO(); hw = csv.writer(hbuf, lineterminator="\n")
    hw.writerow(["symbol", "name", "total_shares", "initial_sellable_shares", "locked_shares", "unlock_day", "ref_price", "lot_size"])
    hline_to_orig: Dict[int, int] = {}
    for idx_h, (sym, m) in enumerate(meta.items(), start=2):
        hline_to_orig[idx_h] = meta_ln[sym]
        sellable = m["initial_sellable_shares"]
        if not sellable:
            try:
                total = engine.parse_int_strict(m["total_shares"], "total_shares")
                locked = engine.parse_int_strict(m["locked_shares"] or "0", "locked_shares")
                if not 0 <= locked <= total:
                    raise ValueError(f"锁定股数 {locked} 须在 0 至总持仓 {total} 股之间")
                sellable = total - locked
            except ValueError as exc:
                errs.append(f"第 {meta_ln[sym]} 行 {exc}")
                continue
        hw.writerow([sym, m["name"] or sym, m["total_shares"], sellable,
                     m["locked_shares"], m["unlock_day"], m["ref_price"], m["lot_size"] or str(default_lot)])
    if errs:
        return None, None, errs
    holdings, hi = engine.parse_holdings_csv(hbuf.getvalue(), sched)
    return (None, None, [_remap_issue_msg(i, hline_to_orig) for i in hi]) if (hi or holdings is None) else (holdings, sched, [])


def run_workbench(csv_text: Optional[str], raw_blocks: Optional[List[Dict[str, Any]]]) -> Tuple[int, Dict[str, Any]]:
    """HTTP /api/run 与 CLI 共用复算入口。"""
    if csv_text is not None and not isinstance(csv_text, str):
        msg = "csv 必须为字符串或 null"
        return 400, {"error": msg, "errors": [msg]}
    used_csv = load_sample_csv() if csv_text is None else csv_text
    used_blocks = DEFAULT_BLOCKS if raw_blocks is None else raw_blocks
    try:
        plan = block_library.expand_workspace(used_blocks)
    except ValueError as exc:
        return 400, {"error": str(exc), "errors": [str(exc)]}
    adapted, lot, a_errs = adapt_blocks(plan.blocks)
    if a_errs or adapted is None: return 400, {"error": a_errs[0], "errors": a_errs}
    cfg, bi = engine.compile_blocks(adapted)
    if bi or cfg is None: msgs = [i.message for i in bi]; return 400, {"error": msgs[0], "errors": msgs}
    holdings, sched, c_errs = parse_unified_csv(used_csv, default_lot=lot)
    if c_errs or holdings is None or sched is None: return 400, {"error": c_errs[0], "errors": c_errs}
    try:
        holdings, data_trace = block_library.apply_holding_rules(holdings, sched, plan, cfg.horizon_days)
    except ValueError as exc:
        return 400, {"error": str(exc), "errors": [str(exc)]}
    total_work = len(holdings) * cfg.horizon_days * len(cfg.scenarios) * len(cfg.capacity_grid.grid_scales())
    max_work = getattr(engine, "MAX_TOTAL_WORK", 200_000)
    if total_work > max_work:
        msg = f"计算量 total_work={total_work} 超过上限 {max_work}（股票×期限×情景×网格点）"
        return 400, {"error": msg, "errors": [msg]}

    raw = engine.run_portfolio_stress_test(holdings, sched, cfg, include_details=True)
    summary, ledger, warnings = [], [], []
    curves: Dict[str, List[Dict[str, Any]]] = {k: [] for k in SCENARIO_KEYS}
    missing_cells = [(d, h.symbol) for d in range(1, cfg.horizon_days + 1) for h in holdings if (d, h.symbol) not in sched.bars]
    if missing_cells:
        warnings.append(f"期限内共缺失 {len(missing_cells)} 个(交易日,证券)行情单元，已按缺数据显式标记")
    for sc in raw["scenarios"]:
        s = sc["summary"]; name = s["scenario_id"]
        exit_day = next((d["day_index"] for d in sc["daily_summary"] if d["remaining_shares"] == 0), None)
        summary.append({"name": name, "label": s["label"], "initial": float(s["initial_value"]), "residual": float(s["ending_residual_value"]),
                        "cost": float(s["total_cost"]), "proceeds": float(s["net_proceeds"]), "sold_pct": float(s["progress_pct"]),
                        "exit_day": exit_day, "bottleneck": s["primary_bottleneck_zh"], "passed": bool(s["passed"]),
                        "missing_data_events": int(s["missing_data_events"])})
        curves[name] = [{"day": d["day_index"], "date": d["trade_date"], "residual": float(d["remaining_value"]),
                         "residual_pct": float(d["remaining_pct"]), "sold_pct": float(d["progress_pct"]),
                         "traded": float(d["gross_amount"]), "cost": float(d["total_cost"]), "proceeds": float(d["net_proceeds"])} for d in sc["daily_summary"]]
        ledger.extend({"scenario": name, "day": r["day_index"], "date": r["trade_date"], "symbol": r["symbol"],
                       "sold": int(r["exec_shares"]), "remaining": int(r["ending_remaining_shares"]),
                       "cost": float(r["total_cost"]), "proceeds": float(r["net_proceeds"]), "reason": r["reason_zh"]} for r in sc["daily_details"])
    cap = raw["capacity"]
    if cap.get("non_monotonic_detected"): warnings.append("容量网格检测到非单调通过区间（已离散穷举保留，未使用二分）")
    capacity = {
        "status": cap["status"], "status_zh": cap["status_zh"],
        "multiplier": float(cap["joint_max_scale_multiplier"]) if cap["joint_max_scale_multiplier"] is not None else None,
        "value": float(cap["joint_actual_initial_value"]) if cap["joint_actual_initial_value"] is not None else None,
        "closest_failed_grid": cap["closest_failed_grid"],
        "comparable_grid_points": cap["comparable_grid_points"],
        "grid": [{"multiplier": float(g["scale_multiplier"]), "value": float(g["actual_initial_value"]),
                  "passed": bool(g["all_scenarios_passed"]), "scenarios": g["scenarios"]} for g in cap["grid_evaluations"]],
        "per_scenario": {k: {"status": v["status"], "multiplier": float(v["max_scale_multiplier"]) if v["max_scale_multiplier"] is not None else None,
                             "value": float(v["actual_initial_value"]) if v["actual_initial_value"] is not None else None} for k, v in cap["per_scenario"].items()},
    }
    evaluation = {
        "horizon_days": cfg.horizon_days,
        "covered_schedule_days": sum(day in sched.day_dates for day in range(1, cfg.horizon_days + 1)),
        "missing_cells": len(missing_cells),
        "max_participation_pct": float(cfg.max_participation_pct),
        "max_residual_pct": float(cfg.capacity_grid.max_residual_pct),
        "max_cost_pct": float(cfg.capacity_grid.max_cost_bps / Decimal("100")),
    }
    return 200, {"summary": summary, "curves": curves, "capacity": capacity, "ledger": ledger,
                 "replay": {"csv": used_csv, "blocks": used_blocks}, "warnings": warnings, "evaluation": evaluation,
                 "block_trace": plan.trace, "data_trace": data_trace}


def read_replay_file(path: str) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Read a saved plan or a result export with its captured inputs."""
    document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(document, dict):
        raise ValueError("复算文件必须包含持仓与积木方案")
    result = document.get("result")
    saved = document.get("replay") or (result.get("replay") if isinstance(result, dict) else None)
    saved = saved or document.get("input") or document
    csv_text, blocks = (saved.get("csv"), saved.get("blocks")) if isinstance(saved, dict) else (None, None)
    if not isinstance(blocks, list) or "csv" not in saved or (csv_text is not None and not isinstance(csv_text, str)):
        raise ValueError("复算文件缺少有效的 csv 和 blocks 字段")
    return csv_text, blocks


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, max_workers: int = MAX_HTTP_WORKERS) -> None:
        self._worker_sem = threading.BoundedSemaphore(max(1, max_workers))
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        self._worker_sem.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_sem.release()


class CowHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT_SEC

    def log_message(self, fmt: str, *args: Any) -> None: return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)

    def _json(self, code: int, obj: Dict[str, Any]) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            return None, (415, "仅支持 Content-Type: application/json")
        cl_raw = self.headers.get("Content-Length")
        if cl_raw is None:
            self.close_connection = True
            return None, (411, "缺少 Content-Length 请求头")
        try: cl = int(cl_raw)
        except ValueError:
            self.close_connection = True
            return None, (400, "无效的 Content-Length")
        if cl < 0:
            self.close_connection = True
            return None, (400, "无效的 Content-Length")
        if cl > MAX_JSON_BYTES:
            self.close_connection = True
            return None, (413, f"JSON 请求体超过上限 {MAX_JSON_BYTES} 字节")
        try: raw = self.rfile.read(cl)
        except (TimeoutError, socket.timeout):
            self.close_connection = True
            return None, (408, "读取请求体超时")
        if len(raw) < cl:
            self.close_connection = True
            return None, (400, "请求体长度不足")
        try: data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError): return None, (400, "请求体不是有效的 UTF-8 JSON")
        return (data, None) if isinstance(data, dict) else (None, (400, "JSON 根节点必须为对象"))

    def do_GET(self) -> None:
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            if not INDEX_PATH.is_file(): self._json(404, {"error": "未找到同目录 index.html"}); return
            self._send(200, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
        elif p in ("/api/sample", "/sample.csv"):
            self._send(200, load_sample_csv().encode("utf-8"), "text/csv; charset=utf-8")
        elif p == "/api/catalog":
            self._json(200, block_library.catalog_response())
        elif p == "/block-library.js":
            self._send(200, (BASE_DIR / "block-library.js").read_bytes(), "text/javascript; charset=utf-8")
        else: self._json(404, {"error": f"未找到路径: {p}"})

    def do_POST(self) -> None:
        p = urlparse(self.path).path
        data, err = self._read_json()
        if err: self._json(err[0], {"error": err[1]}); return
        try:
            if p == "/api/run":
                with _RUN_LOCK:
                    code, res = run_workbench(data.get("csv"), data.get("blocks"))
                self._json(code, res)
            elif p == "/api/parse":
                if not isinstance(data.get("text", ""), str): self._json(400, {"error": "text 必须为字符串"}); return
                self._json(200, parse_nl_text(data.get("text", "")))
            elif p == "/api/block-pack":
                self._json(200, {"blocks": block_library.validate_pack(data)})
            elif p == "/api/validate-workspace":
                block_library.expand_workspace(data.get("blocks"))
                self._json(200, {"valid": True})
            else: self._json(404, {"error": f"未找到路径: {p}"})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception:
            self._json(500, {"error": "服务器内部计算异常"})


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="小牛量化积木 — 组合容量与退出压力测试工作台")
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="服务启动后打开本机默认浏览器")
    input_arg = ap.add_mutually_exclusive_group()
    input_arg.add_argument("--demo", action="store_true")
    input_arg.add_argument("--input", help="持仓 CSV 路径")
    input_arg.add_argument("--replay", help="页面导出的方案或结果 JSON")
    ap.add_argument("--blocks"); ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.replay and args.blocks:
        ap.error("--replay 已包含积木方案")
    if args.demo or args.input or args.replay:
        try:
            if args.replay:
                csv_text, blocks = read_replay_file(args.replay)
            else:
                csv_text = Path(args.input).read_text(encoding="utf-8-sig") if args.input else None
                blocks = json.loads(Path(args.blocks).read_text(encoding="utf-8-sig")) if args.blocks else None
        except (OSError, ValueError) as exc:
            print(f"读取失败：{exc}", file=sys.stderr)
            return 2
        code, res = run_workbench(csv_text, blocks)
        if args.json or code != 200:
            print(json.dumps(res, ensure_ascii=False, indent=2)); return 0 if code == 200 else 1
        print(res["capacity"]["status_zh"])
        for s in res["summary"]:
            print(f"- {s['name']:8s} | 初始={s['initial']:.2f} 残仓={s['residual']:.2f} 费用={s['cost']:.2f} 净回款={s['proceeds']:.2f} 进度={s['sold_pct']:.2f}% 清仓日={s['exit_day']} | {s['bottleneck']}")
        return 0
    if args.host not in LOOPBACK_HOSTS:
        print(f"安全限制：仅允许绑定回环地址，拒绝 {args.host}", file=sys.stderr); return 2
    srv = BoundedThreadingHTTPServer((args.host, args.port), CowHandler)
    url = f"http://{args.host}:{srv.server_port}/"
    print(f"小牛量化积木服务已启动: {url}", flush=True)
    if args.open:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
