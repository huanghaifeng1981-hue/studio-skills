"""Unit tests for studio-daily-ops-audit."""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import daily_ops_audit as doa  # noqa: E402


class DailyOpsAuditTests(unittest.TestCase):
    def test_daily_report_excludes_assistants_ops_and_off_duty(self) -> None:
        report_summary = {
            "messages": [
                {
                    "message_id": "om_1",
                    "msg_type": "image",
                    "create_time": "2026-12-05 17:30:00",
                    "deleted": False,
                    "sender_id": "ou_s1",
                    "sender_name": "门市甲",
                    "sender_type": "user",
                    "text": "",
                    "downloaded_images": [{"view_path": "/tmp/s1.jpg"}],
                },
                {
                    "message_id": "om_2",
                    "msg_type": "text",
                    "create_time": "2026-12-05 18:00:00",
                    "deleted": False,
                    "sender_id": "ou_p1",
                    "sender_name": "摄影师甲",
                    "sender_type": "user",
                    "text": "今日完成 3 组拍摄",
                    "downloaded_images": [],
                },
                {
                    "message_id": "om_3",
                    "msg_type": "text",
                    "create_time": "2026-12-05 18:05:00",
                    "deleted": True,
                    "sender_id": "ou_s2",
                    "sender_name": "门市乙",
                    "sender_type": "user",
                    "text": "撤回消息",
                    "downloaded_images": [],
                },
                {
                    "message_id": "om_4",
                    "msg_type": "text",
                    "create_time": "2026-12-05 19:00:00",
                    "deleted": False,
                    "sender_id": "ou_ops",
                    "sender_name": "运营小B",
                    "sender_type": "user",
                    "text": "明日排班通知",
                    "downloaded_images": [],
                },
                {
                    "message_id": "om_5",
                    "msg_type": "text",
                    "create_time": "2026-12-05 19:10:00",
                    "deleted": False,
                    "sender_id": "ou_newbie",
                    "sender_name": "新员工小赵",
                    "sender_type": "user",
                    "text": "今日日报",
                    "downloaded_images": [],
                },
            ]
        }
        roles = {
            "storefront": ["门市甲<ou_s1>", "门市乙<ou_s2>", "门市丙<ou_s3>"],
            "daily_report_required": ["摄影师甲<ou_p1>", "摄影助理小A<ou_a1>", "运营小B<ou_ops>"],
            "daily_report_exempt": ["摄影助理小A<ou_a1>", "化妆助理小C<ou_a2>", "运营小B<ou_ops>"],
        }
        res = doa.audit_daily_report(report_summary, roles=roles, off_duty=["门市丙"])
        self.assertEqual(res["roster_source"], "config")
        self.assertEqual(res["expected_count"], 3)
        self.assertEqual(res["submitted_count"], 2)
        self.assertEqual(res["missing_count"], 1)
        self.assertEqual(res["missing"], ["门市乙"])
        self.assertIn("摄影助理小A", res["excluded_exempt"])
        self.assertIn("运营小B", res["excluded_exempt"])
        self.assertEqual(res["excluded_off_duty"], ["门市丙"])
        # Exempt sender separated from unregistered newbie
        self.assertEqual([x["name"] for x in res["exempt_or_off_duty_senders"]], ["运营小B"])
        self.assertEqual([x["name"] for x in res["unregistered_senders"]], ["新员工小赵"])
        self.assertTrue(any("新员工小赵" in w for w in res["warnings"]))

    def test_homonym_disambiguation_and_observed_chat_nickname_off_duty(self) -> None:
        # Two different employees named "小王" with distinct open_ids: exempting ou_w1 MUST NOT exempt ou_w2.
        # Employee "谭长燚<ou_tan>" speaks in chat as "谭长焱": passing --off-duty "谭长焱" MUST match via observed_aliases.
        report_summary = {
            "messages": [
                {
                    "message_id": "om_t1",
                    "msg_type": "image",
                    "create_time": "2026-12-05 17:11:00",
                    "deleted": False,
                    "sender_id": "ou_tan",
                    "sender_name": "谭长焱",
                    "sender_type": "user",
                    "text": "",
                    "downloaded_images": [],
                }
            ]
        }
        roles = {
            "storefront": [],
            "daily_report_required": ["小王<ou_w2>", "谭长燚<ou_tan>"],
            "daily_report_exempt": ["小王<ou_w1>"],
        }
        res = doa.audit_daily_report(report_summary, roles=roles, off_duty=["谭长焱"])
        self.assertEqual(res["expected_count"], 1)
        self.assertEqual(res["missing"], ["小王"])
        self.assertEqual(res["excluded_off_duty"], ["谭长燚"])

    def test_failed_image_download_not_misclassified_as_missing(self) -> None:
        growth_summary = {
            "messages": [
                {
                    "message_id": "om_g_fail",
                    "msg_type": "image",
                    "create_time": "2026-12-05 18:00:00",
                    "deleted": False,
                    "sender_id": "ou_s1",
                    "sender_name": "门市甲",
                    "sender_type": "user",
                    "text": "",
                    "image_keys": ["img_fail_1"],
                    "downloaded_images": [{"image_key": "img_fail_1", "error": "network timeout"}],
                }
            ]
        }
        report_summary = {"messages": []}
        roles = {"storefront": ["门市甲<ou_s1>"], "hygiene_makeup": [], "hygiene_digital": []}

        sf = doa.audit_storefront_three_items(growth_summary, report_summary, roles=roles, off_duty=[])
        self.assertEqual(sf["members"][0]["moments_in_growth"]["status"], "download_failed_retry_needed")
        self.assertEqual(sf["members"][0]["daily_report_in_report_group"]["status"], "missing")
        self.assertTrue(any("下载失败" in w for w in sf["warnings"]))

        hyg = doa.audit_hygiene(
            growth_summary,
            hygiene_zones=list(doa.DEFAULT_HYGIENE_ZONES),
            roles=roles,
            off_duty=[],
        )
        self.assertEqual(hyg["failed_image_count"], 1)
        self.assertEqual(hyg["zones"][0]["status"], "download_failed_retry_needed")

    def test_selection_recordings_zero_byte_labels_and_cross_month(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            nov_dir = root / "2026年录音" / "11月"
            dec_dir = root / "2026年录音" / "12月"
            nov_dir.mkdir(parents=True)
            dec_dir.mkdir(parents=True)

            # Nov 30 recording copied into Dec folder on Dec 1 (cross-month fallback)
            (dec_dir / "2026.11.30跨月客人.wma").write_bytes(b"audio-ok")
            # Zero-byte corrupted file MUST be rejected
            (nov_dir / "2026.11.30坏文件客人.wma").write_bytes(b"")
            # Honorific & bracket noise: "梁女士 [家长] 13511262033 / 梁凤丹 [宝宝]" must NOT match unrelated "王女士"
            (nov_dir / "2026.11.30王女士.wma").write_bytes(b"audio-other")
            (nov_dir / "2026.11.30梁凤丹.wma").write_bytes(b"audio-baby")
            # Markdown file MUST NOT count as audio
            (nov_dir / "2026.11.30纯文档选片分析.md").write_text("not audio", encoding="utf-8")

            rec_cfg = {
                "mounted_root": str(root),
                "year_dir_template": "{year}年录音",
                "month_dir_template": "{month}月",
                "audio_extensions": [".wma", ".m4a", ".mp3"],
            }
            res = doa.check_selection_recordings(
                target_date=dt.date(2026, 11, 30),
                selection_names=[
                    "跨月客人",
                    "坏文件客人",
                    "赵女士 [家长] 13800138000",
                    "梁女士 [家长] 13511262033 / 梁凤丹 [宝宝]",
                    "纯文档",
                ],
                recording_cfg=rec_cfg,
            )
            self.assertEqual(res["status"], "ok")
            exact_customers = [x["customer"] for x in res["matched_exact_date"]]
            self.assertEqual(exact_customers, ["跨月客人", "梁女士 [家长] 13511262033 / 梁凤丹 [宝宝]"])
            self.assertTrue(res["matched_exact_date"][0]["files"][0]["cross_month_dir"])
            self.assertIn("坏文件客人", res["missing"])
            self.assertIn("赵女士 [家长] 13800138000", res["missing"])
            self.assertIn("纯文档", res["missing"])
            self.assertEqual(res["corrupted_zero_byte_files"], ["2026.11.30坏文件客人.wma"])

    def test_empty_selection_vs_skipped_selection(self) -> None:
        rec_cfg = {"mounted_root": "/nonexistent"}
        skipped = doa.check_selection_recordings(
            target_date=dt.date(2026, 12, 5), selection_names=None, recording_cfg=rec_cfg
        )
        self.assertEqual(skipped["status"], "skipped_no_selection_list")
        self.assertEqual(len(skipped["warnings"]), 1)

        empty = doa.check_selection_recordings(
            target_date=dt.date(2026, 12, 5), selection_names=[], recording_cfg=rec_cfg
        )
        self.assertEqual(empty["status"], "no_selection_today")
        self.assertEqual(empty["warnings"], [])

    def test_config_rejects_string_instead_of_list_in_roles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "bad.json"
            cfg_path.write_text(
                json.dumps({"roles": {"storefront": "肖梦萍"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                doa.load_config(str(cfg_path))

    def test_collect_end_to_end_writes_bundle_and_draft(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rec_root = root / "nas"
            month_dir = rec_root / "2026年录音" / "12月"
            month_dir.mkdir(parents=True)
            (month_dir / "2026.12.5陈小宝.wma").write_bytes(b"audio")

            cfg_path = root / "ops.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "timezone_offset": "+08:00",
                        "erp": {"base_url": "http://erp.example", "shop_id": "1"},
                        "feishu_targets": {"daily_growth": "daily-growth", "daily_report": "daily-report"},
                        "roles": {
                            "storefront": ["门市甲", "门市乙"],
                            "daily_report_required": ["化妆师甲"],
                            "daily_report_exempt": ["运营甲"],
                            "hygiene_makeup": ["化妆师甲"],
                            "hygiene_digital": [],
                        },
                        "selection_recording": {
                            "mounted_root": str(rec_root),
                            "year_dir_template": "{year}年录音",
                            "month_dir_template": "{month}月",
                            "audio_extensions": [".wma", ".m4a"],
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_feishu_script = root / "feishu_message_check.py"
            fake_feishu_script.write_text("# stub", encoding="utf-8")
            out_dir = root / "out"

            def fake_fetch(**kwargs) -> dict:
                if kwargs["target_alias"] == "daily-growth":
                    return {
                        "warnings": ["示例告警"],
                        "messages": [
                            {
                                "message_id": "om_g1",
                                "msg_type": "image",
                                "create_time": "2026-12-05 09:30:00",
                                "deleted": False,
                                "sender_id": "ou_s1",
                                "sender_name": "门市甲",
                                "sender_type": "user",
                                "text": "一楼卫生",
                                "downloaded_images": [{"view_path": "/tmp/1f.jpg"}],
                            }
                        ],
                    }
                return {
                    "warnings": [],
                    "messages": [
                        {
                            "message_id": "om_r1",
                            "msg_type": "image",
                            "create_time": "2026-12-05 18:10:00",
                            "deleted": False,
                            "sender_id": "ou_s1",
                            "sender_name": "门市甲",
                            "sender_type": "user",
                            "text": "日报+跟踪表",
                            "downloaded_images": [{"view_path": "/tmp/report_s1.jpg"}],
                        }
                    ],
                }

            with mock.patch.object(doa, "run_feishu_fetch", side_effect=fake_fetch):
                rc = doa.main(
                    [
                        "--config",
                        str(cfg_path),
                        "collect",
                        "--date",
                        "2026-12-05",
                        "--off-duty",
                        "门市乙",
                        "--selection-names",
                        "陈小宝,漏录客人",
                        "--feishu-script",
                        str(fake_feishu_script),
                        "--output-dir",
                        str(out_dir),
                    ]
                )

            self.assertEqual(rc, 0)
            bundle = json.loads((out_dir / "audit_bundle.json").read_text(encoding="utf-8"))
            draft = (out_dir / "audit_draft.md").read_text(encoding="utf-8")
            self.assertEqual(bundle["daily_report_check"]["missing"], ["化妆师甲"])
            self.assertEqual(bundle["selection_recording_check"]["missing"], ["漏录客人"])
            self.assertTrue(any("示例告警" in w for w in bundle["warnings"]))
            self.assertNotIn("排空", draft)
            self.assertIn("门市乙**：当日休假", draft)

    def test_resolve_feishu_notify_targets_parses_specs_dedup_and_validates(self) -> None:
        targets = doa.resolve_feishu_notify_targets(
            {
                "user_ids": ["负责人甲|昵称甲<ou_u1>", "ou_u2", "重复甲<ou_u1>"],
                "chat_ids": ["测试群<oc_c1>"],
            }
        )
        self.assertEqual(
            targets,
            [
                {"target_type": "user_id", "target": "ou_u1", "label": "负责人甲"},
                {"target_type": "user_id", "target": "ou_u2", "label": "ou_u2"},
                {"target_type": "chat_id", "target": "oc_c1", "label": "测试群"},
            ],
        )
        with self.assertRaises(ValueError):
            doa.resolve_feishu_notify_targets({"user_ids": ["只有姓名没有ID"]})
        with self.assertRaises(ValueError):
            doa.resolve_feishu_notify_targets({"user_ids": [], "chat_ids": []})

    def test_build_feishu_idempotency_key_length_and_per_recipient_isolation(self) -> None:
        k1 = doa.build_feishu_idempotency_key("2026-12-08", "# 巡检汇报\n- 全部通过", "ou_u1")
        k2 = doa.build_feishu_idempotency_key("2026-12-08", "# 巡检汇报\n- 全部通过", "ou_u2")
        k1_again = doa.build_feishu_idempotency_key("2026-12-08", "# 巡检汇报\n- 全部通过", "ou_u1")
        self.assertLessEqual(len(k1), 50)
        self.assertEqual(k1, k1_again)
        self.assertNotEqual(k1, k2)

    def test_send_feishu_notification_multi_recipients_and_partial_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout='{"message_id": "om_ok"}', stderr="")

        notify_cfg = {
            "enabled": True,
            "cli": "lark-cli",
            "as": "bot",
            "user_ids": ["负责人甲<ou_u1>", "负责人乙<ou_u2>"],
            "chat_ids": [],
        }
        with mock.patch.object(doa, "resolve_lark_cli", return_value="/usr/local/bin/lark-cli"), mock.patch.object(
            doa.subprocess, "run", side_effect=fake_run
        ):
            res = doa.send_feishu_notification("# 今日巡检\n- OK", "2026-12-08", notify_cfg, dry_run=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["sent_count"], 2)
        self.assertEqual(len(calls), 2)
        self.assertIn("--user-id", calls[0])
        self.assertIn("ou_u1", calls[0])
        self.assertIn("--dry-run", calls[0])
        self.assertIn("ou_u2", calls[1])

        def partial_fail(cmd, **kwargs):
            if "ou_u2" in cmd:
                return mock.Mock(returncode=1, stdout="", stderr="permission denied")
            return mock.Mock(returncode=0, stdout='{"message_id": "om_ok"}', stderr="")

        with mock.patch.object(doa, "resolve_lark_cli", return_value="/usr/local/bin/lark-cli"), mock.patch.object(
            doa.subprocess, "run", side_effect=partial_fail
        ):
            with self.assertRaises(RuntimeError) as ctx:
                doa.send_feishu_notification("# 今日巡检\n- OK", "2026-12-08", notify_cfg)
            self.assertIn("成功 1/2", str(ctx.exception))
            self.assertIn("ou_u2", str(ctx.exception))

    def test_notify_command_reads_default_report_and_saves_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "ops.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "feishu_notify": {
                            "enabled": True,
                            "as": "bot",
                            "user_ids": ["负责人甲<ou_u1>", "负责人乙<ou_u2>"],
                            "chat_ids": [],
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_report = root / "outputs" / "studio-daily-ops-audit" / "2026-12-08" / "audit_report.md"
            fake_report.parent.mkdir(parents=True)
            fake_report.write_text("# 门店每日巡检汇报 · 2026-12-08\n- 全部通过", encoding="utf-8")

            captured_msgs: list[str] = []

            def fake_send(msg_text, date_str, notify_cfg, *, dry_run=False, timeout=30.0):
                captured_msgs.append(msg_text)
                return {"ok": True, "dry_run": dry_run, "sent_count": 2, "deliveries": []}

            with mock.patch.dict(doa.os.environ, {"STUDIO_DATA_DIR": str(root)}), mock.patch.object(
                doa, "send_feishu_notification", side_effect=fake_send
            ):
                rc = doa.main(["--config", str(cfg_path), "notify", "--date", "2026-12-08"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(captured_msgs), 1)
            self.assertIn("门店每日巡检汇报", captured_msgs[0])


if __name__ == "__main__":
    unittest.main()
