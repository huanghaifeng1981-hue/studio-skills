#!/usr/bin/env python3
"""Unit and regression tests for studio-erp-tech-erxiao (synthetic fixtures only)."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "update_tech_erxiao_report.py"
SPEC = importlib.util.spec_from_file_location("update_tech_erxiao_report", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


class TestTechErxiaoReport(unittest.TestCase):
    def test_single_shoot_cross_dept_independent(self) -> None:
        payload = {
            "date": "2026-12-06",
            "header_text": "日报表 2026年12月06日 测试店",
            "shop_name": "测试店",
            "orders": [
                {
                    "order_no": "T1001",
                    "amount": "300.0[微信/支付宝]",
                    "type": "选片后期",
                    "flow_text": "摄影：2026/11/16 20:54:44[摄影A]-->引导化妆师：2026/11/16 23:20:51[化妆A]-->选片：2026/12/6 13:44:29[选片A]",
                },
                {
                    "order_no": "T1002",
                    "amount": "200.0[微信/支付宝]",
                    "type": "选片后期",
                    "flow_text": "摄影：2026/11/29 11:01:59[摄影B]-->引导化妆师：2026/11/29 11:16:00[化妆A]-->选片：2026/12/6 18:36:06[选片B]",
                },
                {
                    "order_no": "T1003",
                    "amount": "699.0[抖音]",
                    "type": "套系",
                    "flow_text": "摄影：2026/11/29 11:01:59[摄影B]",
                },
            ],
        }
        res = MOD.aggregate_day_payload(payload, guide_names=["引导A"])
        self.assertEqual(res["order_count"], 2)
        self.assertEqual(res["raw_erxiao_total"], "500.00")
        self.assertEqual(res["photography_total"], "500.00")
        self.assertEqual(res["makeup_total"], "500.00")
        self.assertEqual(res["photography_staff"], [{"name": "摄影A", "amount": "300.00"}, {"name": "摄影B", "amount": "200.00"}])
        self.assertEqual(res["makeup_staff"], [{"name": "化妆A", "amount": "500.00"}])

    def test_missing_either_department_signature_excludes_whole_order_and_feishu_omits_note(self) -> None:
        payload = {
            "date": "2026-12-05",
            "header_text": "日报表 2026年12月05日 测试店",
            "orders": [
                {
                    "order_no": "T2001",
                    "amount": "100.0[微信/支付宝]",
                    "type": "选片后期",
                    "flow_text": "摄影：2026/12/1 10:00:00[摄影A]-->选片：2026/12/5 15:00:00[选片A]",
                },
                {
                    "order_no": "T2002",
                    "amount": "200.0[微信/支付宝]",
                    "type": "选片后期",
                    "flow_text": "该项目流程还未确认！",
                },
            ],
        }
        res = MOD.aggregate_day_payload(payload, guide_names=["引导A"])
        self.assertEqual(res["raw_erxiao_total"], "300.00")
        self.assertEqual(res["photography_total"], "0.00")
        self.assertEqual(res["makeup_total"], "0.00")
        self.assertEqual(res["photography_staff"], [])
        self.assertEqual(res["makeup_staff"], [])
        self.assertEqual(len(res["unconfirmed_orders"]), 2)
        self.assertEqual(res["unconfirmed_orders"][0]["reason"], "缺少化妆部签名")
        self.assertEqual(res["unconfirmed_orders"][1]["reason"], "流程未确认")

        # 飞书正文不应带出缺签单号与缺签金额
        msg = MOD.format_feishu_markdown(res, month_days={"2026-12-05": res}, include_monthly_summary=True)
        self.assertNotIn("T2001", msg)
        self.assertNotIn("T2002", msg)
        self.assertNotIn("未签名确认", msg)

    def test_same_day_selection_excludes_afternoon_next_round_shoot(self) -> None:
        # 上午选片、下午开启新一轮拍摄，不能把下午新一轮人员并入上午选片的收款
        flow = (
            "摄影：2026/11/20 10:00:00[摄影A]-->引导化妆师：2026/11/20 11:00:00[化妆A]-->"
            "选片：2026/12/6 10:30:00[选片A]-->"
            "摄影：2026/12/6 15:00:00[摄影B]-->引导化妆师：2026/12/6 16:00:00[化妆B]"
        )
        p, m = MOD.select_round_tech_staff(flow, "2026-12-06", guide_names=["引导A"])
        self.assertEqual(p, ["摄影A"])
        self.assertEqual(m, ["化妆A"])

    def test_duplicate_selection_clicks_and_next_day_balance_payment(self) -> None:
        # 同一轮重复确认选片两次（间隔 5 秒），次日/跨年补尾款时不能围出空窗口
        flow = (
            "摄影：2025/10/10 10:00:00[旧摄影]-->引导化妆师：2025/10/10 11:00:00[旧化妆]-->"
            "选片：2025/10/20 15:00:00[选片A]-->"
            "摄影：2026/12/20 14:00:00[摄影A]-->引导化妆师：2026/12/20 15:00:00[化妆A]-->"
            "选片：2026/12/31 18:00:00[选片A]-->选片：2026/12/31 18:00:05[选片A]"
        )
        p, m = MOD.select_round_tech_staff(flow, "2027-01-01", guide_names=["引导A"])
        self.assertEqual(p, ["摄影A"])
        self.assertEqual(m, ["化妆A"])

    def test_multi_shoot_package_filters_completed_rounds_across_years(self) -> None:
        flow = (
            "摄影：2024/10/14 13:00:35[摄影旧1]-->摄影：2025/11/10 20:13:10[摄影旧2]-->"
            "摄影：2026/11/29 13:27:52[摄影新]-->摄影：2026/11/29 13:27:59[摄影新]-->"
            "引导化妆师：2024/10/14 14:00:00[化妆旧1]-->引导化妆师：2026/11/29 14:23:30[化妆新]-->"
            "引导化妆师：2026/11/29 14:23:35[化妆新]-->"
            "选片：2024/11/10 18:40:04[选片A]-->选片：2025/12/16 10:43:26[选片B]-->选片：2026/12/7 13:24:29[选片C]"
        )
        p, m = MOD.select_round_tech_staff(flow, "2026-12-07", guide_names=["引导A"])
        self.assertEqual(p, ["摄影新"])
        self.assertEqual(m, ["化妆新"])

    def test_strict_type_and_role_filtering(self) -> None:
        # 缺失或空白 type 报错
        for bad_order in [{"order_no": "T3001", "amount": "100"}, {"order_no": "T3002", "amount": "100", "type": "  "}]:
            with self.assertRaises(ValueError):
                MOD.aggregate_day_payload(
                    {"date": "2026-12-06", "header_text": "日报表 2026年12月06日 测试店", "orders": [bad_order]}
                )

        # 混合类型 "套系/选片后期" 不计入；"摄影助理" 不识别为摄影签名
        payload = {
            "date": "2026-12-06",
            "header_text": "日报表 2026年12月06日 测试店",
            "orders": [
                {
                    "order_no": "T3003",
                    "amount": "500.0",
                    "type": "套系/选片后期",
                    "flow_text": "摄影：2026/12/1 10:00:00[摄影A]-->引导化妆师：2026/12/1 11:00:00[化妆A]",
                },
                {
                    "order_no": "T3004",
                    "amount": "200.0",
                    "type": "选片后期",
                    "flow_text": "摄影助理：2026/12/1 10:00:00[助理A]-->引导化妆师：2026/12/1 11:00:00[化妆A]",
                },
            ],
        }
        res = MOD.aggregate_day_payload(payload, guide_names=["引导A"])
        self.assertEqual(res["order_count"], 1)
        self.assertEqual(res["photography_total"], "0.00")
        self.assertEqual(res["makeup_total"], "0.00")
        self.assertEqual(res["unconfirmed_orders"][0]["reason"], "缺少摄影部签名")

    def test_integer_cent_split_no_sign_reversal_and_full_mode(self) -> None:
        # 0.03 分给 6 人 -> 前 3 人 0.01，后 3 人 0.00（绝不出现 -0.02）
        flow = (
            "摄影：2026/12/1 10:00:00[P1,P2,P3,P4,P5,P6]-->"
            "引导化妆师：2026/12/1 11:00:00[M1]"
        )
        res_pos = MOD.aggregate_day_payload(
            {
                "date": "2026-12-06",
                "header_text": "日报表 2026年12月06日 测试店",
                "orders": [{"order_no": "T4001", "amount": "0.03", "type": "选片后期", "flow_text": flow}],
            },
            co_owner_mode="split",
        )
        amts_pos = sorted(item["amount"] for item in res_pos["photography_staff"])
        self.assertEqual(amts_pos, ["0.00", "0.00", "0.00", "0.01", "0.01", "0.01"])

        # -0.03 退款分给 6 人 -> 前 3 人 -0.01，后 3 人 0.00（绝不出现 +0.02）
        res_neg = MOD.aggregate_day_payload(
            {
                "date": "2026-12-06",
                "header_text": "日报表 2026年12月06日 测试店",
                "orders": [{"order_no": "T4002", "amount": "-0.03[退款]", "type": "选片后期", "flow_text": flow}],
            },
            co_owner_mode="split",
        )
        amts_neg = sorted(item["amount"] for item in res_neg["photography_staff"])
        self.assertEqual(amts_neg, ["-0.01", "-0.01", "-0.01", "0.00", "0.00", "0.00"])

        # full 模式：同部门每人各自计全额
        res_full = MOD.aggregate_day_payload(
            {
                "date": "2026-12-06",
                "header_text": "日报表 2026年12月06日 测试店",
                "orders": [
                    {
                        "order_no": "T4003",
                        "amount": "100.0",
                        "type": "选片后期",
                        "flow_text": "摄影：2026/12/1 10:00:00[摄影A]-->引导化妆师：2026/12/1 11:00:00[化妆A,引导A]",
                    }
                ],
            },
            co_owner_mode="full",
            guide_names=["引导A"],
        )
        self.assertEqual(res_full["photography_total"], "200.00")
        self.assertEqual(
            res_full["photography_staff"],
            [{"name": "引导A", "amount": "100.00"}, {"name": "摄影A", "amount": "100.00"}],
        )

    def test_header_date_missing_or_mismatch_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MOD.aggregate_day_payload({"date": "2026-12-06", "header_text": "日报表 2026年12月05日 测试店", "orders": []})
        with self.assertRaises(ValueError):
            MOD.aggregate_day_payload({"date": "2026-12-06", "header_text": "无日期标题", "orders": []})

    def test_empty_json_index_with_history_body_rejected_and_concurrent_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            report_path = Path(tmpdir) / "技术部二销日业绩统计.md"
            # 正文有历史记录但底部 JSON days 为空 -> 必须拒绝覆盖
            corrupt_content = (
                "# 技术部二销日业绩统计\n\n#### 2026-12-01\n\n旧正文\n\n"
                f"{MOD.DATA_MARKER_START}\n{{\"mode\": \"single_file\", \"days\": {{}}}}\n{MOD.DATA_MARKER_END}\n"
            )
            report_path.write_text(corrupt_content, encoding="utf-8")
            with self.assertRaises(ValueError):
                MOD.load_monthly_store(report_path)

            # 同一天重复写入幂等覆盖 + 跨月倒序 + frontmatter 保留 + 并发写入不丢天
            clean_path = Path(tmpdir) / "clean.md"
            d1 = MOD.aggregate_day_payload(
                {
                    "date": "2026-11-30",
                    "header_text": "日报表 2026年11月30日 测试店",
                    "orders": [{"order_no": "T5001", "amount": "100.0", "type": "选片后期", "flow_text": "摄影：2026/11/20[摄影A]-->引导化妆师：2026/11/20[化妆A]"}],
                }
            )
            MOD.write_days_to_single_report([d1], clean_path)
            clean_path.write_text("---\nversion: \"26.12.1\"\n---\n\n" + clean_path.read_text(encoding="utf-8"), encoding="utf-8")

            # 同日重录为 150 元（验证幂等覆盖不累计成 250）
            d1_updated = MOD.aggregate_day_payload(
                {
                    "date": "2026-11-30",
                    "header_text": "日报表 2026年11月30日 测试店",
                    "orders": [{"order_no": "T5001", "amount": "150.0", "type": "选片后期", "flow_text": "摄影：2026/11/20[摄影A]-->引导化妆师：2026/11/20[化妆A]"}],
                }
            )
            d2 = MOD.aggregate_day_payload(
                {
                    "date": "2026-12-01",
                    "header_text": "日报表 2026年12月01日 测试店",
                    "orders": [{"order_no": "T5002", "amount": "200.0", "type": "选片后期", "flow_text": "摄影：2026/11/25[摄影B]-->引导化妆师：2026/11/25[化妆B]"}],
                }
            )
            t1 = threading.Thread(target=MOD.write_days_to_single_report, args=([d1_updated], clean_path))
            t2 = threading.Thread(target=MOD.write_days_to_single_report, args=([d2], clean_path))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            text = clean_path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\nversion: \"26.12.1\""))
            self.assertLess(text.index("## 2026年12月"), text.index("## 2026年11月"))
            store = MOD.load_monthly_store(clean_path)
            self.assertEqual(set(store["days"].keys()), {"2026-11-30", "2026-12-01"})
            self.assertEqual(store["days"]["2026-11-30"]["photography_total"], "150.00")

    def test_atomic_write_failure_preserves_original_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "report.md"
            target.write_text("ORIGINAL", encoding="utf-8")
            with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    MOD.atomic_write_text(target, "NEW_CONTENT")
            self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL")

    def test_feishu_partial_timeout_continues_remaining_targets(self) -> None:
        calls: list[str] = []

        def fake_run(cmd, **kwargs):
            target = cmd[cmd.index("--user-id") + 1]
            calls.append(target)
            if target == "ou_2":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

        notify_cfg = {"cli": "lark-cli", "as": "bot", "user_ids": ["ou_1", "ou_2", "ou_3"]}
        with mock.patch.object(MOD, "resolve_lark_cli", return_value="/usr/bin/lark-cli"), \
             mock.patch.object(subprocess, "run", side_effect=fake_run):
            res = MOD.send_feishu_notification("测试消息", "2026-12-06", notify_cfg)

        self.assertEqual(calls, ["ou_1", "ou_2", "ou_3"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["sent_count"], 2)
        self.assertEqual(res["unknown_count"], 1)
        self.assertEqual([d["status"] for d in res["deliveries"]], ["sent", "unknown_timeout", "sent"])

    def test_config_explicit_missing_file_raises_and_studio_data_dir_applies_to_output(self) -> None:
        with self.assertRaises(FileNotFoundError):
            MOD.load_config("/nonexistent/path/studio-erp-tech-erxiao.json")
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": tmpdir}):
                cfg = MOD.load_config()
                self.assertTrue(cfg["output_dir"].startswith(tmpdir))


if __name__ == "__main__":
    unittest.main()
