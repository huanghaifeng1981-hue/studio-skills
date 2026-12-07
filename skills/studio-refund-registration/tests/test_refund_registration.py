from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import refund_registration as refund


TABLE_PATH = "/open-apis/bitable/v1/apps/baseExample/tables/tblExample"
RAW_SCHEMA = [
    {"field_id": "fldDate", "field_name": "登记日", "type": 5},
    {"field_id": "fldNumber", "field_name": "订单标识", "type": 2},
    {"field_id": "fldAmount", "field_name": "金额", "type": 2, "ui_type": "Currency",
     "property": {"formatter": "0.00"}},
    {"field_id": "fldUser", "field_name": "经办人", "type": 11, "property": {"multiple": False}},
    {"field_id": "fldSingle", "field_name": "渠道", "type": 3, "property": {"options": [{"name": "到店"}]}},
    {"field_id": "fldMulti", "field_name": "标签", "type": 4, "property": {"options": [{"name": "售后"}]}},
    {"field_id": "fldFormula", "field_name": "合计", "type": 20},
]
CONFIG = {
    "base_token": "baseExample",
    "table_id": "tblExample",
    "field_rules": {
        "required_field_ids": ["fldUser", "fldSingle"],
        "amount_field_ids": ["fldAmount"],
        "today_field_ids": ["fldDate"],
        "unique_field_ids": ["fldNumber"],
    },
}
VALUES = {
    "fldNumber": "1234", "fldAmount": 128.5, "fldUser": [{"id": "ou_example"}],
    "fldSingle": "到店", "fldMulti": ["售后"],
}
NO_MATCH = {"data": [], "record_id_list": [], "has_more": False}
MATCH = {"data": [[1234]], "record_id_list": ["recExisting"], "has_more": False}
EXPECTED_FIELDS = {
    "登记日": 1796572800000, "订单标识": 1234, "金额": 128.5,
    "经办人": [{"id": "ou_example"}], "渠道": "到店", "标签": ["售后"],
}
RECOVERY_MATCH = {
    "record_id_list": ["recExisting"], "has_more": False,
    "field_id_list": ["fldNumber", "fldAmount", "fldDate", "fldUser", "fldSingle", "fldMulti"],
    "data": [[1234, Decimal("128.50"), "2026-12-07T00:00:00.000+08:00",
              [{"id": "ou_example", "name": "测试人员"}], ["到店"], ["售后"]]],
}


class RefundTests(unittest.TestCase):
    def setUp(self):
        gate = patch.object(refund, "advanced_permissions", return_value=False)
        gate.start()
        self.addCleanup(gate.stop)
        with patch.object(refund, "api_items", return_value=iter(RAW_SCHEMA)):
            self.schema = refund.read_schema(TABLE_PATH)
        self.policy = refund.business_rules(CONFIG, self.schema)

    def test_schema_and_validation_collect_all_issues(self):
        self.assertNotIn("fldFormula", self.schema)
        self.assertEqual(self.schema["fldUser"]["mapping"]["user_id_type"], "open_id")
        values = {"fldNumber": "001234", "fldAmount": "128.5", "fldSingle": "到店 ", "fldMulti": ["未知"]}
        with self.assertRaises(refund.RefundError) as caught:
            refund.validate_values(values, self.schema, self.policy, "2026-12-07")
        issues = {i["field_id"]: i for i in caught.exception.details["issues"]}
        self.assertEqual(set(issues), {"fldNumber", "fldAmount", "fldSingle", "fldMulti", "fldUser"})
        self.assertEqual(issues["fldSingle"]["options"], ["到店"])
        self.assertEqual(issues["fldMulti"]["options"], ["售后"])

    def test_confirmation_revalidation_and_wire_types(self):
        with patch.object(refund, "run_lark", return_value=NO_MATCH) as lookup:
            plan = refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-07")
            repeat = refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-08")
            self.assertEqual(plan["client_token"], repeat["client_token"])
            filters = lookup.call_args.args[0]
            self.assertEqual(json.loads(filters[filters.index("--filter-json") + 1]),
                             {"logic": "and", "conditions": [["fldNumber", "==", 1234]]})
        self.assertEqual(refund.preview_fields(plan, self.schema)["登记日"], "2026-12-07T00:00:00.000+08:00")
        confirmation = refund.digest(plan)

        with patch.object(refund, "lark_request") as api:
            with self.assertRaisesRegex(refund.RefundError, "确认编号"):
                refund.add_record(TABLE_PATH, self.schema, self.policy, plan, refund.digest(repeat))
            changed = {**self.schema, "fldSingle": {**self.schema["fldSingle"], "options": ["门店"]}}
            with self.assertRaisesRegex(refund.RefundError, "已变化"):
                refund.add_record(TABLE_PATH, changed, self.policy, plan, confirmation)
            with patch.object(refund, "run_lark", return_value=MATCH):
                with self.assertRaises(refund.RefundError) as caught:
                    refund.add_record(TABLE_PATH, self.schema, self.policy, plan, confirmation)
                self.assertEqual(caught.exception.details["duplicates"][0]["record_ids"], ["recExisting"])
            api.assert_not_called()

        with patch.object(refund, "run_lark", return_value=NO_MATCH):
            response = {"record": {"record_id": "recNew", "fields": EXPECTED_FIELDS}}
            with patch.object(refund, "lark_request", return_value=response) as api:
                self.assertEqual(refund.add_record(TABLE_PATH, self.schema, self.policy, plan, confirmation), "recNew")
                method, path, params, body = api.call_args.args
        self.assertEqual((method, path), ("POST", TABLE_PATH + "/records"))
        self.assertEqual(params, {"user_id_type": "open_id", "client_token": plan["client_token"]})
        self.assertEqual(body["fields"], EXPECTED_FIELDS)

    def test_cli_blocks_on_lookup_failure_and_preserves_api_error(self):
        original = {"ok": False, "error": {"code": 1254066, "message": "UserFieldConvFail"}}
        response = subprocess.CompletedProcess(["lark-cli"], 1, "", json.dumps(original))
        with patch.object(refund.subprocess, "run", return_value=response):
            with self.assertRaises(refund.RefundError) as caught:
                refund.lark_request("POST", TABLE_PATH + "/records", body={"fields": {}})
        self.assertEqual(caught.exception.details, {"code": 1254066, "msg": "UserFieldConvFail"})
        with patch.object(refund, "run_lark", return_value={"has_more": False}):
            with self.assertRaisesRegex(refund.RefundError, "有效的记录列表"):
                refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-07")

    def test_cli_saves_exact_plan_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            config_file, values_file, plan_file = (folder / name for name in ("config", "input", "plan"))
            config_file.write_text(json.dumps(CONFIG), encoding="utf-8")
            values_file.write_text(json.dumps(VALUES), encoding="utf-8")
            args = ["--config", str(config_file), "prepare", "--input", str(values_file),
                    "--plan-out", str(plan_file), "--today", "2026-12-07"]
            with patch.object(refund, "table_path", return_value=TABLE_PATH):
                with patch.object(refund, "read_schema", return_value=self.schema):
                    with patch.object(refund, "run_lark", return_value=NO_MATCH), patch("builtins.print") as output:
                        self.assertEqual(refund.main(args), 0)
                        preview = json.loads(output.call_args.args[0])
                        expected = refund.read_json(str(plan_file))
                        self.assertEqual(preview["confirmation"], refund.digest(json.loads(plan_file.read_text())))
                        self.assertEqual(refund.main(args), 1)
                        self.assertEqual(refund.read_json(str(plan_file)), expected)

    def test_decimal_amount_validation_rejects_underflow_and_rounding(self):
        for raw in ("1e-400", "9.991", "4503599627370496.01"):
            with self.subTest(raw=raw), patch("sys.stdin") as stream:
                stream.read.return_value = raw
                amount = refund.read_json("-")
                self.assertIsInstance(amount, Decimal)
                with self.assertRaises(refund.RefundError) as caught:
                    refund.validate_values({**VALUES, "fldAmount": amount}, self.schema, self.policy, "2026-12-07")
                self.assertEqual(caught.exception.details["issues"][0]["field_id"], "fldAmount")
        values = {**VALUES, "fldAmount": Decimal("128.5000")}
        checked = refund.validate_values(values, self.schema, self.policy, "2026-12-07")
        self.assertEqual(checked["fldAmount"], 128.5)

    def test_advanced_permissions_block_registration_even_when_search_would_be_empty(self):
        with patch.object(refund, "run_lark", return_value=NO_MATCH) as lookup:
            plan = refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-07")
            lookup.reset_mock()
            with patch.object(refund, "advanced_permissions", return_value=True):
                with self.assertRaisesRegex(refund.RefundError, "全表可见性"):
                    refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-07")
                with self.assertRaisesRegex(refund.RefundError, "全表可见性"):
                    refund.add_record(TABLE_PATH, self.schema, self.policy, plan, refund.digest(plan))
                with self.assertRaisesRegex(refund.RefundError, "全表可见性"):
                    refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, refund.digest(plan))
            lookup.assert_not_called()

    def test_policy_rejects_multiple_unique_keys(self):
        config = {"field_rules": {**CONFIG["field_rules"], "unique_field_ids": ["fldNumber", "fldAmount"]}}
        with self.assertRaisesRegex(refund.RefundError, "只支持一个"):
            refund.business_rules(config, self.schema)

    def test_timeout_recovery_compares_all_confirmed_fields_read_only(self):
        with patch.object(refund, "run_lark", return_value=NO_MATCH):
            plan = refund.prepare(TABLE_PATH, self.schema, self.policy, VALUES, "2026-12-07")
            confirmation = refund.digest(plan)
            with patch.object(refund, "lark_request", side_effect=subprocess.TimeoutExpired("lark-cli", 45)) as api:
                with self.assertRaises(refund.RefundError) as caught:
                    refund.add_record(TABLE_PATH, self.schema, self.policy, plan, confirmation)
                self.assertTrue(caught.exception.details["recovery_required"])
                api.assert_called_once()

        changed_row = list(RECOVERY_MATCH["data"][0])
        changed_row[1] = 129
        conflict = {**RECOVERY_MATCH, "data": [changed_row]}
        utc_row = list(RECOVERY_MATCH["data"][0])
        utc_row[2] = "2026-12-06T16:00:00Z"
        utc_match = {**RECOVERY_MATCH, "data": [utc_row]}
        partial = {**RECOVERY_MATCH, "field_id_list": ["fldNumber"], "data": [[1234]]}
        multiple = {**RECOVERY_MATCH, "has_more": True}
        with patch.object(refund, "lark_request") as api:
            results = [conflict, partial, multiple, RECOVERY_MATCH, utc_match, NO_MATCH]
            with patch.object(refund, "run_lark", side_effect=results):
                with self.assertRaises(refund.RefundError) as caught:
                    refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, confirmation)
                self.assertEqual(caught.exception.details["differing_fields"], ["金额"])
                with self.assertRaisesRegex(refund.RefundError, "未返回全部"):
                    refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, confirmation)
                with self.assertRaisesRegex(refund.RefundError, "多条"):
                    refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, confirmation)
                for _ in range(2):
                    self.assertEqual(refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, confirmation),
                                     {"status": "matching_record", "record_id": "recExisting"})
                self.assertEqual(refund.recover_record(TABLE_PATH, self.schema, self.policy, plan, confirmation),
                                 {"status": "not_found"})
            api.assert_not_called()


class PermissionsTests(unittest.TestCase):
    def test_missing_advanced_permissions_status_is_not_treated_as_disabled(self):
        with patch.object(refund, "lark_request", return_value={"app": {}}):
            with self.assertRaisesRegex(refund.RefundError, "无法核实查重可见范围"):
                refund.require_full_visibility(TABLE_PATH)


if __name__ == "__main__":
    unittest.main()
