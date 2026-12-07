#!/usr/bin/env python3
"""Daily studio operations audit orchestrator built on studio-feishu-message-check."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_TZ_OFFSET = "+08:00"
DEFAULT_SUBPROCESS_TIMEOUT = 180.0
DEFAULT_NOTIFY_TIMEOUT = 30.0
DEFAULT_FEISHU_NOTIFY = {
    "enabled": False,
    "cli": "lark-cli",
    "as": "bot",
    "user_ids": [],
    "chat_ids": [],
}
DEFAULT_AUDIO_EXTS = (".wma", ".m4a", ".mp3", ".wav", ".aac", ".amr", ".flac", ".ogg")
DEFAULT_HYGIENE_ZONES = (
    {"id": "storefront_1f", "label": "门市一楼卫生图", "owner_group": "storefront"},
    {"id": "storefront_stairs", "label": "门市楼梯卫生图", "owner_group": "storefront"},
    {"id": "storefront_3f", "label": "门市三楼卫生图", "owner_group": "storefront"},
    {"id": "makeup_area", "label": "化妆区卫生图（妆造部有图即可）", "owner_group": "hygiene_makeup"},
    {"id": "digital_area", "label": "数码卫生图（数码部有图即可）", "owner_group": "hygiene_digital"},
)

SENDER_TAG_RE = re.compile(r"^(.+?)\s*[<（(]\s*(ou_[A-Za-z0-9_-]+)\s*[>）)]$")
ROLE_BRACKET_RE = re.compile(r"[\[【(（]\s*(?:家长|宝宝|儿童|妈妈|爸爸|父亲|母亲|本人)\s*[\]】)）]")
PHONE_OR_ID_RE = re.compile(r"\d{5,}")
GENERIC_NAME_STOPWORDS = {
    "家长",
    "宝宝",
    "儿童",
    "女士",
    "先生",
    "小姐",
    "妈妈",
    "爸爸",
    "奶奶",
    "外婆",
    "爷爷",
    "外公",
    "阿姨",
    "叔叔",
}
HONORIFIC_SUFFIX_RE = re.compile(r"^([\u4e00-\u9fff])(?:女士|先生|小姐|妈妈|爸爸)$")

DATE_YMD_RE = re.compile(r"(?<!\d)(20\d{2})[.\-/年](\d{1,2})[.\-/月](\d{1,2})(?!\d)")
DATE_COMPACT_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
DATE_MD_RE = re.compile(r"(?<!\d)(\d{1,2})[.\-/月](\d{1,2})(?!\d)")


def get_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / "Documents" / "ChatGPT" / "StudioData").resolve()


def get_default_config_path() -> Path:
    return get_studio_data_dir() / "config" / "studio-daily-ops-audit.json"


def _atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically with fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _ensure_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, list):
        raise ValueError(f"配置字段 '{field_name}' 必须是字符串数组（例如 [\"员工A\", \"员工B\"]），不能写成单个字符串。")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"配置字段 '{field_name}' 的元素必须是字符串，实际遇到: {type(item).__name__}")
        cleaned = item.strip()
        if cleaned:
            result.append(cleaned)
    return result


def _default_config() -> dict[str, Any]:
    return {
        "timezone_offset": DEFAULT_TZ_OFFSET,
        "erp": {
            "base_url": "",
            "shop_id": "1",
        },
        "feishu_targets": {
            "daily_growth": "daily-growth",
            "daily_report": "daily-report",
        },
        "hygiene_zones": [dict(z) for z in DEFAULT_HYGIENE_ZONES],
        "roles": {
            "storefront": [],
            "daily_report_required": [],
            "daily_report_exempt": [],
            "hygiene_makeup": [],
            "hygiene_digital": [],
        },
        "selection_recording": {
            "mounted_root": "",
            "year_dir_template": "{year}年录音",
            "month_dir_template": "{month}月",
            "audio_extensions": list(DEFAULT_AUDIO_EXTS),
        },
        "feishu_notify": {
            "enabled": False,
            "cli": "lark-cli",
            "as": "bot",
            "user_ids": [],
            "chat_ids": [],
        },
    }


def load_config(config_path: str | None) -> tuple[dict[str, Any], Path, bool]:
    path = Path(config_path).expanduser().resolve() if config_path else get_default_config_path()
    if not path.is_file():
        if config_path:
            raise FileNotFoundError(f"配置文件不存在: {path}")
        return _default_config(), path, False

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件根节点应为 JSON 对象: {path}")

    merged = _default_config()
    if "timezone_offset" in raw:
        merged["timezone_offset"] = str(raw["timezone_offset"]).strip() or DEFAULT_TZ_OFFSET

    for dict_key in ("erp", "feishu_targets", "selection_recording", "feishu_notify"):
        if dict_key in raw:
            if not isinstance(raw[dict_key], dict):
                raise ValueError(f"配置字段 '{dict_key}' 必须为 JSON 对象: {path}")
            merged[dict_key].update(raw[dict_key])

    notify_cfg = merged["feishu_notify"]
    notify_cfg["enabled"] = bool(notify_cfg.get("enabled", False))
    notify_cfg["cli"] = str(notify_cfg.get("cli") or "lark-cli").strip() or "lark-cli"
    notify_cfg["as"] = str(notify_cfg.get("as") or "bot").strip() or "bot"
    if "user_ids" in notify_cfg:
        notify_cfg["user_ids"] = _ensure_str_list(notify_cfg["user_ids"], "feishu_notify.user_ids")
    if "chat_ids" in notify_cfg:
        notify_cfg["chat_ids"] = _ensure_str_list(notify_cfg["chat_ids"], "feishu_notify.chat_ids")

    if "roles" in raw:
        if not isinstance(raw["roles"], dict):
            raise ValueError(f"配置字段 'roles' 必须为 JSON 对象: {path}")
        for role_key, role_val in raw["roles"].items():
            merged["roles"][role_key] = _ensure_str_list(role_val, f"roles.{role_key}")

    if "audio_extensions" in merged["selection_recording"]:
        exts = _ensure_str_list(
            merged["selection_recording"]["audio_extensions"],
            "selection_recording.audio_extensions",
        )
        merged["selection_recording"]["audio_extensions"] = [
            e if e.startswith(".") else f".{e}" for e in exts
        ] or list(DEFAULT_AUDIO_EXTS)

    if "hygiene_zones" in raw:
        if not isinstance(raw["hygiene_zones"], list) or not all(isinstance(z, dict) for z in raw["hygiene_zones"]):
            raise ValueError(f"配置字段 'hygiene_zones' 必须为对象数组: {path}")
        if raw["hygiene_zones"]:
            merged["hygiene_zones"] = raw["hygiene_zones"]

    return merged, path, True


def resolve_feishu_script(explicit_path: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path).expanduser().resolve())
    sibling = Path(__file__).resolve().parents[2] / "studio-feishu-message-check" / "scripts" / "feishu_message_check.py"
    candidates.append(sibling)
    candidates.append(Path.home() / ".codex" / "skills" / "studio-feishu-message-check" / "scripts" / "feishu_message_check.py")

    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(
        "未找到底层技能脚本 studio-feishu-message-check/scripts/feishu_message_check.py，请先安装该技能或通过 --feishu-script 指定路径。"
    )


def parse_tz(tz_offset: str) -> dt.timezone:
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", tz_offset.strip())
    if not match:
        raise ValueError(f"无效时区偏移: {tz_offset}")
    sign = 1 if match.group(1) == "+" else -1
    return dt.timezone(dt.timedelta(hours=sign * int(match.group(2)), minutes=sign * int(match.group(3))))


def resolve_target_date(date_str: str | None, tz_offset: str) -> dt.date:
    if not date_str:
        return dt.datetime.now(parse_tz(tz_offset)).date()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str.strip()):
        raise ValueError(f"日期格式应为 YYYY-MM-DD，实际为: {date_str}")
    return dt.date.fromisoformat(date_str.strip())


def parse_csv_names(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[,，、\n;；]+", raw)
    return [p.strip() for p in parts if p.strip()]


def load_selection_names(
    names_arg: str | None,
    file_arg: str | None,
    *,
    empty_selection: bool = False,
) -> list[str] | None:
    """Return None when caller provided no selection input; return [] when explicitly empty."""
    if empty_selection:
        if names_arg or file_arg:
            raise ValueError("--empty-selection 不能与 --selection-names / --selection-file 同时使用。")
        return []

    if names_arg is None and file_arg is None:
        return None

    names: list[str] = parse_csv_names(names_arg)
    if file_arg is not None:
        path = Path(file_arg).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"选片名单文件不存在: {path}")
        text = path.read_text(encoding="utf-8").strip()
        if path.suffix.lower() == ".json":
            parsed = json.loads(text) if text else []
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, str) and item.strip():
                        names.append(item.strip())
                    elif isinstance(item, dict):
                        val = str(item.get("name") or item.get("customer") or item.get("客人姓名") or "").strip()
                        if val:
                            names.append(val)
            else:
                raise ValueError("JSON 选片名单文件应为字符串或对象数组。")
        else:
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                names.extend(parse_csv_names(stripped))
    return list(dict.fromkeys(names))


def _parse_person_spec(spec: str) -> tuple[str, set[str], str]:
    """Return (primary_display_name, alias_names_set, open_id_or_empty).

    Supports:
      - "张三"
      - "ou_xxx"
      - "张三<ou_xxx>"
      - "谭长燚|谭长焱<ou_xxx>" (aliases separated by '|')
    """
    text = spec.strip()
    m = SENDER_TAG_RE.fullmatch(text)
    if m:
        raw_names = [n.strip() for n in m.group(1).split("|") if n.strip()]
        oid = m.group(2).strip()
        primary = raw_names[0] if raw_names else oid
        return primary, set(raw_names), oid
    if text.startswith("ou_"):
        return text, set(), text
    raw_names = [n.strip() for n in text.split("|") if n.strip()]
    primary = raw_names[0] if raw_names else text
    return primary, set(raw_names), ""


def _build_observed_oid_aliases(messages_groups: list[list[dict[str, Any]]]) -> dict[str, set[str]]:
    """Collect real-time Feishu sender_name values observed for each open_id."""
    mapping: dict[str, set[str]] = {}
    for msgs in messages_groups:
        for msg in msgs:
            sid = str(msg.get("sender_id") or "").strip()
            sname = str(msg.get("sender_name") or "").strip()
            if sid.startswith("ou_") and sname:
                mapping.setdefault(sid, set()).add(sname)
    return mapping


def _person_matches(spec: str, sender_name: str, sender_id: str) -> bool:
    _, aliases, oid = _parse_person_spec(spec)
    sid = sender_id.strip()
    sname = sender_name.strip()
    if oid:
        return bool(sid) and sid == oid
    if not aliases:
        return False
    return sname in aliases or sid in aliases


def _spec_in_list(
    spec: str,
    candidates: list[str],
    *,
    observed_aliases: dict[str, set[str]] | None = None,
) -> bool:
    """Disambiguated membership check:
    - If BOTH sides carry an open_id, ONLY compare open_id (never merge homonyms with different open_ids).
    - Otherwise compare alias sets, enriched by observed real-time chat nicknames for that open_id.
    """
    _, spec_aliases, spec_oid = _parse_person_spec(spec)
    effective_aliases = set(spec_aliases)
    if spec_oid and observed_aliases and spec_oid in observed_aliases:
        effective_aliases.update(observed_aliases[spec_oid])

    for cand in candidates:
        _, cand_aliases, cand_oid = _parse_person_spec(cand)
        if spec_oid and cand_oid:
            if spec_oid == cand_oid:
                return True
            continue
        if spec_oid and spec_oid in cand_aliases:
            return True
        if cand_oid and cand_oid in effective_aliases:
            return True
        cand_effective = set(cand_aliases)
        if cand_oid and observed_aliases and cand_oid in observed_aliases:
            cand_effective.update(observed_aliases[cand_oid])
        if effective_aliases and cand_effective and (effective_aliases & cand_effective):
            return True
    return False


def _extract_json_object(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    idx = 0
    last: dict[str, Any] = {}
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                last = obj
            idx = end
        except json.JSONDecodeError:
            idx = brace + 1
    return last


def run_feishu_fetch(
    *,
    feishu_script: Path,
    target_alias: str,
    date_str: str,
    output_dir: Path,
    feishu_config: str | None = None,
    identity: str = "user",
    max_image_edge: int | None = None,
    check_members: bool = False,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
) -> dict[str, Any]:
    cmd = [sys.executable, str(feishu_script), "--identity", identity]
    if feishu_config:
        cmd.extend(["--config", feishu_config])
    cmd.extend(
        [
            "fetch",
            "--target",
            target_alias,
            "--date",
            date_str,
            "--download-images",
            "--output-dir",
            str(output_dir),
        ]
    )
    if max_image_edge is not None:
        cmd.extend(["--max-image-edge", str(max_image_edge)])
    if check_members:
        cmd.append("--check-members")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"拉取飞书目标 {target_alias} 超时（超过 {timeout:g} 秒），请检查网络后重试。") from exc

    combined = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    console_obj = _extract_json_object(combined)
    if proc.returncode != 0 or console_obj.get("ok") is False:
        err_msg = str(console_obj.get("error") or combined or f"退出码 {proc.returncode}")
        hint = str(console_obj.get("hint") or "")
        raise RuntimeError(f"拉取飞书目标 {target_alias} 失败: {err_msg}" + (f" ({hint})" if hint else ""))

    summary_json_path = Path(str(console_obj.get("summary_json") or (output_dir / "summary.json")))
    if not summary_json_path.is_file():
        raise FileNotFoundError(f"未生成预期汇总文件: {summary_json_path}")
    return json.loads(summary_json_path.read_text(encoding="utf-8"))


def _active_user_messages(summary: dict[str, Any]) -> list[dict[str, Any]]:
    messages = summary.get("messages") or []
    result: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("deleted"):
            continue
        if msg.get("msg_type") == "system":
            continue
        if str(msg.get("sender_type") or "").lower() in ("app", "bot"):
            continue
        result.append(msg)
    return result


def _summarize_person_messages(messages: list[dict[str, Any]], person_spec: str) -> dict[str, Any]:
    matched = [
        m
        for m in messages
        if _person_matches(person_spec, str(m.get("sender_name") or ""), str(m.get("sender_id") or ""))
    ]
    texts = [str(m.get("text") or "").strip() for m in matched if str(m.get("text") or "").strip()]
    images: list[dict[str, Any]] = []
    failed_images: list[dict[str, Any]] = []
    declared_image_count = 0

    for m in matched:
        declared_image_count += len(m.get("image_keys") or [])
        for img in m.get("downloaded_images") or []:
            if not isinstance(img, dict):
                continue
            if img.get("view_path") and not img.get("error"):
                images.append(
                    {
                        "message_id": m.get("message_id", ""),
                        "create_time": m.get("create_time", ""),
                        "view_path": img["view_path"],
                    }
                )
            elif img.get("error"):
                failed_images.append(
                    {
                        "message_id": m.get("message_id", ""),
                        "create_time": m.get("create_time", ""),
                        "image_key": img.get("image_key", ""),
                        "error": str(img.get("error")),
                    }
                )

    times = [str(m.get("create_time") or "") for m in matched if m.get("create_time")]
    name, _, oid = _parse_person_spec(person_spec)
    return {
        "name": name,
        "open_id": oid or (str(matched[0].get("sender_id") or "") if matched else ""),
        "message_count": len(matched),
        "text_chars": sum(len(t) for t in texts),
        "text_preview": " / ".join(texts)[:200],
        "declared_image_count": max(declared_image_count, len(images) + len(failed_images)),
        "image_count": len(images),
        "failed_image_count": len(failed_images),
        "images": images,
        "failed_images": failed_images,
        "first_time": min(times) if times else "",
        "last_time": max(times) if times else "",
    }


def audit_daily_report(
    report_summary: dict[str, Any],
    *,
    roles: dict[str, Any],
    off_duty: list[str],
    observed_aliases: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    active_msgs = _active_user_messages(report_summary)
    obs = observed_aliases if observed_aliases is not None else _build_observed_oid_aliases([active_msgs])

    storefront = list(roles.get("storefront") or [])
    required_extra = list(roles.get("daily_report_required") or [])
    exempt = list(roles.get("daily_report_exempt") or [])

    configured_required = list(dict.fromkeys([*storefront, *required_extra]))
    roster_source = "config"
    warnings: list[str] = []

    if configured_required:
        candidate_roster = configured_required
    else:
        roster_source = "group_members_fallback"
        rec = report_summary.get("reconciliation") or {}
        fallback_specs: list[str] = []
        for row in [*(rec.get("submitted") or []), *(rec.get("extra_senders") or [])]:
            if isinstance(row, dict):
                rname = str(row.get("name") or "").strip()
                roid = str(row.get("sender_id") or "").strip()
                if rname and roid.startswith("ou_"):
                    fallback_specs.append(f"{rname}<{roid}>")
                elif rname or roid:
                    fallback_specs.append(rname or roid)
        for mname in rec.get("missing") or []:
            if str(mname).strip():
                fallback_specs.append(str(mname).strip())
        candidate_roster = list(dict.fromkeys(fallback_specs))
        warnings.append(
            "配置中尚未填写 roles.storefront / roles.daily_report_required，已临时按工作日报群成员兜底；请补充岗位花名册以精确排除摄影助理、化妆助理与运营。"
        )

    effective_required: list[str] = []
    excluded_exempt: list[str] = []
    excluded_off_duty: list[str] = []

    for person in candidate_roster:
        if not person.strip():
            continue
        primary_name = _parse_person_spec(person)[0]
        if _spec_in_list(person, exempt, observed_aliases=obs):
            excluded_exempt.append(primary_name)
        elif _spec_in_list(person, off_duty, observed_aliases=obs):
            excluded_off_duty.append(primary_name)
        else:
            effective_required.append(person)

    # Also capture exempt members listed only in daily_report_exempt for explicit display.
    for ex_person in exempt:
        ex_name = _parse_person_spec(ex_person)[0]
        if ex_name and ex_name not in excluded_exempt:
            excluded_exempt.append(ex_name)

    submitted: list[dict[str, Any]] = []
    missing: list[str] = []
    for person in effective_required:
        info = _summarize_person_messages(active_msgs, person)
        if info["message_count"] > 0:
            submitted.append(info)
            if info["failed_image_count"] > 0:
                warnings.append(
                    f"工作日报群中 {info['name']} 有 {info['failed_image_count']} 张图片下载失败，请重跑或人工查看原图。"
                )
        else:
            missing.append(info["name"])

    exempt_or_off_senders: list[dict[str, Any]] = []
    unregistered_senders: list[dict[str, Any]] = []
    seen_other_keys: set[str] = set()

    for msg in active_msgs:
        sname = str(msg.get("sender_name") or "").strip()
        sid = str(msg.get("sender_id") or "").strip()
        if not sname and not sid:
            continue
        if any(_person_matches(p, sname, sid) for p in effective_required):
            continue

        dedup_key = sid if sid else sname
        if dedup_key in seen_other_keys:
            continue
        seen_other_keys.add(dedup_key)

        sender_spec = f"{sname}<{sid}>" if (sname and sid.startswith("ou_")) else (sname or sid)
        summary_item = _summarize_person_messages(active_msgs, sender_spec)
        if _spec_in_list(sender_spec, exempt, observed_aliases=obs) or _spec_in_list(sender_spec, off_duty, observed_aliases=obs):
            exempt_or_off_senders.append(summary_item)
        else:
            unregistered_senders.append(summary_item)

    if unregistered_senders:
        unreg_names = ", ".join(x["name"] for x in unregistered_senders)
        warnings.append(f"工作日报群发现未登记在花名册中的发言人：{unreg_names}，请确认是否为新入职员工。")

    return {
        "roster_source": roster_source,
        "expected_count": len(effective_required),
        "submitted_count": len(submitted),
        "missing_count": len(missing),
        "submitted": submitted,
        "missing": missing,
        "excluded_exempt": list(dict.fromkeys(excluded_exempt)),
        "excluded_off_duty": list(dict.fromkeys(excluded_off_duty)),
        "exempt_or_off_duty_senders": exempt_or_off_senders,
        "unregistered_senders": unregistered_senders,
        "warnings": warnings,
    }


def audit_hygiene(
    growth_summary: dict[str, Any],
    *,
    hygiene_zones: list[dict[str, Any]],
    roles: dict[str, Any],
    off_duty: list[str],
    observed_aliases: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    active_msgs = _active_user_messages(growth_summary)
    obs = observed_aliases if observed_aliases is not None else _build_observed_oid_aliases([active_msgs])

    all_images: list[dict[str, Any]] = []
    failed_images: list[dict[str, Any]] = []

    for msg in active_msgs:
        sender_name = str(msg.get("sender_name") or "")
        sender_id = str(msg.get("sender_id") or "")
        role_tags: list[str] = []
        for group_name in ("storefront", "hygiene_makeup", "hygiene_digital"):
            if any(_person_matches(p, sender_name, sender_id) for p in (roles.get(group_name) or [])):
                role_tags.append(group_name)
        for img in msg.get("downloaded_images") or []:
            if not isinstance(img, dict):
                continue
            if img.get("view_path") and not img.get("error"):
                all_images.append(
                    {
                        "sender_name": sender_name,
                        "sender_id": sender_id,
                        "role_tags": role_tags,
                        "create_time": msg.get("create_time", ""),
                        "text_context": str(msg.get("text") or "").strip(),
                        "view_path": img["view_path"],
                    }
                )
            elif img.get("error"):
                failed_images.append(
                    {
                        "sender_name": sender_name,
                        "sender_id": sender_id,
                        "role_tags": role_tags,
                        "create_time": msg.get("create_time", ""),
                        "image_key": img.get("image_key", ""),
                        "error": str(img.get("error")),
                    }
                )

    if all_images:
        zone_default_status = "pending_visual_audit"
    elif failed_images:
        zone_default_status = "download_failed_retry_needed"
    else:
        zone_default_status = "missing_all_images"

    zones_out: list[dict[str, Any]] = []
    for zone in hygiene_zones:
        owner_group = str(zone.get("owner_group") or "")
        owners = [
            _parse_person_spec(p)[0]
            for p in (roles.get(owner_group) or [])
            if not _spec_in_list(p, off_duty, observed_aliases=obs)
        ]
        zones_out.append(
            {
                "id": zone.get("id", ""),
                "label": zone.get("label", ""),
                "owner_group": owner_group,
                "on_duty_owners": owners,
                "status": zone_default_status,
            }
        )

    warnings: list[str] = []
    if failed_images:
        warnings.append(f"日进群共有 {len(failed_images)} 张图片下载失败，未落盘前请勿直接判定对应部门漏拍卫生图。")

    return {
        "required_zone_count": len(zones_out),
        "zones": zones_out,
        "total_images_in_growth_group": len(all_images),
        "failed_image_count": len(failed_images),
        "images": all_images,
        "failed_images": failed_images,
        "warnings": warnings,
        "audit_note": "请对话模型逐张查看 images[].view_path，判断 5 个卫生区域是否齐全及画面是否合格。",
    }


def _derive_item_visual_status(info: dict[str, Any], *, is_off: bool, require_image: bool) -> str:
    if is_off:
        return "off_duty"
    if info["image_count"] > 0:
        return "pending_visual_audit"
    if info["failed_image_count"] > 0:
        return "download_failed_retry_needed"
    if not require_image and info["message_count"] > 0:
        return "pending_visual_audit"
    return "likely_missing" if require_image else "missing"


def audit_storefront_three_items(
    growth_summary: dict[str, Any],
    report_summary: dict[str, Any],
    *,
    roles: dict[str, Any],
    off_duty: list[str],
    observed_aliases: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    growth_msgs = _active_user_messages(growth_summary)
    report_msgs = _active_user_messages(report_summary)
    obs = observed_aliases if observed_aliases is not None else _build_observed_oid_aliases([growth_msgs, report_msgs])

    storefront = list(roles.get("storefront") or [])
    warnings: list[str] = []
    if not storefront:
        warnings.append("配置中尚未填写 roles.storefront（在岗门市名单），无法自动按门市归集三项汇报。")

    members: list[dict[str, Any]] = []
    for person in storefront:
        name = _parse_person_spec(person)[0]
        is_off = _spec_in_list(person, off_duty, observed_aliases=obs)
        growth_info = _summarize_person_messages(growth_msgs, person)
        report_info = _summarize_person_messages(report_msgs, person)

        moments_status = _derive_item_visual_status(growth_info, is_off=is_off, require_image=True)
        daily_status = _derive_item_visual_status(report_info, is_off=is_off, require_image=False)
        tracker_status = _derive_item_visual_status(report_info, is_off=is_off, require_image=False)

        if not is_off and (growth_info["failed_image_count"] > 0 or report_info["failed_image_count"] > 0):
            warnings.append(
                f"门市 {name} 存在下载失败的图片（日进群 {growth_info['failed_image_count']} 张 / 日报群 {report_info['failed_image_count']} 张），请重跑下载后再判定三项汇报。"
            )

        members.append(
            {
                "name": name,
                "off_duty": is_off,
                "moments_in_growth": {
                    "status": moments_status,
                    "message_count": growth_info["message_count"],
                    "image_count": growth_info["image_count"],
                    "failed_image_count": growth_info["failed_image_count"],
                    "images": growth_info["images"],
                    "failed_images": growth_info["failed_images"],
                },
                "daily_report_in_report_group": {
                    "status": daily_status,
                    "message_count": report_info["message_count"],
                    "text_chars": report_info["text_chars"],
                    "text_preview": report_info["text_preview"],
                    "image_count": report_info["image_count"],
                    "failed_image_count": report_info["failed_image_count"],
                    "images": report_info["images"],
                    "failed_images": report_info["failed_images"],
                },
                "tracker_in_report_group": {
                    "status": tracker_status,
                    "note": "与门市工作日报同在日报群中，需由模型结合文字与图片确认跟踪表是否已附带。",
                },
            }
        )

    return {
        "storefront_count": len(members),
        "on_duty_count": sum(1 for m in members if not m["off_duty"]),
        "members": members,
        "warnings": warnings,
    }


def _extract_file_date(filename: str, fallback_year: int) -> dt.date | None:
    stem = Path(filename).stem
    m = DATE_YMD_RE.search(stem)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = DATE_COMPACT_RE.search(stem)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = DATE_MD_RE.search(stem)
    if m:
        try:
            return dt.date(fallback_year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            pass
    return None


def _customer_name_tokens(customer_name: str) -> list[str]:
    """Sanitize ERP customer labels/phones and split multi-person entries into safe matching tokens."""
    cleaned = ROLE_BRACKET_RE.sub(" ", customer_name)
    cleaned = PHONE_OR_ID_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return []

    raw_parts = re.split(r"[/\\|（）()\[\]【】、,，\s]+", cleaned)
    tokens: list[str] = []
    for part in raw_parts:
        p = part.strip()
        if not p or p in GENERIC_NAME_STOPWORDS:
            continue
        # For "梁女士"/"陈先生": keep the full 3-char phrase rather than stripping to single surname "梁".
        if len(p) >= 2 and p not in tokens:
            tokens.append(p)
        # If someone wrote "张晓燕女士" (len >= 4), also add stripped "张晓燕" (>= 2 chars, safe).
        if len(p) >= 4 and not HONORIFIC_SUFFIX_RE.match(p):
            stripped_hon = re.sub(r"(?:女士|先生|小姐|妈妈|爸爸)$", "", p).strip()
            if len(stripped_hon) >= 2 and stripped_hon not in GENERIC_NAME_STOPWORDS and stripped_hon not in tokens:
                tokens.append(stripped_hon)

    return tokens


def _scan_audio_dir(
    directory: Path,
    *,
    allowed_exts: set[str],
    fallback_year: int,
    cross_month: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    valid_files: list[dict[str, Any]] = []
    zero_byte_names: list[str] = []
    if not directory.is_dir():
        return valid_files, zero_byte_names

    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or entry.name.startswith("."):
            continue
        if entry.suffix.lower() not in allowed_exts:
            continue
        size_bytes = entry.stat().st_size
        if size_bytes <= 0:
            zero_byte_names.append(entry.name)
            continue
        norm_stem = re.sub(r"\s+", "", entry.stem).lower()
        file_date = _extract_file_date(entry.name, fallback_year)
        valid_files.append(
            {
                "name": entry.name,
                "path": str(entry),
                "norm_stem": norm_stem,
                "file_date": file_date.isoformat() if file_date else "",
                "size_bytes": size_bytes,
                "cross_month_dir": cross_month,
            }
        )
    return valid_files, zero_byte_names


def _adjacent_next_month(target_date: dt.date) -> tuple[int, int]:
    if target_date.month == 12:
        return target_date.year + 1, 1
    return target_date.year, target_date.month + 1


def check_selection_recordings(
    *,
    target_date: dt.date,
    selection_names: list[str] | None,
    recording_cfg: dict[str, Any],
) -> dict[str, Any]:
    if selection_names is None:
        return {
            "status": "skipped_no_selection_list",
            "target_date": target_date.isoformat(),
            "month_dir": "",
            "matched_exact_date": [],
            "matched_other_date": [],
            "missing": [],
            "corrupted_zero_byte_files": [],
            "warnings": ["未提供当日 ERP 选片表客人名单（可通过 --selection-names、--selection-file 或 --empty-selection 传入），本次跳过选片录音核对。"],
        }

    if len(selection_names) == 0:
        return {
            "status": "no_selection_today",
            "target_date": target_date.isoformat(),
            "month_dir": "",
            "total_selection_count": 0,
            "matched_exact_count": 0,
            "matched_other_date_count": 0,
            "missing_count": 0,
            "matched_exact_date": [],
            "matched_other_date": [],
            "missing": [],
            "corrupted_zero_byte_files": [],
            "warnings": [],
        }

    mounted_root_raw = str(recording_cfg.get("mounted_root") or "").strip()
    if not mounted_root_raw:
        return {
            "status": "config_missing_root",
            "target_date": target_date.isoformat(),
            "month_dir": "",
            "matched_exact_date": [],
            "matched_other_date": [],
            "missing": selection_names,
            "corrupted_zero_byte_files": [],
            "warnings": ["配置中尚未填写 selection_recording.mounted_root，无法定位 NAS 选片录音目录。"],
        }

    root_path = Path(mounted_root_raw).expanduser()
    year_tpl = str(recording_cfg.get("year_dir_template") or "{year}年录音")
    month_tpl = str(recording_cfg.get("month_dir_template") or "{month}月")
    month_dir = root_path / year_tpl.format(year=target_date.year, month=target_date.month) / month_tpl.format(
        year=target_date.year, month=target_date.month
    )

    if not month_dir.is_dir():
        return {
            "status": "nas_unavailable",
            "target_date": target_date.isoformat(),
            "month_dir": str(month_dir),
            "matched_exact_date": [],
            "matched_other_date": [],
            "missing": selection_names,
            "corrupted_zero_byte_files": [],
            "warnings": [f"NAS 选片录音目录不可访问或未挂载: {month_dir}"],
        }

    allowed_exts = {str(ext).lower() for ext in (recording_cfg.get("audio_extensions") or DEFAULT_AUDIO_EXTS)}
    audio_files, zero_byte_files = _scan_audio_dir(month_dir, allowed_exts=allowed_exts, fallback_year=target_date.year)

    next_year, next_month = _adjacent_next_month(target_date)
    next_month_dir = root_path / year_tpl.format(year=next_year, month=next_month) / month_tpl.format(
        year=next_year, month=next_month
    )
    next_month_files, next_zero = _scan_audio_dir(
        next_month_dir, allowed_exts=allowed_exts, fallback_year=target_date.year, cross_month=True
    )

    warnings: list[str] = []
    all_zero_files = [*zero_byte_files, *(f"{next_month_dir.name}/{n}" for n in next_zero)]
    if all_zero_files:
        warnings.append(f"NAS 目录中发现 0 字节损坏录音文件（已拦截不计入齐全）：{', '.join(all_zero_files)}")

    matched_exact: list[dict[str, Any]] = []
    matched_other: list[dict[str, Any]] = []
    missing: list[str] = []
    claimed_paths: dict[str, list[str]] = {}

    target_iso = target_date.isoformat()
    for customer in selection_names:
        tokens = [t.lower() for t in _customer_name_tokens(customer)]
        if not tokens:
            missing.append(customer)
            warnings.append(f"选片客人条目 '{customer}' 清洗标签后无有效姓名词元，请人工复核。")
            continue

        hits = [af for af in audio_files if any(tok in af["norm_stem"] for tok in tokens)]
        exact_hits = [af for af in hits if af["file_date"] == target_iso]

        # Cross-month fallback: e.g. Nov 30 recording copied into Dec folder on Dec 1.
        if not exact_hits and next_month_files:
            cross_exact = [
                af for af in next_month_files if af["file_date"] == target_iso and any(tok in af["norm_stem"] for tok in tokens)
            ]
            if cross_exact:
                exact_hits = cross_exact

        if exact_hits:
            for f in exact_hits:
                claimed_paths.setdefault(f["path"], []).append(customer)
            matched_exact.append(
                {
                    "customer": customer,
                    "files": [
                        {
                            "name": f["name"],
                            "path": f["path"],
                            "size_bytes": f["size_bytes"],
                            "cross_month_dir": f["cross_month_dir"],
                        }
                        for f in exact_hits
                    ],
                }
            )
        elif hits:
            for f in hits:
                claimed_paths.setdefault(f["path"], []).append(customer)
            matched_other.append(
                {
                    "customer": customer,
                    "files": [
                        {"name": f["name"], "path": f["path"], "file_date": f["file_date"], "size_bytes": f["size_bytes"]}
                        for f in hits
                    ],
                }
            )
        else:
            missing.append(customer)

    for fpath, claimants in claimed_paths.items():
        if len(claimants) > 1:
            warnings.append(f"同一录音文件 {Path(fpath).name} 同时匹配了多位客人（{', '.join(claimants)}），请核对是否合单或重名。")

    return {
        "status": "ok",
        "target_date": target_iso,
        "month_dir": str(month_dir),
        "total_selection_count": len(selection_names),
        "audio_file_count_in_month_dir": len(audio_files),
        "matched_exact_count": len(matched_exact),
        "matched_other_date_count": len(matched_other),
        "missing_count": len(missing),
        "matched_exact_date": matched_exact,
        "matched_other_date": matched_other,
        "missing": missing,
        "corrupted_zero_byte_files": all_zero_files,
        "warnings": warnings,
    }


def render_audit_draft_md(bundle: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# 门店每日巡检数据包 · {bundle['date']}",
        "",
        "> 本文件由确定性脚本生成，已汇总名单核对、NAS 选片录音核对与全部待看图压缩路径；请对话模型看图完成卫生分区与门市三项核验后输出最终汇报。",
    ]

    if bundle["warnings"]:
        lines.extend(["", "## 告警与前置说明", ""])
        for w in bundle["warnings"]:
            lines.append(f"- ⚠️ {w}")

    # 1. Hygiene
    hyg = bundle["hygiene_check"]
    lines.extend(["", "## 1. 飞书日进群卫生检查（待看图核验）", ""])
    lines.append(f"- 必查 5 区：{', '.join(z['label'] for z in hyg['zones'])}")
    lines.append(
        f"- 日进群当日成功落盘压缩图片：**{hyg['total_images_in_growth_group']}** 张"
        + (f"（下载失败：{hyg['failed_image_count']} 张）" if hyg.get("failed_image_count") else "")
    )
    for img in hyg["images"]:
        tag_str = f" [{','.join(img['role_tags'])}]" if img["role_tags"] else ""
        ctx = f" | 配文: {img['text_context']}" if img["text_context"] else ""
        lines.append(f"  - [{img['create_time']}] **{img['sender_name']}**{tag_str}: `{img['view_path']}`{ctx}")
    for fimg in hyg.get("failed_images") or []:
        lines.append(f"  - ❌ [{fimg['create_time']}] **{fimg['sender_name']}** 图片下载失败 (`{fimg['image_key']}`): {fimg['error']}")

    # 2. Daily report
    dr = bundle["daily_report_check"]
    lines.extend(["", "## 2. 工作日报检查（飞书工作日报群）", ""])
    lines.append(
        f"- 在岗应交 **{dr['expected_count']}** 人｜已交 **{dr['submitted_count']}** 人｜漏交 **{dr['missing_count']}** 人（名单来源：`{dr['roster_source']}`）"
    )
    if dr["missing"]:
        lines.append(f"- **漏交名单**：{', '.join(dr['missing'])}")
    if dr["excluded_exempt"]:
        lines.append(f"- 已排除免交岗位（助理/运营/管理等）：{', '.join(dr['excluded_exempt'])}")
    if dr["excluded_off_duty"]:
        lines.append(f"- 已排除当日休假人员：{', '.join(dr['excluded_off_duty'])}")
    if dr.get("unregistered_senders"):
        names = ", ".join(f"{x['name']}({x['message_count']}条)" for x in dr["unregistered_senders"])
        lines.append(f"- ⚠️ **未登记在花名册中的发言人**：{names}")
    if dr["submitted"]:
        lines.extend(["", "| 姓名 | 消息数 | 字数 | 图片数 | 首次时间 | 末次时间 |", "|---|---:|---:|---:|---|---|"])
        for row in dr["submitted"]:
            fail_note = f" (失败{row['failed_image_count']})" if row.get("failed_image_count") else ""
            lines.append(
                f"| {row['name']} | {row['message_count']} | {row['text_chars']} | {row['image_count']}{fail_note} | {row['first_time']} | {row['last_time']} |"
            )

    # 3. Selection recordings
    rec = bundle["selection_recording_check"]
    lines.extend(["", "## 3. 选片录音检查（NAS 核对）", ""])
    lines.append(f"- 状态：`{rec['status']}`" + (f"｜目录：`{rec['month_dir']}`" if rec.get("month_dir") else ""))
    if rec["status"] == "no_selection_today":
        lines.append("- 今日 ERP 选片表为 0 单，无需核对录音。")
    elif rec["status"] == "ok":
        lines.append(
            f"- 选片客人 **{rec['total_selection_count']}** 位｜当日精确匹配 **{rec['matched_exact_count']}**｜异日同名 **{rec['matched_other_date_count']}**｜缺失 **{rec['missing_count']}**"
        )
        for item in rec["matched_exact_date"]:
            fnames = ", ".join(
                f"{f['name']}{' [跨月目录]' if f.get('cross_month_dir') else ''}" for f in item["files"]
            )
            lines.append(f"  - ✅ {item['customer']} → `{fnames}`")
        for item in rec["matched_other_date"]:
            fnames = ", ".join(f"{f['name']}({f['file_date'] or '无日期'})" for f in item["files"])
            lines.append(f"  - ⚠️ {item['customer']}（日期非当日，需复核）→ `{fnames}`")
        if rec["missing"]:
            lines.append(f"  - ❌ 缺失录音：{', '.join(rec['missing'])}")

    # 4. Storefront 3 items
    sf = bundle["storefront_three_items_check"]
    lines.extend(["", "## 4. 门市三项汇报检查（朋友圈 / 日报 / 跟踪表）", ""])
    if not sf["members"]:
        lines.append("- 未配置 `roles.storefront` 门市名单，待补充。")
    for m in sf["members"]:
        if m["off_duty"]:
            lines.append(f"- **{m['name']}**：当日休假（免查）")
            continue
        g = m["moments_in_growth"]
        r = m["daily_report_in_report_group"]
        lines.append(
            f"- **{m['name']}**：日进群图片 {g['image_count']} 张（`{g['status']}`）｜日报群消息 {r['message_count']} 条 / 图片 {r['image_count']} 张（`{r['status']}`）"
        )
        for img in g["images"]:
            lines.append(f"  - 日进群图：`{img['view_path']}`")
        for fimg in g.get("failed_images") or []:
            lines.append(f"  - ❌ 日进群图下载失败 (`{fimg['image_key']}`): {fimg['error']}")
        for img in r["images"]:
            lines.append(f"  - 日报群图：`{img['view_path']}`")
        for fimg in r.get("failed_images") or []:
            lines.append(f"  - ❌ 日报群图下载失败 (`{fimg['image_key']}`): {fimg['error']}")

    lines.append("")
    return "\n".join(lines)


def build_feishu_idempotency_key(date_str: str, message_text: str, target_id: str = "") -> str:
    compact_date = date_str.replace("-", "")
    raw = f"{target_id}\n{message_text}" if target_id else message_text
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"daily-ops-audit-{compact_date}-{digest}"


def _extract_notify_target(kind: str, raw_entry: str) -> tuple[str, str]:
    """Return (target_id, display_label) for a user_id or chat_id config entry."""
    text = raw_entry.strip()
    if kind == "user_id":
        label, _, oid = _parse_person_spec(text)
        if not oid or not oid.startswith("ou_"):
            raise ValueError(
                f"飞书私聊接收人格式无效: {raw_entry!r}，请填写 open_id（ou_xxx）或 '姓名<ou_xxx>'。"
            )
        return oid, label
    m = re.fullmatch(r"^(.+?)\s*[<（(]\s*(oc_[A-Za-z0-9_-]+)\s*[>）)]$", text)
    if m:
        return m.group(2).strip(), m.group(1).strip()
    if text.startswith("oc_"):
        return text, text
    raise ValueError(f"飞书群接收目标格式无效: {raw_entry!r}，请填写 chat_id（oc_xxx）或 '群名<oc_xxx>'。")


def resolve_feishu_notify_targets(notify_cfg: dict[str, Any]) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, raw_val: Any) -> None:
        if isinstance(raw_val, list):
            for item in raw_val:
                _add(kind, item)
            return
        val = str(raw_val or "").strip()
        if not val:
            return
        target_id, label = _extract_notify_target(kind, val)
        key = (kind, target_id)
        if key not in seen:
            seen.add(key)
            targets.append({"target_type": kind, "target": target_id, "label": label})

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
    *,
    dry_run: bool = False,
    timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> dict[str, Any]:
    cleaned_msg = message_text.strip()
    if not cleaned_msg:
        raise ValueError("待发送的飞书巡检汇报正文为空，已拒绝发送。")

    targets = resolve_feishu_notify_targets(notify_cfg)
    identity = str(notify_cfg.get("as", "bot")).strip() or "bot"
    if identity not in {"bot", "user"}:
        raise ValueError(f"不支持的飞书发送身份: {identity!r}，仅支持 'bot' 或 'user'。")

    cli_bin = resolve_lark_cli(str(notify_cfg.get("cli", "lark-cli")).strip() or "lark-cli")
    deliveries: list[dict[str, Any]] = []
    errors: list[str] = []

    for item in targets:
        target_type = item["target_type"]
        target_val = item["target"]
        label = item["label"]
        idem_key = build_feishu_idempotency_key(date_str, cleaned_msg, target_val)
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
                input=cleaned_msg,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"{label}({target_type}={target_val}) 超时（超过 {timeout:g} 秒）")
            continue

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            errors.append(f"{label}({target_type}={target_val}) 失败（退出码 {proc.returncode}）：{detail}")
        else:
            deliveries.append(
                {
                    "ok": True,
                    "dry_run": dry_run,
                    "label": label,
                    "target_type": target_type,
                    "target": target_val,
                    "as": identity,
                    "idempotency_key": idem_key,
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


def _summarize_feishu_notify_config(notify_cfg: dict[str, Any]) -> dict[str, Any]:
    enabled = bool(notify_cfg.get("enabled", False))
    try:
        targets = resolve_feishu_notify_targets(notify_cfg)
    except ValueError:
        targets = []
    return {
        "enabled": enabled,
        "as": str(notify_cfg.get("as", "bot")).strip() or "bot",
        "recipient_count": len(targets),
        "recipients": [f"{t['label']}<{t['target']}>" if t["label"] != t["target"] else t["target"] for t in targets],
    }


def cmd_collect(args: argparse.Namespace) -> int:
    cfg, cfg_path, cfg_exists = load_config(args.config)
    tz_offset = str(cfg.get("timezone_offset") or DEFAULT_TZ_OFFSET)
    target_date = resolve_target_date(args.date, tz_offset)
    date_str = target_date.isoformat()

    feishu_script = resolve_feishu_script(args.feishu_script)
    off_duty = parse_csv_names(args.off_duty)
    selection_names = load_selection_names(
        args.selection_names,
        args.selection_file,
        empty_selection=args.empty_selection,
    )

    if args.output_dir:
        out_dir = Path(args.output_dir).expanduser().resolve()
    else:
        base_outputs = (get_studio_data_dir() / "outputs" / "studio-daily-ops-audit").resolve()
        out_dir = (base_outputs / date_str).resolve()
        if not out_dir.is_relative_to(base_outputs):
            raise ValueError(f"输出目录越界: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    targets = cfg["feishu_targets"]
    growth_alias = str(targets.get("daily_growth") or "daily-growth")
    report_alias = str(targets.get("daily_report") or "daily-report")

    growth_summary = run_feishu_fetch(
        feishu_script=feishu_script,
        target_alias=growth_alias,
        date_str=date_str,
        output_dir=out_dir / "feishu" / growth_alias,
        feishu_config=args.feishu_config,
        identity=args.identity,
        max_image_edge=args.max_image_edge,
        check_members=False,
        timeout=args.feishu_timeout,
    )
    report_summary = run_feishu_fetch(
        feishu_script=feishu_script,
        target_alias=report_alias,
        date_str=date_str,
        output_dir=out_dir / "feishu" / report_alias,
        feishu_config=args.feishu_config,
        identity=args.identity,
        max_image_edge=args.max_image_edge,
        check_members=not bool(cfg["roles"].get("storefront") or cfg["roles"].get("daily_report_required")),
        timeout=args.feishu_timeout,
    )

    observed_aliases = _build_observed_oid_aliases(
        [_active_user_messages(growth_summary), _active_user_messages(report_summary)]
    )

    roles = cfg["roles"]
    hygiene_check = audit_hygiene(
        growth_summary,
        hygiene_zones=cfg["hygiene_zones"],
        roles=roles,
        off_duty=off_duty,
        observed_aliases=observed_aliases,
    )
    daily_report_check = audit_daily_report(
        report_summary,
        roles=roles,
        off_duty=off_duty,
        observed_aliases=observed_aliases,
    )
    storefront_check = audit_storefront_three_items(
        growth_summary,
        report_summary,
        roles=roles,
        off_duty=off_duty,
        observed_aliases=observed_aliases,
    )
    recording_check = check_selection_recordings(
        target_date=target_date,
        selection_names=selection_names,
        recording_cfg=cfg["selection_recording"],
    )

    all_warnings: list[str] = []
    if not cfg_exists:
        all_warnings.append(f"未检测到本机巡检配置 {cfg_path}，当前使用默认兜底模式。")
    for src_name, summ in ((growth_alias, growth_summary), (report_alias, report_summary)):
        for w in summ.get("warnings") or []:
            all_warnings.append(f"[飞书:{src_name}] {w}")
    for section in (hygiene_check, daily_report_check, storefront_check, recording_check):
        all_warnings.extend(section.get("warnings") or [])

    erp_cfg = cfg.get("erp") or {}
    notify_summary = _summarize_feishu_notify_config(cfg.get("feishu_notify") or {})
    bundle = {
        "ok": True,
        "date": date_str,
        "config_path": str(cfg_path),
        "erp": {
            "base_url": str(erp_cfg.get("base_url") or ""),
            "shop_id": str(erp_cfg.get("shop_id") or "1"),
        },
        "feishu_notify": notify_summary,
        "warnings": list(dict.fromkeys(all_warnings)),
        "hygiene_check": hygiene_check,
        "daily_report_check": daily_report_check,
        "selection_recording_check": recording_check,
        "storefront_three_items_check": storefront_check,
        "output_dir": str(out_dir),
    }

    bundle_json = out_dir / "audit_bundle.json"
    draft_md = out_dir / "audit_draft.md"
    _atomic_write_text(bundle_json, json.dumps(bundle, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(draft_md, render_audit_draft_md(bundle))

    print(
        json.dumps(
            {
                "ok": True,
                "date": date_str,
                "erp": bundle["erp"],
                "feishu_notify": notify_summary,
                "warnings": bundle["warnings"],
                "hygiene_image_count": hygiene_check["total_images_in_growth_group"],
                "daily_report": {
                    "expected": daily_report_check["expected_count"],
                    "submitted": daily_report_check["submitted_count"],
                    "missing": daily_report_check["missing"],
                },
                "selection_recordings": {
                    "status": recording_check["status"],
                    "missing": recording_check.get("missing", []),
                    "matched_other_date": [x["customer"] for x in recording_check.get("matched_other_date", [])],
                },
                "audit_draft_md": str(draft_md),
                "audit_bundle_json": str(bundle_json),
                "audit_report_md": str(out_dir / "audit_report.md"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    cfg, _, _ = load_config(args.config)
    tz_offset = str(cfg.get("timezone_offset") or DEFAULT_TZ_OFFSET)
    target_date = resolve_target_date(args.date, tz_offset)
    date_str = target_date.isoformat()

    notify_cfg = dict(cfg.get("feishu_notify") or {})
    if args.user_ids or args.chat_ids:
        notify_cfg["user_id"] = ""
        notify_cfg["user_ids"] = list(args.user_ids or [])
        notify_cfg["chat_id"] = ""
        notify_cfg["chat_ids"] = list(args.chat_ids or [])
    if args.as_identity:
        notify_cfg["as"] = args.as_identity

    sources_given = sum(bool(x) for x in (args.report_file, args.message is not None, args.stdin))
    if sources_given > 1:
        raise ValueError("--report-file、--message 与 --stdin 不能同时使用。")

    base_outputs = (get_studio_data_dir() / "outputs" / "studio-daily-ops-audit").resolve()
    default_report_path = (base_outputs / date_str / "audit_report.md").resolve()
    if not default_report_path.is_relative_to(base_outputs):
        raise ValueError(f"默认汇报路径越界: {default_report_path}")

    report_path_used: Path | None = None
    if args.report_file:
        report_path_used = Path(args.report_file).expanduser().resolve()
        if not report_path_used.is_file():
            raise FileNotFoundError(f"巡检汇报文件不存在: {report_path_used}")
        msg_text = report_path_used.read_text(encoding="utf-8")
    elif args.message is not None:
        msg_text = args.message
    elif args.stdin:
        msg_text = sys.stdin.read()
    else:
        if not default_report_path.is_file():
            raise FileNotFoundError(
                f"未找到当日最终巡检汇报文件: {default_report_path}。"
                "请先完成看图核验并写入 audit_report.md，或通过 --report-file / --message / --stdin 传入正文。"
            )
        report_path_used = default_report_path
        msg_text = default_report_path.read_text(encoding="utf-8")

    cleaned_msg = msg_text.strip()
    if not cleaned_msg:
        raise ValueError("待发送的飞书巡检汇报正文为空，已拒绝发送。")

    saved_report_path: str | None = None
    if report_path_used is None and not args.dry_run and not args.no_save_report:
        _atomic_write_text(default_report_path, cleaned_msg + "\n")
        saved_report_path = str(default_report_path)

    res = send_feishu_notification(
        cleaned_msg,
        date_str=date_str,
        notify_cfg=notify_cfg,
        dry_run=bool(args.dry_run),
        timeout=args.timeout,
    )
    out_obj: dict[str, Any] = {
        "ok": True,
        "date": date_str,
        "dry_run": res["dry_run"],
        "sent_count": res["sent_count"],
        "deliveries": res["deliveries"],
    }
    if report_path_used is not None:
        out_obj["report_file"] = str(report_path_used)
    elif saved_report_path is not None:
        out_obj["saved_report_file"] = saved_report_path
    print(json.dumps(out_obj, ensure_ascii=False, indent=2))
    return 0


def cmd_check_recordings(args: argparse.Namespace) -> int:
    cfg, _, _ = load_config(args.config)
    tz_offset = str(cfg.get("timezone_offset") or DEFAULT_TZ_OFFSET)
    target_date = resolve_target_date(args.date, tz_offset)
    selection_names = load_selection_names(
        args.selection_names,
        args.selection_file,
        empty_selection=args.empty_selection,
    )
    rec_cfg = dict(cfg["selection_recording"])
    if args.recording_root:
        rec_cfg["mounted_root"] = args.recording_root
    result = check_selection_recordings(
        target_date=target_date,
        selection_names=selection_names,
        recording_cfg=rec_cfg,
    )
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="门店每日巡检与汇报确定性采集工具")
    parser.add_argument("--config", help="巡检配置文件路径（默认 StudioData/config/studio-daily-ops-audit.json）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="拉取飞书两群并核对日报、卫生、门市三项及选片录音")
    p_collect.add_argument("--date", help="巡检日期 YYYY-MM-DD（默认今天）")
    p_collect.add_argument("--off-duty", help="当日休假/调休人员姓名或 open_id，逗号分隔")
    p_collect.add_argument("--selection-names", help="当日 ERP 选片表客人姓名，逗号分隔")
    p_collect.add_argument("--selection-file", help="当日 ERP 选片表客人名单文件（TXT/JSON）")
    p_collect.add_argument("--empty-selection", action="store_true", help="明确声明当日 ERP 选片表为 0 单")
    p_collect.add_argument("--identity", default="user", choices=("user", "bot"), help="透传给底层飞书脚本的调用身份（默认 user）")
    p_collect.add_argument("--max-image-edge", type=int, help="透传给底层飞书脚本的图片压缩长边上限")
    p_collect.add_argument("--feishu-timeout", type=float, default=DEFAULT_SUBPROCESS_TIMEOUT, help="单群飞书拉取超时秒数（默认 180）")
    p_collect.add_argument("--feishu-script", help="显式指定 feishu_message_check.py 路径")
    p_collect.add_argument("--feishu-config", help="显式指定 feishu-message-check.json 路径")
    p_collect.add_argument("--output-dir", help="自定义输出目录")
    p_collect.set_defaults(func=cmd_collect)

    p_rec = sub.add_parser("check-recordings", help="仅核对当日选片表客人的 NAS 选片录音文件")
    p_rec.add_argument("--date", help="选片日期 YYYY-MM-DD（默认今天）")
    p_rec.add_argument("--selection-names", help="选片表客人姓名，逗号分隔")
    p_rec.add_argument("--selection-file", help="选片表客人名单文件（TXT/JSON）")
    p_rec.add_argument("--empty-selection", action="store_true", help="明确声明当日 ERP 选片表为 0 单")
    p_rec.add_argument("--recording-root", help="临时覆盖 NAS 选片录音根目录")
    p_rec.set_defaults(func=cmd_check_recordings)

    p_notify = sub.add_parser("notify", help="将最终《门店每日巡检汇报》推送到配置的飞书联系人或群")
    p_notify.add_argument("--date", help="巡检日期 YYYY-MM-DD（默认今天）")
    p_notify.add_argument("--report-file", help="最终巡检汇报 Markdown 文件路径（默认读取当日 outputs 下的 audit_report.md）")
    p_notify.add_argument("--message", help="直接传入 Markdown 汇报正文")
    p_notify.add_argument("--stdin", action="store_true", help="从标准输入读取 Markdown 汇报正文")
    p_notify.add_argument("--user-id", dest="user_ids", action="append", help="临时覆盖飞书私聊接收人（支持 ou_xxx 或 '姓名<ou_xxx>'，可重复传）")
    p_notify.add_argument("--chat-id", dest="chat_ids", action="append", help="临时覆盖飞书群接收目标（支持 oc_xxx 或 '群名<oc_xxx>'，可重复传）")
    p_notify.add_argument("--as", dest="as_identity", choices=("bot", "user"), help="临时覆盖 lark-cli 发送身份（默认取配置，通常为 bot）")
    p_notify.add_argument("--dry-run", action="store_true", help="仅预览 lark-cli 请求，不实际发送")
    p_notify.add_argument("--no-save-report", action="store_true", help="通过 --message/--stdin 发送时不落盘到默认 audit_report.md")
    p_notify.add_argument("--timeout", type=float, default=DEFAULT_NOTIFY_TIMEOUT, help="单次飞书发送超时秒数（默认 30）")
    p_notify.set_defaults(func=cmd_notify)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
