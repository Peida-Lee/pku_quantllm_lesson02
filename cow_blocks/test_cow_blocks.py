"""小牛量化积木 — 手算核验、边界校验、规则解析与 HTTP/CLI 契约测试（纯标准库 unittest）。"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

from cow_blocks import engine, server


HAND_CALC_CSV = (
    "trade_date,symbol,name,total_shares,initial_sellable_shares,unlock_day,ref_price,ref_volume,tradable,note\n"
    "2026-03-02,000001,测试银行,2500,1500,3,10.00,10000,1,\n"
    "2026-03-03,000001,测试银行,2500,1500,3,10.00,10000,1,\n"
    "2026-03-04,000001,测试银行,2500,1500,3,10.00,10000,1,\n"
)

HAND_CALC_BLOCKS = [
    {"type": "portfolio", "lot": 100, "max_residual_pct": 5, "max_cost_pct": 2},
    {"type": "horizon", "days": 3},
    {"type": "participation", "pct": 10},
    {"type": "fees", "commission_bps": 3, "min_fee": 5, "levy_bps": 5, "impact_bps": 4},
    {"type": "scenario", "name": "base"},
    {"type": "scenario", "name": "thin"},
    {"type": "scenario", "name": "blocked"},
    {"type": "scenario", "name": "cost"},
]


class TestCowBlocksHandCalcAndValidation(unittest.TestCase):
    def test_hand_calculated_four_scenarios_and_conservation(self) -> None:
        code, res = server.run_workbench(HAND_CALC_CSV, HAND_CALC_BLOCKS)
        self.assertEqual(code, 200, res)
        by_name = {s["name"]: s for s in res["summary"]}

        # 基准情景：Day1 卖 1000 (费 10.40), Day2 卖 500 (费 7.60), Day3 解锁卖 1000 (费 10.40)
        base = by_name["base"]
        self.assertEqual(base["initial"], 25000.0)
        self.assertEqual(base["residual"], 0.0)
        self.assertEqual(base["cost"], 28.4)
        self.assertEqual(base["proceeds"], 24971.6)
        self.assertEqual(base["sold_pct"], 100.0)
        self.assertEqual(base["exit_day"], 3)

        # 费用翻倍情景：所有费用严格翻倍为 56.80 元
        cost_sc = by_name["cost"]
        self.assertEqual(cost_sc["cost"], 56.8)
        self.assertEqual(cost_sc["proceeds"], 24943.2)
        self.assertEqual(cost_sc["exit_day"], 3)

        # 流动性下降情景（0.5x）：每日最多卖 500 股，3 日共卖 1500 股，残仓 1000 股（10000 元）
        thin = by_name["thin"]
        self.assertEqual(thin["residual"], 10000.0)
        self.assertEqual(thin["cost"], 23.1)
        self.assertEqual(thin["proceeds"], 14976.9)
        self.assertIsNone(thin["exit_day"])

        # 受限卖出情景（Day1-2 禁卖，零成交不收最低佣金）：仅 Day3 卖 1000 股，费 10.40 元
        blocked = by_name["blocked"]
        self.assertEqual(blocked["residual"], 15000.0)
        self.assertEqual(blocked["cost"], 10.4)
        self.assertEqual(blocked["proceeds"], 9989.6)
        self.assertIsNone(blocked["exit_day"])

        # 前导零保留
        self.assertTrue(all(row["symbol"] == "000001" for row in res["ledger"]))

    def test_price_precision_cap_calendar_and_quantity_limits(self) -> None:
        # 1. ref_price 超过两位小数（分）拒绝
        bad_prec = HAND_CALC_CSV.replace("10.00", "10.005")
        code, res = server.run_workbench(bad_prec, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("两位小数", res["error"])

        # 2. ref_price 超出上限拒绝
        bad_cap = HAND_CALC_CSV.replace("10.00", "2000000.00")
        code, res = server.run_workbench(bad_cap, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("上限", res["error"])

        # 3. 虚假日历日（2026-02-30）拒绝
        bad_date = HAND_CALC_CSV.replace("2026-03-02", "2026-02-30")
        code, res = server.run_workbench(bad_date, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("日历日", res["error"])

        # 4. 股数超出上限拒绝
        bad_shares = HAND_CALC_CSV.replace("2500,1500", "99999999999,1500")
        code, res = server.run_workbench(bad_shares, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("上限", res["error"])

    def test_total_work_limit_before_running(self) -> None:
        # 50 股 × 100 天 × 4 情景 × 12 网格点 = 240,000 > MAX_TOTAL_WORK (200,000)
        lines = ["trade_date,symbol,name,total_shares,initial_sellable_shares,unlock_day,ref_price,ref_volume,tradable,note"]
        for i in range(1, 51):
            lines.append(f"2026-03-02,{i:06d},股{i},1000,1000,,10.00,50000,1,")
        blocks = [
            {"type": "portfolio", "lot": 100, "max_residual_pct": 5, "max_cost_pct": 2},
            {"type": "horizon", "days": 100},
            {"type": "participation", "pct": 10},
            {"type": "fees", "commission_bps": 3, "min_fee": 5, "levy_bps": 5, "impact_bps": 4},
            {"type": "scenario", "name": "base"},
            {"type": "scenario", "name": "thin"},
            {"type": "scenario", "name": "blocked"},
            {"type": "scenario", "name": "cost"},
        ]
        code, res = server.run_workbench("\n".join(lines), blocks)
        self.assertEqual(code, 400)
        self.assertIn("total_work", res["error"])

    def test_three_market_states_missing_zero_restricted(self) -> None:
        csv_text = (
            "trade_date,symbol,name,total_shares,initial_sellable_shares,unlock_day,ref_price,ref_volume,tradable,note\n"
            "2026-03-02,000001,三态测试,1000,1000,,10.00,,1,留空行情\n"
            "2026-03-03,000001,三态测试,1000,1000,,10.00,0,1,零成交量\n"
            "2026-03-04,000001,三态测试,1000,1000,,10.00,5000,0,禁止卖出\n"
        )
        blocks = [
            {"type": "portfolio", "lot": 100, "max_residual_pct": 5, "max_cost_pct": 2},
            {"type": "horizon", "days": 3},
            {"type": "participation", "pct": 10},
            {"type": "fees", "commission_bps": 3, "min_fee": 5, "levy_bps": 5, "impact_bps": 4},
            {"type": "scenario", "name": "base"},
        ]
        code, res = server.run_workbench(csv_text, blocks)
        self.assertEqual(code, 200, res)
        reasons = [row["reason"] for row in res["ledger"]]
        self.assertIn("缺少当日市场行情数据", reasons[0])
        self.assertIn("有效市场成交量为零", reasons[1])
        self.assertIn("基础行情禁止卖出", reasons[2])
        self.assertTrue(any("缺失" in w for w in res["warnings"]))

    def test_nl_rule_parser_cn_and_en(self) -> None:
        self.assertEqual(server.parse_nl_text("十天，参与率百分之十二点五"), {"pct": 12.5, "days": 10})
        self.assertEqual(server.parse_nl_text("sell over eight trading days at fifteen percent"), {"pct": 15, "days": 8})
        self.assertEqual(server.parse_nl_text("twenty-five days, 5%"), {"pct": 5, "days": 25})
        self.assertEqual(server.parse_nl_text("仅设置参与率8"), {"pct": 8})
        self.assertEqual(server.parse_nl_text("无关文本"), {})
        # 边界：负号不可被吞、无效数值保持无草稿
        self.assertEqual(server.parse_nl_text("-5%"), {})
        self.assertEqual(server.parse_nl_text("-2天"), {})
        self.assertEqual(server.parse_nl_text("参与率-5%，期限-2天"), {})
        self.assertEqual(server.parse_nl_text("参与率百分之负五，负三天"), {})
        self.assertEqual(server.parse_nl_text("0%，0天"), {})
        self.assertEqual(server.parse_nl_text("150%，2.5天"), {})
        self.assertEqual(server.parse_nl_text("参与率：-5%，10天"), {"days": 10})
        self.assertEqual(server.parse_nl_text("持仓缩减50%，参与率不超过5%"), {"pct": 5})
        self.assertEqual(server.parse_nl_text("最大残仓2%，参与率百分之十二点五"), {"pct": 12.5})
        self.assertEqual(server.parse_nl_text("最大残仓2%，十天内退出"), {"days": 10})

    def test_relative_trading_days_and_inferred_sellable_inventory(self) -> None:
        csv_text = (
            "day_index,symbol,total_shares,locked_shares,unlock_day,ref_price,ref_volume,tradable\n"
            "1,000001,100,30,2,10.00,500,1\n"
            "2,000001,,,,,500,1\n"
        )
        holdings, schedule, errors = server.parse_unified_csv(csv_text)
        self.assertFalse(errors)
        self.assertEqual(holdings[0].initial_sellable_shares, 70)
        self.assertEqual(holdings[0].locked_shares, 30)
        self.assertEqual(holdings[0].unlock_day, 2)
        self.assertEqual(schedule.day_dates, {1: "D01", 2: "D02"})
        self.assertEqual(schedule.bars[1, "000001"].ref_volume, 500)

        code, result = server.run_workbench(" \n", None)
        self.assertEqual(code, 400)
        self.assertIn("不能为空", result["error"])
        invalid_status = csv_text.replace("500,1", ",typo", 1)
        _, _, errors = server.parse_unified_csv(invalid_status)
        self.assertTrue(any("第 2 行" in error and "tradable" in error for error in errors))

        excessive_lock = csv_text.replace(",100,30,2,", ",100,120,2,")
        code, result = server.run_workbench(excessive_lock, None)
        self.assertEqual(code, 400)
        self.assertIn("锁定股数 120", result["error"])
        self.assertIn("总持仓 100 股", result["error"])

    def test_replay_result_and_missing_coverage_report(self) -> None:
        blocks = [dict(block) for block in server.DEFAULT_BLOCKS]
        blocks[1]["days"] = 12
        status, first = server.run_workbench(None, blocks)
        self.assertEqual(status, 200)
        self.assertEqual(first["evaluation"]["horizon_days"], 12)
        self.assertEqual(first["evaluation"]["covered_schedule_days"], 8)
        self.assertEqual(first["evaluation"]["missing_cells"], 17)
        self.assertTrue(first["warnings"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "result.json"
            document = {"input": {"csv": None, "blocks": server.DEFAULT_BLOCKS}, "result": first}
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            replay_input = server.read_replay_file(str(path))
            self.assertEqual(server.run_workbench(*replay_input), (200, first))

    def test_failed_grid_diagnoses_smallest_threshold_gap(self) -> None:
        csv_text = "day_index,symbol,total_shares,ref_price,ref_volume\n1,000001,100,10.00,100\n"
        blocks = [
            {"type": "portfolio", "lot": 1, "max_residual_pct": 5, "max_cost_pct": 2},
            {"type": "horizon", "days": 1, "grid_min_scale": "0.5", "grid_max_scale": "1", "grid_step_scale": "0.5"},
            {"type": "participation", "pct": 10},
            {"type": "fees", "commission_bps": 0, "min_fee": 5, "levy_bps": 0, "impact_bps": 0},
            {"type": "scenario", "name": "base"},
        ]
        code, result = server.run_workbench(csv_text, blocks)
        self.assertEqual(code, 200)
        capacity = result["capacity"]
        self.assertEqual(capacity["status"], "ALL_FAILED")
        closest = capacity["closest_failed_grid"]
        self.assertEqual(closest["multiplier"], "0.5")
        self.assertEqual(closest["breaches"], [
            {"scenario": "base", "metric": "residual", "actual_pct": "80.0000", "limit_pct": "5.0000", "gap_pp": "75.0000"},
            {"scenario": "base", "metric": "cost", "actual_pct": "5.0000", "limit_pct": "2.0000", "gap_pp": "3.0000"},
        ])
        _, empty_market = server.run_workbench(csv_text.replace(",100\n", ",0\n"), blocks)
        self.assertEqual(empty_market["capacity"]["status"], "ALL_FAILED")
        self.assertIsNone(empty_market["capacity"]["closest_failed_grid"])

    def test_http_contract_security_and_cli_parity(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.CowHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # GET /api/sample
            with urlopen(f"http://127.0.0.1:{port}/api/sample") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/csv", resp.headers["Content-Type"])
                sample_text = resp.read().decode("utf-8")
                self.assertIn("000001", sample_text)

            # POST /api/parse
            req = Request(
                f"http://127.0.0.1:{port}/api/parse",
                data=json.dumps({"text": "八个交易日，百分之十"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req) as resp:
                self.assertEqual(json.loads(resp.read()), {"days": 8, "pct": 10})

            # POST /api/run 与 CLI --demo --json 完全一致
            req_run = Request(
                f"http://127.0.0.1:{port}/api/run",
                data=json.dumps({"csv": None, "blocks": server.DEFAULT_BLOCKS}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req_run) as resp:
                http_res = json.loads(resp.read())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = server.main(["--demo", "--json"])
            self.assertEqual(rc, 0)
            cli_res = json.loads(buf.getvalue())
            self.assertEqual(http_res, cli_res)

            # 超大 Content-Length 返回 413
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/api/run")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(server.MAX_JSON_BYTES + 10))
            conn.endheaders()
            resp_big = conn.getresponse()
            self.assertEqual(resp_big.status, 413)
            conn.close()

            # 缺少 Content-Length 返回 411
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/api/parse")
            conn.putheader("Content-Type", "application/json")
            conn.endheaders()
            resp_411 = conn.getresponse()
            self.assertEqual(resp_411.status, 411)
            conn.close()

            # 非 application/json 返回 415
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            body = b'{"text":"10 days"}'
            conn.putrequest("POST", "/api/parse")
            conn.putheader("Content-Type", "text/plain")
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp_415 = conn.getresponse()
            self.assertEqual(resp_415.status, 415)
            conn.close()

            # 缺失逗号等非法 JSON 返回可读 400
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            bad_json = b'{"csv": null "blocks": []}'
            conn.putrequest("POST", "/api/run")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(bad_json)))
            conn.endheaders(bad_json)
            resp_400 = conn.getresponse()
            self.assertEqual(resp_400.status, 400)
            self.assertIn("error", json.loads(resp_400.read()))
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

        # 非回环绑定拒绝
        self.assertEqual(server.main(["--host", "0.0.0.0"]), 2)

    def test_csv_header_dups_missing_vol_blank_dup_and_date_day_mapping(self) -> None:
        # 1. 表头重复列拒绝
        dup_hdr = (
            "trade_date,symbol,total_shares,ref_price,ref_price,ref_volume\n"
            "2026-03-02,000001,1000,10.00,10.00,5000\n"
        )
        code, res = server.run_workbench(dup_hdr, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("重复列", res["error"])

        # 2. 缺少 ref_volume/market_volume 列拒绝（不静默跑成缺数据）
        no_vol = (
            "trade_date,symbol,total_shares,ref_price,tradable\n"
            "2026-03-02,000001,1000,10.00,1\n"
        )
        code, res = server.run_workbench(no_vol, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("ref_volume", res["error"])

        # 3. 留空行情重复 (symbol, 交易日) 不可跳过校验，且按原输入行号报错
        blank_dup = (
            "trade_date,symbol,total_shares,ref_price,ref_volume,tradable\n"
            "2026-03-02,000001,1000,10.00,,1\n"
            "2026-03-03,000001,1000,10.00,5000,1\n"
            "2026-03-02,000001,1000,10.00,,1\n"
        )
        code, res = server.run_workbench(blank_dup, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("第 4 行", res["error"])
        self.assertIn("第 2 行", res["error"])

        # 4. trade_date + day_index 不一致映射拒绝
        bad_map = (
            "day_index,trade_date,symbol,total_shares,ref_price,ref_volume,tradable\n"
            "1,2026-03-02,000001,1000,10.00,5000,1\n"
            "1,2026-03-03,000002,1000,10.00,5000,1\n"
        )
        code, res = server.run_workbench(bad_map, HAND_CALC_BLOCKS)
        self.assertEqual(code, 400)
        self.assertIn("映射不一致", res["error"])

        # 5. trade_date + day_index 一致映射正常通过
        good_map = (
            "day_index,trade_date,symbol,total_shares,ref_price,ref_volume,tradable\n"
            "1,2026-03-02,000001,1000,10.00,5000,1\n"
            "2,2026-03-03,000001,1000,10.00,5000,1\n"
        )
        code, res = server.run_workbench(good_map, HAND_CALC_BLOCKS)
        self.assertEqual(code, 200, res)

        # 6. 非字符串、非 null 的 csv 给类型错误，不静默读示例
        for bad_csv in (123, ["a"], {"a": 1}, True):
            code, res = server.run_workbench(bad_csv, HAND_CALC_BLOCKS)  # type: ignore[arg-type]
            self.assertEqual(code, 400)
            self.assertIn("csv", res["error"])


if __name__ == "__main__":
    unittest.main()
