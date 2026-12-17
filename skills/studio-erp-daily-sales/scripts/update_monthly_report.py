#!/usr/bin/env python3
"""Deterministic parser and monthly Markdown report generator for ERP daily sales."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

DATA_MARKER_START = "<!-- studio-erp-daily-sales:json"
DATA_MARKER_END = "-->"

DEFAULT_FEISHU_NOTIFY: dict[str, Any] = {
    "enabled": False,
    "cli": "lark-cli",
    "as": "bot",
    "user_id": "",
    "user_ids": [],
    "chat_id": "",
    "chat_ids": [],
    "include_monthly_summary": True,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "erp_base_url": "",
    "shop_id": "1",
    "shop_name": "旗舰店",
    "output_dir": "~/Documents/ChatGPT/StudioData/outputs/studio-erp-daily-sales",
    "report_file": "",
    "co_owner_mode": "split",
    "feishu_notify": dict(DEFAULT_FEISHU_NOTIFY),
}

AMOUNT_RE = re.compile(
    r"^\s*"
    r"(?P<sign1>[+-])?\s*"
    r"(?:[¥￥]\s*)?"
    r"(?P<sign2>[+-])?\s*"
    r"(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:元)?"
    r"(?:\s*(?:\[[^\[\]]*\]|\([^()]*\)|（[^（）]*）))*"
    r"\s*$"
)
HEADER_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
SUMMARY_CELL_RE = re.compile(r"^(?:本页|当日|今日|收入|总)?(?:合计|总计|小计)(?:\s*[:：（(].*)?$")
EMPTY_HINT_RE = re.compile(r"^(?:[^\n]{0,4}收入表|(?:当日|今日|本页)?(?:暂无|无|没有)[^|]{0,16}(?:数据|记录|收入|收款)?)$")


def default_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Documents" / "ChatGPT" / "StudioData"


def load_config(config_path: str | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["feishu_notify"] = dict(DEFAULT_FEISHU_NOTIFY)
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path).expanduser())
    else:
        candidates.append(default_studio_data_dir() / "config" / "studio-erp-daily-sales.json")

    for path in candidates:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if v is None:
                        continue
                    if k == "feishu_notify" and isinstance(v, dict):
                        cfg["feishu_notify"].update({nk: nv for nk, nv in v.items() if nv is not None})
                    else:
                        cfg[k] = v
            cfg["_config_path"] = str(path)
            break
    else:
        cfg["_config_path"] = str(candidates[0])

    cfg["output_dir"] = str(Path(str(cfg["output_dir"])).expanduser())
    if str(cfg.get("report_file", "")).strip():
        cfg["report_file"] = str(Path(str(cfg["report_file"])).expanduser())
    else:
        cfg["report_file"] = ""
    return cfg


def normalize_date(date_str: str) -> str:
    text = date_str.strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$", text)
    if not m:
        raise ValueError(f"无效日期格式: {date_str!r}，请使用 YYYY-MM-DD 或 YYYY/M/D")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    dt = datetime(year, month, day)
    return dt.strftime("%Y-%m-%d")


def normalize_month(month_str: str) -> str:
    text = month_str.strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})月?$", text)
    if not m:
        raise ValueError(f"无效月份格式: {month_str!r}，请使用 YYYY-MM")
    year, month = int(m.group(1)), int(m.group(2))
    if not (1900 <= year <= 2100 and 1 <= month <= 12):
        raise ValueError(f"超出有效范围的月份: {month_str!r}")
    return f"{year:04d}-{month:02d}"


def parse_amount(raw: str) -> Decimal:
    text = (raw or "").strip()
    if not text:
        return Decimal("0.00")
    m = AMOUNT_RE.match(text)
    if not m:
        raise ValueError(f"无法解析收款金额: {raw!r}")
    sign1, sign2, num_part = m.group("sign1"), m.group("sign2"), m.group("num")
    if sign1 and sign2:
        raise ValueError(f"收款金额包含重复正负号: {raw!r}")
    sign = sign1 or sign2 or ""
    num_str = f"{sign}{num_part.replace(',', '')}"
    try:
        val = Decimal(num_str)
    except InvalidOperation as exc:
        raise ValueError(f"非法数字格式: {raw!r}") from exc
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def extract_header_date(header_text: str) -> str | None:
    m = HEADER_DATE_RE.search(header_text or "")
    if not m:
        return None
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def resolve_sales_owners(raw_owner: str, co_owner_mode: str = "split") -> list[str]:
    text = (raw_owner or "").strip()
    if not text:
        return ["未标注归属"]

    parts = [p.strip() for p in re.split(r"[,，、/]+", text) if p.strip()]
    if not parts:
        return ["未标注归属"]

    if co_owner_mode == "split":
        return parts
    if co_owner_mode == "first":
        return [parts[0]]
    if co_owner_mode == "raw":
        return [",".join(parts)]
    raise ValueError(f"不支持的合单归属模式: {co_owner_mode!r}")


def format_money(val: Decimal) -> str:
    return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def escape_md_cell(text: str) -> str:
    cleaned = " ".join(str(text).splitlines()).strip()
    return cleaned.replace("|", "\\|")


def _is_banner_or_empty_row(cells: list[str]) -> bool:
    non_empty = {c for c in cells if c}
    if not non_empty:
        return True
    if len(non_empty) == 1:
        only_val = next(iter(non_empty))
        return bool(EMPTY_HINT_RE.match(only_val))
    return False


def _is_summary_row(cells: list[str], owner_col_idx: int) -> bool:
    check_limit = min(len(cells), max(6, owner_col_idx + 1))
    for idx in range(check_limit):
        if SUMMARY_CELL_RE.match(cells[idx]):
            return True
    return False


def _locate_income_table_columns(rows: list[Any]) -> tuple[int, int, list[list[str]]] | None:
    normalized_rows: list[list[str]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, list):
            raise ValueError(f"收入表 rows[{idx}] 格式非法，期望单元格数组")
        normalized_rows.append([str(c).strip() for c in row])

    if not normalized_rows:
        return None

    for idx, cells in enumerate(normalized_rows):
        if "业绩归属" in cells and "收款" in cells:
            return cells.index("业绩归属"), cells.index("收款"), normalized_rows[idx + 1 :]
        if not _is_banner_or_empty_row(cells):
            raise ValueError(
                "收入表缺少必需表头列（需同时包含 '业绩归属' 与 '收款'），已中止统计以防算错列。"
            )

    # 所有行均为空行、'收入表' 标题横幅或 '暂无数据' 提示行 -> 当日无收款记录
    return None


def aggregate_day_payload(
    payload: dict[str, Any],
    co_owner_mode: str = "split",
    verify_header_date: bool = True,
) -> dict[str, Any]:
    if co_owner_mode not in {"split", "first", "raw"}:
        raise ValueError(f"不支持的合单归属模式: {co_owner_mode!r}")

    target_date = normalize_date(str(payload["date"]))
    header_text = str(payload.get("header_text", ""))
    header_date = extract_header_date(header_text)
    if verify_header_date and header_date and header_date != target_date:
        raise ValueError(
            f"ERP 页面报表标题日期({header_date})与目标日期({target_date})不一致，疑似旧页面缓存，已中止写入。"
        )
    if verify_header_date and not header_date:
        raise ValueError(
            f"未能从 ERP 页面标题({header_text!r})解析出日期，无法确认是否已加载目标日期 {target_date}。"
        )

    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ValueError("输入 JSON 缺少收入表 rows 数组")

    located = _locate_income_table_columns(rows)
    totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    row_count = 0
    grand_total = Decimal("0.00")

    if located is not None:
        owner_col_idx, amount_col_idx, data_rows = located
        min_required_len = max(owner_col_idx, amount_col_idx) + 1

        for row_offset, cells in enumerate(data_rows, start=1):
            if _is_banner_or_empty_row(cells):
                continue
            if (
                len(cells) >= min_required_len
                and cells[owner_col_idx] == "业绩归属"
                and cells[amount_col_idx] == "收款"
            ):
                continue
            if _is_summary_row(cells, owner_col_idx):
                continue
            if len(cells) < min_required_len:
                raise ValueError(
                    f"收入表第 {row_offset} 条数据行列数不足（仅 {len(cells)} 列，至少需要 {min_required_len} 列）：{cells!r}"
                )

            raw_owner = cells[owner_col_idx]
            raw_amount = cells[amount_col_idx]
            if not raw_owner and not raw_amount:
                continue

            amount = parse_amount(raw_amount)
            if amount < 0:
                continue
            row_count += 1
            grand_total += amount

            owners = resolve_sales_owners(raw_owner, co_owner_mode=co_owner_mode)
            if len(owners) == 1:
                totals[owners[0]] += amount
            else:
                count = len(owners)
                per_share = (amount / Decimal(count)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                remainder = (amount - per_share * count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                for idx, owner_name in enumerate(owners):
                    share = per_share + (remainder if idx == 0 else Decimal("0.00"))
                    totals[owner_name] += share

    grand_total = grand_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    sorted_staff = sorted(
        ((name, amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) for name, amt in totals.items()),
        key=lambda item: (-item[1], item[0]),
    )

    shop_name = str(payload.get("shop_name", "")).strip()
    if not shop_name and header_text:
        m = HEADER_DATE_RE.search(header_text)
        if m:
            tail = header_text[m.end() :].strip()
            if tail:
                shop_name = tail.split()[0]

    return {
        "date": target_date,
        "shop_name": shop_name or "旗舰店",
        "co_owner_mode": co_owner_mode,
        "row_count": row_count,
        "total": format_money(grand_total),
        "staff": [{"name": name, "amount": format_money(amt)} for name, amt in sorted_staff],
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def load_monthly_store(md_path: Path, expected_month: str | None = None) -> dict[str, Any]:
    if not md_path.exists():
        return {"days": {}}
    if not md_path.is_file():
        raise ValueError(f"月度报表路径不是普通文件: {md_path}")

    content = md_path.read_text(encoding="utf-8")
    if not content.strip():
        return {"days": {}}

    start_idx = content.rfind(DATA_MARKER_START)
    if start_idx == -1:
        raise ValueError(
            f"已有月度报表 {md_path} 缺少底部数据标记 {DATA_MARKER_START!r}，为防止覆盖丢失历史记录已中止写入。"
        )
    json_start = start_idx + len(DATA_MARKER_START)
    end_idx = content.find(DATA_MARKER_END, json_start)
    if end_idx == -1:
        raise ValueError(
            f"已有月度报表 {md_path} 底部数据标记未闭合，为防止覆盖丢失历史记录已中止写入。"
        )

    raw_json = content[json_start:end_idx].strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"已有月度报表 {md_path} 底部 JSON 数据损坏（{exc}），为防止覆盖丢失历史记录已中止写入。"
        ) from exc

    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        raise ValueError(
            f"已有月度报表 {md_path} 底部数据结构非法（缺少 days 字典），已中止写入。"
        )
    stored_month = data.get("month")
    if expected_month and stored_month and stored_month != expected_month:
        raise ValueError(
            f"月度报表 {md_path} 内部月份({stored_month})与目标月份({expected_month})不一致，已中止写入。"
        )
    return data


def atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def co_owner_label(mode: str) -> str:
    return {
        "split": "多人业绩平均分",
        "first": "多人业绩计给第一位",
        "raw": "多人业绩保留原组合",
    }.get(mode, mode)


def render_monthly_markdown(month_key: str, store: dict[str, Any]) -> str:
    year_str, month_str = month_key.split("-")
    days_map: dict[str, dict[str, Any]] = store.get("days", {})
    sorted_dates = sorted(days_map.keys())

    shop_names = sorted({escape_md_cell(d.get("shop_name", "旗舰店")) for d in days_map.values() if d.get("shop_name")})
    shop_display = " / ".join(shop_names) if shop_names else "旗舰店"

    modes = {d.get("co_owner_mode", "split") for d in days_map.values()}
    mode_display = " / ".join(co_owner_label(m) for m in sorted(modes)) if modes else co_owner_label("split")

    monthly_staff: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    monthly_total = Decimal("0.00")
    latest_updated = ""

    for date_key in sorted_dates:
        day = days_map[date_key]
        monthly_total += Decimal(str(day["total"]))
        if day.get("updated_at", "") > latest_updated:
            latest_updated = day.get("updated_at", "")
        for item in day.get("staff", []):
            monthly_staff[item["name"]] += Decimal(str(item["amount"]))

    sorted_monthly_staff = sorted(
        monthly_staff.items(),
        key=lambda item: (-item[1], item[0]),
    )

    lines: list[str] = [
        f"# {year_str}年{int(month_str):02d}月 门市业绩汇总",
        "",
        f"- **分店**：{shop_display}",
        f"- **统计口径**：ERP 日报表 · 收入表「业绩归属 + 收款」（{mode_display}）",
        f"- **已记录天数**：{len(sorted_dates)} 天",
        f"- **本月累计总业绩**：**{format_money(monthly_total)} 元**",
        f"- **最后更新**：{latest_updated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 本月门市累计汇总",
        "",
        "| 业绩归属 | 本月累计业绩（元） |",
        "|---|---:|",
    ]

    if sorted_monthly_staff:
        for name, amt in sorted_monthly_staff:
            lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
    else:
        lines.append("| （暂无数据） | 0.00 |")
    lines.append(f"| **本月合计** | **{format_money(monthly_total)}** |")

    lines.extend(["", "## 每日门市业绩明细", ""])

    for date_key in reversed(sorted_dates):
        day = days_map[date_key]
        lines.extend([
            f"### {date_key}",
            "",
            f"- **当日总业绩**：**{day['total']} 元**（收入表共 {day['row_count']} 笔）",
            "",
            "| 业绩归属 | 当日总业绩（元） |",
            "|---|---:|",
        ])
        staff_list = day.get("staff", [])
        if staff_list:
            for item in staff_list:
                lines.append(f"| {escape_md_cell(item['name'])} | {item['amount']} |")
        else:
            lines.append("| （当日无收款记录） | 0.00 |")
        lines.append(f"| **当日合计** | **{day['total']}** |")
        lines.append("")

    store_payload = {
        "month": month_key,
        "days": {k: days_map[k] for k in sorted_dates},
    }
    serialized = json.dumps(store_payload, ensure_ascii=False, indent=2)
    lines.extend([
        DATA_MARKER_START,
        serialized,
        DATA_MARKER_END,
        "",
    ])
    return "\n".join(lines)


def extract_frontmatter(content: str) -> str:
    """保留已有 Markdown 页首 YAML frontmatter（如 version、implementation、feishu_url）。"""
    m = re.match(r"^---\r?\n.*?\r?\n---\r?\n", content, flags=re.DOTALL)
    return m.group(0) if m else ""


def render_combined_markdown(
    store: dict[str, Any],
    title: str = "门市日业绩统计",
    frontmatter: str = "",
) -> str:
    days_map: dict[str, dict[str, Any]] = store.get("days", {})
    sorted_all_dates = sorted(days_map.keys())

    shop_names = sorted({escape_md_cell(d.get("shop_name", "旗舰店")) for d in days_map.values() if d.get("shop_name")})
    shop_display = " / ".join(shop_names) if shop_names else "旗舰店"

    modes = {d.get("co_owner_mode", "split") for d in days_map.values()}
    mode_display = " / ".join(co_owner_label(m) for m in sorted(modes)) if modes else co_owner_label("split")

    months_grouped: dict[str, list[str]] = defaultdict(list)
    latest_updated = ""
    for date_key in sorted_all_dates:
        months_grouped[date_key[:7]].append(date_key)
        day = days_map[date_key]
        if day.get("updated_at", "") > latest_updated:
            latest_updated = day.get("updated_at", "")

    # 最新月份排在最前面，方便打开文档直接查看当月进度
    sorted_months = sorted(months_grouped.keys(), reverse=True)

    lines: list[str] = []
    if frontmatter:
        lines.append(frontmatter.rstrip("\r\n"))
        lines.append("")

    lines.extend([
        f"# {title}",
        "",
        f"- **分店**：{shop_display}",
        f"- **统计口径**：ERP 日报表 · 收入表「业绩归属 + 收款」（{mode_display}）",
        f"- **已记录月份**：{len(sorted_months)} 个月（共 {len(sorted_all_dates)} 天）",
        f"- **最后更新**：{latest_updated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ])

    for m_idx, month_key in enumerate(sorted_months):
        year_str, month_str = month_key.split("-")
        month_dates = sorted(months_grouped[month_key], reverse=True)

        monthly_staff: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
        monthly_total = Decimal("0.00")
        for date_key in month_dates:
            day = days_map[date_key]
            monthly_total += Decimal(str(day["total"]))
            for item in day.get("staff", []):
                monthly_staff[item["name"]] += Decimal(str(item["amount"]))

        sorted_monthly_staff = sorted(
            monthly_staff.items(),
            key=lambda item: (-item[1], item[0]),
        )

        if m_idx > 0:
            lines.extend(["---", ""])

        lines.extend([
            f"## {year_str}年{int(month_str):02d}月",
            "",
            f"- **本月已记录天数**：{len(month_dates)} 天",
            f"- **本月累计总业绩**：**{format_money(monthly_total)} 元**",
            "",
            "### 本月门市累计汇总",
            "",
            "| 业绩归属 | 本月累计业绩（元） |",
            "|---|---:|",
        ])

        if sorted_monthly_staff:
            for name, amt in sorted_monthly_staff:
                lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
        else:
            lines.append("| （暂无数据） | 0.00 |")
        lines.append(f"| **本月合计** | **{format_money(monthly_total)}** |")

        lines.extend(["", "### 每日门市业绩明细", ""])
        for date_key in month_dates:
            day = days_map[date_key]
            lines.extend([
                f"#### {date_key}",
                "",
                f"- **当日总业绩**：**{day['total']} 元**（收入表共 {day['row_count']} 笔）",
                "",
                "| 业绩归属 | 当日总业绩（元） |",
                "|---|---:|",
            ])
            staff_list = day.get("staff", [])
            if staff_list:
                for item in staff_list:
                    lines.append(f"| {escape_md_cell(item['name'])} | {item['amount']} |")
            else:
                lines.append("| （当日无收款记录） | 0.00 |")
            lines.append(f"| **当日合计** | **{day['total']}** |")
            lines.append("")

    store_payload = {
        "mode": "single_file",
        "days": {k: days_map[k] for k in sorted_all_dates},
    }
    serialized = json.dumps(store_payload, ensure_ascii=False, indent=2)
    lines.extend([
        DATA_MARKER_START,
        serialized,
        DATA_MARKER_END,
        "",
    ])
    return "\n".join(lines)


def write_days_to_single_report(
    day_summaries: list[dict[str, Any]],
    report_file: Path,
) -> Path:
    store = load_monthly_store(report_file)
    frontmatter = ""
    if report_file.is_file():
        frontmatter = extract_frontmatter(report_file.read_text(encoding="utf-8"))

    days_dict = store.setdefault("days", {})
    for summary in day_summaries:
        days_dict[summary["date"]] = summary

    title = report_file.stem or "门市日业绩统计"
    rendered = render_combined_markdown(store, title=title, frontmatter=frontmatter)
    atomic_write_text(report_file, rendered)
    return report_file


def write_days_to_monthly_reports(
    day_summaries: list[dict[str, Any]],
    output_dir: Path,
) -> list[Path]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for summary in day_summaries:
        grouped[summary["date"][:7]].append(summary)

    output_dir.mkdir(parents=True, exist_ok=True)

    # 先预加载并校验所有涉及月份的既有文件，确保任一文件损坏时在写入前全部拦截
    stores_by_month: dict[str, tuple[Path, dict[str, Any]]] = {}
    for month_key, items in grouped.items():
        md_path = output_dir / f"{month_key}.md"
        store = load_monthly_store(md_path, expected_month=month_key)
        days_dict = store.setdefault("days", {})
        for summary in items:
            days_dict[summary["date"]] = summary
        stores_by_month[month_key] = (md_path, store)

    for month_key, (md_path, store) in stores_by_month.items():
        frontmatter = ""
        if md_path.is_file():
            frontmatter = extract_frontmatter(md_path.read_text(encoding="utf-8"))
        rendered = render_monthly_markdown(month_key, store)
        if frontmatter:
            rendered = f"{frontmatter.rstrip()}\n\n{rendered}"
        atomic_write_text(md_path, rendered)

    return [stores_by_month[s["date"][:7]][0] for s in day_summaries]


def write_day_to_monthly_report(
    day_summary: dict[str, Any],
    output_dir: Path,
) -> Path:
    return write_days_to_monthly_reports([day_summary], output_dir)[0]


def resolve_target_mode(
    cfg: dict[str, Any],
    report_file_arg: str | None,
    output_dir_arg: str | None,
) -> tuple[Path | None, Path]:
    if report_file_arg:
        rf = Path(report_file_arg).expanduser()
        return rf, rf.parent
    if output_dir_arg:
        return None, Path(output_dir_arg).expanduser()
    if cfg.get("report_file"):
        rf = Path(str(cfg["report_file"])).expanduser()
        return rf, rf.parent
    return None, Path(str(cfg["output_dir"])).expanduser()


def format_day_brief(day_summary: dict[str, Any], md_path: Path) -> str:
    lines = [
        f"日期：{day_summary['date']}（{day_summary['shop_name']}）",
        f"当日总业绩：{day_summary['total']} 元（收入表共 {day_summary['row_count']} 笔）",
        "",
        "| 业绩归属 | 当日总业绩（元） |",
        "|---|---:|",
    ]
    if day_summary["staff"]:
        for item in day_summary["staff"]:
            lines.append(f"| {escape_md_cell(item['name'])} | {item['amount']} |")
    else:
        lines.append("| （当日无收款记录） | 0.00 |")
    lines.append(f"| **合计** | **{day_summary['total']}** |")
    lines.append("")
    lines.append(f"已更新报表：{md_path}")
    return "\n".join(lines)


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.output_dir:
        cfg["output_dir"] = str(Path(args.output_dir).expanduser())
    if args.report_file:
        cfg["report_file"] = str(Path(args.report_file).expanduser())
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def format_feishu_markdown(
    day_summary: dict[str, Any],
    month_days: dict[str, dict[str, Any]] | None = None,
    include_monthly_summary: bool = True,
) -> str:
    date_str = day_summary["date"]
    shop_name = day_summary.get("shop_name", "旗舰店")
    mode_label = co_owner_label(day_summary.get("co_owner_mode", "split"))
    lines = [
        f"**【门市日业绩】{date_str}（{shop_name}）**",
        f"当日总业绩：**{day_summary['total']} 元**（收入表共 {day_summary['row_count']} 笔 · {mode_label}）",
        "",
    ]
    staff_list = day_summary.get("staff", [])
    if staff_list:
        for item in staff_list:
            lines.append(f"- {item['name']}：{item['amount']} 元")
    else:
        lines.append("- （当日无收款记录）0.00 元")

    if include_monthly_summary and month_days:
        month_key = date_str[:7]
        year_str, month_str = month_key.split("-")
        monthly_staff: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
        monthly_total = Decimal("0.00")
        for d in month_days.values():
            monthly_total += Decimal(str(d["total"]))
            for item in d.get("staff", []):
                monthly_staff[item["name"]] += Decimal(str(item["amount"]))
        sorted_monthly = sorted(monthly_staff.items(), key=lambda kv: (-kv[1], kv[0]))

        lines.extend([
            "",
            f"**【{year_str}年{int(month_str):02d}月累计】已记录 {len(month_days)} 天 · 共 {format_money(monthly_total)} 元**",
        ])
        for name, amt in sorted_monthly:
            lines.append(f"- {name}：{format_money(amt)} 元")

    return "\n".join(lines)


def build_feishu_idempotency_key(date_str: str, message_text: str, target_id: str = "") -> str:
    compact_date = date_str.replace("-", "")
    raw = f"{target_id}\n{message_text}" if target_id else message_text
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"erp-sales-{compact_date}-{digest}"


def resolve_feishu_targets(notify_cfg: dict[str, Any]) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, raw_val: Any) -> None:
        if isinstance(raw_val, list):
            for item in raw_val:
                _add(kind, item)
            return
        val = str(raw_val or "").strip()
        if val and (kind, val) not in seen:
            seen.add((kind, val))
            targets.append((kind, val))

    _add("user_id", notify_cfg.get("user_ids"))
    _add("user_id", notify_cfg.get("user_id"))
    _add("chat_id", notify_cfg.get("chat_ids"))
    _add("chat_id", notify_cfg.get("chat_id"))
    if not targets:
        raise ValueError("飞书推送配置未指定接收目标，请配置 feishu_notify.user_ids 或 feishu_notify.chat_ids。")
    return targets


def resolve_lark_cli(cli_name: str = "lark-cli") -> str:
    found = shutil.which(cli_name)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / cli_name
    if fallback.is_file():
        return str(fallback)
    raise FileNotFoundError(f"未找到飞书 CLI 工具 {cli_name!r}，请确认已安装 lark-cli 并配置好 PATH。")


def send_feishu_notification(
    message_text: str,
    date_str: str,
    notify_cfg: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    targets = resolve_feishu_targets(notify_cfg)
    identity = str(notify_cfg.get("as", "bot")).strip() or "bot"
    if identity not in {"bot", "user"}:
        raise ValueError(f"不支持的飞书发送身份: {identity!r}，仅支持 'bot' 或 'user'。")

    cli_bin = resolve_lark_cli(str(notify_cfg.get("cli", "lark-cli")).strip() or "lark-cli")
    deliveries: list[dict[str, Any]] = []
    errors: list[str] = []

    for target_type, target_val in targets:
        idem_key = build_feishu_idempotency_key(date_str, message_text, target_val)
        cmd = [
            cli_bin,
            "im",
            "+messages-send",
            "--as",
            identity,
            "--user-id" if target_type == "user_id" else "--chat-id",
            target_val,
            "--markdown",
            "-",
            "--idempotency-key",
            idem_key,
        ]
        if dry_run:
            cmd.append("--dry-run")

        proc = subprocess.run(
            cmd,
            input=message_text,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            errors.append(f"{target_type}={target_val} 失败（退出码 {proc.returncode}）：{detail}")
        else:
            deliveries.append(
                {
                    "ok": True,
                    "dry_run": dry_run,
                    "idempotency_key": idem_key,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "stdout": proc.stdout.strip(),
                }
            )

    if errors:
        raise RuntimeError(
            f"飞书消息部分或全部发送失败（成功 {len(deliveries)}/{len(targets)}）：" + "；".join(errors)
        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "sent_count": len(deliveries),
        "deliveries": deliveries,
    }


def load_month_days_for_date(
    target_date: str,
    report_file: Path | None,
    output_dir: Path,
) -> tuple[Path, dict[str, dict[str, Any]]]:
    month_key = target_date[:7]
    if report_file is not None:
        store = load_monthly_store(report_file)
        month_days = {k: v for k, v in store.get("days", {}).items() if k.startswith(f"{month_key}-")}
        return report_file, month_days
    md_path = output_dir / f"{month_key}.md"
    store = load_monthly_store(md_path, expected_month=month_key)
    return md_path, store.get("days", {})


def cmd_record(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    report_file, output_dir = resolve_target_mode(cfg, args.report_file, args.output_dir)
    co_owner_mode = args.co_owner_mode or cfg.get("co_owner_mode", "split")

    if args.input_json:
        raw_text = Path(args.input_json).read_text(encoding="utf-8")
    else:
        raw_text = sys.stdin.read()

    payload = json.loads(raw_text)
    items = payload if isinstance(payload, list) else [payload]
    if not items:
        raise ValueError("输入 JSON 列表为空，无待处理日期记录。")

    summaries = [
        aggregate_day_payload(
            item,
            co_owner_mode=co_owner_mode,
            verify_header_date=not args.skip_date_verify,
        )
        for item in items
    ]
    if report_file is not None:
        written = write_days_to_single_report(summaries, report_file)
        paths = [written for _ in summaries]
    else:
        paths = write_days_to_monthly_reports(summaries, output_dir)
    results = list(zip(summaries, paths))

    notify_cfg = dict(cfg.get("feishu_notify", {}))
    should_notify = (
        True
        if args.notify
        else (False if args.no_notify else bool(notify_cfg.get("enabled", False)))
    )
    notify_result: dict[str, Any] | None = None
    if should_notify:
        latest_summary = max(summaries, key=lambda s: s["date"])
        _, month_days = load_month_days_for_date(latest_summary["date"], report_file, output_dir)
        msg_text = format_feishu_markdown(
            latest_summary,
            month_days=month_days,
            include_monthly_summary=bool(notify_cfg.get("include_monthly_summary", True)),
        )
        notify_result = send_feishu_notification(
            msg_text,
            date_str=latest_summary["date"],
            notify_cfg=notify_cfg,
            dry_run=bool(args.dry_run),
        )

    if args.json:
        out_obj: Any = [{"summary": s, "report_path": str(p)} for s, p in results]
        if notify_result is not None:
            out_obj = {"records": out_obj, "feishu_notify": notify_result}
        print(json.dumps(out_obj, ensure_ascii=False, indent=2))
    else:
        for idx, (summary, md_path) in enumerate(results):
            if idx > 0:
                print("\n---\n")
            print(format_day_brief(summary, md_path))
        if notify_result is not None:
            tag = "（预览 dry-run）" if notify_result["dry_run"] else ""
            summary_targets = ", ".join(
                f"{d['target_type']}={d['target']}" for d in notify_result["deliveries"]
            )
            print(f"\n已推送飞书通知{tag}（共 {notify_result['sent_count']} 个接收方）：{summary_targets}")
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    report_file, output_dir = resolve_target_mode(cfg, args.report_file, args.output_dir)
    notify_cfg = dict(cfg.get("feishu_notify", {}))
    if args.user_ids or args.chat_ids:
        notify_cfg["user_id"] = ""
        notify_cfg["user_ids"] = list(args.user_ids or [])
        notify_cfg["chat_id"] = ""
        notify_cfg["chat_ids"] = list(args.chat_ids or [])
    if args.as_identity:
        notify_cfg["as"] = args.as_identity

    if args.date:
        target_date = normalize_date(args.date)
        md_path, month_days = load_month_days_for_date(target_date, report_file, output_dir)
    elif report_file is not None:
        store = load_monthly_store(report_file)
        all_days = store.get("days", {})
        if not all_days:
            print(f"报表 {report_file} 暂无任何日期记录。", file=sys.stderr)
            return 1
        target_date = max(all_days.keys())
        month_key = target_date[:7]
        md_path = report_file
        month_days = {k: v for k, v in all_days.items() if k.startswith(f"{month_key}-")}
    else:
        print("按月分文件模式下请提供 --date YYYY-MM-DD。", file=sys.stderr)
        return 2

    day_summary = month_days.get(target_date)
    if not day_summary:
        print(f"未在 {md_path} 中找到 {target_date} 的记录。", file=sys.stderr)
        return 1

    msg_text = format_feishu_markdown(
        day_summary,
        month_days=month_days,
        include_monthly_summary=bool(notify_cfg.get("include_monthly_summary", True)),
    )
    res = send_feishu_notification(
        msg_text,
        date_str=target_date,
        notify_cfg=notify_cfg,
        dry_run=bool(args.dry_run),
    )
    if args.dry_run:
        print("=== 飞书消息预览 ===")
        print(msg_text)
        print("====================")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    report_file, output_dir = resolve_target_mode(cfg, args.report_file, args.output_dir)

    if args.date:
        target_date = normalize_date(args.date)
        month_key = target_date[:7]
        if report_file is not None:
            md_path = report_file
            store = load_monthly_store(md_path)
        else:
            md_path = output_dir / f"{month_key}.md"
            store = load_monthly_store(md_path, expected_month=month_key)
        day = store.get("days", {}).get(target_date)
        if not day:
            print(f"未在 {md_path} 中找到 {target_date} 的记录。", file=sys.stderr)
            return 1
        print(format_day_brief(day, md_path))
        return 0

    if args.month:
        month_key = normalize_month(args.month)
        if report_file is not None:
            if not report_file.is_file():
                print(f"未找到汇总报表：{report_file}", file=sys.stderr)
                return 1
            store = load_monthly_store(report_file)
            month_days = {k: v for k, v in store.get("days", {}).items() if k.startswith(f"{month_key}-")}
            if not month_days:
                print(f"未在 {report_file} 中找到 {month_key} 的记录。", file=sys.stderr)
                return 1
            rendered = render_monthly_markdown(month_key, {"days": month_days})
            marker_idx = rendered.rfind(DATA_MARKER_START)
            print((rendered[:marker_idx] if marker_idx != -1 else rendered).strip())
            return 0

        md_path = output_dir / f"{month_key}.md"
        if not md_path.is_file():
            print(f"未找到月度报表：{md_path}", file=sys.stderr)
            return 1
        content = md_path.read_text(encoding="utf-8")
        marker_idx = content.rfind(DATA_MARKER_START)
        print((content[:marker_idx] if marker_idx != -1 else content).strip())
        return 0

    if report_file is not None:
        if not report_file.is_file():
            print(f"未找到汇总报表：{report_file}", file=sys.stderr)
            return 1
        content = report_file.read_text(encoding="utf-8")
        marker_idx = content.rfind(DATA_MARKER_START)
        print((content[:marker_idx] if marker_idx != -1 else content).strip())
        return 0

    print("请提供 --date YYYY-MM-DD 或 --month YYYY-MM", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ERP 门市当日业绩汇总与 Markdown 报表工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("config", help="输出当前生效的外部配置")
    p_cfg.add_argument("--config", help="外部 JSON 配置文件路径")
    p_cfg.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_cfg.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_cfg.set_defaults(func=cmd_config)

    p_rec = sub.add_parser("record", help="解析 ERP 日报表 JSON 并更新 Markdown 报表")
    p_rec.add_argument("--input-json", help="输入 JSON 文件路径（省略时从 stdin 读取）")
    p_rec.add_argument("--config", help="外部 JSON 配置文件路径")
    p_rec.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_rec.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_rec.add_argument("--co-owner-mode", choices=["split", "first", "raw"], help="多人业绩归属方式")
    p_rec.add_argument("--skip-date-verify", action="store_true", help="跳过报表标题日期校验（仅调试用）")
    notify_group = p_rec.add_mutually_exclusive_group()
    notify_group.add_argument("--notify", action="store_true", help="落盘后强制发送飞书通知")
    notify_group.add_argument("--no-notify", action="store_true", help="仅落盘，不发送飞书通知")
    p_rec.add_argument("--dry-run", action="store_true", help="飞书推送仅预览不实际发送")
    p_rec.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_rec.set_defaults(func=cmd_record)

    p_notify = sub.add_parser("notify", help="将已归档的某日及当月累计业绩发送到飞书")
    p_notify.add_argument("--date", help="指定发送日期（YYYY-MM-DD；单文件模式下省略则默认最新一天）")
    p_notify.add_argument("--config", help="外部 JSON 配置文件路径")
    p_notify.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_notify.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_notify.add_argument("--user-id", action="append", dest="user_ids", help="临时覆盖飞书接收用户 open_id（可重复指定多人）")
    p_notify.add_argument("--chat-id", action="append", dest="chat_ids", help="临时覆盖飞书接收群 chat_id（可重复指定多群）")
    p_notify.add_argument("--as", dest="as_identity", choices=["bot", "user"], help="发送身份（bot 或 user）")
    p_notify.add_argument("--dry-run", action="store_true", help="仅预览消息与请求，不实际发送")
    p_notify.set_defaults(func=cmd_notify)

    p_show = sub.add_parser("show", help="查看已归档的某日、某月或全量汇总报表")
    p_show.add_argument("--date", help="查看指定日期（YYYY-MM-DD）")
    p_show.add_argument("--month", help="查看指定月份（YYYY-MM）")
    p_show.add_argument("--config", help="外部 JSON 配置文件路径")
    p_show.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_show.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_show.set_defaults(func=cmd_show)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
