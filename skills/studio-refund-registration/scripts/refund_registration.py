#!/usr/bin/env python3
"""客服退款登记的表头读取、校验、查重和确认后新增。"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from decimal import Decimal, DecimalException
from pathlib import Path


TABLE_NAME = "04退款提成冲回表"
CHINA_TIME = dt.timezone(dt.timedelta(hours=8))
SUPPORTED_TYPES = {1, 2, 3, 4, 5, 7, 11, 13}
READ_ONLY_TYPES = {19, 20, 1001, 1002, 1003, 1004, 1005}
POLICY_KEYS = ("required_field_ids", "amount_field_ids", "today_field_ids", "unique_field_ids")


class RefundError(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(json_text(value).encode("utf-8")).hexdigest()


def config_path(override):
    if override:
        return Path(override).expanduser()
    default = Path.home() / "Documents" / "ChatGPT" / "StudioData"
    directory = Path(os.environ.get("STUDIO_DATA_DIR") or default).expanduser()
    return directory / "config" / "studio-refund-registration.json"


def run_lark(args, body=None):
    command = ["lark-cli", *args, "--as", "user", "--format", "json"]
    result = subprocess.run(
        command, capture_output=True, encoding="utf-8",
        input=json_text(body) if body is not None else None, timeout=45,
    )
    for raw in (result.stdout, result.stderr):
        try:
            payload = json.loads(raw, parse_float=Decimal)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        error = payload.get("error") or payload
        if payload.get("ok") is False or payload.get("code", 0) != 0:
            raise RefundError(
                "飞书接口调用失败",
                code=error.get("code"), msg=error.get("msg", error.get("message")),
            )
        if result.returncode == 0 and isinstance(payload.get("data"), dict):
            return payload["data"]
    raise RefundError("lark-cli 未返回有效的接口响应", exit_code=result.returncode)


def lark_request(method, path, params=None, body=None):
    args = ["api", method, path]
    if params is not None:
        args.extend(["--params", json_text(params)])
    if body is not None:
        args.extend(["--data", "-"])
    return run_lark(args, body)


def api_items(method, path, params=None, body=None):
    query = dict(params or {}, page_size=100)
    seen = set()
    while True:
        page = lark_request(method, path, query, body)
        items = page.get("items")
        has_more = page.get("has_more")
        if not isinstance(items, list) or type(has_more) is not bool:
            raise RefundError("飞书分页响应缺少 items 或 has_more")
        yield from items
        if not has_more:
            return
        token = page.get("page_token")
        if not isinstance(token, str) or not token or token in seen:
            raise RefundError("飞书分页响应缺少有效的新页标记")
        seen.add(token)
        query["page_token"] = token


def table_path(config):
    base = config.get("base_token")
    table = config.get("table_id")
    if not isinstance(base, str) or not re.fullmatch(r"[A-Za-z0-9]+", base):
        raise RefundError("请在外部配置填写有效的 base_token")
    if not isinstance(table, str) or not re.fullmatch(r"tbl[A-Za-z0-9]+", table):
        raise RefundError("请在外部配置填写有效的 table_id")
    tables_path = f"/open-apis/bitable/v1/apps/{base}/tables"
    if not any(t.get("table_id") == table and t.get("name") == TABLE_NAME
               for t in api_items("GET", tables_path)):
        raise RefundError(f"配置指向的表无法核验为「{TABLE_NAME}」")
    return f"{tables_path}/{table}"


def advanced_permissions(path):
    data = lark_request("GET", path.rsplit("/tables/", 1)[0])
    enabled = (data.get("app") or {}).get("is_advanced")
    if type(enabled) is not bool:
        raise RefundError("飞书未返回有效的高级权限状态，无法核实查重可见范围")
    return enabled


def require_full_visibility(path):
    if advanced_permissions(path):
        raise RefundError("目标多维表格已开启高级权限，当前流程无法核实全表可见性，已停止登记")


def read_schema(path):
    fields = {}
    names = set()
    for item in api_items("GET", f"{path}/fields"):
        field_id = item["field_id"]
        name = item["field_name"]
        kind = item["type"]
        ui_type = item.get("ui_type")
        if kind in READ_ONLY_TYPES or ui_type == "Button":
            continue
        if field_id in fields or name in names:
            raise RefundError("飞书表头包含重复的字段 ID 或字段名")
        names.add(name)
        prop = item.get("property") or {}
        field = {
            "name": name, "type": kind, "ui_type": ui_type,
            "supported": kind in SUPPORTED_TYPES,
            "required": item.get("required") is True or prop.get("required") is True,
            "unique": item.get("unique") is True or prop.get("unique") is True,
        }
        if kind in {3, 4}:
            field["options"] = [option["name"] for option in prop.get("options") or []]
        if kind == 2:
            formatter = prop.get("formatter")
            pattern = re.fullmatch(r"(?:0|#,##0)(?:\.(0+))?", formatter or "")
            field["decimal_places"] = len(pattern.group(1) or "") if pattern else None
        if kind == 11:
            field["multiple"] = prop.get("multiple") is True
            field["mapping"] = {"user_id_type": "open_id", "example": [{"id": "ou_example"}]}
        fields[field_id] = field
    if not fields:
        raise RefundError("目标表没有可登记的字段")
    return fields


def business_rules(config, schema):
    rules = config.get("field_rules")
    if not isinstance(rules, dict):
        raise RefundError("请根据 schema 在外部配置补齐 field_rules")
    policy = {}
    for key in POLICY_KEYS:
        value = rules.get(key)
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            raise RefundError(f"请在外部配置核对并填写 field_rules.{key}")
        policy[key] = set(value)
    policy["required_field_ids"].update(k for k, f in schema.items() if f["required"])
    policy["unique_field_ids"].update(k for k, f in schema.items() if f["unique"])
    if len(policy["unique_field_ids"]) > 1:
        raise RefundError("只支持一个稳定的退款唯一标识，请核对字段规则和表头")
    allowed = (SUPPORTED_TYPES, {2}, {5}, {1, 2})
    for key, types in zip(POLICY_KEYS, allowed):
        for field_id in sorted(policy[key]):
            if field_id not in schema or schema[field_id]["type"] not in types:
                raise RefundError(f"字段规则 {key} 与当前表头不符", field_id=field_id)
    if not policy["amount_field_ids"]:
        raise RefundError("请根据表头配置至少一个必须明确的金额字段")
    for field_id in sorted(policy["amount_field_ids"]):
        if schema[field_id]["decimal_places"] is None:
            raise RefundError("无法从飞书表头识别金额精度", field_id=field_id)
    return {key: sorted(value) for key, value in policy.items()}


def normalize_number(value, decimal_places):
    if type(value) not in {int, float, Decimal}:
        raise ValueError("请提供明确的 JSON 数值")
    exact = value if isinstance(value, Decimal) else Decimal(str(value))
    if not exact.is_finite() or exact.copy_abs() > 2**53 - 1:
        raise ValueError("请提供明确且可精确区分的数值")
    if exact == exact.to_integral_value():
        return int(exact)
    if decimal_places is not None:
        # 直接检查十进制系数，避免 Decimal 上下文先舍入输入。
        parts = exact.as_tuple()
        digits = bytes(parts.digits)
        trailing_zeros = len(digits) - len(digits.rstrip(b"\0"))
        if -parts.exponent - trailing_zeros > decimal_places:
            raise ValueError(f"金额最多支持 {decimal_places} 位小数，请确认实际金额")
    wire_value = float(exact)
    if Decimal(str(wire_value)) != exact:
        raise ValueError("该数值无法原样提交，请核对精度")
    return wire_value


def normalize(field, value, unique=False, amount=False):
    kind = field["type"]
    if kind in {1, 13} and isinstance(value, str) and value.strip():
        return value.strip()
    if kind == 2:
        if unique:
            if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value):
                value = int(value)
            if type(value) is int and 0 < value <= 2**53 - 1:
                return value
            raise ValueError("数字标识须为能精确保存的正整数，不能有前导零")
        return normalize_number(value, field["decimal_places"] if amount else None)
    if kind == 3 and isinstance(value, str) and value in field["options"]:
        return value
    if kind == 4 and isinstance(value, list) and value and all(
        isinstance(item, str) and item in field["options"] for item in value
    ):
        return list(dict.fromkeys(value))
    if kind in {3, 4}:
        raise ValueError("请选择与表内选项完全一致的值" if kind == 3 else "请提供由表内选项组成的数组")
    if kind == 5:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            day = dt.date.fromisoformat(value)
            value = int(dt.datetime.combine(day, dt.time(), CHINA_TIME).timestamp()) * 1000
        if type(value) is int and 10**12 <= value < 10**13:
            return value
        raise ValueError("请提供 YYYY-MM-DD 或 13 位毫秒时间戳整数")
    if kind == 7 and type(value) is bool:
        return value
    if kind == 11:
        if isinstance(value, list) and value and (field["multiple"] or len(value) == 1) and all(
            isinstance(item, dict) and set(item) == {"id"} and isinstance(item["id"], str)
            and re.fullmatch(r"ou_[A-Za-z0-9]+", item["id"]) for item in value
        ):
            return value
        raise ValueError("请提供已核实的人员 open_id，格式为 [{\"id\": \"ou_…\"}]"
                         + ("，该字段仅允许一人" if not field["multiple"] else ""))
    if not field["supported"]:
        raise ValueError("当前脚本不支持写入该字段类型")
    raise ValueError("请提供有效的字段值")


def validate_values(values, schema, policy, today=None):
    if not isinstance(values, dict):
        raise RefundError("输入应为以字段 ID 为键的 JSON 对象")
    required = set(policy["required_field_ids"] + policy["amount_field_ids"] + policy["unique_field_ids"])
    unknown = values.keys() - schema.keys()
    issues = [{"field_id": k, "reason": "未知或只读字段"} for k in sorted(unknown)]
    normalized = {}
    for field_id, field in schema.items():
        value = values.get(field_id)
        try:
            if field_id not in values and field_id in policy["today_field_ids"] and today:
                value = today
            if value is None or value == "" or value == []:
                if field_id in required or field_id in values or field_id in policy["today_field_ids"]:
                    raise ValueError("缺少明确值")
                continue
            normalized[field_id] = normalize(
                field, value, field_id in policy["unique_field_ids"], field_id in policy["amount_field_ids"],
            )
        except ValueError as exc:
            issue = {"field_id": field_id, "field_name": field["name"], "reason": str(exc)}
            if "options" in field:
                issue["options"] = field["options"]
            issues.append(issue)
    if issues:
        raise RefundError("待登记内容需要补齐或纠正", issues=issues)
    return normalized


def lookup_records(path, field_id, value, projected_ids):
    _, base, _, table = path.rsplit("/", 3)
    request = {"logic": "and", "conditions": [[field_id, "==", value]]}
    args = [
        "base", "+record-list", "--base-token", base, "--table-id", table,
        "--filter-json", json_text(request), "--limit", "2",
    ]
    for key in projected_ids:
        args.extend(["--field-id", key])
    result = run_lark(args)
    matches = result.get("record_id_list")
    rows = result.get("data")
    has_more = result.get("has_more")
    if (not isinstance(matches, list) or not isinstance(rows, list) or len(rows) != len(matches)
            or type(has_more) is not bool or (has_more and not matches)
            or any(not isinstance(record_id, str) or not record_id for record_id in matches)
            or len(set(matches)) != len(matches)):
        raise RefundError("查重接口未返回有效的记录列表")
    return matches, has_more, result


def reject_duplicates(path, schema, policy, values):
    require_full_visibility(path)
    for field_id in policy["unique_field_ids"]:
        matches, _, _ = lookup_records(path, field_id, values[field_id], [field_id])
        if matches:
            raise RefundError("唯一标识已存在，禁止重复登记", duplicates=[
                {"field_name": schema[field_id]["name"], "record_ids": matches},
            ])


def prepare(path, schema, policy, values, today):
    fields = validate_values(values, schema, policy, today)
    reject_duplicates(path, schema, policy, fields)
    keys = {key: fields[key] for key in policy["unique_field_ids"]}
    # 相同业务键使用同一幂等键，覆盖两个确认流程同时通过查重的窗口。
    raw_token = bytes.fromhex(digest([path, keys]))[:16]
    token = uuid.UUID(bytes=raw_token, version=4) if keys else uuid.uuid4()
    return {
        "target": digest(path), "schema": digest(schema), "policy": digest(policy),
        "fields": fields, "client_token": str(token),
    }


def preview_fields(plan, schema):
    preview = {}
    for field_id, value in plan["fields"].items():
        field = schema[field_id]
        if field["type"] == 5:
            value = dt.datetime.fromtimestamp(value / 1000, CHINA_TIME).isoformat(timespec="milliseconds")
        preview[field["name"]] = value
    return preview


def confirmed_fields(path, schema, policy, plan, confirmation):
    if not isinstance(plan, dict) or not isinstance(plan.get("fields"), dict):
        raise RefundError("无效的预检文件，请重新预检并确认")
    expected = {"target": digest(path), "schema": digest(schema), "policy": digest(policy)}
    if any(plan.get(key) != value for key, value in expected.items()):
        raise RefundError("目标表、表头或字段规则已变化，请重新预检并确认")
    fields = validate_values(plan["fields"], schema, policy)
    if digest({**plan, "fields": fields}) != confirmation:
        raise RefundError("确认编号与预检内容不一致，请重新预检并确认")
    return fields


def field_matches(field, expected, actual):
    kind = field["type"]
    if kind == 2:
        return (type(actual) in {int, float, Decimal}
                and Decimal(str(expected)) == Decimal(str(actual)))
    if kind == 3 and isinstance(actual, list):
        return actual == [expected]
    if kind == 4 and isinstance(actual, list):
        return all(isinstance(item, str) for item in actual) and sorted(actual) == sorted(expected)
    if kind == 5 and isinstance(actual, str):
        if actual.endswith("Z"):
            actual = actual[:-1] + "+00:00"
        try:
            observed = dt.datetime.fromisoformat(actual)
        except ValueError:
            return False
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=CHINA_TIME)
        return observed == dt.datetime.fromtimestamp(0, dt.timezone.utc) + dt.timedelta(milliseconds=expected)
    if kind == 11:
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in actual)
                and sorted(item["id"] for item in actual) == sorted(item["id"] for item in expected))
    return type(actual) is type(expected) and actual == expected


def recover_record(path, schema, policy, plan, confirmation):
    fields = confirmed_fields(path, schema, policy, plan, confirmation)
    require_full_visibility(path)
    keys = policy["unique_field_ids"]
    if not keys:
        raise RefundError("缺少稳定的退款唯一标识，无法自动核对新增结果")
    key = keys[0]
    matches, has_more, result = lookup_records(path, key, fields[key], fields)
    if not matches:
        return {"status": "not_found"}
    if has_more or len(matches) > 1:
        raise RefundError("查询到多条同一唯一标识的记录，请人工核对冲突", record_ids=matches)

    projected_ids = result.get("field_id_list")
    row = result["data"][0]
    if (not isinstance(projected_ids, list) or not isinstance(row, list)
            or len(projected_ids) != len(row) or set(projected_ids) != set(fields)
            or len(projected_ids) != len(fields)):
        raise RefundError("飞书未返回全部已确认字段，无法核对新增结果", record_id=matches[0])
    observed = dict(zip(projected_ids, row))
    differences = [
        schema[key]["name"] for key, expected in fields.items()
        if not field_matches(schema[key], expected, observed[key])
    ]
    if differences:
        raise RefundError("已有记录与本次确认内容冲突", record_id=matches[0], differing_fields=differences)
    return {"status": "matching_record", "record_id": matches[0]}


def add_record(path, schema, policy, plan, confirmation):
    fields = confirmed_fields(path, schema, policy, plan, confirmation)
    reject_duplicates(path, schema, policy, fields)
    body = {"fields": {schema[key]["name"]: value for key, value in fields.items()}}
    try:
        result = lark_request(
            "POST", f"{path}/records",
            {"user_id_type": "open_id", "client_token": plan["client_token"]}, body,
        )
    except (RefundError, OSError, subprocess.TimeoutExpired) as exc:
        details = exc.details if isinstance(exc, RefundError) else {}
        raise RefundError(
            f"新增结果未确认，请保留原预检文件并执行只读 recover。{exc}",
            recovery_required=True, **details,
        ) from exc
    record = result.get("record") or {}
    record_id = record.get("record_id")
    echoed = record.get("fields") or {}
    if not isinstance(record_id, str) or not record_id or not all(
        field_matches(schema[key], value, echoed.get(schema[key]["name"]))
        for key, value in fields.items()
    ):
        raise RefundError(
            "新增响应未能核对记录及确认内容，请保留原预检文件并执行只读 recover",
            recovery_required=True, record_id=record_id,
        )
    return record_id


def read_json(source):
    if source == "-":
        return json.load(sys.stdin, parse_float=Decimal)
    return json.loads(Path(source).expanduser().read_text(encoding="utf-8"), parse_float=Decimal)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("schema", help="只读查看飞书当前表头")
    prep = commands.add_parser("prepare", help="只读预检并保存待确认内容")
    prep.add_argument("--input", default="-", help="字段 JSON 路径，默认从标准输入读取")
    prep.add_argument("--plan-out", type=Path, required=True, help="新的预检 JSON 路径")
    prep.add_argument("--today", default=dt.datetime.now(CHINA_TIME).date().isoformat())
    add = commands.add_parser("add", help="用户确认后新增一条记录")
    recover = commands.add_parser("recover", help="新增结果未确认时只读核对已有记录")
    for command in (add, recover):
        command.add_argument("--plan", required=True)
        command.add_argument("--confirmation", required=True, help="已展示并经用户确认的预检编号")
    args = parser.parse_args(argv)

    try:
        config = read_json(str(config_path(args.config)))
        if not isinstance(config, dict):
            raise RefundError("配置文件应为 JSON 对象")
        path = table_path(config)
        schema = read_schema(path)
        if args.command == "schema":
            output = {
                "table": TABLE_NAME, "fields": schema,
                "advanced_permissions": advanced_permissions(path),
            }
        else:
            policy = business_rules(config, schema)
            if args.command == "prepare":
                plan = prepare(path, schema, policy, read_json(args.input), args.today)
                plan_path = args.plan_out.expanduser()
                descriptor = os.open(plan_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(json_text(plan) + "\n")
                output = {"confirmation": digest(plan), "fields": preview_fields(plan, schema)}
            else:
                plan = read_json(args.plan)
                if args.command == "recover":
                    output = recover_record(path, schema, policy, plan, args.confirmation)
                else:
                    output = {"record_id": add_record(path, schema, policy, plan, args.confirmation)}
                output["table"] = TABLE_NAME
        print(json_text({"ok": True, **output}))
        return 0
    except (RefundError, OSError, ValueError, KeyError, DecimalException, subprocess.TimeoutExpired) as exc:
        details = exc.details if isinstance(exc, RefundError) else {}
        print(json_text({"ok": False, "error": str(exc), **details}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
