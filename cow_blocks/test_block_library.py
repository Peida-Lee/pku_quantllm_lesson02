"""Executable catalog coverage and reusable-block regression tests."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cow_blocks import block_library as library, engine, server
from cow_blocks.test_cow_blocks import HAND_CALC_BLOCKS, HAND_CALC_CSV


def preset(key, **values):
    return {"type": "catalog", "key": key, "values": values}


def example_pack():
    path = Path(__file__).with_name("example-block-pack.json")
    return json.loads(path.read_text(encoding="utf-8"))


def macro(definition=None, **values):
    return {"type": "custom", "definition": definition or example_pack()["blocks"][0], "values": values}


class TestBlockLibrary(unittest.TestCase):
    def test_all_palette_entries_compute(self):
        runners = {"min_coverage": {"value": 0}, "minimum_volume": {"value": 0},
                   "max_concentration": {"value": 100}, "max_locked": {"value": 100}}
        for key, entry in library.CATALOG.items():
            with self.subTest(key=key):
                status, result = server.run_workbench(None, [*server.DEFAULT_BLOCKS, preset(key, **runners.get(key, {}))])
                self.assertEqual(status, 200, result)
                self.assertEqual(result["block_trace"][0]["key"], key)
                if entry["kind"] == "scenario":
                    self.assertEqual(len(result["summary"]), 5)
                    self.assertEqual(len(result["curves"][result["summary"][-1]["name"]]), 8)
                elif entry["kind"] == "filter":
                    self.assertEqual(result["data_trace"][0]["title"], entry["title"])

    def test_presets_override_legacy_aliases(self):
        original = deepcopy(HAND_CALC_BLOCKS)
        original[1]["params"] = {"horizon_days": 4, "max_residual_pct": 77, "max_cost_bps": 3000}
        original[2]["params"] = {"max_participation_pct": 50}
        original[3]["params"] = {"stamp_duty_bps": 900, "min_commission_cny": 80, "impact_coeff_bps": 100}
        blocks = [preset("set_participation", pct=11), *original, macro(pace=6),
                  preset("set_days", days=2), preset("residual_limit", max_residual_pct=7),
                  preset("cost_limit", max_cost_pct=1.25), preset("minimum_fee", min_fee=4),
                  preset("levy", levy_bps=0), preset("impact", impact_bps=0)]
        plan = library.expand_workspace(blocks)
        adapted, _, errors = server.adapt_blocks(plan.blocks)
        self.assertFalse(errors)
        config, errors = engine.compile_blocks(adapted)
        self.assertFalse(errors)
        self.assertEqual(config.horizon_days, 2)
        self.assertEqual(config.max_participation_pct, Decimal("6"))
        self.assertEqual(config.capacity_grid.max_residual_pct, Decimal("7"))
        self.assertEqual(config.capacity_grid.max_cost_bps, Decimal("125"))
        self.assertEqual(config.fee_schedule.min_commission_cny, Decimal("4"))
        self.assertEqual(config.fee_schedule.stamp_duty_bps, 0)
        self.assertEqual(config.fee_schedule.impact_coeff_bps, 0)
        self.assertEqual(original[2]["params"]["max_participation_pct"], 50)

    def test_filter_order_guard_and_exact_security_codes(self):
        csv = (
            "day_index,symbol,total_shares,ref_price,ref_volume\n"
            "1,000001,1000,10.00,50000\n"
            "1,000002,10,10.00,0\n"
        )
        common = HAND_CALC_BLOCKS[:4] + [preset("zero_fees"), preset("set_days", days=1)]
        status, result = server.run_workbench(csv, [*common, preset("scale_portfolio", value=.5),
                                                    preset("keep_symbols", value="000001")])
        self.assertEqual(status, 200, result)
        self.assertEqual(result["summary"][0]["initial"], 5000)
        self.assertEqual(result["summary"][0]["cost"], 0)
        self.assertEqual({row["symbol"] for row in result["ledger"]}, {"000001"})
        self.assertEqual([(row["before"], row["after"]) for row in result["data_trace"]], [(2, 2), (2, 1)])
        status, error = server.run_workbench(csv, [*common, preset("min_assets", value=2),
                                                   preset("keep_symbols", value="000001")])
        self.assertEqual(status, 400)
        self.assertIn("低于要求", error["error"])
        status, error = server.run_workbench(csv, [*common, preset("scale_portfolio", value=.5),
                                                   preset("min_shares", value=800)])
        self.assertEqual(status, 400)
        self.assertIn("组合为空", error["error"])
        status, result = server.run_workbench(csv, [*common, preset("min_shares", value=800),
                                                    preset("scale_portfolio", value=.5)])
        self.assertEqual(status, 200, result)

    def test_custom_only_scenario_live_parameters_and_frozen_replay(self):
        base = HAND_CALC_BLOCKS[:4]
        status, slow = server.run_workbench(HAND_CALC_CSV, [*base, macro(pace=4)])
        self.assertEqual(status, 200, slow)
        status, fast = server.run_workbench(HAND_CALC_CSV, [*base, macro(pace=12)])
        self.assertEqual(status, 200, fast)
        self.assertEqual(len(slow["summary"]), 1)
        self.assertEqual(slow["summary"][0]["residual"], 19000)
        self.assertEqual(fast["summary"][0]["residual"], 7000)
        self.assertEqual(slow["summary"][0]["name"], fast["summary"][0]["name"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "closed-result.json"
            path.write_text(json.dumps({"result": slow}, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(server.run_workbench(*server.read_replay_file(str(path))), (200, slow))

    def test_pack_schema_and_bounds(self):
        document = example_pack()
        rows = library.validate_pack(document)
        self.assertEqual(rows[0]["fields"]["pace"]["unit"], "%")
        self.assertEqual(rows[1]["fields"]["days"]["kind"], "days")
        self.assertEqual(library.expand_custom(macro(pace=".01"))[0][1]["pct"], .01)
        for value in (.0099, 100.0001, True, "NaN", "0.012345"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                library.expand_custom(macro(pace=value))
        for mutation in ("unknown", "binding", "duplicates", "shape", "version", "extra"):
            invalid = deepcopy(document)
            definition = invalid["blocks"][0]
            if mutation == "unknown":
                definition["steps"][0]["block"] = "undefined_action"
            elif mutation == "binding":
                definition["steps"][0]["values"]["pct"] = {"input": "undeclared"}
            elif mutation == "duplicates":
                invalid["blocks"].append(definition)
            elif mutation == "shape":
                definition["steps"].append({"block": "set_days", "values": {"days": {"input": "pace"}}})
            elif mutation == "extra":
                definition["steps"][0]["values"]["unknown"] = 10
            else:
                invalid["version"] = True
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                library.validate_pack(invalid)

    def test_custom_nonzero_fee_slippage_and_cash_conservation(self):
        csv = "day_index,symbol,total_shares,ref_price,ref_volume\n1,000001,1000,10.00,10000\n"
        definition = {"id": "fee-check", "title": "提高手续费和滑点", "steps": [
            {"block": "slippage", "values": {"slippage_bps": 4}},
            {"block": "fee_stress_custom", "values": {
                "label": "非零费率", "commission_multiplier": 2, "min_commission_multiplier": 2,
                "stamp_duty_multiplier": 2, "slippage_multiplier": 3, "impact_multiplier": 2,
            }},
        ]}
        base = [*HAND_CALC_BLOCKS[:4], preset("set_days", days=1), macro(definition)]
        status, result = server.run_workbench(csv, base)
        self.assertEqual(status, 200, result)
        row = result["summary"][0]
        # Gross 10,000. Minimum fee 10, tax 10, slippage 12, and impact 0.80.
        self.assertEqual((row["cost"], row["proceeds"], row["residual"], row["exit_day"]), (32.8, 9967.2, 0, 1))
        self.assertEqual((result["ledger"][0]["sold"], result["ledger"][0]["cost"]), (1000, 32.8))

    def test_http_catalog_pack_and_workspace_validation(self):
        with server.BoundedThreadingHTTPServer(("127.0.0.1", 0), server.CowHandler) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{http.server_port}"

            def request(path, data=None):
                body = None if data is None else json.dumps(data).encode()
                req = Request(root + path, data=body, headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=5) as response:
                    return json.load(response)

            try:
                catalog = request("/api/catalog")
                self.assertEqual({row["key"] for row in catalog["blocks"]}, set(library.CATALOG))
                self.assertEqual(len(request("/api/block-pack", example_pack())["blocks"]), 2)
                self.assertEqual(request("/api/validate-workspace", {"blocks": [macro()]}), {"valid": True})
                with self.assertRaises(HTTPError) as raised:
                    request("/api/validate-workspace", {"blocks": [macro(pace=101)]})
                self.assertEqual(raised.exception.code, 400)
                raised.exception.close()
            finally:
                http.shutdown()
                thread.join()

    def test_largest_grid_passes_even_when_smaller_scale_fails(self):
        csv = "day_index,symbol,total_shares,ref_price,ref_volume\n1,000001,100,1.00,10000\n"
        blocks = [
            {"type": "portfolio", "lot": 1, "max_residual_pct": 0, "max_cost_pct": 1.5},
            {"type": "horizon", "days": 1, "grid_min_scale": .5, "grid_max_scale": 1.1, "grid_step_scale": .5},
            {"type": "participation", "pct": 10},
            {"type": "fees", "commission_bps": 0, "min_fee": 1, "levy_bps": 0, "impact_bps": 0},
            {"type": "scenario", "name": "base"},
        ]
        status, result = server.run_workbench(csv, blocks)
        self.assertEqual(status, 200, result)
        capacity = result["capacity"]
        self.assertEqual([(point["multiplier"], point["passed"]) for point in capacity["grid"]],
                         [(.5, False), (1.0, True)])
        self.assertEqual(capacity["status"], "HIT_UPPER_BOUND")
        self.assertEqual(capacity["multiplier"], 1.0)
        self.assertIn("更大的规模尚待测试", capacity["status_zh"])
