"""studio-employee-penalty 全量离线单元测试与 P0/P1/P2 回归测试（全虚构数据，零外部依赖）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import zlib
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import employee_penalty as ep  # noqa: E402
from png_card_cropper import (  # noqa: E402
    PNG_SIGNATURE,
    PngImage,
    crop_kanban_card,
    detect_kanban_columns,
    read_png,
    write_png,
)


def _make_synthetic_kanban_png(
    height: int = 700,
    gap_px: int = 10,
    truncate_second_card: bool = False,
) -> PngImage:
    """构造模拟浅色飞书看板截图（2 个部门列，每列 2 张纯白卡片）。"""
    w, h = 1200, height
    rows = [bytearray([255, 255, 255] * w) for _ in range(h)]

    def fill_rect(x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int]) -> None:
        r, g, b = rgb
        for y in range(max(0, y0), min(h, y1)):
            row = rows[y]
            for x in range(max(0, x0), min(w, x1)):
                off = x * 3
                row[off] = r
                row[off + 1] = g
                row[off + 2] = b

    # 左侧栏浅灰背景
    fill_rect(0, 0, 220, h, (247, 248, 250))

    c0_top, c0_bot = 180, 390
    c1_top = c0_bot + gap_px
    c1_bot = h if truncate_second_card else c1_top + 210
    col_bot = h if truncate_second_card else min(h - 10, c1_bot + 40)

    # 列 0（部门A，浅蓝紫底）
    fill_rect(320, 130, 560, col_bot, (242, 245, 255))
    fill_rect(334, 145, 390, 165, (190, 210, 255))
    fill_rect(332, c0_top, 548, c0_bot, (255, 255, 255))
    fill_rect(345, c0_top + 30, 420, c0_top + 45, (40, 40, 40))
    fill_rect(332, c1_top, 548, c1_bot, (255, 255, 255))
    fill_rect(345, c1_top + 30, 420, c1_top + 45, (40, 40, 40))

    # 列 1（部门B，浅橙底）
    fill_rect(580, 130, 820, col_bot, (255, 246, 237))
    fill_rect(594, 145, 650, 165, (255, 220, 180))
    fill_rect(592, c0_top, 808, c0_bot, (255, 255, 255))
    fill_rect(610, c0_top + 40, 630, c0_top + 60, (220, 30, 30))  # 卡片 0 红点
    fill_rect(592, c1_top, 808, c1_bot, (255, 255, 255))
    # 在卡片 1 最顶部放绿色标记线，用于验证 1px 缝隙时卡片 0 绝不混入卡片 1 像素
    fill_rect(600, c1_top, 800, c1_top + 1, (0, 200, 0))
    fill_rect(610, c1_top + 40, 630, c1_top + 60, (30, 80, 220))  # 卡片 1 蓝点

    return PngImage(width=w, height=h, channels=3, rows=rows)


def _has_color(im: PngImage, target: tuple[int, int, int]) -> bool:
    for y in range(im.height):
        for x in range(im.width):
            if im.get_rgb(x, y) == target:
                return True
    return False


class TestEmployeePenalty(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.studio_data = Path(self.tmp_dir.name) / "StudioData"
        self.cfg_path = self.studio_data / "config" / "studio-employee-penalty.json"
        self.cfg = {
            "wiki_url": "https://example.feishu.cn/wiki/NodeToken",
            "base_token": "BaseTokenDemo",
            "table_id": "tblDemo123",
            "views": {"grid": "vewGrid", "kanban": "vewKanban"},
            "defaults": {"issuer": "陈店长"},
            "kanban_columns": ["部门A", "部门B"],
            "employees": {
                "张三": {
                    "open_id": "ou_demo_zhangsan",
                    "department": "部门B",
                    "role": "岗位B",
                    "manager": "王主管",
                },
                "李四": {
                    "open_id": "ou_demo_lisi",
                    "department": "部门B",
                    "role": "岗位B",
                    "manager": "王主管",
                },
            },
        }
        ep.save_config(self.cfg_path, self.cfg)
        (self.studio_data / "registry").mkdir()
        self.existing = [
            {
                "record_id": "rec_demo_1",
                "row_index": 0,
                "date": "2026-12-03",
                "employee": "张三",
                "open_id": "ou_demo_zhangsan",
                "department": "部门B",
                "role": "岗位B",
                "amount": 10,
                "reason": "未打扫卫生",
                "status": "未扣款",
                "manager": "王主管",
                "issuer": "陈店长",
            },
            {
                "record_id": "rec_demo_2",
                "row_index": 1,
                "date": "2026-12-03",
                "employee": "李四",
                "open_id": "ou_demo_lisi",
                "department": "部门B",
                "role": "岗位B",
                "amount": 10,
                "reason": "未打扫卫生",
                "status": "未扣款",
                "manager": "王主管",
                "issuer": "陈店长",
            },
        ]

    # --- P0 回归：空白 record_id 与 --apply 精确 ID 绑定 ---

    def test_two_writers_one_number_and_stale_read(self):
        directory = self.studio_data / "registry"
        barrier = Barrier(2)
        def attempt(_):
            barrier.wait()
            try:
                ep.reserve_numbers(directory, [], ["0001"], str(_))
                return True
            except RuntimeError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(2))), [False, True])
        with self.assertRaises(RuntimeError):
            ep.reserve_numbers(directory, [], ["0002"], "another")
        ep.reserve_numbers(directory, [{"number": "0001"}], ["0002"], "another")
        with self.assertRaises(RuntimeError):
            ep.reserve_numbers(directory, [{"number": "0001"}, {"number": "0002"}], ["0003"], "another")

    def test_missing_share_cannot_fall_back_to_local(self):
        with self.assertRaises(ValueError):
            ep.shared_number_dir(self.cfg)
        with self.assertRaises(RuntimeError):
            ep.shared_number_dir({**self.cfg, "smb_share_root": str(self.studio_data)})

    def test_same_day_override_does_not_hide_later_exact_duplicate(self):
        item = self.existing[0]
        records = [{**item, "reason": "另一缘由"}, item]
        with self.assertRaises(ValueError):
            ep._check_batch_duplicates([item], records, allow_duplicate=False, allow_same_day=True)

    def test_disconnect_after_creation_preserves_ids(self):
        with (mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(self.studio_data)}),
              mock.patch.object(ep, "shared_number_dir", return_value=self.studio_data / "registry"),
              mock.patch.object(ep, "fetch_all_records", return_value=[]),
              mock.patch.object(ep, "run_lark_cli", return_value={"data": {"record_ids": ["rec_new"]}}),
              mock.patch.object(ep, "fetch_records_by_ids", side_effect=RuntimeError("断线")),
              contextlib.redirect_stdout(io.StringIO()) as stream):
            plan = self.studio_data / "test-plan.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ep.main(["--config", str(self.cfg_path), "prepare", "--offline",
                                          "--employee", "张三", "--amount", "10", "--reason", "测试",
                                          "--plan-out", str(plan)]), 0)
            rc = ep.main(["--config", str(self.cfg_path), "add", "--apply", "--plan-file", str(plan)])
        self.assertEqual(rc, ep.EXIT_SUBMITTED_UNVERIFIED)
        receipt = json.loads(Path(json.loads(stream.getvalue())["receipt_file"]).read_text())
        self.assertEqual(receipt["record_ids"], ["rec_new"])
        self.assertEqual(receipt["state"], "submitted_unverified")

    def test_card_identity_rejects_swapped_columns_and_people(self):
        from penalty_guard import verify_card_text
        record = self.existing[0]
        lines = ["张三", "2026/12/03", "¥10.00", "未打扫卫生"]
        verify_card_text(["部门B"], lines, record)
        for header, body in [(["部门A"], lines), (["部门B"], ["李四"] + lines[1:])]:
            with self.assertRaises(ValueError):
                verify_card_text(header, body, record)
        with self.assertRaises(ValueError):
            verify_card_text(["部门B"], lines, record, ambiguous=True)

    def test_four_digit_numbers(self) -> None:
        self.assertEqual(ep.next_penalty_numbers([{}], 2), ["0001", "0002"])
        self.assertEqual(ep.next_penalty_numbers([{"number": "0099"}], 2), ["0100", "0101"])
        for numbers in (["9999"], ["0000"], ["1"], ["0002", "0002"]):
            with self.assertRaises(ValueError):
                ep.next_penalty_numbers([{"number": n} for n in numbers], 1)

    def test_p0_blank_record_id_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ep.filter_records_for_status_update(self.existing, record_ids=["   "])
        with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(self.studio_data)}):
            rc = ep.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "update-status",
                    "--record-id",
                    "   ",
                    "--status",
                    "已扣款",
                    "--apply",
                ]
            )
        self.assertEqual(rc, 1)

    def test_p0_update_status_apply_requires_explicit_ids_and_batch_flag(self) -> None:
        with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(self.studio_data)}):
            # 仅按姓名 --apply 必须拒绝
            rc1 = ep.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "update-status",
                    "--employee",
                    "张三",
                    "--status",
                    "已扣款",
                    "--apply",
                ]
            )
            self.assertEqual(rc1, 1)

            # 多条 ID 未加 --allow-batch 必须拒绝
            rc2 = ep.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "update-status",
                    "--record-id",
                    "rec_demo_1",
                    "--record-id",
                    "rec_demo_2",
                    "--status",
                    "已扣款",
                    "--apply",
                ]
            )
            self.assertEqual(rc2, 1)

    # --- P1-1 回归：满 200 条分页续页与游标停滞阻断 ---

    def test_p1_pagination_continues_and_blocks_stalled_cursor(self) -> None:
        page1 = {
            "ok": True,
            "data": {
                "fields": ["日期", "名字", "部门", "职务", "罚款金额", "扣款缘由", "罚款状态", "主管", "开单人"],
                "data": [["2026-12-01T00:00:00+08:00", [{"id": "ou_1", "name": "甲"}], ["部门A"], ["岗位A"], 10, "事由1", ["未扣款"], ["王主管"], ["陈店长"]]],
                "record_id_list": ["rec_p1"],
                "has_more": True,
                "next_offset": 1,
            },
        }
        page2 = {
            "ok": True,
            "data": {
                "fields": ["日期", "名字", "部门", "职务", "罚款金额", "扣款缘由", "罚款状态", "主管", "开单人"],
                "data": [["2026-12-02T00:00:00+08:00", [{"id": "ou_2", "name": "乙"}], ["部门B"], ["岗位B"], 20, "事由2", ["未扣款"], ["王主管"], ["陈店长"]]],
                "record_id_list": ["rec_p2"],
                "has_more": False,
            },
        }
        with mock.patch.object(ep, "run_lark_cli", side_effect=[page1, page2]) as m:
            recs = ep.fetch_all_records(self.cfg)
        self.assertEqual([r["record_id"] for r in recs], ["rec_p1", "rec_p2"])
        self.assertEqual(m.call_count, 2)

        # 游标不前进必须抛错中止
        stalled = {
            "ok": True,
            "data": {"fields": [], "data": [], "record_id_list": [], "has_more": True, "next_offset": 0},
        }
        with mock.patch.object(ep, "run_lark_cli", return_value=stalled):
            with self.assertRaises(RuntimeError):
                ep.fetch_all_records(self.cfg)

    # --- P1-2 回归：批内防重、同日追加确认、进程互斥锁 ---

    def test_p1_batch_internal_duplicate_and_same_day_checks(self) -> None:
        raw_dup_batch = [
            {"employee": "张三", "reason": "未交日报", "amount": 10, "date": "2026-12-07"},
            {"employee": "张三", "reason": "未交日报", "amount": 10, "date": "2026-12-07"},
        ]
        prepared = ep.prepare_batch_items(raw_dup_batch, self.cfg, [])
        self.assertEqual(prepared[0]["duplicates"], [])
        self.assertEqual(prepared[1]["duplicates"][0]["level"], "exact")
        with self.assertRaises(ValueError):
            ep._check_batch_duplicates(prepared, [], allow_duplicate=False, allow_same_day=False)

        # 同日不同缘由需 --allow-same-day
        same_day_items = ep.prepare_batch_items(
            [{"employee": "张三", "reason": "未带工牌", "amount": 5, "date": "2026-12-03"}],
            self.cfg,
            self.existing,
        )
        with self.assertRaises(ValueError):
            ep._check_batch_duplicates(
                same_day_items, self.existing, allow_duplicate=False, allow_same_day=False
            )
        ep._check_batch_duplicates(
            same_day_items, self.existing, allow_duplicate=False, allow_same_day=True
        )

    # --- P1-3 回归：金额 NaN/缺失、身份冲突、同名冲突、Plan 篡改校验 ---

    def test_p1_validation_and_plan_integrity(self) -> None:
        # 拒绝缺失金额与 NaN/Inf
        for bad_amt in (None, "", float("nan"), float("inf"), -5, 0):
            with self.assertRaises(ValueError):
                ep.build_prepared_item(
                    {"employee": "张三", "reason": "未交日报", "amount": bad_amt, "date": "2026-12-07"},
                    self.cfg,
                    [],
                )

        # 拒绝 open_id 与花名册冲突
        with self.assertRaises(ValueError):
            ep.build_prepared_item(
                {
                    "employee": "张三",
                    "open_id": "ou_other_person",
                    "reason": "未交日报",
                    "amount": 10,
                    "date": "2026-12-07",
                },
                self.cfg,
                [],
            )

        # 同名不同 open_id 在 extract_roster_from_records 中必须报冲突
        _, conflicts = ep.extract_roster_from_records(
            [
                {"employee": "王五", "open_id": "ou_a", "date": "2026-12-01", "row_index": 0},
                {"employee": "王五", "open_id": "ou_b", "date": "2026-12-02", "row_index": 1},
            ]
        )
        self.assertIn("王五", conflicts)

        # Plan 篡改必须被拒绝
        plan_body = {"base_token": "BaseTokenDemo", "table_id": "tblDemo123", "items": [{"employee": "张三"}]}
        plan = {**plan_body, "plan_sha256": ep.compute_plan_sha256(plan_body)}
        plan_path = self.studio_data / "outputs" / "plan.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan["items"][0]["employee"] = "李四"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            ep._load_and_verify_plan(str(plan_path), self.cfg)

    # --- P1-4 回归：回读绝不误认旧记录 + 核验失败返回退出码 3 + CLI 非零码 ---

    def test_p1_add_never_matches_old_record_and_returns_nonzero_on_unverified(self) -> None:
        with mock.patch.dict(os.environ, {"STUDIO_DATA_DIR": str(self.studio_data)}):
            # 先 prepare 生成 plan 文件
            plan_path = self.studio_data / "outputs" / "confirmed_plan.json"
            rc_prep = ep.main(
                [
                    "--config",
                    str(self.cfg_path),
                    "prepare",
                    "--offline",
                    "--employee",
                    "张三",
                    "--reason",
                    "未打扫卫生",
                    "--amount",
                    "25",
                    "--date",
                    "2026-12-03",
                    "--plan-out",
                    str(plan_path),
                ]
            )
            self.assertEqual(rc_prep, 0)

            # 模拟创建返回新 ID rec_new_999，但回读暂不可见（线上已有同名同日同缘由但不同金额的旧记录 rec_demo_1）
            with (
                mock.patch.object(ep, "shared_number_dir", return_value=self.studio_data / "registry"),
                mock.patch.object(ep, "fetch_all_records", return_value=self.existing),
                mock.patch.object(ep, "run_lark_cli", return_value={"ok": True, "data": {"record_id_list": ["rec_new_999"]}}),
                mock.patch.object(ep, "fetch_records_by_ids", return_value={}),
                mock.patch.object(ep.time, "sleep", return_value=None),
            ):
                rc_add = ep.main(
                    [
                        "--config",
                        str(self.cfg_path),
                        "add",
                        "--plan-file",
                        str(plan_path),
                        "--allow-duplicate",
                        "--apply",
                    ]
                )
            self.assertEqual(rc_add, ep.EXIT_SUBMITTED_UNVERIFIED)

        # 底层 CLI 非零退出码即使带 JSON 也必须报错
        fake_proc = mock.Mock(returncode=1, stdout='{"ok": true}', stderr="boom")
        with mock.patch.object(ep.subprocess, "run", return_value=fake_proc):
            with self.assertRaises(RuntimeError):
                ep.run_lark_cli(["base", "+record-list"])

    # --- P1-6 回归：禁止把运行数据写进代码仓库 ---

    def test_p1_block_writing_inside_repo(self) -> None:
        repo_path = Path(__file__).resolve().parents[3] / "skills" / "studio-employee-penalty" / "leak.json"
        with self.assertRaises(ValueError):
            ep.assert_outside_repo(repo_path)

    # --- P1-5 & P2 回归：PNG CRC/尺寸校验、隐藏列阻断、首屏残卡阻断、1px 缝隙零泄漏、严格日期 ---

    def test_p1_p2_png_security_kanban_crop_and_strict_date(self) -> None:
        # 严格日期拒绝尾随文字
        self.assertEqual(ep.normalize_date("2026/12/3"), "2026-12-03")
        with self.assertRaises(ValueError):
            ep.normalize_date("2026-12-03 extra")

        # 正常 1px 缝隙：卡片 0 绝不能混入卡片 1 顶部的绿色像素 (0, 200, 0)
        img_tight = _make_synthetic_kanban_png(height=900, gap_px=1)
        tight_path = self.studio_data / "tight.png"
        write_png(img_tight, tight_path)
        loaded = read_png(tight_path)
        cols = detect_kanban_columns(loaded)
        self.assertEqual(len(cols), 2)

        c0 = crop_kanban_card(loaded, 1, 0, columns=cols, expected_column_count=2)
        c1 = crop_kanban_card(loaded, 1, 1, columns=cols, expected_column_count=2)
        self.assertTrue(_has_color(c0, (220, 30, 30)))
        self.assertFalse(_has_color(c0, (0, 200, 0)))
        self.assertTrue(_has_color(c1, (30, 80, 220)))
        self.assertTrue(_has_color(c1, (255, 220, 180)))  # 拼接了部门栏头

        # 期望列数不符（模拟隐藏首列）必须报错阻断
        with self.assertRaises(RuntimeError):
            crop_kanban_card(loaded, 0, 0, columns=cols, expected_column_count=3)

        # 首屏截断残卡必须报错阻断
        img_trunc = _make_synthetic_kanban_png(height=550, gap_px=10, truncate_second_card=True)
        cols_trunc = detect_kanban_columns(img_trunc)
        with self.assertRaises(RuntimeError):
            crop_kanban_card(img_trunc, 1, 1, columns=cols_trunc, expected_column_count=2)

        # PNG CRC 损坏必须报错
        bad_bytes = bytearray(tight_path.read_bytes())
        bad_bytes[-10] ^= 0xFF
        bad_png = self.studio_data / "bad_crc.png"
        bad_png.write_bytes(bytes(bad_bytes))
        with self.assertRaises(ValueError):
            read_png(bad_png)

        # 超大尺寸 IHDR 必须在解压前被拒绝
        huge_ihdr = struct.pack(">IIBBBBB", 30000, 30000, 8, 2, 0, 0, 0)
        crc = zlib.crc32(b"IHDR" + huge_ihdr) & 0xFFFFFFFF
        huge_png = self.studio_data / "huge.png"
        huge_png.write_bytes(PNG_SIGNATURE + struct.pack(">I", 13) + b"IHDR" + huge_ihdr + struct.pack(">I", crc))
        with self.assertRaises(ValueError):
            read_png(huge_png)


if __name__ == "__main__":
    unittest.main()
