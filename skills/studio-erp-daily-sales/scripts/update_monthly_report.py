#!/usr/bin/env python3
"""Deterministic parser and monthly Markdown report generator for ERP daily sales."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

DATA_MARKER_START = "<!-- studio-erp-daily-sales:json"
DATA_MARKER_END = "-->"

DEFAULT_CONFIG: dict[str, Any] = {
    "erp_base_url": "",
    "shop_id": "1",
    "shop_name": "旗舰店",
    "output_dir": "~/Documents/ChatGPT/StudioData/outputs/studio-erp-daily-sales",
    "co_owner_mode": "split",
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
EMPTY_HINT_RE = re.compile(r"^(?:收入表|(?:当日|今日|本页)?(?:暂无|无|没有)[^|]{0,16}(?:数据|记录|收入|收款)?)$")


def default_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Documents" / "ChatGPT" / "StudioData"


def load_config(config_path: str | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path).expanduser())
    else:
        candidates.append(default_studio_data_dir() / "config" / "studio-erp-daily-sales.json")

    for path in candidates:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if v is not None})
            cfg["_config_path"] = str(path)
            break
    else:
        cfg["_config_path"] = str(candidates[0])

    cfg["output_dir"] = str(Path(str(cfg["output_dir"])).expanduser())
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

    for date_key in sorted_dates:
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
        rendered = render_monthly_markdown(month_key, store)
        atomic_write_text(md_path, rendered)

    return [stores_by_month[s["date"][:7]][0] for s in day_summaries]


def write_day_to_monthly_report(
    day_summary: dict[str, Any],
    output_dir: Path,
) -> Path:
    return write_days_to_monthly_reports([day_summary], output_dir)[0]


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
    lines.append(f"已更新月度报表：{md_path}")
    return "\n".join(lines)


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.output_dir:
        cfg["output_dir"] = str(Path(args.output_dir).expanduser())
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    output_dir = Path(args.output_dir).expanduser() if args.output_dir else Path(cfg["output_dir"])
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
    paths = write_days_to_monthly_reports(summaries, output_dir)
    results = list(zip(summaries, paths))

    if args.json:
        print(
            json.dumps(
                [{"summary": s, "report_path": str(p)} for s, p in results],
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for idx, (summary, md_path) in enumerate(results):
            if idx > 0:
                print("\n---\n")
            print(format_day_brief(summary, md_path))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    output_dir = Path(args.output_dir).expanduser() if args.output_dir else Path(cfg["output_dir"])

    if args.date:
        target_date = normalize_date(args.date)
        month_key = target_date[:7]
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
        md_path = output_dir / f"{month_key}.md"
        if not md_path.is_file():
            print(f"未找到月度报表：{md_path}", file=sys.stderr)
            return 1
        content = md_path.read_text(encoding="utf-8")
        marker_idx = content.rfind(DATA_MARKER_START)
        print((content[:marker_idx] if marker_idx != -1 else content).strip())
        return 0

    print("请提供 --date YYYY-MM-DD 或 --month YYYY-MM", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ERP 门市当日业绩汇总与按月 Markdown 报表工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("config", help="输出当前生效的外部配置")
    p_cfg.add_argument("--config", help="外部 JSON 配置文件路径")
    p_cfg.add_argument("--output-dir", help="覆盖输出目录")
    p_cfg.set_defaults(func=cmd_config)

    p_rec = sub.add_parser("record", help="解析 ERP 日报表 JSON 并更新按月 Markdown 报表")
    p_rec.add_argument("--input-json", help="输入 JSON 文件路径（省略时从 stdin 读取）")
    p_rec.add_argument("--config", help="外部 JSON 配置文件路径")
    p_rec.add_argument("--output-dir", help="覆盖输出目录")
    p_rec.add_argument("--co-owner-mode", choices=["split", "first", "raw"], help="多人业绩归属方式")
    p_rec.add_argument("--skip-date-verify", action="store_true", help="跳过报表标题日期校验（仅调试用）")
    p_rec.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_rec.set_defaults(func=cmd_record)

    p_show = sub.add_parser("show", help="查看已归档的某日或某月汇总报表")
    p_show.add_argument("--date", help="查看指定日期（YYYY-MM-DD）")
    p_show.add_argument("--month", help="查看指定月份（YYYY-MM）")
    p_show.add_argument("--config", help="外部 JSON 配置文件路径")
    p_show.add_argument("--output-dir", help="覆盖输出目录")
    p_show.set_defaults(func=cmd_show)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
