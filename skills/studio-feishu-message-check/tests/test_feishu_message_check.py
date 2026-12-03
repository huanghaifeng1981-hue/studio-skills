"""Unit tests for studio-feishu-message-check."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import feishu_message_check as fmc  # noqa: E402


def _run_main_quiet(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fmc.main(argv)
    out = buf.getvalue().strip()
    return rc, json.loads(out) if out else {}


class SecurityAndWindowTests(unittest.TestCase):
    def test_safe_slug_prevents_traversal_and_preserves_cjk_uniqueness(self) -> None:
        self.assertEqual(fmc._safe_slug("daily-report"), "daily-report")
        self.assertEqual(fmc._safe_slug("工作日报群"), "工作日报群")
        self.assertNotEqual(fmc._safe_slug("工作日报群"), fmc._safe_slug("门店卫生群"))
        self.assertNotEqual(fmc._safe_slug("日报/A"), fmc._safe_slug("日报_A"))

        for dangerous in ("..", ".", "../etc/passwd", "../../outside", "   "):
            slug = fmc._safe_slug(dangerous)
            self.assertNotIn("..", slug)
            self.assertNotIn("/", slug)
            self.assertNotIn("\\", slug)
            self.assertTrue(slug)

    def test_build_time_window_validates_dates_and_offsets(self) -> None:
        start, end, label = fmc.build_time_window(
            date_str="2026-12-04", start_str=None, end_str=None, tz_offset="+08:00"
        )
        self.assertEqual(start, "2026-12-04T00:00:00+08:00")
        self.assertEqual(end, "2026-12-04T23:59:59+08:00")
        self.assertEqual(label, "2026-12-04")

        # Naive ISO timestamps auto-fill configured timezone offset and produce distinct sub-day label
        s2, e2, label2 = fmc.build_time_window(
            date_str=None,
            start_str="2026-12-04T09:00:00",
            end_str="2026-12-04T12:30:00",
            tz_offset="+08:00",
        )
        self.assertEqual(s2, "2026-12-04T09:00:00+08:00")
        self.assertEqual(e2, "2026-12-04T12:30:00+08:00")
        self.assertEqual(label2, "2026-12-04_090000-123000")

        # Reject invalid calendar dates, path-traversal strings, inverted windows, and mutually exclusive args
        for bad_kwargs in (
            {"date_str": "2026/12/04", "start_str": None, "end_str": None},
            {"date_str": "2026-02-31", "start_str": None, "end_str": None},
            {"date_str": None, "start_str": "../../etc", "end_str": None},
            {"date_str": None, "start_str": "2026-12-05", "end_str": "2026-12-04"},
            {"date_str": "2026-12-04", "start_str": "2026-12-04T08:00:00+08:00", "end_str": None},
        ):
            with self.assertRaises(ValueError):
                fmc.build_time_window(**bad_kwargs, tz_offset="+08:00")


class MessageParsingTests(unittest.TestCase):
    def test_parse_text_image_post_card_and_xml_media(self) -> None:
        text_res = fmc.parse_message_content("text", json.dumps({"text": "今日已完成 3 组客人选片"}))
        self.assertEqual(text_res["text"], "今日已完成 3 组客人选片")
        self.assertEqual(text_res["image_keys"], [])

        img_res = fmc.parse_message_content("image", json.dumps({"image_key": "img_v3_abc"}))
        self.assertEqual(img_res["image_keys"], ["img_v3_abc"])

        post_payload = {
            "zh_cn": {
                "title": "今日卫生打卡",
                "content": [
                    [{"tag": "text", "text": "化妆台已清理 "}, {"tag": "at", "user_name": "店长"}],
                    [{"tag": "img", "image_key": "img_v3_hygiene_1"}],
                    [{"tag": "media", "file_key": "file_v3_clip_1", "image_key": "img_v3_cover_1"}],
                ],
            }
        }
        post_res = fmc.parse_message_content("post", json.dumps(post_payload))
        self.assertIn("今日卫生打卡", post_res["text"])
        self.assertIn("化妆台已清理 @店长", post_res["text"])
        self.assertEqual(post_res["image_keys"], ["img_v3_hygiene_1", "img_v3_cover_1"])
        self.assertEqual(post_res["files"][0]["file_key"], "file_v3_clip_1")

        # Interactive card with 2D list `content` inside rich-text element must not drop text/images
        card_payload = {
            "header": {"title": {"content": "收款通知"}},
            "elements": [
                {"tag": "markdown", "content": "客户尾款 1280 元"},
                {
                    "tag": "post",
                    "content": [
                        [{"tag": "text", "text": "支付方式：微信"}],
                        [{"tag": "img", "img_key": "img_card_receipt_1"}],
                    ],
                },
            ],
        }
        card_res = fmc.parse_message_content("interactive", card_payload)
        self.assertIn("收款通知", card_res["text"])
        self.assertIn("客户尾款 1280 元", card_res["text"])
        self.assertIn("支付方式：微信", card_res["text"])
        self.assertEqual(card_res["image_keys"], ["img_card_receipt_1"])

        # lark-cli XML-like file/video markers
        file_res = fmc.parse_message_content("file", '<file key="file_v3_report" name="12月排班表.xlsx"/>')
        self.assertEqual(file_res["files"], [{"file_key": "file_v3_report", "file_name": "12月排班表.xlsx", "type": "file"}])

        video_res = fmc.parse_message_content("video", '<video key="file_v3_vid" duration="12s"/>')
        self.assertEqual(video_res["files"][0]["file_key"], "file_v3_vid")

        cli_post = fmc.parse_message_content(
            "post",
            "今日日报\n![Image](img_v3_02181_p1)\n[Image: img_v3_02181_p2]",
        )
        self.assertEqual(cli_post["text"], "今日日报")
        self.assertEqual(cli_post["image_keys"], ["img_v3_02181_p1", "img_v3_02181_p2"])

    def test_timestamp_formats_seconds_millis_micros_and_float(self) -> None:
        # 2026-12-04 00:00:00+08:00 == 1796313600
        self.assertEqual(fmc.format_timestamp("1796313600", "+08:00"), "2026-12-04 00:00:00")
        self.assertEqual(fmc.format_timestamp("1796313600500", "+08:00"), "2026-12-04 00:00:00")
        self.assertEqual(fmc.format_timestamp("1796313600500123", "+08:00"), "2026-12-04 00:00:00")
        self.assertEqual(fmc.format_timestamp("1796313600.75", "+08:00"), "2026-12-04 00:00:00")


class RunLarkContractTests(unittest.TestCase):
    def test_run_lark_prefers_stderr_envelope_and_filters_write_scopes(self) -> None:
        stderr_err = json.dumps(
            {
                "ok": False,
                "error": {
                    "type": "authorization",
                    "subtype": "missing_scope",
                    "message": "permission denied",
                    "missing_scopes": ["im:message", "im:message:readonly"],
                },
            }
        )
        fake_proc = subprocess.CompletedProcess(
            args=["lark-cli"],
            returncode=1,
            stdout='{"partial": "stdout_noise"}',
            stderr=stderr_err,
        )
        with mock.patch("shutil.which", return_value="/usr/local/bin/lark-cli"), mock.patch(
            "subprocess.run", return_value=fake_proc
        ):
            with self.assertRaises(fmc.LarkCLIError) as ctx:
                fmc.run_lark(["im", "+chat-messages-list", "--as", "user", "--chat-id", "oc_1"])

        exc = ctx.exception
        self.assertEqual(exc.subtype, "missing_scope")
        self.assertEqual(exc.missing_scopes, ["im:message:readonly"])
        self.assertIn("im:message:readonly", exc.hint)
        self.assertNotIn('"im:message"', exc.hint)
        self.assertNotIn("im:message ", exc.hint)

    def test_run_lark_bot_identity_never_prompts_auth_login(self) -> None:
        stderr_err = json.dumps(
            {
                "ok": False,
                "error": {
                    "type": "authorization",
                    "subtype": "missing_scope",
                    "message": "bot missing scope",
                    "missing_scopes": ["im:chat:read"],
                    "console_url": "https://open.feishu.cn/app/cli_xxx/auth",
                },
            }
        )
        fake_proc = subprocess.CompletedProcess(args=["lark-cli"], returncode=1, stdout="", stderr=stderr_err)
        with mock.patch("shutil.which", return_value="/usr/local/bin/lark-cli"), mock.patch(
            "subprocess.run", return_value=fake_proc
        ):
            with self.assertRaises(fmc.LarkCLIError) as ctx:
                fmc.run_lark(["im", "+chat-list", "--as", "bot"])

        self.assertNotIn("auth login", ctx.exception.hint)
        self.assertEqual(ctx.exception.console_url, "https://open.feishu.cn/app/cli_xxx/auth")

    def test_run_lark_converts_timeout(self) -> None:
        with mock.patch("shutil.which", return_value="/usr/local/bin/lark-cli"), mock.patch(
            "subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="lark-cli", timeout=5)
        ):
            with self.assertRaises(fmc.LarkCLIError) as ctx:
                fmc.run_lark(["whoami"], timeout=5)
        self.assertEqual(ctx.exception.subtype, "timeout")


class ReconciliationAndThreadTests(unittest.TestCase):
    def test_reconcile_handles_threads_bots_and_duplicate_names(self) -> None:
        raw = [
            {
                "message_id": "om_root",
                "msg_type": "text",
                "create_time": "2026-12-04T09:00:00+08:00",
                "deleted": False,
                "sender": {"id": "ou_bot", "name": "日报提醒助手", "sender_type": "app"},
                "content": json.dumps({"text": "请在本条消息下回复今日日报"}),
                "thread_replies": [
                    {
                        "message_id": "om_reply_1",
                        "msg_type": "text",
                        "create_time": "2026-12-04T18:05:00+08:00",
                        "deleted": False,
                        "sender": {"id": "ou_zhang_1", "name": "张三", "sender_type": "user"},
                        "content": json.dumps({"text": "摄影张三日报：拍完 3 套"}),
                    },
                    {
                        # Out-of-window next-day reply should be filtered out
                        "message_id": "om_reply_next_day",
                        "msg_type": "text",
                        "create_time": "2026-12-05T09:00:00+08:00",
                        "deleted": False,
                        "sender": {"id": "ou_zhang_2", "name": "张三", "sender_type": "user"},
                        "content": json.dumps({"text": "次日补交"}),
                    },
                ],
            },
            {
                "message_id": "om_recalled",
                "msg_type": "text",
                "create_time": "2026-12-04T18:12:00+08:00",
                "deleted": True,
                "sender": {"id": "ou_li", "name": "李四", "sender_type": "user"},
                "content": json.dumps({"text": "撤回消息"}),
            },
            {
                "message_id": "om_boss",
                "msg_type": "text",
                "create_time": "2026-12-04T18:15:00+08:00",
                "deleted": False,
                "sender": {"id": "ou_boss", "name": "老板", "sender_type": "user"},
                "content": json.dumps({"text": "收到"}),
            },
            {
                "message_id": "om_extra",
                "msg_type": "image",
                "create_time": "2026-12-04T18:20:00+08:00",
                "deleted": False,
                "sender": {"id": "ou_part", "name": "兼职小王|修图", "sender_type": "user"},
                "content": json.dumps({"image_key": "img_1"}),
            },
        ]
        start_ts = fmc.parse_epoch_seconds("2026-12-04T00:00:00+08:00")
        end_ts = fmc.parse_epoch_seconds("2026-12-04T23:59:59+08:00")
        normalized = fmc.normalize_messages(raw, start_ts=start_ts, end_ts=end_ts)

        rec = fmc.reconcile_senders(
            normalized,
            expected_senders=["张三<ou_zhang_1>", "张三(ou_zhang_2)", "李四", "老板"],
            exclude_senders=["老板"],
        )
        self.assertEqual(rec["expected_count"], 3)
        self.assertEqual(rec["submitted_count"], 1)
        self.assertEqual(rec["missing_count"], 2)
        self.assertEqual(rec["missing"], ["张三", "李四"])
        self.assertEqual(rec["recalled_message_count"], 1)
        self.assertEqual(rec["bot_message_count"], 1)
        self.assertEqual([e["name"] for e in rec["extra_senders"]], ["兼职小王|修图"])

    def test_string_expected_senders_config_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "bad.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "targets": {
                            "daily": {
                                "chat_id": "oc_1",
                                "expected_senders": "员工A,员工B",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc, out = _run_main_quiet(["--config", str(cfg_path), "fetch", "--target", "daily", "--date", "2026-12-04"])
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])
            self.assertIn("expected_senders", out["error"])


class EndToEndWorkflowTests(unittest.TestCase):
    def test_fetch_paginates_backfills_threads_and_tracks_saved_vs_failed_images(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            out_dir = root / "out"
            cfg_path.write_text(
                json.dumps(
                    {
                        "timezone_offset": "+08:00",
                        "max_image_edge": 0,
                        "targets": {
                            "payment": {
                                "name": "收款核对群",
                                "chat_id": "oc_demo_1",
                                "download_images": True,
                                "expected_senders": ["门市甲", "门市乙", "门市丙"],
                                "exclude_senders": [],
                                "audit_rules": "核对金额",
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            download_calls: list[list[str]] = []

            def fake_run_lark(args: list[str], *, cwd: Path | None = None, timeout: float = 90.0) -> dict:
                if args[:2] == ["im", "+chat-messages-list"]:
                    if "--page-token" not in args:
                        return {
                            "ok": True,
                            "data": {
                                "has_more": True,
                                "page_token": "tok_page_2",
                                "messages": [
                                    {
                                        "message_id": "om_pay_1",
                                        "msg_type": "image",
                                        "create_time": "2026-12-04T15:00:00+08:00",
                                        "deleted": False,
                                        "thread_id": "omt_1",
                                        "thread_has_more": True,
                                        "sender": {"id": "ou_1", "name": "门市甲|早班"},
                                        "content": json.dumps({"image_key": "img_pay_1"}),
                                    }
                                ],
                            },
                        }
                    return {
                        "ok": True,
                        "data": {
                            "has_more": False,
                            "messages": [
                                {
                                    "message_id": "om_pay_2",
                                    "msg_type": "image",
                                    "create_time": "2026-12-04T16:00:00+08:00",
                                    "deleted": False,
                                    "sender": {"id": "ou_3", "name": "门市丙"},
                                    "content": json.dumps({"image_key": "img_pay_fail"}),
                                }
                            ],
                        },
                    }

                if args[:2] == ["im", "+threads-messages-list"]:
                    return {
                        "ok": True,
                        "data": {
                            "has_more": False,
                            "messages": [
                                {
                                    "message_id": "om_thread_reply",
                                    "msg_type": "text",
                                    "create_time": "2026-12-04T15:30:00+08:00",
                                    "deleted": False,
                                    "sender": {"id": "ou_2", "name": "门市乙"},
                                    "content": json.dumps({"text": "已在楼中楼核对无误"}),
                                }
                            ],
                        },
                    }

                if args[:2] == ["im", "+messages-resources-download"]:
                    download_calls.append(args)
                    fkey = args[args.index("--file-key") + 1]
                    if fkey == "img_pay_fail":
                        raise fmc.LarkCLIError("resource unavailable", subtype="not_found")
                    out_base = args[args.index("--output") + 1]
                    assert cwd is not None
                    saved = cwd / f"{out_base}.jpg"
                    saved.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-bytes")
                    return {"ok": True, "data": {"saved_path": saved.name, "size_bytes": 19}}

                raise AssertionError(f"Unexpected lark-cli call: {args}")

            with mock.patch.object(fmc, "run_lark", side_effect=fake_run_lark):
                rc1, res1 = _run_main_quiet(
                    ["--config", str(cfg_path), "fetch", "--target", "payment", "--date", "2026-12-04", "--output-dir", str(out_dir)]
                )
                rc2, res2 = _run_main_quiet(
                    ["--config", str(cfg_path), "fetch", "--target", "payment", "--date", "2026-12-04", "--output-dir", str(out_dir)]
                )

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            # First run attempted 2 images (1 ok + 1 failed); second run reused cached ok image and retried only the failed one
            self.assertEqual(len(download_calls), 3)
            self.assertEqual(res2["saved_image_count"], 1)
            self.assertEqual(res2["failed_image_count"], 1)
            self.assertEqual(res2["reconciliation"]["missing"], ["门市甲"])  # 门市甲|早班 != 门市甲, 门市乙 matched via thread backfill!

            summary_md = (out_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("已落盘：1，下载失败：1", summary_md)
            self.assertIn("话题回复", summary_md)
            self.assertTrue(res2["downloaded_images"][0]["raw_path"].endswith(".jpg"))
            self.assertTrue(res2["downloaded_images"][0]["cached"])

    def test_search_clamps_page_size_and_list_members_surfaces_truncation(self) -> None:
        captured_calls: list[list[str]] = []

        def fake_run_lark(args: list[str], *, cwd: Path | None = None, timeout: float = 90.0) -> dict:
            captured_calls.append(args)
            if args[:2] == ["im", "+messages-search"]:
                return {"ok": True, "data": {"has_more": False, "messages": []}}
            if args[:2] == ["im", "+chat-members-list"]:
                return {
                    "ok": True,
                    "data": {
                        "users": [{"name": "员工A", "member_id": "ou_a"}],
                        "truncations": [{"member_type": "user", "limit": 100}],
                    },
                }
            raise AssertionError(f"Unexpected call: {args}")

        with mock.patch.object(fmc, "run_lark", side_effect=fake_run_lark):
            rc_s, out_s = _run_main_quiet(["search", "--query", "收款", "--limit", "80", "--date", "2026-12-04"])
            rc_m, out_m = _run_main_quiet(["list-members", "--chat-id", "oc_big_group"])

        self.assertEqual(rc_s, 0)
        search_argv = captured_calls[0]
        self.assertEqual(search_argv[search_argv.index("--page-size") + 1], "50")
        self.assertIn("--page-all", search_argv)

        self.assertEqual(rc_m, 0)
        self.assertTrue(out_m["truncated"])
        self.assertTrue(out_m["warnings"])


if __name__ == "__main__":
    unittest.main()
