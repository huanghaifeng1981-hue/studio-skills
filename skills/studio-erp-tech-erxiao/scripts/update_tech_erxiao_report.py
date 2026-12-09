#!/usr/bin/env python3
"""Deterministic parser and monthly Markdown report generator for ERP tech dept erxiao (二销) daily sales."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import date as date_cls, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

DATA_MARKER_START = "<!-- studio-erp-tech-erxiao:json"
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
    "output_dir": "",
    "report_file": "",
    "co_owner_mode": "split",
    "guide_names": ["小七"],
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
HISTORY_DAY_HEADING_RE = re.compile(r"(?m)^#{3,4}\s+\d{4}-\d{2}-\d{2}\s*$")
FLOW_EVENT_RE = re.compile(
    r"(?P<role>[^：:>\n\r|]+?)[：:]\s*"
    r"(?P<y>\d{4})[/-](?P<m>\d{1,2})[/-](?P<d>\d{1,2})"
    r"(?:\s+(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?)?"
    r"\s*\[(?P<names>[^\]]+)\]"
)

EXACT_GUIDE_ROLES = {"引导", "引导师"}
EXACT_MAKEUP_ROLES = {"化妆", "化妆师"}
EXACT_GUIDE_MAKEUP_ROLES = {"引导化妆师"} | EXACT_GUIDE_ROLES | EXACT_MAKEUP_ROLES


def default_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Documents" / "ChatGPT" / "StudioData"


def _clean_name_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = str(item or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def load_config(config_path: str | None = None) -> dict[str, Any]:
    data_dir = default_studio_data_dir()
    cfg = dict(DEFAULT_CONFIG)
    cfg["output_dir"] = str(data_dir / "outputs" / "studio-erp-tech-erxiao")
    cfg["feishu_notify"] = dict(DEFAULT_FEISHU_NOTIFY)
    cfg["guide_names"] = list(DEFAULT_CONFIG["guide_names"])

    if config_path:
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"指定的外部配置文件不存在: {path}")
        candidates = [path]
    else:
        candidates = [data_dir / "config" / "studio-erp-tech-erxiao.json"]

    for path in candidates:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if v is None:
                        continue
                    if k == "feishu_notify" and isinstance(v, dict):
                        cfg["feishu_notify"].update({nk: nv for nk, nv in v.items() if nv is not None})
                    elif k == "guide_names":
                        cfg[k] = _clean_name_list(v)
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


def format_money(val: Decimal) -> str:
    return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def escape_md_cell(text: str) -> str:
    cleaned = " ".join(str(text).splitlines()).strip()
    return cleaned.replace("|", "\\|")


def co_owner_label(mode: str) -> str:
    if mode == "split":
        return "同部门多人平均分"
    if mode == "full":
        return "同部门多人各自全额计入"
    return mode


def parse_flow_events(flow_text: str) -> list[dict[str, Any]]:
    """Parse ERP '流程确认' string into list of structured events."""
    text = (flow_text or "").strip()
    if not text or "流程还未确认" in text or "未确认" in text:
        return []

    events: list[dict[str, Any]] = []
    for m in FLOW_EVENT_RE.finditer(text):
        role = m.group("role").strip()
        role = re.sub(r"^[-—–>\s]+", "", role).strip()
        year = int(m.group("y"))
        month = int(m.group("m"))
        day = int(m.group("d"))
        hour = int(m.group("H") or 0)
        minute = int(m.group("M") or 0)
        second = int(m.group("S") or 0)
        try:
            ts = datetime(year, month, day, hour, minute, second)
        except ValueError:
            continue
        raw_names = m.group("names").strip()
        names = [n.strip() for n in re.split(r"[,，、/]+", raw_names) if n.strip()]
        if not names:
            continue
        events.append({"role": role, "ts": ts, "names": names})
    return events


def _classify_event_role(role: str) -> str | None:
    """Strictly classify ERP flow confirmation role names."""
    r = role.strip()
    if r == "选片":
        return "select"
    if r == "摄影":
        return "photography"
    if r in EXACT_GUIDE_MAKEUP_ROLES:
        return "guide_makeup"
    return None


def _extract_dept_staff_from_events(
    events: list[dict[str, Any]],
    guide_set: set[str],
) -> tuple[list[str], list[str]]:
    photography: list[str] = []
    makeup: list[str] = []
    seen_photo: set[str] = set()
    seen_makeup: set[str] = set()

    for ev in events:
        role = ev["role"].strip()
        kind = _classify_event_role(role)
        if kind == "photography":
            for name in ev["names"]:
                if name not in seen_photo:
                    seen_photo.add(name)
                    photography.append(name)
        elif kind == "guide_makeup":
            for name in ev["names"]:
                if role in EXACT_GUIDE_ROLES or name in guide_set:
                    if name not in seen_photo:
                        seen_photo.add(name)
                        photography.append(name)
                else:
                    if name not in seen_makeup:
                        seen_makeup.add(name)
                        makeup.append(name)

    return photography, makeup


def _collapse_effective_select_rounds(
    select_times: list[datetime],
    tech_events: list[dict[str, Any]],
) -> list[dict[str, datetime]]:
    """Collapse repeated selection clicks into effective selection rounds.

    Consecutive selection timestamps are merged into the same round if they occur on the
    same calendar day OR if no photography/guide_makeup event occurred between them.
    """
    if not select_times:
        return []
    ordered = sorted(select_times)
    rounds: list[dict[str, datetime]] = [{"first": ordered[0], "last": ordered[0]}]
    for ts in ordered[1:]:
        prev = rounds[-1]
        same_day = ts.date() == prev["last"].date()
        has_tech_between = any(prev["last"] < ev["ts"] <= ts for ev in tech_events)
        if same_day or not has_tech_between:
            prev["last"] = ts
        else:
            rounds.append({"first": ts, "last": ts})
    return rounds


def select_round_tech_staff(
    flow_text: str,
    target_date_str: str,
    guide_names: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Determine (photography_dept_staff, makeup_dept_staff) for the shooting round matching target_date."""
    events = parse_flow_events(flow_text)
    if not events:
        return [], []

    guide_set = set(guide_names or [])
    target_dt_date: date_cls = datetime.strptime(normalize_date(target_date_str), "%Y-%m-%d").date()
    day_end = datetime(target_dt_date.year, target_dt_date.month, target_dt_date.day, 23, 59, 59)

    tech_events = sorted(
        (
            ev for ev in events
            if _classify_event_role(ev["role"]) in {"photography", "guide_makeup"} and ev["ts"] <= day_end
        ),
        key=lambda ev: ev["ts"],
    )
    if not tech_events:
        return [], []

    select_times = sorted(
        ev["ts"] for ev in events
        if _classify_event_role(ev["role"]) == "select" and ev["ts"] <= day_end
    )
    select_rounds = _collapse_effective_select_rounds(select_times, tech_events)

    if not select_rounds:
        # 从未记录过选片事件（如早期单次拍摄单），取收款日及之前的拍摄记录
        return _extract_dept_staff_from_events(tech_events, guide_set)

    # 1. 若目标收款日当天存在有效选片轮次，以上界为当日选片最晚时间，避免并入当日选片后的新一轮拍摄
    today_round_idx = next(
        (idx for idx, r in enumerate(select_rounds) if r["last"].date() == target_dt_date),
        None,
    )
    if today_round_idx is not None:
        upper_ts = select_rounds[today_round_idx]["last"]
        lower_ts = select_rounds[today_round_idx - 1]["last"] if today_round_idx > 0 else None
        round_events = [
            ev for ev in tech_events
            if ev["ts"] <= upper_ts and (lower_ts is None or ev["ts"] > lower_ts)
        ]
        return _extract_dept_staff_from_events(round_events, guide_set)

    # 2. 目标收款日当天无选片事件：先检查最近一次有效选片之后是否有未选片的新一轮拍摄
    last_round = select_rounds[-1]
    after_last_events = [ev for ev in tech_events if ev["ts"] > last_round["last"]]
    if after_last_events:
        return _extract_dept_staff_from_events(after_last_events, guide_set)

    # 3. 否则视为对最近一次有效选片的补尾款/退款，回退到该有效选片轮次
    prev_round_last = select_rounds[-2]["last"] if len(select_rounds) >= 2 else None
    fallback_events = [
        ev for ev in tech_events
        if ev["ts"] <= last_round["last"] and (prev_round_last is None or ev["ts"] > prev_round_last)
    ]
    return _extract_dept_staff_from_events(fallback_events, guide_set)


def _allocate_amount(
    totals: dict[str, Decimal],
    names: list[str],
    amount: Decimal,
    co_owner_mode: str,
) -> Decimal:
    """Allocate an order's amount within one department using integer-cent divmod (never reverses sign)."""
    if not names:
        return Decimal("0.00")

    if co_owner_mode == "full":
        for name in names:
            totals[name] += amount
        return amount * Decimal(len(names))

    if co_owner_mode == "split":
        n = len(names)
        if n == 1:
            totals[names[0]] += amount
            return amount
        cents = int((amount * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))
        sign = -1 if cents < 0 else 1
        abs_cents = abs(cents)
        base_cents, rem_cents = divmod(abs_cents, n)
        for idx, name in enumerate(names):
            share_cents = sign * (base_cents + (1 if idx < rem_cents else 0))
            totals[name] += Decimal(share_cents) / Decimal(100)
        return amount

    raise ValueError(f"不支持的同部门多人分摊模式: {co_owner_mode!r}")


def aggregate_day_payload(
    payload: dict[str, Any],
    co_owner_mode: str = "split",
    guide_names: list[str] | None = None,
    verify_header_date: bool = True,
) -> dict[str, Any]:
    if co_owner_mode not in {"split", "full"}:
        raise ValueError(f"不支持的同部门多人分摊模式: {co_owner_mode!r}，仅支持 'split' 或 'full'")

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

    orders = payload.get("orders")
    if not isinstance(orders, list):
        raise ValueError("输入 JSON 缺少 orders 数组")

    photo_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    makeup_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    photo_dept_total = Decimal("0.00")
    makeup_dept_total = Decimal("0.00")
    raw_erxiao_total = Decimal("0.00")
    order_count = 0

    unconfirmed_orders: list[dict[str, str]] = []
    order_records: list[dict[str, Any]] = []

    for idx, item in enumerate(orders):
        if not isinstance(item, dict):
            raise ValueError(f"orders[{idx}] 格式非法，期望对象")
        if "type" not in item:
            raise ValueError(f"orders[{idx}] 缺少必需字段 'type'，已中止以防误计非选片后期记录")
        order_type = str(item.get("type") or "").strip()
        if not order_type:
            raise ValueError(f"orders[{idx}] 的 'type' 为空，已中止以防误计非选片后期记录")
        if order_type != "选片后期":
            continue

        order_no = str(item.get("order_no", "")).strip() or f"未知单号#{idx + 1}"
        amount = parse_amount(str(item.get("amount", "")))
        flow_text = str(item.get("flow_text", ""))

        order_count += 1
        raw_erxiao_total += amount

        p_staff, m_staff = select_round_tech_staff(
            flow_text=flow_text,
            target_date_str=target_date,
            guide_names=guide_names,
        )

        # 任一部门缺少签名确认，整笔均不计入两部门个人业绩，仅在当日明细备注留痕
        if p_staff and m_staff:
            photo_dept_total += _allocate_amount(photo_totals, p_staff, amount, co_owner_mode)
            makeup_dept_total += _allocate_amount(makeup_totals, m_staff, amount, co_owner_mode)
            confirmed = True
        else:
            confirmed = False
            if not p_staff and not m_staff:
                reason = "流程未确认"
            elif not p_staff:
                reason = "缺少摄影部签名"
            else:
                reason = "缺少化妆部签名"
            unconfirmed_orders.append(
                {
                    "order_no": order_no,
                    "amount": format_money(amount),
                    "reason": reason,
                }
            )

        order_records.append(
            {
                "order_no": order_no,
                "amount": format_money(amount),
                "confirmed": confirmed,
                "photography_staff": p_staff if confirmed else [],
                "makeup_staff": m_staff if confirmed else [],
            }
        )

    sorted_photo = [
        {"name": name, "amount": format_money(amt)}
        for name, amt in sorted(photo_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    sorted_makeup = [
        {"name": name, "amount": format_money(amt)}
        for name, amt in sorted(makeup_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "date": target_date,
        "shop_name": str(payload.get("shop_name") or "旗舰店").strip(),
        "co_owner_mode": co_owner_mode,
        "order_count": order_count,
        "raw_erxiao_total": format_money(raw_erxiao_total),
        "photography_total": format_money(photo_dept_total),
        "makeup_total": format_money(makeup_dept_total),
        "photography_staff": sorted_photo,
        "makeup_staff": sorted_makeup,
        "unconfirmed_orders": unconfirmed_orders,
        "orders": order_records,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def load_monthly_store(md_path: Path, expected_month: str | None = None) -> dict[str, Any]:
    if not md_path.is_file():
        return {"month": expected_month, "days": {}} if expected_month else {"days": {}}

    content = md_path.read_text(encoding="utf-8")
    if not content.strip():
        return {"month": expected_month, "days": {}} if expected_month else {"days": {}}

    start_idx = content.rfind(DATA_MARKER_START)
    if start_idx == -1:
        raise ValueError(
            f"已有非空报表文件 {md_path} 缺少底部数据块（{DATA_MARKER_START}），已中止写入以防覆盖原有历史记录。"
        )
    end_idx = content.find(DATA_MARKER_END, start_idx)
    if end_idx == -1:
        raise ValueError(
            f"已有报表文件 {md_path} 底部数据块缺少结束标记（{DATA_MARKER_END}），已中止写入以防数据损坏。"
        )
    raw_json = content[start_idx + len(DATA_MARKER_START) : end_idx].strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"已有报表文件 {md_path} 底部数据块 JSON 损坏，已中止写入：{exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        raise ValueError(f"已有报表文件 {md_path} 底部数据块结构异常，已中止写入。")

    days_obj = data["days"]
    body_before_marker = content[:start_idx]
    if not days_obj and HISTORY_DAY_HEADING_RE.search(body_before_marker):
        raise ValueError(
            f"已有报表文件 {md_path} 正文包含历史日期记录，但底部 JSON 索引为空，已中止写入以防静默抹除历史。"
        )

    for d_key, d_val in days_obj.items():
        if not isinstance(d_val, dict) or d_val.get("date") != d_key:
            raise ValueError(f"已有报表文件 {md_path} 底部数据块中日期 {d_key!r} 结构异常，已中止写入。")

    if expected_month is not None and data.get("month") not in (None, expected_month):
        raise ValueError(
            f"已有报表文件 {md_path} 记录月份({data.get('month')})与目标月份({expected_month})不一致，已中止写入。"
        )
    return data


@contextmanager
def report_file_lock(target_path: Path) -> Iterator[None]:
    """Acquire an exclusive inter-process file lock around read-merge-write."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.parent / f".{target_path.name}.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)


def atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def extract_frontmatter(content: str) -> str:
    m = re.match(r"^---\r?\n.*?\r?\n---\r?\n", content, flags=re.DOTALL)
    return m.group(0) if m else ""


def _compute_month_aggregates(month_days: dict[str, dict[str, Any]]) -> dict[str, Any]:
    photo_staff: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    makeup_staff: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    raw_total = Decimal("0.00")
    photo_total = Decimal("0.00")
    makeup_total = Decimal("0.00")
    order_count = 0

    for day in month_days.values():
        raw_total += Decimal(str(day.get("raw_erxiao_total", "0.00")))
        photo_total += Decimal(str(day.get("photography_total", "0.00")))
        makeup_total += Decimal(str(day.get("makeup_total", "0.00")))
        order_count += int(day.get("order_count", 0))
        for item in day.get("photography_staff", []):
            photo_staff[item["name"]] += Decimal(str(item["amount"]))
        for item in day.get("makeup_staff", []):
            makeup_staff[item["name"]] += Decimal(str(item["amount"]))

    return {
        "order_count": order_count,
        "raw_total": raw_total,
        "photo_total": photo_total,
        "makeup_total": makeup_total,
        "photo_staff": sorted(photo_staff.items(), key=lambda kv: (-kv[1], kv[0])),
        "makeup_staff": sorted(makeup_staff.items(), key=lambda kv: (-kv[1], kv[0])),
    }


def _collect_unconfirmed_orders(day: dict[str, Any]) -> list[dict[str, str]]:
    if "unconfirmed_orders" in day and isinstance(day["unconfirmed_orders"], list):
        return day["unconfirmed_orders"]
    # Backward compatibility with older stored JSON
    seen: set[tuple[str, str]] = set()
    merged: list[dict[str, str]] = []
    for key in ("unconfirmed_photography", "unconfirmed_makeup"):
        for item in day.get(key, []):
            pair = (str(item.get("order_no", "")), str(item.get("amount", "0.00")))
            if pair not in seen:
                seen.add(pair)
                merged.append({"order_no": pair[0], "amount": pair[1], "reason": "流程未确认"})
    return merged


def _append_day_markdown(lines: list[str], date_key: str, day: dict[str, Any], heading_level: str = "####") -> None:
    lines.extend([
        f"{heading_level} {date_key}",
        "",
        (
            f"- **当日选片后期收款**：**{day['raw_erxiao_total']} 元**（共 {day['order_count']} 笔）"
            f"｜**摄影部有效业绩**：**{day['photography_total']} 元**｜**化妆部有效业绩**：**{day['makeup_total']} 元**"
        ),
        "",
        "**摄影部（含引导师）**",
        "",
        "| 姓名 | 当日二销业绩（元） |",
        "|---|---:|",
    ])
    p_list = day.get("photography_staff", [])
    if p_list:
        for item in p_list:
            lines.append(f"| {escape_md_cell(item['name'])} | {item['amount']} |")
    else:
        lines.append("| （当日无有效摄影部二销） | 0.00 |")
    lines.append(f"| **摄影部合计** | **{day['photography_total']}** |")

    lines.extend([
        "",
        "**化妆部**",
        "",
        "| 姓名 | 当日二销业绩（元） |",
        "|---|---:|",
    ])
    m_list = day.get("makeup_staff", [])
    if m_list:
        for item in m_list:
            lines.append(f"| {escape_md_cell(item['name'])} | {item['amount']} |")
    else:
        lines.append("| （当日无有效化妆部二销） | 0.00 |")
    lines.append(f"| **化妆部合计** | **{day['makeup_total']}** |")

    unconfirmed = _collect_unconfirmed_orders(day)
    if unconfirmed:
        desc = "、".join(
            f"单号 {escape_md_cell(u['order_no'])}（{u['amount']}元，{escape_md_cell(u.get('reason', '流程未确认'))}）"
            for u in unconfirmed
        )
        lines.append("")
        lines.append(f"> 备注：未完整签名确认不计入个人业绩：{desc}。")

    lines.append("")


def render_monthly_markdown(month_key: str, store: dict[str, Any]) -> str:
    year_str, month_str = month_key.split("-")
    days_map: dict[str, dict[str, Any]] = store.get("days", {})
    sorted_dates = sorted(days_map.keys(), reverse=True)

    shop_names = sorted({escape_md_cell(d.get("shop_name", "旗舰店")) for d in days_map.values() if d.get("shop_name")})
    shop_display = " / ".join(shop_names) if shop_names else "旗舰店"
    modes = {d.get("co_owner_mode", "split") for d in days_map.values()}
    mode_display = " / ".join(co_owner_label(m) for m in sorted(modes)) if modes else co_owner_label("split")

    agg = _compute_month_aggregates(days_map)
    latest_updated = max((d.get("updated_at", "") for d in days_map.values()), default="")

    lines: list[str] = [
        f"# {year_str}年{int(month_str):02d}月 技术部二销日业绩月度汇总",
        "",
        f"- **分店**：{shop_display}",
        f"- **统计口径**：ERP 日报表 · 收入表「选片后期」收款 + 订单「流程确认」（跨部门独立统计；引导师归摄影部；{mode_display}；缺任一部门签名不计业绩）",
        f"- **已记录天数**：{len(sorted_dates)} 天（选片后期共 {agg['order_count']} 笔，总收款 **{format_money(agg['raw_total'])} 元**）",
        f"- **本月摄影部累计业绩**：**{format_money(agg['photo_total'])} 元**｜**本月化妆部累计业绩**：**{format_money(agg['makeup_total'])} 元**",
        f"- **最后更新**：{latest_updated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 本月摄影部累计汇总（含引导师）",
        "",
        "| 姓名 | 本月累计二销（元） |",
        "|---|---:|",
    ]
    if agg["photo_staff"]:
        for name, amt in agg["photo_staff"]:
            lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
    else:
        lines.append("| （暂无数据） | 0.00 |")
    lines.append(f"| **摄影部本月合计** | **{format_money(agg['photo_total'])}** |")

    lines.extend([
        "",
        "## 本月化妆部累计汇总",
        "",
        "| 姓名 | 本月累计二销（元） |",
        "|---|---:|",
    ])
    if agg["makeup_staff"]:
        for name, amt in agg["makeup_staff"]:
            lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
    else:
        lines.append("| （暂无数据） | 0.00 |")
    lines.append(f"| **化妆部本月合计** | **{format_money(agg['makeup_total'])}** |")

    lines.extend(["", "## 每日技术部二销明细", ""])
    for date_key in sorted_dates:
        _append_day_markdown(lines, date_key, days_map[date_key], heading_level="###")

    store_payload = {
        "month": month_key,
        "days": {k: days_map[k] for k in sorted(days_map.keys())},
    }
    serialized = json.dumps(store_payload, ensure_ascii=False, indent=2)
    lines.extend([DATA_MARKER_START, serialized, DATA_MARKER_END, ""])
    return "\n".join(lines)


def render_combined_markdown(
    store: dict[str, Any],
    title: str = "技术部二销日业绩统计",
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

    sorted_months = sorted(months_grouped.keys(), reverse=True)

    lines: list[str] = []
    if frontmatter:
        lines.append(frontmatter.rstrip("\r\n"))
        lines.append("")

    lines.extend([
        f"# {title}",
        "",
        f"- **分店**：{shop_display}",
        f"- **统计口径**：ERP 日报表 · 收入表「选片后期」收款 + 订单「流程确认」（跨部门独立统计；引导师归摄影部；{mode_display}；缺任一部门签名不计业绩）",
        f"- **已记录月份**：{len(sorted_months)} 个月（共 {len(sorted_all_dates)} 天）",
        f"- **最后更新**：{latest_updated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ])

    for m_idx, month_key in enumerate(sorted_months):
        year_str, month_str = month_key.split("-")
        month_dates = sorted(months_grouped[month_key], reverse=True)
        month_days = {d: days_map[d] for d in month_dates}
        agg = _compute_month_aggregates(month_days)

        if m_idx > 0:
            lines.extend(["---", ""])

        lines.extend([
            f"## {year_str}年{int(month_str):02d}月",
            "",
            f"- **本月已记录天数**：{len(month_dates)} 天（选片后期共 {agg['order_count']} 笔，总收款 **{format_money(agg['raw_total'])} 元**）",
            f"- **本月摄影部累计业绩**：**{format_money(agg['photo_total'])} 元**｜**本月化妆部累计业绩**：**{format_money(agg['makeup_total'])} 元**",
            "",
            "### 本月摄影部累计汇总（含引导师）",
            "",
            "| 姓名 | 本月累计二销（元） |",
            "|---|---:|",
        ])
        if agg["photo_staff"]:
            for name, amt in agg["photo_staff"]:
                lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
        else:
            lines.append("| （暂无数据） | 0.00 |")
        lines.append(f"| **摄影部本月合计** | **{format_money(agg['photo_total'])}** |")

        lines.extend([
            "",
            "### 本月化妆部累计汇总",
            "",
            "| 姓名 | 本月累计二销（元） |",
            "|---|---:|",
        ])
        if agg["makeup_staff"]:
            for name, amt in agg["makeup_staff"]:
                lines.append(f"| {escape_md_cell(name)} | {format_money(amt)} |")
        else:
            lines.append("| （暂无数据） | 0.00 |")
        lines.append(f"| **化妆部本月合计** | **{format_money(agg['makeup_total'])}** |")

        lines.extend(["", "### 每日技术部二销明细", ""])
        for date_key in month_dates:
            _append_day_markdown(lines, date_key, days_map[date_key], heading_level="####")

    store_payload = {
        "mode": "single_file",
        "days": {k: days_map[k] for k in sorted_all_dates},
    }
    serialized = json.dumps(store_payload, ensure_ascii=False, indent=2)
    lines.extend([DATA_MARKER_START, serialized, DATA_MARKER_END, ""])
    return "\n".join(lines)


def write_days_to_single_report(day_summaries: list[dict[str, Any]], report_file: Path) -> Path:
    with report_file_lock(report_file):
        store = load_monthly_store(report_file)
        frontmatter = ""
        if report_file.is_file():
            frontmatter = extract_frontmatter(report_file.read_text(encoding="utf-8"))

        days_dict = store.setdefault("days", {})
        for summary in day_summaries:
            days_dict[summary["date"]] = summary

        title = report_file.stem or "技术部二销日业绩统计"
        rendered = render_combined_markdown(store, title=title, frontmatter=frontmatter)
        atomic_write_text(report_file, rendered)
    return report_file


def write_days_to_monthly_reports(day_summaries: list[dict[str, Any]], output_dir: Path) -> list[Path]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for summary in day_summaries:
        grouped[summary["date"][:7]].append(summary)

    output_dir.mkdir(parents=True, exist_ok=True)
    dir_lock_target = output_dir / ".monthly-reports"
    with report_file_lock(dir_lock_target):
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
        (
            f"选片后期收款：{day_summary['raw_erxiao_total']} 元（共 {day_summary['order_count']} 笔）"
            f"｜摄影部：{day_summary['photography_total']} 元｜化妆部：{day_summary['makeup_total']} 元"
        ),
        "",
        "【摄影部（含引导师）】",
    ]
    if day_summary.get("photography_staff"):
        for item in day_summary["photography_staff"]:
            lines.append(f"- {item['name']}：{item['amount']} 元")
    else:
        lines.append("- （无有效二销）0.00 元")

    lines.extend(["", "【化妆部】"])
    if day_summary.get("makeup_staff"):
        for item in day_summary["makeup_staff"]:
            lines.append(f"- {item['name']}：{item['amount']} 元")
    else:
        lines.append("- （无有效二销）0.00 元")

    unconfirmed = _collect_unconfirmed_orders(day_summary)
    if unconfirmed:
        lines.append("")
        lines.append(
            "未完整签名不计业绩："
            + "、".join(f"{u['order_no']}({u['amount']}元,{u.get('reason', '流程未确认')})" for u in unconfirmed)
        )

    lines.extend(["", f"已更新报表：{md_path}"])
    return "\n".join(lines)


def format_feishu_markdown(
    day_summary: dict[str, Any],
    month_days: dict[str, dict[str, Any]] | None = None,
    include_monthly_summary: bool = True,
) -> str:
    date_str = day_summary["date"]
    shop_name = day_summary.get("shop_name", "旗舰店")
    lines = [
        f"**【技术部二销日业绩】{date_str}（{shop_name}）**",
        f"当日选片后期收款：**{day_summary['raw_erxiao_total']} 元**（共 {day_summary['order_count']} 笔 · 跨部门独立统计）",
        "",
        f"**摄影部（含引导师）**：**{day_summary['photography_total']} 元**",
    ]
    p_list = day_summary.get("photography_staff", [])
    if p_list:
        for item in p_list:
            lines.append(f"- {item['name']}：{item['amount']} 元")
    else:
        lines.append("- （当日无有效二销）0.00 元")

    lines.extend(["", f"**化妆部**：**{day_summary['makeup_total']} 元**"])
    m_list = day_summary.get("makeup_staff", [])
    if m_list:
        for item in m_list:
            lines.append(f"- {item['name']}：{item['amount']} 元")
    else:
        lines.append("- （当日无有效二销）0.00 元")

    if include_monthly_summary and month_days:
        month_key = date_str[:7]
        year_str, month_str = month_key.split("-")
        agg = _compute_month_aggregates(month_days)
        lines.extend([
            "",
            f"**【{year_str}年{int(month_str):02d}月累计】已记录 {len(month_days)} 天**",
            f"**摄影部累计**：**{format_money(agg['photo_total'])} 元**",
        ])
        if agg["photo_staff"]:
            for name, amt in agg["photo_staff"]:
                lines.append(f"- {name}：{format_money(amt)} 元")
        else:
            lines.append("- （暂无数据）0.00 元")

        lines.extend(["", f"**化妆部累计**：**{format_money(agg['makeup_total'])} 元**"])
        if agg["makeup_staff"]:
            for name, amt in agg["makeup_staff"]:
                lines.append(f"- {name}：{format_money(amt)} 元")
        else:
            lines.append("- （暂无数据）0.00 元")

    return "\n".join(lines)


def build_feishu_idempotency_key(date_str: str, message_text: str, target_id: str = "") -> str:
    compact_date = date_str.replace("-", "")
    raw = f"{target_id}\n{message_text}" if target_id else message_text
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"erp-tech-erxiao-{compact_date}-{digest}"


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
    idempotency_key_override: str | None = None,
) -> dict[str, Any]:
    """Send message to all configured targets without aborting remaining targets on single-target timeout/failure."""
    targets = resolve_feishu_targets(notify_cfg)
    identity = str(notify_cfg.get("as", "bot")).strip() or "bot"
    if identity not in {"bot", "user"}:
        raise ValueError(f"不支持的飞书发送身份: {identity!r}，仅支持 'bot' 或 'user'。")

    cli_bin = resolve_lark_cli(str(notify_cfg.get("cli", "lark-cli")).strip() or "lark-cli")
    deliveries: list[dict[str, Any]] = []
    sent_count = 0
    failed_count = 0
    unknown_count = 0

    for target_type, target_val in targets:
        idem_key = (
            idempotency_key_override.strip()
            if idempotency_key_override and len(targets) == 1
            else build_feishu_idempotency_key(date_str, message_text, target_val)
        )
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

        try:
            proc = subprocess.run(
                cmd,
                input=message_text,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            unknown_count += 1
            deliveries.append(
                {
                    "ok": False,
                    "status": "unknown_timeout",
                    "dry_run": dry_run,
                    "idempotency_key": idem_key,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "error": "调用 lark-cli 超时（30s），远端投递状态未知，请使用相同 idempotency_key 核对或定向重试。",
                }
            )
            continue
        except OSError as exc:
            failed_count += 1
            deliveries.append(
                {
                    "ok": False,
                    "status": "failed",
                    "dry_run": dry_run,
                    "idempotency_key": idem_key,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "error": f"执行 lark-cli 异常：{exc}",
                }
            )
            continue

        if proc.returncode != 0:
            failed_count += 1
            detail = (proc.stderr or proc.stdout or "").strip()
            deliveries.append(
                {
                    "ok": False,
                    "status": "failed",
                    "dry_run": dry_run,
                    "idempotency_key": idem_key,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "error": f"退出码 {proc.returncode}：{detail}",
                }
            )
        else:
            sent_count += 1
            deliveries.append(
                {
                    "ok": True,
                    "status": "sent",
                    "dry_run": dry_run,
                    "idempotency_key": idem_key,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "stdout": proc.stdout.strip(),
                }
            )

    return {
        "ok": (failed_count == 0 and unknown_count == 0),
        "dry_run": dry_run,
        "total_targets": len(targets),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "unknown_count": unknown_count,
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


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.output_dir:
        cfg["output_dir"] = str(Path(args.output_dir).expanduser())
    if args.report_file:
        cfg["report_file"] = str(Path(args.report_file).expanduser())
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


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
            guide_names=cfg.get("guide_names", ["小七"]),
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
            out_obj = {"report_saved": True, "records": out_obj, "feishu_notify": notify_result}
        print(json.dumps(out_obj, ensure_ascii=False, indent=2))
    else:
        for idx, (summary, md_path) in enumerate(results):
            if idx > 0:
                print("\n---\n")
            print(format_day_brief(summary, md_path))
        if notify_result is not None:
            tag = "（预览 dry-run）" if notify_result["dry_run"] else ""
            if notify_result["ok"]:
                summary_targets = ", ".join(
                    f"{d['target_type']}={d['target']}" for d in notify_result["deliveries"]
                )
                print(f"\n已推送飞书通知{tag}（共 {notify_result['sent_count']} 个接收方）：{summary_targets}")
            else:
                print(
                    f"\n[警告] 报表已成功落盘，但飞书推送{tag}未全部成功"
                    f"（成功 {notify_result['sent_count']} / 失败 {notify_result['failed_count']} / 超时未知 {notify_result['unknown_count']}）：",
                    file=sys.stderr,
                )
                print(json.dumps(notify_result, ensure_ascii=False, indent=2), file=sys.stderr)
                return 1

    if notify_result is not None and not notify_result["ok"]:
        return 1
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
        idempotency_key_override=args.idempotency_key,
    )
    if args.dry_run:
        print("=== 飞书消息预览 ===")
        print(msg_text)
        print("====================")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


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
    parser = argparse.ArgumentParser(description="ERP 技术部二销日业绩月度汇总与 Markdown 报表工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("config", help="输出当前生效的外部配置")
    p_cfg.add_argument("--config", help="外部 JSON 配置文件路径")
    p_cfg.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_cfg.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_cfg.set_defaults(func=cmd_config)

    p_rec = sub.add_parser("record", help="解析 ERP 选片后期与流程确认 JSON 并更新 Markdown 报表")
    p_rec.add_argument("--input-json", help="输入 JSON 文件路径（省略时从 stdin 读取）")
    p_rec.add_argument("--config", help="外部 JSON 配置文件路径")
    p_rec.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_rec.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_rec.add_argument("--co-owner-mode", choices=["split", "full"], help="同部门多人分摊方式")
    p_rec.add_argument("--skip-date-verify", action="store_true", help="跳过报表标题日期校验（仅调试用）")
    notify_group = p_rec.add_mutually_exclusive_group()
    notify_group.add_argument("--notify", action="store_true", help="落盘后强制发送飞书通知")
    notify_group.add_argument("--no-notify", action="store_true", help="仅落盘，不发送飞书通知")
    p_rec.add_argument("--dry-run", action="store_true", help="飞书推送仅预览不实际发送")
    p_rec.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_rec.set_defaults(func=cmd_record)

    p_notify = sub.add_parser("notify", help="将已归档的某日及当月累计技术部二销发送到飞书")
    p_notify.add_argument("--date", help="指定发送日期（YYYY-MM-DD；单文件模式下省略则默认最新一天）")
    p_notify.add_argument("--config", help="外部 JSON 配置文件路径")
    p_notify.add_argument("--output-dir", help="覆盖输出目录（按月分文件模式）")
    p_notify.add_argument("--report-file", help="覆盖单文件汇总报表路径（所有月份合一）")
    p_notify.add_argument("--user-id", action="append", dest="user_ids", help="临时覆盖飞书接收用户 open_id（可重复指定多人）")
    p_notify.add_argument("--chat-id", action="append", dest="chat_ids", help="临时覆盖飞书接收群 chat_id（可重复指定多群）")
    p_notify.add_argument("--as", dest="as_identity", choices=["bot", "user"], help="发送身份（bot 或 user）")
    p_notify.add_argument("--idempotency-key", help="定向单目标重发时复用原 idempotency-key")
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
