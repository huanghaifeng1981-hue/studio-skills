"""Unit tests for studio-erp-daily-sales monthly report generator."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "update_monthly_report.py"
SPEC = importlib.util.spec_from_file_location("update_monthly_report", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


SAMPLE_HEADER = [
    "", "预约单号", "客户", "门市", "拍照类型", "业绩归属",
    "总未缴", "收款", "总款", "类型", "审核", "打单人", "说明",
]


class UpdateMonthlyReportTests(unittest.TestCase):
    def test_parse_amount_valid_and_invalid_variants(self) -> None:
        self.assertEqual(MOD.parse_amount("499.0[抖音]"), Decimal("499.00"))
        self.assertEqual(MOD.parse_amount("1501.0[充值]"), Decimal("1501.00"))
        self.assertEqual(MOD.parse_amount("0.0[其他]"), Decimal("0.00"))
        self.assertEqual(MOD.parse_amount("-120.5[退款]"), Decimal("-120.50"))
        self.assertEqual(MOD.parse_amount("1,280.45[微信/支付宝]"), Decimal("1280.45"))
        self.assertEqual(MOD.parse_amount("¥499.0元(微信)"), Decimal("499.00"))
        self.assertEqual(MOD.parse_amount("500.0[微信][订金]"), Decimal("500.00"))
        self.assertEqual(MOD.parse_amount(""), Decimal("0.00"))

        for bad in ("2026-12-02", "2026/12/02", "12abc34", "12,34", "+-100", "收款"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    MOD.parse_amount(bad)

    def test_uses_yeji_guishu_column_and_splits_equally(self) -> None:
        payload = {
            "date": "2026/12/2",
            "header_text": "日报表\n\n2026年12月02日 旗舰店",
            "rows": [
                SAMPLE_HEADER,
                # 故意让门市列与业绩归属列不同，验证取的是「业绩归属」
                ["", "38973", "客户1", "其他门市", "百日", "米米", "179", "1501.0[充值]", "1680.0", "套系", "", "", ""],
                ["", "38971", "客户2", "乐乐", "其他", "乐乐", "0", "0.0[其他]", "0.0", "套系", "", "", ""],
                ["", "38969", "客户3", "欢欢", "儿童", "欢欢", "0", "499.0[抖音]", "538.9", "套系", "", "", ""],
                ["", "38965", "客户4", "依依,元甲", "证件照", "依依,元甲", "0", "380.0[微信/支付宝]", "380.0", "套系", "", "", ""],
                ["", "38967", "客户5", "悠悠", "其他", "悠悠", "0", "0.0[其他]", "0.0", "套系", "", "", ""],
                ["", "38968", "客户6", "欢欢", "儿童", "欢欢", "0", "499.0[抖音]", "538.9", "套系", "", "", ""],
                ["", "38970", "客户7", "木木,乐乐", "成人礼", "木木,乐乐", "880", "500.0[微信/支付宝]", "1380.0", "套系", "", "", ""],
                ["", "38972", "客户8", "木木", "成人礼", "木木", "0", "1688.0[转账]", "1688.0", "套系", "", "", ""],
                ["", "38968", "客户6", "欢欢", "儿童", "欢欢", "0", "39.9[抖音]", "538.9", "拍照", "", "欢欢", ""],
                ["", "38969", "客户3", "欢欢", "儿童", "欢欢", "0", "39.9[抖音]", "538.9", "拍照", "", "悠悠", ""],
            ],
        }
        summary = MOD.aggregate_day_payload(payload, co_owner_mode="split")
        self.assertEqual(summary["date"], "2026-12-02")
        self.assertEqual(summary["total"], "5146.80")
        staff_map = {item["name"]: item["amount"] for item in summary["staff"]}
        self.assertEqual(staff_map["木木"], "1938.00")
        self.assertEqual(staff_map["米米"], "1501.00")
        self.assertEqual(staff_map["欢欢"], "1077.80")
        self.assertEqual(staff_map["乐乐"], "250.00")
        self.assertEqual(staff_map["依依"], "190.00")
        self.assertEqual(staff_map["元甲"], "190.00")
        self.assertEqual(staff_map["悠悠"], "0.00")
        self.assertNotIn("其他门市", staff_map)

    def test_banner_row_and_summary_footer_are_ignored(self) -> None:
        payload = {
            "date": "2026-12-02",
            "header_text": "日报表 2026年12月02日 旗舰店",
            "rows": [
                ["\u00a0\u00a0f收入表"],
                SAMPLE_HEADER,
                ["", "38973", "客户1", "乐乐", "百日", "米米,乐乐", "0", "1000.0[微信]", "1000.0", "套系", "", "", ""],
                ["合计", "", "", "", "", "", "0", "1000.0", "1000.0", "", "", "", ""],
            ],
        }
        summary = MOD.aggregate_day_payload(payload, co_owner_mode="split")
        self.assertEqual(summary["row_count"], 1)
        self.assertEqual(summary["total"], "1000.00")
        staff_map = {item["name"]: item["amount"] for item in summary["staff"]}
        self.assertEqual(staff_map, {"乐乐": "500.00", "米米": "500.00"})

    def test_missing_required_columns_raises_without_silent_fallback(self) -> None:
        header_without_yeji = [
            "", "预约单号", "客户", "门市", "拍照类型", "其他列",
            "总未缴", "收款", "总款", "类型", "审核", "打单人", "说明",
        ]
        for bad_rows in (
            [header_without_yeji, ["", "1", "客户", "木木", "套系", "木木", "0", "500.0", "500.0", "", "", "", ""]],
            [["", "1", "客户", "木木", "套系", "木木", "0", "500.0", "500.0", "", "", "", ""]],
        ):
            with self.subTest(bad_rows=bad_rows[0]):
                with self.assertRaises(ValueError):
                    MOD.aggregate_day_payload(
                        {
                            "date": "2026-12-02",
                            "header_text": "日报表 2026年12月02日 旗舰店",
                            "rows": bad_rows,
                        }
                    )

    def test_zero_income_day_variants(self) -> None:
        for empty_rows in (
            [],
            [["收入表"]],
            [["收入表"], ["暂无数据"]],
            [["收入表"], SAMPLE_HEADER, ["暂无相关记录"]],
        ):
            with self.subTest(rows=empty_rows):
                summary = MOD.aggregate_day_payload(
                    {
                        "date": "2026-12-03",
                        "header_text": "日报表 2026年12月03日 旗舰店",
                        "rows": empty_rows,
                    }
                )
                self.assertEqual(summary["row_count"], 0)
                self.assertEqual(summary["total"], "0.00")
                self.assertEqual(summary["staff"], [])

    def test_three_way_split_preserves_exact_total_and_skips_refunds(self) -> None:
        payload = {
            "date": "2026-12-16",
            "header_text": "日报表 2026年12月16日 旗舰店",
            "rows": [
                SAMPLE_HEADER,
                ["", "1", "客户", "木木", "套系", "木木", "0", "499.0[抖音]", "499.0", "", "", "", ""],
                ["", "2", "客户", "木木", "套系", "木木", "0", "-1500.0[微信/支付宝]", "0", "", "", "", ""],
                ["", "3", "客户", "甲", "套系", "甲,乙,丙", "0", "100.0[微信]", "100.0", "", "", "", ""],
                ["", "4", "客户", "甲", "套系", "甲,乙,丁", "0", "-100.0[退款]", "0", "", "", "", ""],
                ["合计", "", "", "", "", "", "", "-1001.0"],
            ],
        }
        summary = MOD.aggregate_day_payload(payload)
        self.assertEqual(summary["row_count"], 2)
        self.assertEqual(summary["total"], "599.00")
        staff_map = {item["name"]: item["amount"] for item in summary["staff"]}
        self.assertEqual(staff_map, {"木木": "499.00", "甲": "33.34", "乙": "33.33", "丙": "33.33"})

        payload["rows"] = [payload["rows"][0], payload["rows"][2]]
        refund_only = MOD.aggregate_day_payload(payload)
        self.assertEqual(refund_only["row_count"], 0)
        self.assertEqual(refund_only["total"], "0.00")
        self.assertEqual(refund_only["staff"], [])

    def test_header_date_mismatch_or_missing_raises(self) -> None:
        for bad_header in ("日报表\n2026年12月01日 旗舰店", "日报表 旗舰店"):
            with self.subTest(header=bad_header):
                with self.assertRaises(ValueError):
                    MOD.aggregate_day_payload(
                        {
                            "date": "2026-12-02",
                            "header_text": bad_header,
                            "rows": [SAMPLE_HEADER],
                        }
                    )

    def test_monthly_markdown_idempotent_update_and_totals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            day1 = MOD.aggregate_day_payload(
                {
                    "date": "2026-12-01",
                    "header_text": "日报表\n2026年12月01日 旗舰店",
                    "rows": [
                        SAMPLE_HEADER,
                        ["", "1", "A", "依依,元甲", "成人礼", "依依，元甲", "0", "1600.0[抖音]", "1600.0", "套系", "", "", ""],
                    ],
                }
            )
            day2 = MOD.aggregate_day_payload(
                {
                    "date": "2026-12-02",
                    "header_text": "日报表\n2026年12月02日 旗舰店",
                    "rows": [
                        SAMPLE_HEADER,
                        ["", "2", "B", "欢欢", "儿童", "欢欢", "0", "500.0[抖音]", "500.0", "套系", "", "", ""],
                        ["", "3", "C", "依依", "儿童", "依依", "0", "200.0[微信]", "200.0", "套系", "", "", ""],
                    ],
                }
            )

            md_path = MOD.write_day_to_monthly_report(day1, out_dir)
            MOD.write_day_to_monthly_report(day2, out_dir)
            # Re-write day2 to verify idempotent overwrite
            day2_updated = MOD.aggregate_day_payload(
                {
                    "date": "2026-12-02",
                    "header_text": "日报表\n2026年12月02日 旗舰店",
                    "rows": [
                        SAMPLE_HEADER,
                        ["", "2", "B", "欢欢", "儿童", "欢欢", "0", "600.0[抖音]", "600.0", "套系", "", "", ""],
                        ["", "3", "C", "依依", "儿童", "依依", "0", "200.0[微信]", "200.0", "套系", "", "", ""],
                    ],
                }
            )
            MOD.write_day_to_monthly_report(day2_updated, out_dir)

            text = md_path.read_text(encoding="utf-8")
            self.assertEqual(md_path.name, "2026-12.md")
            self.assertIn("**2400.00 元**", text)
            self.assertIn("| 依依 | 1000.00 |", text)
            self.assertIn("| 元甲 | 800.00 |", text)
            self.assertIn("| 欢欢 | 600.00 |", text)
            self.assertEqual(text.count("### 2026-12-02"), 1)
            self.assertLess(text.index("### 2026-12-02"), text.index("### 2026-12-01"))
            self.assertNotIn("| 欢欢 | 500.00 |", text)
            self.assertIn("## 本月门市累计汇总", text)
            self.assertIn("## 每日门市业绩明细", text)
            self.assertNotIn("## 每日总业绩一览", text)

    def test_corrupted_existing_report_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            md_path = out_dir / "2026-12.md"
            day = MOD.aggregate_day_payload(
                {
                    "date": "2026-12-02",
                    "header_text": "日报表 2026年12月02日 旗舰店",
                    "rows": [SAMPLE_HEADER],
                }
            )

            for corrupted in (
                "# 手工修改后误删了底部注释\n\n历史重要内容",
                f"# 标题\n{MOD.DATA_MARKER_START}\n{{not-valid-json}}\n{MOD.DATA_MARKER_END}\n",
                f"# 标题\n{MOD.DATA_MARKER_START}\n{{\"days\": {{}}}}",
            ):
                with self.subTest(corrupted=corrupted[:20]):
                    md_path.write_text(corrupted, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        MOD.write_day_to_monthly_report(day, out_dir)
                    self.assertEqual(md_path.read_text(encoding="utf-8"), corrupted)

    def test_cli_batch_validation_and_show_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "out"
            bad_batch = tmp / "bad_batch.json"
            bad_batch.write_text(
                json.dumps(
                    [
                        {
                            "date": "2026-12-01",
                            "header_text": "日报表 2026年12月01日 旗舰店",
                            "rows": [["收入表"], SAMPLE_HEADER],
                        },
                        {
                            "date": "2026-12-02",
                            "header_text": "日报表 2026年12月01日 旗舰店",
                            "rows": [["收入表"], SAMPLE_HEADER],
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                MOD.main(["record", "--input-json", str(bad_batch), "--output-dir", str(out_dir)])
            self.assertFalse((out_dir / "2026-12.md").exists())

            good_day = tmp / "good.json"
            good_day.write_text(
                json.dumps(
                    {
                        "date": "2026-12-02",
                        "header_text": "日报表 2026年12月02日 旗舰店",
                        "rows": [
                            ["收入表"],
                            SAMPLE_HEADER,
                            ["", "1", "客户A", "木木", "套系", "木木", "0", "888.0[微信]", "888.0", "套系", "", "", ""],
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rec_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(tmp)}), contextlib.redirect_stdout(rec_buf):
                rc_rec = MOD.main(["record", "--input-json", str(good_day), "--output-dir", str(out_dir)])
            self.assertEqual(rc_rec, 0)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = MOD.main(["show", "--month", "2026/12", "--output-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            self.assertIn("888.00", buf.getvalue())
            self.assertNotIn(MOD.DATA_MARKER_START, buf.getvalue())

            with self.assertRaises(ValueError):
                MOD.main(["show", "--month", "../evil", "--output-dir", str(out_dir)])

    def test_single_report_file_multi_month_and_frontmatter_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            report_file = tmp / "门市日业绩统计.md"
            batch_file = tmp / "multi_month.json"
            batch_file.write_text(
                json.dumps(
                    [
                        {
                            "date": "2026-11-30",
                            "header_text": "日报表 2026年11月30日 旗舰店",
                            "rows": [
                                ["收入表"],
                                SAMPLE_HEADER,
                                ["", "1", "A", "木木", "套系", "木木", "0", "1000.0[微信]", "1000.0", "套系", "", "", ""],
                            ],
                        },
                        {
                            "date": "2026-12-02",
                            "header_text": "日报表 2026年12月02日 旗舰店",
                            "rows": [
                                ["收入表"],
                                SAMPLE_HEADER,
                                ["", "2", "B", "欢欢", "套系", "欢欢,乐乐", "0", "600.0[抖音]", "600.0", "套系", "", "", ""],
                            ],
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 首次写入单文件（隔离外部 StudioData，避免触发真实飞书配置）
            rec_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(tmp)}), contextlib.redirect_stdout(rec_buf):
                rc = MOD.main(["record", "--input-json", str(batch_file), "--report-file", str(report_file)])
            self.assertEqual(rc, 0)
            content = report_file.read_text(encoding="utf-8")
            self.assertIn("# 门市日业绩统计", content)
            self.assertIn("## 2026年12月", content)
            self.assertIn("## 2026年11月", content)
            # 12月应在11月之前（最新月份置顶）
            self.assertLess(content.index("## 2026年12月"), content.index("## 2026年11月"))

            # 给文件加上知识库 YAML frontmatter（含 feishu_url），再次更新应原样保留
            fm = '---\nversion: "26.12.1"\nimplementation: "在用"\nfeishu_url: "https://example.feishu.cn/wiki/test"\n---\n\n'
            report_file.write_text(fm + content, encoding="utf-8")
            with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(tmp)}), contextlib.redirect_stdout(io.StringIO()):
                rc2 = MOD.main(["record", "--input-json", str(batch_file), "--report-file", str(report_file)])
            self.assertEqual(rc2, 0)
            updated = report_file.read_text(encoding="utf-8")
            self.assertTrue(updated.startswith('---\nversion: "26.12.1"\nimplementation: "在用"\nfeishu_url: "https://example.feishu.cn/wiki/test"\n---\n'))

            # 验证单文件模式下的 show --month / show --date / show
            out_month = io.StringIO()
            with contextlib.redirect_stdout(out_month):
                self.assertEqual(MOD.main(["show", "--month", "2026-12", "--report-file", str(report_file)]), 0)
            self.assertIn("600.00", out_month.getvalue())
            self.assertNotIn("2026-11-30", out_month.getvalue())

            out_all = io.StringIO()
            with contextlib.redirect_stdout(out_all):
                self.assertEqual(MOD.main(["show", "--report-file", str(report_file)]), 0)
            self.assertIn("2026年12月", out_all.getvalue())
            self.assertIn("2026年11月", out_all.getvalue())
            self.assertNotIn(MOD.DATA_MARKER_START, out_all.getvalue())

    def test_feishu_notify_format_validation_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            report_file = tmp / "门市日业绩统计.md"
            cfg_file = tmp / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "report_file": str(report_file),
                        "feishu_notify": {
                            "enabled": True,
                            "cli": "lark-cli",
                            "as": "bot",
                            "user_ids": ["ou_test_user_1", "ou_test_user_2"],
                            "chat_ids": [],
                            "include_monthly_summary": True,
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            batch_file = tmp / "day.json"
            batch_file.write_text(
                json.dumps(
                    {
                        "date": "2026-12-06",
                        "header_text": "日报表 2026年12月06日 旗舰店",
                        "rows": [
                            ["\u00a0\u00a0f收入表"],
                            SAMPLE_HEADER,
                            ["", "1", "A", "依依", "套系", "依依,乐乐", "0", "1000.0[抖音]", "1000.0", "套系", "", "", ""],
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 未指定任何接收目标应报错
            with self.assertRaises(ValueError):
                MOD.send_feishu_notification("hi", "2026-12-06", {"user_ids": [], "chat_ids": []})

            fake_proc = subprocess.CompletedProcess(args=["lark-cli"], returncode=0, stdout='{"ok":true}', stderr="")
            with mock.patch.object(MOD, "resolve_lark_cli", return_value="/usr/local/bin/lark-cli"), mock.patch.object(
                MOD.subprocess, "run", return_value=fake_proc
            ) as mock_run:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = MOD.main(["record", "--config", str(cfg_file), "--input-json", str(batch_file)])
                self.assertEqual(rc, 0)
                self.assertEqual(mock_run.call_count, 2)
                called_cmds = [call.args[0] for call in mock_run.call_args_list]
                sent_text = mock_run.call_args_list[0].kwargs["input"]
                self.assertIn("ou_test_user_1", called_cmds[0])
                self.assertIn("ou_test_user_2", called_cmds[1])
                # 两位接收方的 idempotency-key 应各自独立
                key1 = called_cmds[0][called_cmds[0].index("--idempotency-key") + 1]
                key2 = called_cmds[1][called_cmds[1].index("--idempotency-key") + 1]
                self.assertNotEqual(key1, key2)
                self.assertIn("【门市日业绩】2026-12-06", sent_text)
                self.assertIn("1000.00 元", sent_text)
                self.assertIn("【2026年12月累计】", sent_text)

                # --no-notify 不触发发送
                mock_run.reset_mock()
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_no = MOD.main(
                        ["record", "--config", str(cfg_file), "--input-json", str(batch_file), "--no-notify"]
                    )
                self.assertEqual(rc_no, 0)
                self.assertEqual(mock_run.call_count, 0)

                # 单独调用 notify --dry-run
                out_dry = io.StringIO()
                with contextlib.redirect_stdout(out_dry):
                    rc_n = MOD.main(["notify", "--config", str(cfg_file), "--date", "2026-12-06", "--dry-run"])
                self.assertEqual(rc_n, 0)
                self.assertIn("--dry-run", mock_run.call_args.args[0])
                self.assertIn("飞书消息预览", out_dry.getvalue())


if __name__ == "__main__":
    unittest.main()
