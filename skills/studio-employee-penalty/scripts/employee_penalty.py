#!/usr/bin/env python3
"""员工扣款表（飞书多维表格）确定性读写与看板单人卡片裁切 CLI。"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from penalty_guard import check_crop, reserve_numbers, shared_number_dir
from png_card_cropper import crop_kanban_card, detect_kanban_columns, read_png, write_png

REQUIRED_SCOPES = ("base:record:read", "base:record:create", "base:record:update")
VALID_STATUSES = ("未扣款", "已扣款")
BIZ_TZ = dt.timezone(dt.timedelta(hours=8))
PAGE_LIMIT = 200
EXIT_SUBMITTED_UNVERIFIED = 3


def today_biz_date() -> str:
    return dt.datetime.now(BIZ_TZ).date().strftime("%Y-%m-%d")


def now_biz_stamp() -> str:
    return dt.datetime.now(BIZ_TZ).strftime("%Y%m%d-%H%M%S")


def resolve_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Documents" / "ChatGPT" / "StudioData"


def resolve_config_path(config_arg: Optional[str] = None) -> Path:
    if config_arg:
        return Path(config_arg).expanduser()
    return resolve_studio_data_dir() / "config" / "studio-employee-penalty.json"


def _find_repo_root(path: Path) -> Optional[Path]:
    """检测路径是否位于 studio-skills 代码仓内部（避免运行数据写进代码仓）。"""
    cur = path.resolve()
    candidates = [cur, *cur.parents]
    for parent in candidates:
        if (parent / "AGENTS.md").is_file() and (parent / "skills").is_dir():
            return parent
    return None


def assert_outside_repo(path: Path, label: str = "输出路径") -> Path:
    resolved = path.expanduser().resolve()
    repo_root = _find_repo_root(resolved)
    if repo_root is not None:
        raise ValueError(
            f"安全拦截：{label} ({resolved}) 位于代码仓库 ({repo_root}) 内，"
            "严禁将配置、回执或截图等运行数据写入代码仓"
        )
    return resolved


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(
            f"未找到配置文件: {config_path}。请参考 references/config.example.json 创建。"
        )
    return json.loads(config_path.read_text(encoding="utf-8"))


def save_config(config_path: Path, cfg: Dict[str, Any]) -> None:
    safe_path = assert_outside_repo(config_path, label="配置文件")
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = safe_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(safe_path)


@contextlib.contextmanager
def acquire_write_lock(lock_dir: Optional[Path] = None) -> Iterator[None]:
    """本机进程级互斥锁，防止多进程并发穿透防重校验。"""
    base_dir = lock_dir or (resolve_studio_data_dir() / "outputs" / "studio-employee-penalty")
    safe_dir = assert_outside_repo(base_dir, label="锁目录")
    safe_dir.mkdir(parents=True, exist_ok=True)
    lock_path = safe_dir / ".write.lock"

    try:
        import fcntl  # type: ignore
    except ImportError:
        fcntl = None  # Windows 回退原子创建锁文件

    if fcntl is not None:
        with open(lock_path, "a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    f"检测到另一个扣款写入进程正在运行（锁文件 {lock_path}），已中止以防重复写入"
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    else:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError as exc:
            raise RuntimeError(
                f"检测到另一个扣款写入进程正在运行（锁文件 {lock_path}），已中止以防重复写入"
            ) from exc
        try:
            os.close(fd)
            yield
        finally:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass


def run_lark_cli(args: Sequence[str]) -> Dict[str, Any]:
    cmd = ["lark-cli", *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout[:300]
        raise RuntimeError(f"lark-cli 执行失败 (exit={proc.returncode}): {detail}")
    if not stdout:
        raise RuntimeError("lark-cli 无输出")
    idx = stdout.find("{")
    if idx < 0:
        raise RuntimeError(f"lark-cli 返回非 JSON: {stdout[:300]}")
    try:
        payload = json.loads(stdout[idx:])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"lark-cli JSON 解析失败: {exc}") from exc
    if payload.get("ok") is False:
        err = payload.get("error", {})
        raise RuntimeError(f"lark-cli 返回错误: {err.get('message') or err}")
    return payload


def normalize_date(date_str: Optional[str]) -> str:
    """严格校验完整 YYYY-MM-DD 或 YYYY/MM/DD 日期，缺省取 Asia/Shanghai 当天。"""
    if date_str is None or str(date_str).strip() == "":
        return today_biz_date()
    cleaned = str(date_str).strip().replace("/", "-")
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", cleaned)
    if not m:
        raise ValueError(f"无效日期格式: {date_str!r}，请严格使用 YYYY-MM-DD")
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return dt.date(y, mo, d).strftime("%Y-%m-%d")


def parse_records_payload(
    payload: Dict[str, Any], row_offset: int = 0
) -> List[Dict[str, Any]]:
    """将 lark-cli base +record-list / +record-get 的列式响应转为结构化记录列表。"""
    data_obj = payload.get("data", {})
    fields = data_obj.get("fields") or []
    rows = data_obj.get("data") or []
    record_ids = data_obj.get("record_id_list") or []

    records: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows):
        raw_map = dict(zip(fields, row))
        users = raw_map.get("名字") or []
        user_obj = users[0] if isinstance(users, list) and users else {}
        date_val = raw_map.get("日期") or ""
        date_iso = str(date_val)[:10] if date_val else ""

        def _first_select(key: str) -> str:
            val = raw_map.get(key)
            if isinstance(val, list) and val:
                return str(val[0])
            return str(val or "")

        records.append(
            {
                "record_id": record_ids[idx] if idx < len(record_ids) else "",
                "row_index": row_offset + idx,
                "number": str(raw_map.get("扣款编号") or ""),
                "date": date_iso,
                "employee": str(user_obj.get("name") or ""),
                "open_id": str(user_obj.get("id") or ""),
                "department": _first_select("部门"),
                "role": _first_select("职务"),
                "amount": raw_map.get("罚款金额"),
                "reason": str(raw_map.get("扣款缘由") or ""),
                "status": _first_select("罚款状态"),
                "manager": _first_select("主管"),
                "issuer": _first_select("开单人"),
                "remark": str(raw_map.get("备注") or ""),
            }
        )
    return records


def fetch_all_records(
    cfg: Dict[str, Any],
    view_id: Optional[str] = None,
    page_limit: int = PAGE_LIMIT,
) -> List[Dict[str, Any]]:
    """按 has_more + next_offset 协议分页拉取全量记录，游标异常直接中止。"""
    all_records: List[Dict[str, Any]] = []
    offset = 0
    seen_offsets: Set[int] = set()

    while True:
        if offset in seen_offsets:
            raise RuntimeError(f"分页游标重复 (offset={offset})，中止读取以防数据不完整")
        seen_offsets.add(offset)

        cli_args = [
            "base",
            "+record-list",
            "--as",
            "user",
            "--base-token",
            cfg["base_token"],
            "--table-id",
            cfg["table_id"],
            "--limit",
            str(page_limit),
            "--offset",
            str(offset),
            "--json",
        ]
        if view_id:
            cli_args.extend(["--view-id", view_id])

        payload = run_lark_cli(cli_args)
        batch = parse_records_payload(payload, row_offset=len(all_records))
        all_records.extend(batch)

        data_obj = payload.get("data") or {}
        if not data_obj.get("has_more"):
            break

        next_offset = data_obj.get("next_offset")
        if next_offset is None or not isinstance(next_offset, int) or next_offset <= offset:
            raise RuntimeError(
                f"分页返回 has_more=true 但 next_offset={next_offset!r} 未前进 (当前 offset={offset})，"
                "已中止读取以防漏数据"
            )
        offset = next_offset

    return all_records


def fetch_records_by_ids(
    cfg: Dict[str, Any], record_ids: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    """使用 +record-get 按精确 record_id 读取记录，返回 record_id -> record 映射。"""
    clean_ids = [rid.strip() for rid in record_ids if rid and rid.strip()]
    if not clean_ids:
        return {}
    cli_args = [
        "base",
        "+record-get",
        "--as",
        "user",
        "--base-token",
        cfg["base_token"],
        "--table-id",
        cfg["table_id"],
        "--format",
        "json",
    ]
    for rid in clean_ids:
        cli_args.extend(["--record-id", rid])

    payload = run_lark_cli(cli_args)
    parsed = parse_records_payload(payload)
    return {r["record_id"]: r for r in parsed if r.get("record_id")}


def compute_kanban_positions(
    records: Sequence[Dict[str, Any]],
    kanban_columns: Sequence[str],
    preserve_view_order: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """计算每条记录在看板视图所属部门列中的位置。

    当 preserve_view_order=True 时（记录已通过 --view-id 拉取），严格沿用视图返回顺序；
    否则按部门分组 + 日期降序（空日期置底）+ 原表顺序计算。
    """
    col_map = {name: idx for idx, name in enumerate(kanban_columns)}
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        grouped.setdefault(rec.get("department", ""), []).append(rec)

    positions: Dict[str, Dict[str, Any]] = {}
    for dept, items in grouped.items():
        if preserve_view_order:
            ordered = list(items)
        else:
            ordered = sorted(
                items,
                key=lambda r: (
                    1 if r.get("date") else 0,
                    r.get("date") or "",
                    -int(r.get("row_index", 0)),
                ),
                reverse=True,
            )
        col_idx = col_map.get(dept, -1)
        for card_idx, rec in enumerate(ordered):
            rid = rec.get("record_id") or f"row_{rec.get('row_index', 0)}"
            positions[rid] = {
                "department": dept,
                "column_index": col_idx,
                "card_index": card_idx,
            }
    return positions


def extract_roster_from_records(
    records: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
    """按日期升序提取每位员工最新资料，同时检测同名不同 open_id 冲突。"""
    ordered = sorted(
        records, key=lambda r: (r.get("date") or "", int(r.get("row_index", 0)))
    )
    name_to_ids: Dict[str, Set[str]] = {}
    for rec in ordered:
        name = rec.get("employee", "").strip()
        open_id = rec.get("open_id", "").strip()
        if name and open_id:
            name_to_ids.setdefault(name, set()).add(open_id)

    conflicts = {
        name: sorted(ids) for name, ids in name_to_ids.items() if len(ids) > 1
    }

    roster: Dict[str, Dict[str, str]] = {}
    for rec in ordered:
        name = rec.get("employee", "").strip()
        open_id = rec.get("open_id", "").strip()
        if not name or not open_id or name in conflicts:
            continue
        roster[name] = {
            "open_id": open_id,
            "department": rec.get("department", ""),
            "role": rec.get("role", ""),
            "manager": rec.get("manager", ""),
        }
    return roster, conflicts


def _parse_positive_amount(amount_val: Any, employee: str, reason: str) -> float:
    if amount_val is None or str(amount_val).strip() == "":
        raise ValueError(f"员工 {employee}（{reason}）未提供罚款金额 amount，金额必须由用户明确提供")
    try:
        amount = float(amount_val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效罚款金额: {amount_val!r}") from exc
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError(f"罚款金额必须是有限正数，当前为 {amount_val!r}")
    return round(amount, 2)


def build_prepared_item(
    raw_item: Dict[str, Any],
    cfg: Dict[str, Any],
    existing_records: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """补全单条扣款记录、校验身份/金额/状态并按 (open_id, date) 执行防重检测。"""
    employee = str(raw_item.get("employee") or "").strip()
    if not employee:
        raise ValueError("缺少员工姓名 employee")

    reason = str(raw_item.get("reason") or "").strip()
    if not reason:
        raise ValueError(f"员工 {employee} 缺少扣款缘由 reason")

    date_iso = normalize_date(raw_item.get("date"))
    employees_cfg = cfg.get("employees") or {}
    emp_info = employees_cfg.get(employee) or {}

    roster_open_id = str(emp_info.get("open_id") or "").strip()
    explicit_open_id = str(raw_item.get("open_id") or "").strip()
    if explicit_open_id and roster_open_id and explicit_open_id != roster_open_id:
        raise ValueError(
            f"员工身份冲突：{employee} 在花名册中的 open_id 为 {roster_open_id}，"
            f"与输入 {explicit_open_id} 不一致，已拒绝以防扣错人"
        )
    open_id = explicit_open_id or roster_open_id

    department = str(raw_item.get("department") or emp_info.get("department") or "").strip()
    role = str(raw_item.get("role") or emp_info.get("role") or "").strip()
    manager = str(raw_item.get("manager") or emp_info.get("manager") or "").strip()

    # 新增罚款状态默认固定为「未扣款」，不从配置静默改写；显式值必须通过枚举校验
    raw_status = raw_item.get("status")
    status = "未扣款" if raw_status is None or str(raw_status).strip() == "" else str(raw_status).strip()
    if status not in VALID_STATUSES:
        raise ValueError(f"无效罚款状态 {status!r}，仅支持 {VALID_STATUSES}")

    defaults = cfg.get("defaults") or {}
    issuer = str(raw_item.get("issuer") or defaults.get("issuer") or "").strip()
    remark = str(raw_item.get("remark") or "").strip()
    amount = _parse_positive_amount(raw_item.get("amount"), employee, reason)

    missing_fields: List[str] = []
    if not open_id:
        missing_fields.append("open_id（未在花名册中找到该员工）")
    if not department:
        missing_fields.append("部门")
    if not role:
        missing_fields.append("职务")
    if not manager:
        missing_fields.append("主管")
    if not issuer:
        missing_fields.append("开单人（请在外部配置 defaults.issuer 中设置）")

    # 防重检测：优先按 (open_id, date) 精确匹配；缺 open_id 时退化为 (employee, date)
    duplicates: List[Dict[str, Any]] = []
    for rec in existing_records:
        same_person = (
            bool(open_id and rec.get("open_id") == open_id)
            or (not open_id and rec.get("employee") == employee)
        )
        if same_person and rec.get("date") == date_iso:
            dup_level = "exact" if rec.get("reason", "").strip() == reason else "same_day"
            duplicates.append(
                {
                    "level": dup_level,
                    "source": rec.get("_source", "remote"),
                    "record_id": rec.get("record_id", ""),
                    "date": rec.get("date"),
                    "reason": rec.get("reason"),
                    "amount": rec.get("amount"),
                }
            )

    record_payload: Dict[str, Any] = {
        "日期": f"{date_iso} 00:00",
        "名字": [{"id": open_id}] if open_id else [],
        "部门": [department] if department else [],
        "职务": [role] if role else [],
        "罚款金额": amount,
        "扣款缘由": reason,
        "罚款状态": [status],
        "主管": [manager] if manager else [],
        "开单人": [issuer] if issuer else [],
    }
    if remark:
        record_payload["备注"] = remark

    return {
        "employee": employee,
        "open_id": open_id,
        "date": date_iso,
        "department": department,
        "role": role,
        "manager": manager,
        "amount": amount,
        "reason": reason,
        "status": status,
        "issuer": issuer,
        "remark": remark,
        "missing_fields": missing_fields,
        "duplicates": duplicates,
        "record_payload": record_payload,
    }


def prepare_batch_items(
    raw_items: Sequence[Dict[str, Any]],
    cfg: Dict[str, Any],
    existing_records: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """逐条构造并执行线上 + 批次内部防重检测。"""
    seen: List[Dict[str, Any]] = list(existing_records)
    prepared: List[Dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        item = build_prepared_item(raw, cfg, seen)
        prepared.append(item)
        seen.append(
            {
                "_source": f"batch[{idx}]",
                "record_id": f"batch_item_{idx}",
                "open_id": item["open_id"],
                "employee": item["employee"],
                "date": item["date"],
                "reason": item["reason"],
                "amount": item["amount"],
            }
        )
    return prepared


def compute_plan_sha256(plan_body: Dict[str, Any]) -> str:
    canonical = json.dumps(plan_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def save_plan_file(plan: Dict[str, Any], plan_out: Optional[str] = None) -> Path:
    if plan_out:
        path = assert_outside_repo(Path(plan_out), label="确认计划文件")
    else:
        plans_dir = resolve_studio_data_dir() / "outputs" / "studio-employee-penalty" / "plans"
        safe_dir = assert_outside_repo(plans_dir, label="计划目录")
        path = safe_dir / f"plan_{now_biz_stamp()}_{plan['plan_sha256'][:8]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def persist_receipt(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def save_receipt(kind: str, data: Dict[str, Any]) -> Path:
    receipts_dir = resolve_studio_data_dir() / "outputs" / "studio-employee-penalty" / "receipts"
    safe_dir = assert_outside_repo(receipts_dir, label="回执目录")
    safe_dir.mkdir(parents=True, exist_ok=True)
    path = safe_dir / f"{kind}_{now_biz_stamp()}_{uuid.uuid4().hex}.json"
    persist_receipt(path, data)
    return path


def verify_created_record(expected: Dict[str, Any], actual: Optional[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """逐字段核验回读到的记录是否与提交内容一致。"""
    if not actual:
        return False, ["回读未找到该 record_id"]
    mismatches: List[str] = []
    if actual.get("number") != expected.get("number"):
        mismatches.append("扣款编号不一致")
    if actual.get("open_id") != expected.get("open_id"):
        mismatches.append(f"open_id 不一致: {actual.get('open_id')} != {expected.get('open_id')}")
    if actual.get("date") != expected.get("date"):
        mismatches.append(f"日期不一致: {actual.get('date')} != {expected.get('date')}")
    actual_amt = actual.get("amount")
    if actual_amt is None or abs(float(actual_amt) - float(expected["amount"])) > 1e-6:
        mismatches.append(f"金额不一致: {actual_amt} != {expected['amount']}")
    if (actual.get("reason") or "").strip() != expected.get("reason", "").strip():
        mismatches.append(f"缘由不一致: {actual.get('reason')} != {expected.get('reason')}")
    if actual.get("status") != expected.get("status"):
        mismatches.append(f"状态不一致: {actual.get('status')} != {expected.get('status')}")
    if actual.get("department") != expected.get("department"):
        mismatches.append(f"部门不一致: {actual.get('department')} != {expected.get('department')}")
    if actual.get("role") != expected.get("role"):
        mismatches.append(f"职务不一致: {actual.get('role')} != {expected.get('role')}")
    if actual.get("manager") != expected.get("manager"):
        mismatches.append(f"主管不一致: {actual.get('manager')} != {expected.get('manager')}")
    if actual.get("issuer") != expected.get("issuer"):
        mismatches.append(f"开单人不一致: {actual.get('issuer')} != {expected.get('issuer')}")
    return len(mismatches) == 0, mismatches


def kanban_view_url(cfg: Dict[str, Any]) -> str:
    wiki_url = cfg["wiki_url"].rstrip("/")
    table_id = cfg["table_id"]
    view_id = (cfg.get("views") or {}).get("kanban", "")
    if view_id:
        return f"{wiki_url}?table={table_id}&view={view_id}"
    return f"{wiki_url}?table={table_id}"


def sanitize_filename(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_") or "card"


def cmd_doctor(args: argparse.Namespace) -> int:
    config_path = resolve_config_path(args.config)
    config_ok = config_path.exists()
    cfg = load_config(config_path) if config_ok else {}

    auth_status = run_lark_cli(["auth", "status", "--json"])
    user_info = (auth_status.get("identities") or {}).get("user") or {}
    scopes = set((user_info.get("scope") or "").split())
    missing_scopes = [s for s in REQUIRED_SCOPES if s not in scopes]
    has_issuer = bool((cfg.get("defaults") or {}).get("issuer"))

    result = {
        "ok": config_ok and has_issuer and user_info.get("status") == "ready" and not missing_scopes,
        "config_path": str(config_path),
        "config_exists": config_ok,
        "has_default_issuer": has_issuer,
        "employee_count": len(cfg.get("employees") or {}),
        "user_status": user_info.get("status"),
        "user_name": user_info.get("userName"),
        "missing_scopes": missing_scopes,
        "kanban_url": kanban_view_url(cfg) if config_ok else "",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def cmd_sync_roster(args: argparse.Namespace) -> int:
    config_path = resolve_config_path(args.config)
    cfg = load_config(config_path)
    records = fetch_all_records(cfg)
    extracted, conflicts = extract_roster_from_records(records)

    if conflicts:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "检测到同名员工对应多个不同 open_id，已中止覆盖，请人工消歧后维护配置文件",
                    "conflicts": conflicts,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    merged = dict(cfg.get("employees") or {})
    added = [k for k in extracted if k not in merged]
    updated = [k for k in extracted if k in merged and merged[k] != extracted[k]]
    merged.update(extracted)

    if not args.dry_run:
        cfg["employees"] = merged
        save_config(config_path, cfg)

    print(
        json.dumps(
            {
                "ok": True,
                "dry_run": args.dry_run,
                "total_employees": len(merged),
                "added": added,
                "updated": updated,
                "config_path": str(config_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    kanban_vid = (cfg.get("views") or {}).get("kanban") or None
    records = fetch_all_records(cfg, view_id=kanban_vid)
    positions = compute_kanban_positions(
        records,
        cfg.get("kanban_columns") or [],
        preserve_view_order=bool(kanban_vid),
    )

    if args.number:
        if not re.fullmatch(r"[0-9]{4}", args.number) or args.number == "0000":
            raise ValueError("请提供 0001 至 9999 的四位扣款编号")
        all_rows = fetch_all_records(cfg) if kanban_vid else records
        records = [row for row in all_rows if row["number"] == args.number]
        if len(records) > 1:
            raise ValueError("扣款编号重复，请核对原始记录")
    filtered = []
    for rec in records:
        if args.employee and rec.get("employee") != args.employee:
            continue
        if args.department and rec.get("department") != args.department:
            continue
        if args.date and rec.get("date") != normalize_date(args.date):
            continue
        pos = positions.get(rec.get("record_id", ""), {})
        filtered.append({**rec, **pos})

    if not kanban_vid:
        filtered.sort(
            key=lambda r: (r.get("date") or "", int(r.get("row_index", 0))),
            reverse=True,
        )
    if args.limit and args.limit > 0:
        filtered = filtered[: args.limit]

    print(
        json.dumps(
            {
                "ok": True,
                "count": len(filtered),
                "kanban_url": kanban_view_url(cfg),
                "records": filtered,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _collect_raw_items(args: argparse.Namespace) -> List[Dict[str, Any]]:
    if args.items_json:
        raw = json.loads(args.items_json)
        if not isinstance(raw, list) or not raw:
            raise ValueError("--items-json 必须是非空 JSON 数组")
        return raw
    if args.items_file:
        raw = json.loads(Path(args.items_file).read_text(encoding="utf-8"))
        if not isinstance(raw, list) or not raw:
            raise ValueError("--items-file 必须包含非空 JSON 数组")
        return raw
    return [
        {
            "employee": args.employee,
            "reason": args.reason,
            "amount": args.amount,
            "date": args.date,
            "department": args.department,
            "role": args.role,
            "manager": args.manager,
            "status": args.status,
            "issuer": args.issuer,
            "remark": args.remark,
        }
    ]


def cmd_prepare(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    existing = fetch_all_records(cfg) if not args.offline else []
    raw_items = _collect_raw_items(args)
    prepared = prepare_batch_items(raw_items, cfg, existing)

    has_missing = any(p["missing_fields"] for p in prepared)
    has_exact_dup = any(
        any(d["level"] == "exact" for d in p["duplicates"]) for p in prepared
    )
    has_same_day = any(
        any(d["level"] == "same_day" for d in p["duplicates"]) for p in prepared
    )

    plan_body = {
        "base_token": cfg["base_token"],
        "table_id": cfg["table_id"],
        "items": prepared,
    }
    plan_sha256 = compute_plan_sha256(plan_body)
    plan_obj = {**plan_body, "plan_sha256": plan_sha256}

    plan_path_str = ""
    if not has_missing and not args.no_save_plan:
        plan_path_str = str(save_plan_file(plan_obj, plan_out=args.plan_out))

    print(
        json.dumps(
            {
                "ok": not has_missing,
                "has_missing_fields": has_missing,
                "has_exact_duplicates": has_exact_dup,
                "has_same_day_records": has_same_day,
                "count": len(prepared),
                "plan_sha256": plan_sha256,
                "plan_file": plan_path_str,
                "kanban_url": kanban_view_url(cfg),
                "items": prepared,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not has_missing else 2


def _load_and_verify_plan(plan_file: str, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    plan = json.loads(Path(plan_file).expanduser().read_text(encoding="utf-8"))
    saved_sha = plan.get("plan_sha256")
    plan_body = {
        "base_token": plan.get("base_token"),
        "table_id": plan.get("table_id"),
        "items": plan.get("items"),
    }
    if not saved_sha or compute_plan_sha256(plan_body) != saved_sha:
        raise ValueError("确认计划文件校验失败（plan_sha256 不匹配），请重新执行 prepare")
    if plan.get("base_token") != cfg.get("base_token") or plan.get("table_id") != cfg.get("table_id"):
        raise ValueError("确认计划文件的目标表标识与当前配置不一致，已中止写入")
    items = plan.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("确认计划文件 items 为空")
    return items


def _check_batch_duplicates(
    prepared: Sequence[Dict[str, Any]],
    existing_records: Sequence[Dict[str, Any]],
    allow_duplicate: bool,
    allow_same_day: bool,
) -> None:
    """在持锁后的最新线上快照上重新核对精确重复与同日追加。"""
    seen: List[Dict[str, Any]] = list(existing_records)
    exact_hits: List[str] = []
    same_day_hits: List[str] = []

    for idx, item in enumerate(prepared):
        open_id = item.get("open_id", "")
        employee = item.get("employee", "")
        date_iso = item.get("date", "")
        reason = item.get("reason", "").strip()
        for rec in seen:
            same_person = (
                bool(open_id and rec.get("open_id") == open_id)
                or (not open_id and rec.get("employee") == employee)
            )
            if same_person and rec.get("date") == date_iso:
                if (rec.get("reason") or "").strip() == reason:
                    exact_hits.append(f"{employee}({date_iso} {reason})")
                else:
                    same_day_hits.append(f"{employee}({date_iso} 已有:{rec.get('reason')})")
        seen.append(
            {
                "open_id": open_id,
                "employee": employee,
                "date": date_iso,
                "reason": reason,
                "record_id": f"batch_{idx}",
            }
        )

    if exact_hits and not allow_duplicate:
        raise ValueError(
            "检测到同人同日同缘由重复记录（如确认需重复写入请加 --allow-duplicate）: "
            + ", ".join(exact_hits)
        )
    if same_day_hits and not allow_same_day:
        raise ValueError(
            "检测到同人同日已有其他扣款记录（如确认需同日追加请加 --allow-same-day）: "
            + ", ".join(same_day_hits)
        )


def _extract_created_ids(create_res: Dict[str, Any]) -> List[str]:
    created_data = create_res.get("data") or {}
    if isinstance(created_data.get("record_id_list"), list):
        return [str(x).strip() for x in created_data["record_id_list"] if str(x).strip()]
    if isinstance(created_data.get("record_ids"), list):
        return [str(x).strip() for x in created_data["record_ids"] if str(x).strip()]
    created_records = created_data.get("records") or created_data.get("create_records") or []
    return [
        str(r.get("record_id") or r.get("id") or "").strip()
        for r in created_records
        if isinstance(r, dict) and str(r.get("record_id") or r.get("id") or "").strip()
    ]


def next_penalty_numbers(records: Sequence[Dict[str, Any]], count: int) -> List[str]:
    used = set()
    for record in records:
        number = record.get("number")
        if not number:
            continue  # 历史记录允许留空
        if not re.fullmatch(r"[0-9]{4}", number) or number == "0000" or number in used:
            raise ValueError(f"扣款编号格式错误或重复，请先核对：{number}")
        used.add(number)
    highest = int(max(used, default="0000"))
    if highest + count > 9999:
        raise ValueError("四位扣款编号已不足，本批未写入")
    return [f"{value:04d}" for value in range(highest + 1, highest + count + 1)]


def cmd_add(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))

    if args.apply and not args.dry_run and not args.plan_file:
        raise ValueError("正式写入需要 prepare 确认后的 --plan-file")
    with acquire_write_lock():
        existing = fetch_all_records(cfg)
        if args.plan_file:
            prepared = _load_and_verify_plan(args.plan_file, cfg)
        else:
            raw_items = _collect_raw_items(args)
            prepared = prepare_batch_items(raw_items, cfg, existing)

        missing = [p for p in prepared if p.get("missing_fields")]
        if missing:
            raise ValueError(
                "存在缺失必填信息，无法写入: "
                + "; ".join(f"{p['employee']}: {p['missing_fields']}" for p in missing)
            )

        _check_batch_duplicates(
            prepared,
            existing,
            allow_duplicate=args.allow_duplicate,
            allow_same_day=args.allow_same_day,
        )

        plan_key = compute_plan_sha256(
            {"base_token": cfg["base_token"], "table_id": cfg["table_id"], "items": prepared}
        )
        for item, number in zip(prepared, next_penalty_numbers(existing, len(prepared))):
            item["number"] = number
            item["record_payload"]["扣款编号"] = number
        batch_body = {"create_records": [p["record_payload"] for p in prepared]}
        if not args.apply or args.dry_run:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "message": "默认预览模式，未执行写入；确认无误后请加 --apply 执行",
                        "kanban_url": kanban_view_url(cfg),
                        "payload": batch_body,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        numbers = [item["number"] for item in prepared]
        directory = shared_number_dir(cfg)
        journal = {
            "state": "prepared", "plan_sha256": plan_key, "numbers": numbers,
            "items": prepared, "record_ids": [],
        }
        receipt_path = save_receipt("add", journal)
        reserve_numbers(directory, existing, numbers, plan_key)
        journal["state"] = "submission_unknown"
        persist_receipt(receipt_path, journal)
        try:
            create_res = run_lark_cli(
                [
                    "base",
                    "+record-batch-create",
                    "--as",
                    "user",
                    "--base-token",
                    cfg["base_token"],
                    "--table-id",
                    cfg["table_id"],
                    "--json",
                    json.dumps(batch_body, ensure_ascii=False),
                ]
            )
            created_ids = _extract_created_ids(create_res)
            journal.update(state="submitted_unverified", record_ids=created_ids)
            persist_receipt(receipt_path, journal)

            # 使用 +record-get 按精确 ID 回读核验，绝不回退匹配旧记录
            fetched_by_id: Dict[str, Dict[str, Any]] = {}
            if len(created_ids) == len(prepared):
                for attempt in range(4):
                    if attempt > 0:
                        time.sleep(1.0)
                    fetched_by_id = fetch_records_by_ids(cfg, created_ids)
                    if all(rid in fetched_by_id for rid in created_ids):
                        break

            kanban_vid = (cfg.get("views") or {}).get("kanban") or None
            kanban_records = fetch_all_records(cfg, view_id=kanban_vid)
            positions = compute_kanban_positions(
                kanban_records,
                cfg.get("kanban_columns") or [],
                preserve_view_order=bool(kanban_vid),
            )

        except Exception:
            print(json.dumps({"ok": False, "state": journal["state"], "receipt_file": str(receipt_path),
                              "record_ids": journal["record_ids"], "numbers": numbers,
                              "error": "提交或回读中断，请按回执核对，禁止重跑创建"}, ensure_ascii=False))
            return EXIT_SUBMITTED_UNVERIFIED

        targets: List[Dict[str, Any]] = []
        for idx, item in enumerate(prepared):
            rid = created_ids[idx] if idx < len(created_ids) else ""
            actual = fetched_by_id.get(rid) if rid else None
            verified, mismatches = (
                verify_created_record(item, actual)
                if rid
                else (False, ["创建响应未返回精确 record_id，已标记待人工核验（严禁重跑 add）"])
            )
            pos = positions.get(
                rid, {"department": item["department"], "column_index": -1, "card_index": -1}
            )
            targets.append(
                {
                    "record_id": rid,
                    "number": item["number"],
                    "verified": verified,
                    "mismatches": mismatches,
                    "employee": item["employee"],
                    "open_id": item["open_id"],
                    "date": item["date"],
                    "department": item["department"],
                    "amount": item["amount"],
                    "reason": item["reason"],
                    "status": item["status"],
                    "column_index": pos["column_index"],
                    "card_index": pos["card_index"],
                }
            )

        all_verified = len(targets) == len(prepared) and all(t["verified"] for t in targets)
        result = {
            "ok": all_verified,
            "state": "verified" if all_verified else "submitted_unverified",
            "created_count": len(targets),
            "kanban_url": kanban_view_url(cfg),
            "targets": targets,
        }
        persist_receipt(receipt_path, {**journal, **result})
        result["receipt_file"] = str(receipt_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if all_verified else EXIT_SUBMITTED_UNVERIFIED


def _normalize_record_ids(raw_ids: Optional[Sequence[str]]) -> List[str]:
    """严格规范化 record_id 列表：拒绝任何空字符串或纯空白 ID。"""
    if not raw_ids:
        return []
    cleaned: List[str] = []
    for raw in raw_ids:
        val = str(raw).strip() if raw is not None else ""
        if not val:
            raise ValueError("检测到空或纯空白 --record-id，已中止以防取消筛选导致批量误改")
        if val not in cleaned:
            cleaned.append(val)
    return cleaned


def filter_records_for_status_update(
    records: Sequence[Dict[str, Any]],
    record_ids: Sequence[str] = (),
    employee: Optional[str] = None,
    date_str: Optional[str] = None,
    reason_query: Optional[str] = None,
    from_status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按 record_id 或员工/日期/缘由/原状态筛选待更新状态的扣款记录。"""
    clean_ids = _normalize_record_ids(record_ids)
    id_set = set(clean_ids)
    target_date = normalize_date(date_str) if date_str else None
    matched: List[Dict[str, Any]] = []
    for rec in records:
        if id_set and rec.get("record_id") not in id_set:
            continue
        if employee and rec.get("employee") != employee.strip():
            continue
        if target_date and rec.get("date") != target_date:
            continue
        if reason_query and reason_query.strip() not in (rec.get("reason") or ""):
            continue
        if from_status and rec.get("status") != from_status.strip():
            continue
        matched.append(rec)
    matched.sort(
        key=lambda r: (r.get("date") or "", int(r.get("row_index", 0))),
        reverse=True,
    )
    return matched


def build_status_update_payload(
    record_ids: Sequence[str], new_status: str
) -> Dict[str, Any]:
    if new_status not in VALID_STATUSES:
        raise ValueError(f"无效罚款状态 {new_status!r}，仅支持 {VALID_STATUSES}")
    clean_ids = _normalize_record_ids(record_ids)
    if not clean_ids:
        raise ValueError("未指定任何待更新的 record_id")
    return {
        "update_records": {rid: {"罚款状态": [new_status]} for rid in clean_ids}
    }


def cmd_update_status(args: argparse.Namespace) -> int:
    if args.status not in VALID_STATUSES:
        raise ValueError(f"无效罚款状态 {args.status!r}，仅支持 {VALID_STATUSES}")

    clean_ids = _normalize_record_ids(args.record_id)
    if not clean_ids and not args.employee:
        raise ValueError("请至少提供 --record-id 或 --employee 以定位目标记录")

    cfg = load_config(resolve_config_path(args.config))

    # 预览模式：允许按人名/日期/缘由筛选，不修改任何线上数据
    if not args.apply:
        records = fetch_all_records(cfg)
        from_status = args.from_status
        if from_status is None and not clean_ids:
            from_status = "未扣款" if args.status == "已扣款" else "已扣款"
        matched = filter_records_for_status_update(
            records,
            record_ids=clean_ids,
            employee=args.employee,
            date_str=args.date,
            reason_query=args.reason,
            from_status=from_status,
        )
        if not matched:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "未找到匹配的扣款记录",
                        "matched_count": 0,
                        "records": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

        target_ids = [r["record_id"] for r in matched]
        payload = build_status_update_payload(target_ids, args.status)
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "target_status": args.status,
                    "matched_count": len(matched),
                    "records": matched,
                    "payload": payload,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # 执行模式（--apply）：强制必须提供预览后明确确认的精确 --record-id 集合
    if not clean_ids:
        raise ValueError(
            "安全拦截：--apply 执行状态更新必须提供明确确认的精确 --record-id，"
            "禁止仅凭姓名/日期现场重筛后直接写入"
        )
    if len(clean_ids) > 1 and not args.allow_batch:
        raise ValueError(
            f"检测到批量更新 {len(clean_ids)} 条记录，请经用户明确确认后加 --allow-batch 执行"
        )

    with acquire_write_lock():
        current_by_id = fetch_records_by_ids(cfg, clean_ids)
        missing_ids = [rid for rid in clean_ids if rid not in current_by_id]
        if missing_ids:
            raise ValueError(f"指定的 record_id 在线上不存在，已中止整批更新: {missing_ids}")

        expected_from = args.from_status or ("未扣款" if args.status == "已扣款" else "已扣款")
        status_conflicts = [
            f"{rid}(当前:{current_by_id[rid].get('status')})"
            for rid in clean_ids
            if current_by_id[rid].get("status") != expected_from
        ]
        if status_conflicts:
            raise ValueError(
                f"以下记录当前状态不是预期的 {expected_from!r}，已中止整批更新: {status_conflicts}"
            )

        payload = build_status_update_payload(clean_ids, args.status)
        run_lark_cli(
            [
                "base",
                "+record-batch-update",
                "--as",
                "user",
                "--base-token",
                cfg["base_token"],
                "--table-id",
                cfg["table_id"],
                "--json",
                json.dumps(payload, ensure_ascii=False),
            ]
        )

        # 使用 +record-get 精确回读核验（最多重试 3 次）
        refreshed: Dict[str, Dict[str, Any]] = {}
        for attempt in range(3):
            if attempt > 0:
                time.sleep(1.0)
            refreshed = fetch_records_by_ids(cfg, clean_ids)
            if all(
                rid in refreshed and refreshed[rid].get("status") == args.status
                for rid in clean_ids
            ):
                break

        verified_records: List[Dict[str, Any]] = []
        for rid in clean_ids:
            cur = refreshed.get(rid)
            verified_records.append(
                {
                    "record_id": rid,
                    "verified": bool(cur and cur.get("status") == args.status),
                    "employee": cur.get("employee") if cur else "",
                    "date": cur.get("date") if cur else "",
                    "amount": cur.get("amount") if cur else None,
                    "reason": cur.get("reason") if cur else "",
                    "status": cur.get("status") if cur else "",
                }
            )

        all_ok = all(r["verified"] for r in verified_records)
        result = {
            "ok": all_ok,
            "state": "verified" if all_ok else "submitted_unverified",
            "updated_count": len(verified_records),
            "target_status": args.status,
            "records": verified_records,
        }
        receipt_path = save_receipt("update_status", result)
        result["receipt_file"] = str(receipt_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if all_ok else EXIT_SUBMITTED_UNVERIFIED


def cmd_crop_cards(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    kanban_columns = cfg.get("kanban_columns") or []
    col_map = {name: idx for idx, name in enumerate(kanban_columns)}

    if args.targets_json:
        targets = json.loads(args.targets_json)
    elif args.targets_file:
        targets = json.loads(Path(args.targets_file).read_text(encoding="utf-8"))
    else:
        targets = [
            {
                "employee": args.employee,
                "department": args.department,
                "card_index": args.card_index,
                "date": normalize_date(args.date) if args.date else None,
                "record_id": args.record_id or "",
            }
        ]

    records = fetch_all_records(cfg)
    by_id = {r["record_id"]: r for r in records if r.get("record_id")}
    img = read_png(args.screenshot)
    cols = detect_kanban_columns(img)
    expected_cols = len(kanban_columns) if kanban_columns and not args.skip_column_count_check else None

    out_dir = (
        Path(args.output_dir).expanduser()
        if args.output_dir
        else resolve_studio_data_dir()
        / "outputs"
        / "studio-employee-penalty"
        / today_biz_date()
    )
    safe_out_dir = assert_outside_repo(out_dir, label="卡片输出目录")
    safe_out_dir.mkdir(parents=True, exist_ok=True)

    outputs: List[Dict[str, Any]] = []
    for idx, t in enumerate(targets):
        actual = by_id.get(t.get("record_id"))
        if not actual:
            raise ValueError("裁切必须提供真实且可回查的 record_id")
        for key in ("employee", "department", "date", "number"):
            if t.get(key) and t[key] != actual.get(key):
                raise ValueError(f"目标与线上记录的 {key} 不一致")
        t = {**t, **actual}
        dept = str(t.get("department") or "")
        col_idx = t.get("column_index")
        if col_idx is None or int(col_idx) < 0:
            if dept not in col_map:
                raise ValueError(f"未知部门 {dept!r}，无法映射到看板列 {kanban_columns}")
            col_idx = col_map[dept]
        else:
            col_idx = int(col_idx)

        card_idx = int(t.get("card_index", 0))
        emp = sanitize_filename(str(t.get("employee") or f"emp{idx + 1}"))
        date_tag = sanitize_filename(str(t.get("date") or today_biz_date()))
        dept_tag = sanitize_filename(dept or f"col{col_idx}")
        rid_tag = sanitize_filename(str(t.get("record_id") or f"idx{idx + 1}"))
        filename = f"{date_tag}_{rid_tag}_{emp}_{dept_tag}.png"
        out_path = safe_out_dir / filename

        card_img = crop_kanban_card(
            img,
            column_index=col_idx,
            card_index=card_idx,
            columns=cols,
            expected_column_count=expected_cols,
            reject_truncated=True,
        )
        fields = ("employee", "department", "date", "amount", "reason")
        ambiguous = any(r["record_id"] != actual["record_id"] and
                        all(r.get(key) == actual.get(key) for key in fields) for r in records)
        check_crop(img, cols[col_idx], card_idx, actual, ambiguous)
        write_png(card_img, out_path)
        outputs.append(
            {
                "employee": t.get("employee"),
                "department": dept,
                "card_index": card_idx,
                "record_id": t.get("record_id", ""),
                "path": str(out_path),
                "width": card_img.width,
                "height": card_img.height,
                "visual_verify_required": True,
            }
        )

    print(
        json.dumps(
            {
                "ok": True,
                "detected_columns": len(cols),
                "output_dir": str(safe_out_dir),
                "cards": outputs,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="飞书员工扣款表读写与看板单人卡片裁切 CLI")
    parser.add_argument("--config", help="配置文件路径（默认读取 StudioData/config/studio-employee-penalty.json）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查 lark-cli 授权与本地配置")
    p_doc.set_defaults(func=cmd_doctor)

    p_sync = sub.add_parser("sync-roster", help="从线上扣款表同步最新员工花名册")
    p_sync.add_argument("--dry-run", action="store_true", help="仅预览变更不写入配置")
    p_sync.set_defaults(func=cmd_sync_roster)

    p_list = sub.add_parser("list", help="查询扣款记录并计算看板卡片位置")
    p_list.add_argument("--number", help="按四位扣款编号精确查询")
    p_list.add_argument("--employee", help="按姓名过滤")
    p_list.add_argument("--department", help="按部门过滤")
    p_list.add_argument("--date", help="按日期过滤 (YYYY-MM-DD)")
    p_list.add_argument("--limit", type=int, default=20, help="最多返回条数")
    p_list.set_defaults(func=cmd_list)

    def _add_item_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--items-json", help="批量记录 JSON 数组字符串")
        p.add_argument("--items-file", help="批量记录 JSON 数组文件路径")
        p.add_argument("--employee", help="员工姓名")
        p.add_argument("--reason", help="扣款缘由")
        p.add_argument("--amount", type=float, help="罚款金额（元，必须明确提供）")
        p.add_argument("--date", help="日期 (YYYY-MM-DD，默认 Asia/Shanghai 今天)")
        p.add_argument("--department", help="部门（可省略，默认按花名册自动补全）")
        p.add_argument("--role", help="职务（可省略，默认按花名册自动补全）")
        p.add_argument("--manager", help="主管（可省略，默认按花名册自动补全）")
        p.add_argument("--status", choices=VALID_STATUSES, help="罚款状态（默认固定为 未扣款）")
        p.add_argument("--issuer", help="开单人（可省略，默认取外部配置 defaults.issuer）")
        p.add_argument("--remark", help="备注（可选）")

    p_prep = sub.add_parser("prepare", help="补全字段、防重预检并生成不可变确认计划文件（不写入）")
    _add_item_flags(p_prep)
    p_prep.add_argument("--offline", action="store_true", help="跳过线上防重查询（仅离线测试用）")
    p_prep.add_argument("--plan-out", help="自定义确认计划文件保存路径（须在代码仓外）")
    p_prep.add_argument("--no-save-plan", action="store_true", help="不落盘计划文件")
    p_prep.set_defaults(func=cmd_prepare)

    p_add = sub.add_parser("add", help="预览或写入扣款记录（默认预览，加 --apply 才执行写入并回读核验）")
    _add_item_flags(p_add)
    p_add.add_argument("--plan-file", help="prepare 生成的不可变确认计划文件路径（推荐）")
    p_add.add_argument("--apply", action="store_true", help="真正执行写入并按精确 record_id 回读核验")
    p_add.add_argument("--dry-run", action="store_true", help="强制仅预览不写入")
    p_add.add_argument("--allow-duplicate", action="store_true", help="允许写入同人同日同缘由重复记录")
    p_add.add_argument("--allow-same-day", action="store_true", help="允许同人同日追加不同缘由的新扣款")
    p_add.set_defaults(func=cmd_add)

    p_upd = sub.add_parser("update-status", help="预览或更新已有记录的罚款状态（--apply 必须传精确 --record-id）")
    p_upd.add_argument("--record-id", action="append", help="指定 record_id（可重复传多个，禁止空白）")
    p_upd.add_argument("--employee", help="按员工姓名筛选（仅预览模式）")
    p_upd.add_argument("--date", help="按日期筛选 (YYYY-MM-DD，仅预览模式)")
    p_upd.add_argument("--reason", help="按扣款缘由关键词筛选（仅预览模式）")
    p_upd.add_argument("--from-status", choices=VALID_STATUSES, help="期望的原罚款状态")
    p_upd.add_argument("--status", required=True, choices=VALID_STATUSES, help="目标罚款状态（已扣款 / 未扣款）")
    p_upd.add_argument("--apply", action="store_true", help="真正执行更新并精确回读核验")
    p_upd.add_argument("--allow-batch", action="store_true", help="允许一次更新多条 record_id")
    p_upd.set_defaults(func=cmd_update_status)

    p_crop = sub.add_parser("crop-cards", help="从看板视图整页截图中逐人裁切单张卡片 PNG")
    p_crop.add_argument("--screenshot", required=True, help="整页看板 PNG 路径")
    p_crop.add_argument("--targets-json", help="目标卡片 JSON 数组（含 department, card_index, employee, date, record_id）")
    p_crop.add_argument("--targets-file", help="目标卡片 JSON 文件路径")
    p_crop.add_argument("--department", help="单张裁切时的部门名")
    p_crop.add_argument("--card-index", type=int, default=0, help="单张裁切时在部门列中的 0-based 序号")
    p_crop.add_argument("--employee", help="单张裁切时的员工姓名")
    p_crop.add_argument("--date", help="单张裁切时的日期")
    p_crop.add_argument("--record-id", help="目标记录 record_id（用于防止覆盖）")
    p_crop.add_argument("--output-dir", help="输出目录（须在代码仓外）")
    p_crop.add_argument("--skip-column-count-check", action="store_true", help="跳过可见列数一致性检查（慎用）")
    p_crop.set_defaults(func=cmd_crop_cards)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
