#!/usr/bin/env python3
"""Read-only Feishu group & P2P message checker powered by lark-cli."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

CORE_READ_SCOPES = ("im:chat:read", "im:message:readonly")
MEMBER_READ_SCOPES = ("im:chat.members:read",)
SEARCH_READ_SCOPES = ("search:message",)
ALL_READONLY_SCOPES = (*CORE_READ_SCOPES, *MEMBER_READ_SCOPES, *SEARCH_READ_SCOPES)
REQUIRED_READ_SCOPES = CORE_READ_SCOPES

DEFAULT_TZ_OFFSET = "+08:00"
DEFAULT_MAX_IMAGE_EDGE = 1200
DEFAULT_CLI_TIMEOUT = 90.0
DEFAULT_MAX_FETCH_PAGES = 100
CHAT_MESSAGES_PAGE_SIZE = 50
CHAT_LIST_MAX_PAGE_SIZE = 100
SEARCH_MAX_PAGE_SIZE = 50


class LarkCLIError(RuntimeError):
    """Structured error raised when lark-cli fails."""

    def __init__(
        self,
        message: str,
        *,
        subtype: str = "cli_error",
        missing_scopes: list[str] | None = None,
        hint: str = "",
        console_url: str = "",
        raw: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.subtype = subtype
        self.missing_scopes = missing_scopes or []
        self.hint = hint
        self.console_url = console_url
        self.raw = raw or {}


def get_studio_data_dir() -> Path:
    env_dir = os.environ.get("STUDIO_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / "Documents" / "ChatGPT" / "StudioData").resolve()


def get_default_config_path() -> Path:
    return get_studio_data_dir() / "config" / "feishu-message-check.json"


def _ensure_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, list):
        raise ValueError(f"配置字段 '{field_name}' 必须是字符串数组（例如 [\"员工A\", \"员工B\"]）。")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"配置字段 '{field_name}' 的元素必须是字符串，实际遇到: {type(item).__name__}")
        cleaned = item.strip()
        if cleaned:
            result.append(cleaned)
    return result


def load_config(config_path: str | None) -> dict[str, Any]:
    path = Path(config_path).expanduser().resolve() if config_path else get_default_config_path()
    if not path.is_file():
        if config_path:
            raise FileNotFoundError(f"配置文件不存在: {path}")
        return {"timezone_offset": DEFAULT_TZ_OFFSET, "max_image_edge": DEFAULT_MAX_IMAGE_EDGE, "targets": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"配置文件格式错误（根节点应为 JSON 对象）: {path}")
    data.setdefault("timezone_offset", DEFAULT_TZ_OFFSET)
    data.setdefault("max_image_edge", DEFAULT_MAX_IMAGE_EDGE)
    data.setdefault("targets", {})
    if not isinstance(data["targets"], dict):
        raise ValueError(f"配置文件 'targets' 字段必须为 JSON 对象: {path}")
    try:
        data["max_image_edge"] = int(data["max_image_edge"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"配置文件 'max_image_edge' 必须为整数: {data['max_image_edge']!r}") from exc
    return data


def _atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically via a same-directory temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    idx = 0
    objs: list[dict[str, Any]] = []
    length = len(text)
    while idx < length:
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                objs.append(obj)
            idx = end
        except json.JSONDecodeError:
            idx = brace + 1
    return objs


def _pick_envelope(objs: list[dict[str, Any]], *, prefer_error: bool) -> dict[str, Any]:
    if not objs:
        return {}
    if prefer_error:
        for obj in reversed(objs):
            if obj.get("ok") is False or isinstance(obj.get("error"), dict):
                return obj
    else:
        for obj in reversed(objs):
            if obj.get("ok") is True:
                return obj
        for obj in reversed(objs):
            if "ok" in obj:
                return obj
    return objs[-1]


def _extract_cli_identity(args: list[str]) -> str:
    for idx, token in enumerate(args):
        if token == "--as" and idx + 1 < len(args):
            return args[idx + 1].strip() or "user"
        if token.startswith("--as="):
            return token.split("=", 1)[1].strip() or "user"
    return "user"


def _select_minimal_readonly_scopes(missing_scopes: list[str]) -> list[str]:
    """Pick minimal read-only scopes from an N-of-1 missing_scopes candidate list."""
    if not missing_scopes:
        return []
    readonly_hits = [s for s in missing_scopes if s in ALL_READONLY_SCOPES]
    if readonly_hits:
        return list(dict.fromkeys(readonly_hits))
    suffix_hits = [s for s in missing_scopes if s.endswith((":readonly", ":read"))]
    if suffix_hits:
        return [suffix_hits[0]]
    return [missing_scopes[0]]


def run_lark(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = DEFAULT_CLI_TIMEOUT,
) -> dict[str, Any]:
    """Execute lark-cli with timeout, update-notice suppression, and strict envelope checks."""
    if shutil.which("lark-cli") is None:
        raise LarkCLIError(
            "未检测到 lark-cli，请先在本机安装并登录飞书 CLI。",
            subtype="missing_binary",
            hint="安装 lark-cli 并执行 `lark-cli auth status --json` 检查登录态。",
        )

    env = dict(os.environ)
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"

    cmd = ["lark-cli", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise LarkCLIError(
            f"lark-cli 执行超时（超过 {timeout:g} 秒）",
            subtype="timeout",
            hint="请检查本机网络连接，或缩小查询时间范围后重试。",
        ) from exc

    stdout_text = (proc.stdout or "").strip()
    stderr_text = (proc.stderr or "").strip()
    stdout_objs = _extract_json_objects(stdout_text)
    stderr_objs = _extract_json_objects(stderr_text)

    if proc.returncode == 0:
        payload = _pick_envelope(stdout_objs, prefer_error=False)
        if not payload:
            raise LarkCLIError(
                f"lark-cli 未返回有效 JSON 数据: {stdout_text or stderr_text or 'empty output'}",
                subtype="invalid_output",
            )
        if "ok" in payload and payload.get("ok") is not True:
            err_payload = _pick_envelope(stderr_objs, prefer_error=True) or payload
        else:
            return payload
    else:
        err_payload = _pick_envelope(stderr_objs, prefer_error=True) or _pick_envelope(stdout_objs, prefer_error=True)

    err = err_payload.get("error") if isinstance(err_payload.get("error"), dict) else {}
    subtype = str(err.get("subtype") or ("auth_error" if err.get("type") == "authorization" else "cli_error"))
    raw_missing = [str(s) for s in err.get("missing_scopes", [])] if isinstance(err.get("missing_scopes"), list) else []
    minimal_missing = _select_minimal_readonly_scopes(raw_missing)
    fallback_text = stderr_text or stdout_text or f"lark-cli 退出码 {proc.returncode}"
    message = str(err.get("message") or fallback_text)
    hint = str(err.get("hint") or "")
    console_url = str(err.get("console_url") or "")
    identity = _extract_cli_identity(args)

    if minimal_missing:
        if identity == "bot":
            if not hint:
                url_tip = f"（后台地址: {console_url}）" if console_url else ""
                hint = f"请在飞书开放平台后台为应用开通只读权限: {' '.join(minimal_missing)}{url_tip}"
        else:
            recommended = list(dict.fromkeys([*CORE_READ_SCOPES, *minimal_missing]))
            scope_str = " ".join(recommended)
            hint = f'请执行只读授权命令并扫码：lark-cli auth login --scope "{scope_str}" --no-wait --json'

    raise LarkCLIError(
        message,
        subtype=subtype,
        missing_scopes=minimal_missing or raw_missing,
        hint=hint,
        console_url=console_url,
        raw=err_payload,
    )


def parse_tz(tz_offset: str) -> dt.timezone:
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", tz_offset.strip())
    if not match:
        raise ValueError(f"无效时区偏移格式: {tz_offset}（示例: +08:00）")
    sign = 1 if match.group(1) == "+" else -1
    hours = int(match.group(2))
    minutes = int(match.group(3))
    if hours > 23 or minutes > 59:
        raise ValueError(f"无效时区偏移数值: {tz_offset}")
    return dt.timezone(dt.timedelta(hours=sign * hours, minutes=sign * minutes))


def _parse_iso_date_strict(date_text: str) -> dt.date:
    cleaned = date_text.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        raise ValueError(f"日期格式应为 YYYY-MM-DD，实际为: {date_text}")
    try:
        return dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"非法日历日期: {date_text}") from exc


def _normalize_iso_bound(
    raw: str,
    *,
    default_time: str,
    tz: dt.timezone,
    tz_offset: str,
) -> tuple[dt.datetime, str]:
    cleaned = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        _parse_iso_date_strict(cleaned)
        iso_str = f"{cleaned}T{default_time}{tz_offset}"
        return dt.datetime.fromisoformat(iso_str), iso_str

    try:
        parsed = dt.datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"无效时间格式: {raw}（应为 YYYY-MM-DD 或 ISO 8601 时间）") from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
        return parsed, parsed.isoformat(timespec="seconds")
    return parsed, cleaned


def build_time_window(
    *,
    date_str: str | None,
    start_str: str | None,
    end_str: str | None,
    tz_offset: str,
) -> tuple[str, str, str]:
    """Return (start_iso, end_iso, safe_window_label)."""
    tz = parse_tz(tz_offset)
    if date_str and (start_str or end_str):
        raise ValueError("--date 不能与 --start / --end 同时指定。")

    if start_str or end_str:
        today = dt.datetime.now(tz).strftime("%Y-%m-%d")
        start_dt, start_iso = _normalize_iso_bound(
            start_str or today,
            default_time="00:00:00",
            tz=tz,
            tz_offset=tz_offset,
        )
        end_dt, end_iso = _normalize_iso_bound(
            end_str or today,
            default_time="23:59:59",
            tz=tz,
            tz_offset=tz_offset,
        )
        if start_dt > end_dt:
            raise ValueError(f"开始时间不能晚于结束时间: {start_iso} > {end_iso}")

        local_start = start_dt.astimezone(tz)
        local_end = end_dt.astimezone(tz)
        s_day = local_start.strftime("%Y-%m-%d")
        e_day = local_end.strftime("%Y-%m-%d")
        s_hms = local_start.strftime("%H%M%S")
        e_hms = local_end.strftime("%H%M%S")
        if s_day == e_day and s_hms == "000000" and e_hms == "235959":
            label = s_day
        elif s_day == e_day:
            label = f"{s_day}_{s_hms}-{e_hms}"
        else:
            label = f"{s_day}_{s_hms}_to_{e_day}_{e_hms}"
        return start_iso, end_iso, label

    target_date = date_str or dt.datetime.now(tz).strftime("%Y-%m-%d")
    _parse_iso_date_strict(target_date)
    return (
        f"{target_date}T00:00:00{tz_offset}",
        f"{target_date}T23:59:59{tz_offset}",
        target_date,
    )


NUMERIC_TS_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def parse_epoch_seconds(value: Any, tz_offset: str = DEFAULT_TZ_OFFSET) -> float | None:
    if value is None or value == "":
        return None
    tz = parse_tz(tz_offset)
    text = str(value).strip()
    if not text:
        return None
    if NUMERIC_TS_RE.fullmatch(text):
        try:
            num = float(text)
        except ValueError:
            return None
        abs_num = abs(num)
        if abs_num >= 1e14:
            num /= 1_000_000.0
        elif abs_num >= 1e11:
            num /= 1_000.0
        return num
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return parsed.timestamp()
    except ValueError:
        return None


def format_timestamp(value: Any, tz_offset: str = DEFAULT_TZ_OFFSET) -> str:
    if value is None or value == "":
        return ""
    tz = parse_tz(tz_offset)
    text = str(value).strip()
    epoch = parse_epoch_seconds(text, tz_offset)
    if epoch is not None:
        try:
            return dt.datetime.fromtimestamp(epoch, tz=tz).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            return text
    return text


def _collect_interactive_parts(node: Any, texts: list[str], image_keys: list[str]) -> None:
    if isinstance(node, dict):
        for key in ("title", "content", "text"):
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val.strip())
            elif isinstance(val, (dict, list)):
                _collect_interactive_parts(val, texts, image_keys)
        for img_field in ("img_key", "image_key"):
            img_val = node.get(img_field)
            if isinstance(img_val, str) and img_val.strip():
                image_keys.append(img_val.strip())
        for key, val in node.items():
            if key in ("title", "content", "text", "img_key", "image_key"):
                continue
            if isinstance(val, (dict, list)):
                _collect_interactive_parts(val, texts, image_keys)
    elif isinstance(node, list):
        for item in node:
            _collect_interactive_parts(item, texts, image_keys)


IMAGE_KEY_INLINE_RE = re.compile(r"\[Image:\s*(img_[A-Za-z0-9_-]+)\s*\]|!\[[^\]]*\]\((img_[A-Za-z0-9_-]+)\)")
MEDIA_XML_TAG_RE = re.compile(r"<(file|audio|video|folder)\b([^>]*)/?>", re.IGNORECASE)
XML_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
BRACKET_FILE_RE = re.compile(r"\[(?:File|Audio|Video|Media):\s*([^\]]+)\]", re.IGNORECASE)


def _extract_inline_media(text: str) -> tuple[str, list[str]]:
    """Extract lark-cli formatted image keys from string content and return remaining plain text."""
    found_keys: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1) or match.group(2)
        if key:
            found_keys.append(key)
        return ""

    cleaned = IMAGE_KEY_INLINE_RE.sub(_repl, text)
    cleaned_lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    return "\n".join(cleaned_lines), found_keys


def _extract_inline_files(text: str, default_type: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    for match in MEDIA_XML_TAG_RE.finditer(text):
        tag_type = match.group(1).lower()
        attrs = dict(XML_ATTR_RE.findall(match.group(2)))
        fkey = attrs.get("key", "").strip()
        fname = (attrs.get("name") or fkey).strip()
        if fkey and fkey not in seen:
            seen.add(fkey)
            found.append({"file_key": fkey, "file_name": fname, "type": tag_type})

    for match in BRACKET_FILE_RE.finditer(text):
        raw_val = match.group(1).strip()
        fkeys = re.findall(r"\bfile_[A-Za-z0-9_-]+\b", raw_val)
        for fkey in fkeys:
            if fkey not in seen:
                seen.add(fkey)
                found.append({"file_key": fkey, "file_name": raw_val, "type": default_type})

    for fkey in re.findall(r"\bfile_[A-Za-z0-9_-]+\b", text):
        if fkey not in seen:
            seen.add(fkey)
            found.append({"file_key": fkey, "file_name": fkey, "type": default_type})

    return found


def parse_message_content(msg_type: str, raw_content: Any) -> dict[str, Any]:
    """Parse Feishu message body (both lark-cli formatted strings and raw JSON) into text, image_keys, and files."""
    data: Any = raw_content
    if isinstance(raw_content, str):
        stripped = raw_content.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                data = json.loads(stripped)
            except json.JSONDecodeError:
                data = stripped

    text_parts: list[str] = []
    image_keys: list[str] = []
    files: list[dict[str, str]] = []

    if msg_type == "text":
        if isinstance(data, dict):
            text = str(data.get("text") or "").strip()
            if text:
                text_parts.append(text)
        elif isinstance(data, str) and data.strip():
            cleaned, inline_imgs = _extract_inline_media(data)
            if cleaned:
                text_parts.append(cleaned)
            image_keys.extend(inline_imgs)

    elif msg_type == "image":
        if isinstance(data, dict):
            key = str(data.get("image_key") or "").strip()
            if key:
                image_keys.append(key)
        elif isinstance(data, str) and data.strip():
            _, inline_imgs = _extract_inline_media(data)
            if inline_imgs:
                image_keys.extend(inline_imgs)
            else:
                direct = re.findall(r"\bimg_[A-Za-z0-9_-]+\b", data)
                image_keys.extend(direct)

    elif msg_type == "post":
        if isinstance(data, dict):
            post_body: dict[str, Any] = {}
            if "content" in data and isinstance(data["content"], list):
                post_body = data
            else:
                for locale in ("zh_cn", "en_us", "ja_jp"):
                    if isinstance(data.get(locale), dict):
                        post_body = data[locale]
                        break
                if not post_body:
                    for val in data.values():
                        if isinstance(val, dict) and isinstance(val.get("content"), list):
                            post_body = val
                            break
            title = str(post_body.get("title") or "").strip()
            if title:
                text_parts.append(title)
            for line in post_body.get("content", []):
                if not isinstance(line, list):
                    continue
                line_buf: list[str] = []
                for elem in line:
                    if not isinstance(elem, dict):
                        continue
                    tag = elem.get("tag")
                    if tag in ("text", "a"):
                        val = str(elem.get("text") or "")
                        if val:
                            line_buf.append(val)
                    elif tag == "at":
                        name = str(elem.get("user_name") or elem.get("user_id") or "")
                        if name:
                            line_buf.append(f"@{name}")
                    elif tag == "img":
                        key = str(elem.get("image_key") or "").strip()
                        if key:
                            image_keys.append(key)
                    elif tag == "media":
                        fkey = str(elem.get("file_key") or "").strip()
                        if fkey:
                            files.append({"file_key": fkey, "file_name": fkey, "type": "media"})
                        ikey = str(elem.get("image_key") or "").strip()
                        if ikey:
                            image_keys.append(ikey)
                joined = "".join(line_buf).strip()
                if joined:
                    text_parts.append(joined)
        elif isinstance(data, str) and data.strip():
            cleaned, inline_imgs = _extract_inline_media(data)
            files.extend(_extract_inline_files(data, "file"))
            if cleaned:
                text_parts.append(cleaned)
            image_keys.extend(inline_imgs)

    elif msg_type in ("file", "media", "audio", "video", "folder"):
        if isinstance(data, dict):
            fkey = str(data.get("file_key") or "").strip()
            fname = str(data.get("file_name") or fkey).strip()
            if fkey:
                files.append({"file_key": fkey, "file_name": fname, "type": msg_type})
            if fname:
                text_parts.append(f"[{msg_type}: {fname}]")
        elif isinstance(data, str) and data.strip():
            files.extend(_extract_inline_files(data, msg_type))
            text_parts.append(data.strip())

    elif msg_type == "interactive":
        if isinstance(data, (dict, list)):
            _collect_interactive_parts(data, text_parts, image_keys)
        elif isinstance(data, str) and data.strip():
            cleaned, inline_imgs = _extract_inline_media(data)
            if cleaned:
                text_parts.append(cleaned)
            image_keys.extend(inline_imgs)

    elif msg_type == "merge_forward":
        if isinstance(data, str) and data.strip():
            cleaned, inline_imgs = _extract_inline_media(data)
            files.extend(_extract_inline_files(data, "file"))
            text_parts.append(cleaned or "[合并转发消息]")
            image_keys.extend(inline_imgs)
        else:
            text_parts.append("[合并转发消息]")

    elif msg_type == "system":
        if isinstance(data, dict):
            tpl = str(data.get("template") or "").strip()
            text_parts.append(tpl or "[系统消息]")
        elif isinstance(data, str) and data.strip():
            text_parts.append(data.strip())
        else:
            text_parts.append("[系统消息]")

    else:
        if isinstance(data, (dict, list)):
            _collect_interactive_parts(data, text_parts, image_keys)
        elif isinstance(data, str) and data.strip():
            cleaned, inline_imgs = _extract_inline_media(data)
            files.extend(_extract_inline_files(data, msg_type))
            if cleaned:
                text_parts.append(cleaned)
            image_keys.extend(inline_imgs)

    dedup_images = list(dict.fromkeys(image_keys))
    dedup_texts = [t for t in text_parts if t]
    return {
        "text": "\n".join(dedup_texts).strip(),
        "image_keys": dedup_images,
        "files": files,
    }


def _flatten_raw_messages(raw_messages: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Flatten top-level messages and nested thread_replies while deduplicating by message_id."""
    flattened: list[tuple[dict[str, Any], str]] = []
    seen_ids: set[str] = set()

    def _visit(msg: dict[str, Any], host_id: str) -> None:
        msg_id = str(msg.get("message_id") or "").strip()
        if msg_id:
            if msg_id in seen_ids:
                return
            seen_ids.add(msg_id)
        flattened.append((msg, host_id))
        replies = msg.get("thread_replies")
        if isinstance(replies, list):
            parent = msg_id or host_id
            for reply in replies:
                if isinstance(reply, dict):
                    _visit(reply, parent)

    for item in raw_messages:
        if isinstance(item, dict):
            _visit(item, "")

    return flattened


def normalize_messages(
    raw_messages: list[dict[str, Any]],
    tz_offset: str = DEFAULT_TZ_OFFSET,
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for msg, host_id in _flatten_raw_messages(raw_messages):
        raw_ctime = msg.get("create_time")
        msg_ts = parse_epoch_seconds(raw_ctime, tz_offset)
        if msg_ts is not None:
            if start_ts is not None and msg_ts < start_ts:
                continue
            if end_ts is not None and msg_ts > end_ts:
                continue

        sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
        sender_id = str(sender.get("id") or sender.get("open_id") or sender.get("open_bot_id") or "").strip()
        msg_type = str(msg.get("msg_type") or "unknown")
        default_sender = "系统" if msg_type == "system" else "未知发送人"
        sender_name = str(sender.get("name") or sender_id or default_sender).strip()
        sender_type = str(sender.get("sender_type") or "").strip()
        parsed = parse_message_content(msg_type, msg.get("content", ""))
        parent_id = str(msg.get("parent_id") or host_id or "").strip()

        normalized.append(
            {
                "message_id": str(msg.get("message_id") or ""),
                "parent_id": parent_id,
                "msg_type": msg_type,
                "create_time": format_timestamp(raw_ctime, tz_offset),
                "_create_ts": msg_ts,
                "deleted": bool(msg.get("deleted", False)),
                "updated": bool(msg.get("updated", False)),
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_type": sender_type,
                "text": parsed["text"],
                "image_keys": parsed["image_keys"],
                "files": parsed["files"],
                "thread_id": str(msg.get("thread_id") or ""),
                "downloaded_images": [],
            }
        )

    return normalized


EXPECTED_SPEC_RE = re.compile(r"^(.+?)\s*[<（(]\s*(ou_[A-Za-z0-9_-]+)\s*[>）)]$")


def _parse_expected_spec(spec: str) -> tuple[str, str, str]:
    """Parse expected sender spec into (display_label, expected_name, expected_open_id)."""
    cleaned = spec.strip()
    match = EXPECTED_SPEC_RE.fullmatch(cleaned)
    if match:
        name = match.group(1).strip()
        oid = match.group(2).strip()
        return name or oid, name, oid
    if cleaned.startswith("ou_"):
        return cleaned, "", cleaned
    return cleaned, cleaned, ""


def reconcile_senders(
    messages: list[dict[str, Any]],
    *,
    expected_senders: list[str] | None = None,
    exclude_senders: list[str] | None = None,
    include_bots: bool = False,
) -> dict[str, Any]:
    """Deterministically compute submitted, missing, and extra senders."""
    excluded = {s.strip() for s in (exclude_senders or []) if s.strip()}

    expected_specs: list[tuple[str, str, str]] = []
    explicitly_expected_tokens: set[str] = set()
    seen_specs: set[tuple[str, str]] = set()
    for raw in expected_senders or []:
        if not raw or not raw.strip():
            continue
        display, exp_name, exp_oid = _parse_expected_spec(raw)
        if display in excluded or (exp_name and exp_name in excluded) or (exp_oid and exp_oid in excluded):
            continue
        dedup_key = (exp_name, exp_oid)
        if dedup_key in seen_specs:
            continue
        seen_specs.add(dedup_key)
        expected_specs.append((display, exp_name, exp_oid))
        if exp_name:
            explicitly_expected_tokens.add(exp_name)
        if exp_oid:
            explicitly_expected_tokens.add(exp_oid)

    recalled_count = 0
    bot_message_count = 0
    per_sender: dict[str, dict[str, Any]] = {}

    for msg in messages:
        if msg.get("deleted"):
            recalled_count += 1
            continue
        if msg.get("msg_type") == "system":
            continue

        name = str(msg.get("sender_name") or "").strip()
        sid = str(msg.get("sender_id") or "").strip()
        stype = str(msg.get("sender_type") or "").strip().lower()

        if not name or name in excluded or (sid and sid in excluded):
            continue

        if stype in ("app", "bot", "system") and not include_bots:
            if name not in explicitly_expected_tokens and sid not in explicitly_expected_tokens:
                bot_message_count += 1
                continue

        sender_key = sid or f"name:{name}"
        ctime = str(msg.get("create_time") or "")
        cts = msg.get("_create_ts")
        entry = per_sender.setdefault(
            sender_key,
            {
                "name": name,
                "sender_id": sid,
                "message_count": 0,
                "text_chars": 0,
                "image_count": 0,
                "file_count": 0,
                "first_time": ctime,
                "last_time": ctime,
                "_first_ts": cts,
                "_last_ts": cts,
            },
        )
        entry["message_count"] += 1
        entry["text_chars"] += len(str(msg.get("text") or "").strip())
        entry["image_count"] += len(msg.get("image_keys") or [])
        entry["file_count"] += len(msg.get("files") or [])

        if cts is not None:
            if entry["_first_ts"] is None or cts < entry["_first_ts"]:
                entry["_first_ts"] = cts
                entry["first_time"] = ctime
            if entry["_last_ts"] is None or cts > entry["_last_ts"]:
                entry["_last_ts"] = cts
                entry["last_time"] = ctime
        elif ctime:
            if not entry["first_time"] or ctime < entry["first_time"]:
                entry["first_time"] = ctime
            if not entry["last_time"] or ctime > entry["last_time"]:
                entry["last_time"] = ctime

    def _public_entry(raw_entry: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in raw_entry.items() if not k.startswith("_")}

    matched_keys: set[str] = set()
    submitted_expected: list[dict[str, Any]] = []
    missing_expected: list[str] = []

    for display, exp_name, exp_oid in expected_specs:
        matched_key: str | None = None
        if exp_oid and exp_oid in per_sender:
            matched_key = exp_oid
        elif exp_name:
            for key, info in per_sender.items():
                if info["name"] == exp_name and (not exp_oid or info["sender_id"] == exp_oid):
                    if key not in matched_keys:
                        matched_key = key
                        break
            if matched_key is None:
                for key, info in per_sender.items():
                    if info["name"] == exp_name and (not exp_oid or info["sender_id"] == exp_oid):
                        matched_key = key
                        break

        if matched_key is not None:
            matched_keys.add(matched_key)
            submitted_expected.append(_public_entry(per_sender[matched_key]))
        else:
            missing_expected.append(display)

    extra_senders = [
        _public_entry(info)
        for key, info in sorted(per_sender.items(), key=lambda kv: (kv[1]["name"], kv[0]))
        if key not in matched_keys
    ]

    return {
        "expected_count": len(expected_specs),
        "submitted_count": len(submitted_expected) if expected_specs else len(per_sender),
        "missing_count": len(missing_expected),
        "recalled_message_count": recalled_count,
        "bot_message_count": bot_message_count,
        "submitted": submitted_expected
        if expected_specs
        else [_public_entry(v) for v in sorted(per_sender.values(), key=lambda x: (x["name"], x["sender_id"]))],
        "missing": missing_expected,
        "extra_senders": extra_senders if expected_specs else [],
    }


def _safe_slug(text: str) -> str:
    """Build a collision-resistant, traversal-safe directory/file slug supporting CJK names."""
    raw = text.strip()
    if not raw:
        return "chat"
    cleaned = re.sub(r"[^\w.-]+", "_", raw)
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = cleaned.strip("._-")
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    if not cleaned:
        return f"chat_{digest}"
    if cleaned != raw:
        return f"{cleaned}_{digest}"
    return cleaned


def compress_image(src: Path, dst: Path, max_edge: int) -> tuple[Path, bool, str]:
    """Compress/resize image locally via atomic temp file to save multimodal tokens."""
    if max_edge <= 0:
        return src, False, ""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and dst.stat().st_size > 0:
        return dst, True, ""

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=dst.suffix or ".jpg", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.unlink(missing_ok=True)
    errors: list[str] = []

    try:
        if sys.platform == "darwin" and shutil.which("sips"):
            proc = subprocess.run(
                [
                    "sips",
                    "-Z",
                    str(max_edge),
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    "80",
                    str(src),
                    "--out",
                    str(tmp_path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                os.replace(tmp_path, dst)
                return dst, True, ""
            errors.append(f"sips exit {proc.returncode}")

        try:
            from PIL import Image  # type: ignore

            with Image.open(src) as img:
                img = img.convert("RGB")
                img.thumbnail((max_edge, max_edge))
                img.save(tmp_path, format="JPEG", quality=82, optimize=True)
            if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                os.replace(tmp_path, dst)
                return dst, True, ""
        except ImportError:
            errors.append("未安装 Pillow")
        except Exception as exc:
            errors.append(f"Pillow 压缩失败: {exc}")
    finally:
        tmp_path.unlink(missing_ok=True)

    reason = "；".join(errors) or "无可用本地图片压缩后端"
    return src, False, f"本地压缩跳过，保留原图（{reason}）"


def _find_cached_raw_image(raw_dir: Path, base: str) -> Path | None:
    exact = raw_dir / base
    if exact.is_file() and exact.stat().st_size > 0:
        return exact
    for candidate in sorted(raw_dir.glob(f"{base}.*")):
        if (
            candidate.is_file()
            and not candidate.name.startswith(".")
            and not candidate.name.endswith((".tmp", ".part"))
            and candidate.stat().st_size > 0
        ):
            return candidate
    return None


def download_message_images(
    messages: list[dict[str, Any]],
    *,
    output_dir: Path,
    max_image_edge: int,
    identity: str = "user",
) -> list[dict[str, Any]]:
    raw_dir = output_dir / "raw"
    comp_dir = output_dir / "compressed"
    raw_dir.mkdir(parents=True, exist_ok=True)

    downloaded: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("deleted"):
            continue
        msg_id = msg.get("message_id", "")
        for idx, image_key in enumerate(msg.get("image_keys") or [], 1):
            base = _safe_slug(f"{msg_id}_{idx}_{image_key}")
            cached_raw = _find_cached_raw_image(raw_dir, base)
            if cached_raw is not None:
                raw_path = cached_raw
                cached = True
            else:
                try:
                    dl_payload = run_lark(
                        [
                            "im",
                            "+messages-resources-download",
                            "--as",
                            identity,
                            "--message-id",
                            msg_id,
                            "--file-key",
                            image_key,
                            "--type",
                            "image",
                            "--output",
                            base,
                            "--format",
                            "json",
                        ],
                        cwd=raw_dir,
                    )
                except LarkCLIError as exc:
                    item = {
                        "message_id": msg_id,
                        "image_key": image_key,
                        "sender_name": msg.get("sender_name", ""),
                        "create_time": msg.get("create_time", ""),
                        "error": str(exc),
                    }
                    msg["downloaded_images"].append(item)
                    downloaded.append(item)
                    continue

                dl_data = dl_payload.get("data") if isinstance(dl_payload.get("data"), dict) else {}
                saved_path_str = str(dl_data.get("saved_path") or "").strip()
                resolved_raw: Path | None = None
                if saved_path_str:
                    sp = Path(saved_path_str)
                    candidate = sp if sp.is_absolute() else (raw_dir / sp)
                    if candidate.is_file() and candidate.stat().st_size > 0:
                        resolved_raw = candidate.resolve()
                if resolved_raw is None:
                    resolved_raw = _find_cached_raw_image(raw_dir, base)

                if resolved_raw is None:
                    # Clean up any empty zero-byte placeholder left behind.
                    for zero_file in [raw_dir / base, *raw_dir.glob(f"{base}.*")]:
                        if zero_file.is_file() and zero_file.stat().st_size == 0:
                            zero_file.unlink(missing_ok=True)
                    item = {
                        "message_id": msg_id,
                        "image_key": image_key,
                        "sender_name": msg.get("sender_name", ""),
                        "create_time": msg.get("create_time", ""),
                        "error": "图片下载命令已返回但本地文件为空或未生成",
                    }
                    msg["downloaded_images"].append(item)
                    downloaded.append(item)
                    continue

                raw_path = resolved_raw
                cached = False

            comp_target = comp_dir / f"{base}.jpg"
            view_path, is_compressed, comp_warn = compress_image(raw_path, comp_target, max_image_edge)
            item = {
                "message_id": msg_id,
                "image_key": image_key,
                "sender_name": msg.get("sender_name", ""),
                "create_time": msg.get("create_time", ""),
                "raw_path": str(raw_path),
                "view_path": str(view_path),
                "compressed": is_compressed,
                "cached": cached,
            }
            if comp_warn:
                item["compress_warning"] = comp_warn
            msg["downloaded_images"].append(item)
            downloaded.append(item)

    return downloaded


def _escape_md_cell(value: Any) -> str:
    text = str(value or "").replace("\r\n", " ").replace("\n", " ").strip()
    return text.replace("|", "\\|")


def render_markdown_summary(report: dict[str, Any]) -> str:
    saved_cnt = report.get("saved_image_count", 0)
    failed_cnt = report.get("failed_image_count", 0)
    img_stat = (
        f"已落盘：{saved_cnt}，下载失败：{failed_cnt}"
        if failed_cnt > 0
        else f"已落盘：{saved_cnt}"
    )

    lines: list[str] = [
        f"# 飞书消息检查摘要 · {report['target_name']}",
        "",
    ]

    warnings = report.get("warnings") or []
    if warnings:
        lines.append("> [!WARNING]")
        for warn in warnings:
            lines.append(f"> - {warn}")
        lines.append("")

    lines.extend(
        [
            f"- **时间范围**：`{report['start']}` ~ `{report['end']}`",
            f"- **会话标识**：`{report['chat_id'] or report['user_id']}`",
            f"- **有效消息数**：{report['active_message_count']}（已撤回：{report['reconciliation']['recalled_message_count']}）",
            f"- **图片总数**：{report['image_count']}（{img_stat}）",
        ]
    )
    if report.get("audit_rules"):
        lines.append(f"- **核验规则**：{report['audit_rules']}")

    rec = report["reconciliation"]
    lines.extend(["", "## 1. 人员提交统计", ""])
    if rec["expected_count"] > 0:
        lines.append(
            f"- 应交 **{rec['expected_count']}** 人｜已交 **{rec['submitted_count']}** 人｜漏交 **{rec['missing_count']}** 人"
        )
        if rec["missing"]:
            lines.append(f"- **漏交名单**：{', '.join(rec['missing'])}")
    else:
        lines.append(f"- 共有 **{rec['submitted_count']}** 人发言（未配置固定应交名单）")

    if rec["submitted"]:
        lines.extend(["", "| 姓名 | 消息数 | 文字字数 | 图片数 | 首次发言 | 末次发言 |", "|---|---:|---:|---:|---|---|"])
        for row in rec["submitted"]:
            lines.append(
                f"| {_escape_md_cell(row['name'])} | {row['message_count']} | {row['text_chars']} | "
                f"{row['image_count']} | {_escape_md_cell(row['first_time'])} | {_escape_md_cell(row['last_time'])} |"
            )

    if rec["extra_senders"]:
        names = ", ".join(f"{r['name']}({r['message_count']}条)" for r in rec["extra_senders"])
        lines.extend(["", f"- **其他发言人**：{names}"])

    lines.extend(["", "## 2. 消息明细", ""])
    for msg in report["messages"]:
        if msg.get("deleted"):
            continue
        reply_tag = " · 话题回复" if msg.get("parent_id") else ""
        header = f"### [{msg['create_time']}] {msg['sender_name']} (`{msg['msg_type']}`{reply_tag})"
        lines.append(header)
        if msg["text"]:
            lines.append(msg["text"])
        for img in msg.get("downloaded_images") or []:
            if "error" in img:
                lines.append(f"- 图片下载失败（`{img['image_key']}`）：{img['error']}")
            else:
                warn_suffix = f"（{img['compress_warning']}）" if img.get("compress_warning") else ""
                lines.append(f"- 图片：`{img['view_path']}`{warn_suffix}")
        if msg["image_keys"] and not msg.get("downloaded_images"):
            lines.append(f"- 含 {len(msg['image_keys'])} 张图片（未开启 `--download-images`）")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _extract_pagination_next(payload: dict[str, Any]) -> tuple[bool, str]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    pag = meta.get("pagination") if isinstance(meta.get("pagination"), dict) else {}

    has_more = bool(data.get("has_more")) or (pag.get("complete") is False)
    next_token = str(data.get("page_token") or pag.get("next_token") or "").strip()
    return has_more, next_token


def cmd_doctor(args: argparse.Namespace) -> int:
    identity = args.identity
    status: dict[str, Any] = {
        "lark_cli_installed": shutil.which("lark-cli") is not None,
        "identity": identity,
        "studio_data_dir": str(get_studio_data_dir()),
        "default_config_path": str(get_default_config_path()),
        "config_exists": get_default_config_path().is_file(),
        "whoami": None,
        "im_read_ready": False,
        "capabilities": {
            "chat_read": False,
            "message_read": False,
            "member_read": False,
            "search_read": False,
        },
        "missing_scopes": [],
        "optional_missing_scopes": [],
        "next_action": "",
    }
    try:
        status["whoami"] = run_lark(["whoami", "--as", identity])
    except LarkCLIError as exc:
        status["error"] = str(exc)
        status["next_action"] = exc.hint
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 1

    granted_scopes: set[str] | None = None
    if identity == "user":
        try:
            auth_info = run_lark(["auth", "status", "--json", "--verify"])
            identities = auth_info.get("identities") if isinstance(auth_info.get("identities"), dict) else {}
            user_info = identities.get("user") if isinstance(identities.get("user"), dict) else {}
            scope_raw = user_info.get("scope")
            if isinstance(scope_raw, str):
                granted_scopes = set(scope_raw.split())
        except LarkCLIError:
            granted_scopes = None

    try:
        run_lark(["im", "+chat-list", "--as", identity, "--page-size", "1", "--format", "json"])
        status["capabilities"]["chat_read"] = True
    except LarkCLIError as exc:
        status["im_read_ready"] = False
        if exc.subtype == "missing_scope" or exc.missing_scopes:
            status["missing_scopes"] = exc.missing_scopes or list(CORE_READ_SCOPES)
        status["error"] = str(exc)
        status["next_action"] = exc.hint
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 2

    if granted_scopes is not None:
        has_msg_read = bool(granted_scopes & {"im:message:readonly", "im:message", "im:message:get_as_user"})
        has_mem_read = "im:chat.members:read" in granted_scopes
        has_search_read = "search:message" in granted_scopes
        status["capabilities"]["message_read"] = has_msg_read
        status["capabilities"]["member_read"] = has_mem_read
        status["capabilities"]["search_read"] = has_search_read

        missing_core: list[str] = []
        if not status["capabilities"]["chat_read"]:
            missing_core.append("im:chat:read")
        if not has_msg_read:
            missing_core.append("im:message:readonly")

        optional_missing: list[str] = []
        if not has_mem_read:
            optional_missing.append("im:chat.members:read")
        if not has_search_read:
            optional_missing.append("search:message")
        status["optional_missing_scopes"] = optional_missing

        if missing_core:
            status["im_read_ready"] = False
            status["missing_scopes"] = missing_core
            scope_str = " ".join([*CORE_READ_SCOPES, *optional_missing])
            status["next_action"] = (
                f'缺少消息读取权限，请执行扫码授权：lark-cli auth login --scope "{scope_str}" --no-wait --json'
            )
            print(json.dumps(status, ensure_ascii=False, indent=2))
            return 2
    else:
        # Under bot identity or when scope introspection is unavailable, chat_read probe succeeded.
        status["capabilities"]["message_read"] = True

    status["im_read_ready"] = True
    if status["optional_missing_scopes"]:
        opt_str = " ".join([*CORE_READ_SCOPES, *status["optional_missing_scopes"]])
        status["next_action"] = (
            "核心群聊与消息读取已就绪；若需使用 list-members / --check-members 或 search，"
            f'可补充授权：lark-cli auth login --scope "{opt_str}" --no-wait --json'
        )
    else:
        status["next_action"] = "lark-cli 只读权限已就绪，可直接运行 list-chats、list-members、fetch 或 search。"

    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def cmd_list_chats(args: argparse.Namespace) -> int:
    if args.limit <= 0:
        raise ValueError("--limit 必须为正整数。")
    page_size = min(args.limit, CHAT_LIST_MAX_PAGE_SIZE)
    page_limit = max(1, math.ceil(args.limit / CHAT_LIST_MAX_PAGE_SIZE))

    if args.query:
        cli_args = [
            "im",
            "+chat-search",
            "--as",
            args.identity,
            "--query",
            args.query,
            "--page-size",
            str(page_size),
            "--format",
            "json",
        ]
    else:
        cli_args = [
            "im",
            "+chat-list",
            "--as",
            args.identity,
            "--page-size",
            str(page_size),
            "--sort",
            "active_time",
            "--format",
            "json",
        ]
        if args.types:
            cli_args.extend(["--types", args.types])

    if args.limit > CHAT_LIST_MAX_PAGE_SIZE:
        cli_args.extend(["--page-all", "--page-limit", str(page_limit)])

    payload = run_lark(cli_args)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    items = data.get("items") or data.get("chats") or []
    has_more, _ = _extract_pagination_next(payload)
    if len(items) > args.limit:
        has_more = True
        items = items[: args.limit]

    simplified = [
        {
            "chat_id": item.get("chat_id", ""),
            "name": item.get("name", ""),
            "chat_type": item.get("chat_type") or item.get("chat_mode") or "group",
            "member_count": item.get("member_count"),
        }
        for item in items
        if isinstance(item, dict)
    ]
    print(
        json.dumps(
            {"ok": True, "count": len(simplified), "has_more": has_more, "chats": simplified},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _resolve_target(args: argparse.Namespace, cfg: dict[str, Any]) -> dict[str, Any]:
    targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
    target_cfg: dict[str, Any] = {}
    target_key = getattr(args, "target", None)
    if target_key:
        if target_key not in targets:
            available = ", ".join(sorted(targets.keys())) or "（配置中尚无目标）"
            raise ValueError(f"未在配置中找到目标 '{target_key}'，当前可用目标: {available}")
        raw_target = targets[target_key]
        if not isinstance(raw_target, dict):
            raise ValueError(f"配置目标 '{target_key}' 必须为 JSON 对象。")
        target_cfg = dict(raw_target)

    cli_chat_id = str(getattr(args, "chat_id", None) or "").strip()
    cli_user_id = str(getattr(args, "user_id", None) or "").strip()
    if cli_chat_id and cli_user_id:
        raise ValueError("--chat-id 与 --user-id 不能同时指定。")

    cfg_chat_id = str(target_cfg.get("chat_id") or "").strip()
    cfg_user_id = str(target_cfg.get("user_id") or "").strip()
    if cfg_chat_id and cfg_user_id and not (cli_chat_id or cli_user_id):
        raise ValueError(f"配置目标 '{target_key}' 中 chat_id 与 user_id 不能同时非空。")

    if cli_chat_id:
        chat_id, user_id = cli_chat_id, ""
    elif cli_user_id:
        chat_id, user_id = "", cli_user_id
    else:
        chat_id, user_id = cfg_chat_id, cfg_user_id

    if not chat_id and not user_id:
        raise ValueError("请指定 --target、--chat-id 或 --user-id 其中之一。")
    if user_id and getattr(args, "identity", "user") == "bot":
        raise ValueError("--user-id 私聊查询仅支持 --identity user；使用 bot 身份时请传入 --chat-id。")

    expected_senders = _ensure_str_list(target_cfg.get("expected_senders"), "expected_senders")
    exclude_senders = _ensure_str_list(target_cfg.get("exclude_senders"), "exclude_senders")

    return {
        "target_key": target_key or (chat_id or user_id),
        "target_name": str(target_cfg.get("name") or target_key or chat_id or user_id),
        "chat_id": chat_id,
        "user_id": user_id,
        "download_images": bool(getattr(args, "download_images", False) or target_cfg.get("download_images", False)),
        "include_bots": bool(getattr(args, "include_bots", False) or target_cfg.get("include_bots", False)),
        "expected_senders": expected_senders,
        "exclude_senders": exclude_senders,
        "audit_rules": str(target_cfg.get("audit_rules") or ""),
    }


def _fetch_chat_members(chat_id: str, *, identity: str) -> tuple[list[dict[str, str]], list[str]]:
    payload = run_lark(
        [
            "im",
            "+chat-members-list",
            "--as",
            identity,
            "--chat-id",
            chat_id,
            "--member-types",
            "user",
            "--page-all",
            "--page-limit",
            "0",
            "--format",
            "json",
        ]
    )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    users = data.get("users") or data.get("items") or []
    members = [
        {
            "name": str(u.get("name") or "").strip(),
            "open_id": str(u.get("member_id") or u.get("open_id") or "").strip(),
        }
        for u in users
        if isinstance(u, dict)
    ]

    warnings: list[str] = []
    truncations = data.get("truncations")
    has_more, _ = _extract_pagination_next(payload)
    if isinstance(truncations, list) and truncations:
        warnings.append(
            f"群成员列表触发飞书服务端安全上限被截断（truncations={json.dumps(truncations, ensure_ascii=False)}），"
            "返回名单不完整，建议在配置文件 expected_senders 中显式维护应交名单。"
        )
    elif has_more:
        warnings.append("群成员列表仍有未拉取完的分页（has_more=true），返回名单可能不完整。")

    return members, warnings


def cmd_list_members(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    target = _resolve_target(args, cfg)
    if not target["chat_id"]:
        raise ValueError("list-members 仅支持群聊，请提供 --chat-id 或群聊 --target。")

    members, warnings = _fetch_chat_members(target["chat_id"], identity=args.identity)
    result: dict[str, Any] = {
        "ok": True,
        "chat_id": target["chat_id"],
        "target_name": target["target_name"],
        "member_count": len(members),
        "truncated": bool(warnings),
        "members": members,
    }
    if warnings:
        result["warnings"] = warnings
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _fetch_all_chat_messages(
    *,
    chat_id: str,
    user_id: str,
    identity: str,
    start_iso: str,
    end_iso: str,
    max_pages: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    if max_pages <= 0:
        raise ValueError("--max-pages 必须为正整数。")

    warnings: list[str] = []
    all_raw: list[dict[str, Any]] = []
    page_token = ""
    remaining_pages = max_pages

    while remaining_pages > 0:
        batch_limit = min(remaining_pages, 50)
        cli_args = [
            "im",
            "+chat-messages-list",
            "--as",
            identity,
            "--start",
            start_iso,
            "--end",
            end_iso,
            "--order",
            "asc",
            "--page-size",
            str(CHAT_MESSAGES_PAGE_SIZE),
            "--page-all",
            "--page-limit",
            str(batch_limit),
            "--no-reactions",
            "--format",
            "json",
        ]
        if chat_id:
            cli_args.extend(["--chat-id", chat_id])
        else:
            cli_args.extend(["--user-id", user_id])
        if page_token:
            cli_args.extend(["--page-token", page_token])

        payload = run_lark(cli_args)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        batch_msgs = data.get("messages") or data.get("items") or []
        if isinstance(batch_msgs, list):
            all_raw.extend(m for m in batch_msgs if isinstance(m, dict))

        has_more, next_token = _extract_pagination_next(payload)
        remaining_pages -= batch_limit
        if not has_more:
            break
        if not next_token or next_token == page_token or remaining_pages <= 0:
            warnings.append(
                f"消息分页在达到上限（{max_pages} 页）后仍有剩余（has_more=true），"
                "统计结果可能不完整，请缩小时间范围或调大 --max-pages。"
            )
            break
        page_token = next_token

    # Backfill any truncated or failed thread_replies on host messages.
    for msg in all_raw:
        thread_id = str(msg.get("thread_id") or "").strip()
        if not thread_id:
            continue
        if not (msg.get("thread_has_more") or msg.get("thread_replies_error")):
            continue
        try:
            th_payload = run_lark(
                [
                    "im",
                    "+threads-messages-list",
                    "--as",
                    identity,
                    "--thread",
                    thread_id,
                    "--order",
                    "asc",
                    "--page-size",
                    "50",
                    "--page-all",
                    "--page-limit",
                    "50",
                    "--no-reactions",
                    "--format",
                    "json",
                ]
            )
            th_data = th_payload.get("data") if isinstance(th_payload.get("data"), dict) else {}
            th_msgs = th_data.get("messages") or th_data.get("items") or []
            if isinstance(th_msgs, list):
                msg["thread_replies"] = [m for m in th_msgs if isinstance(m, dict)]
            th_more, _ = _extract_pagination_next(th_payload)
            if th_more:
                warnings.append(f"话题 {thread_id} 回复数超过分页上限，部分楼中楼回复可能未完全拉取。")
        except LarkCLIError as exc:
            warnings.append(f"补拉话题 {thread_id} 回复失败：{exc}")

    return all_raw, warnings


def cmd_fetch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    tz_offset = str(cfg.get("timezone_offset") or DEFAULT_TZ_OFFSET)
    max_edge = args.max_image_edge if args.max_image_edge is not None else int(cfg.get("max_image_edge", DEFAULT_MAX_IMAGE_EDGE))
    target = _resolve_target(args, cfg)
    start_iso, end_iso, window_label = build_time_window(
        date_str=args.date,
        start_str=args.start,
        end_str=args.end,
        tz_offset=tz_offset,
    )
    start_ts = parse_epoch_seconds(start_iso, tz_offset)
    end_ts = parse_epoch_seconds(end_iso, tz_offset)

    raw_messages, warnings = _fetch_all_chat_messages(
        chat_id=target["chat_id"],
        user_id=target["user_id"],
        identity=args.identity,
        start_iso=start_iso,
        end_iso=end_iso,
        max_pages=args.max_pages,
    )
    messages = normalize_messages(raw_messages, tz_offset=tz_offset, start_ts=start_ts, end_ts=end_ts)

    expected = list(target["expected_senders"])
    if args.check_members and target["chat_id"] and not expected:
        members, mem_warnings = _fetch_chat_members(target["chat_id"], identity=args.identity)
        warnings.extend(mem_warnings)
        expected = [
            f"{m['name']}<{m['open_id']}>" if m["name"] and m["open_id"] else (m["name"] or m["open_id"])
            for m in members
            if m["name"] or m["open_id"]
        ]

    if args.output_dir:
        out_dir = Path(args.output_dir).expanduser().resolve()
    else:
        base_outputs = (get_studio_data_dir() / "outputs" / "feishu-message-check").resolve()
        out_dir = (base_outputs / window_label / _safe_slug(target["target_key"])).resolve()
        if not out_dir.is_relative_to(base_outputs):
            raise ValueError(f"输出目录越界: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    downloaded_images: list[dict[str, Any]] = []
    if target["download_images"]:
        downloaded_images = download_message_images(
            messages,
            output_dir=out_dir,
            max_image_edge=max_edge,
            identity=args.identity,
        )

    saved_image_count = sum(1 for item in downloaded_images if not item.get("error"))
    failed_image_count = sum(1 for item in downloaded_images if item.get("error"))
    if failed_image_count > 0:
        warnings.append(f"共有 {failed_image_count} 张图片下载失败，请检查权限或重试。")

    reconciliation = reconcile_senders(
        messages,
        expected_senders=expected,
        exclude_senders=target["exclude_senders"],
        include_bots=target["include_bots"],
    )

    # Strip internal sorting timestamps before serializing messages to JSON.
    public_messages = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
    active_messages = [m for m in public_messages if not m.get("deleted")]
    total_images = sum(len(m.get("image_keys") or []) for m in active_messages)

    report: dict[str, Any] = {
        "ok": True,
        "target_key": target["target_key"],
        "target_name": target["target_name"],
        "chat_id": target["chat_id"],
        "user_id": target["user_id"],
        "start": start_iso,
        "end": end_iso,
        "audit_rules": target["audit_rules"],
        "active_message_count": len(active_messages),
        "image_count": total_images,
        "saved_image_count": saved_image_count,
        "failed_image_count": failed_image_count,
        "output_dir": str(out_dir),
        "warnings": warnings,
        "reconciliation": reconciliation,
        "downloaded_images": downloaded_images,
        "messages": public_messages,
    }

    summary_json = out_dir / "summary.json"
    summary_md = out_dir / "summary.md"
    _atomic_write_text(summary_json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(summary_md, render_markdown_summary(report))

    console_out = {
        "ok": True,
        "target_name": report["target_name"],
        "start": start_iso,
        "end": end_iso,
        "active_message_count": report["active_message_count"],
        "image_count": report["image_count"],
        "saved_image_count": saved_image_count,
        "failed_image_count": failed_image_count,
        "warnings": warnings,
        "reconciliation": reconciliation,
        "summary_md": str(summary_md),
        "summary_json": str(summary_json),
        "downloaded_images": downloaded_images,
    }
    print(json.dumps(console_out, ensure_ascii=False, indent=2))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    if args.limit <= 0:
        raise ValueError("--limit 必须为正整数。")
    cfg = load_config(args.config)
    tz_offset = str(cfg.get("timezone_offset") or DEFAULT_TZ_OFFSET)
    page_size = min(args.limit, SEARCH_MAX_PAGE_SIZE)
    page_limit = min(40, max(1, math.ceil(args.limit / SEARCH_MAX_PAGE_SIZE)))

    cli_args = [
        "im",
        "+messages-search",
        "--as",
        args.identity,
        "--query",
        args.query,
        "--page-size",
        str(page_size),
        "--no-reactions",
        "--format",
        "json",
    ]
    if args.limit > SEARCH_MAX_PAGE_SIZE:
        cli_args.extend(["--page-all", "--page-limit", str(page_limit)])

    start_ts: float | None = None
    end_ts: float | None = None
    if args.date or args.start or args.end:
        start_iso, end_iso, _ = build_time_window(
            date_str=args.date,
            start_str=args.start,
            end_str=args.end,
            tz_offset=tz_offset,
        )
        start_ts = parse_epoch_seconds(start_iso, tz_offset)
        end_ts = parse_epoch_seconds(end_iso, tz_offset)
        cli_args.extend(["--start", start_iso, "--end", end_iso])
    if args.chat_id:
        cli_args.extend(["--chat-id", args.chat_id])
    if args.attachment:
        cli_args.extend(["--include-attachment-type", args.attachment])

    payload = run_lark(cli_args)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    raw_messages = data.get("messages") or data.get("items") or []
    messages = normalize_messages(raw_messages, tz_offset=tz_offset, start_ts=start_ts, end_ts=end_ts)
    public_messages = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
    has_more, _ = _extract_pagination_next(payload)
    if len(public_messages) > args.limit:
        has_more = True
        public_messages = public_messages[: args.limit]

    print(
        json.dumps(
            {
                "ok": True,
                "query": args.query,
                "count": len(public_messages),
                "has_more": has_more,
                "messages": public_messages,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="飞书群聊与私聊消息只读巡检工具（基于 lark-cli）")
    parser.add_argument("--config", help="外部配置文件路径（默认读取 StudioData/config/feishu-message-check.json）")
    parser.add_argument("--identity", default="user", choices=("user", "bot"), help="lark-cli 调用身份（默认 user）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查 lark-cli 登录状态与只读权限")
    p_doc.set_defaults(func=cmd_doctor)

    p_chats = sub.add_parser("list-chats", help="列出或按关键词搜索可见群聊/私聊")
    p_chats.add_argument("--query", help="按群名关键词搜索")
    p_chats.add_argument("--types", help="会话类型（如 group 或 group,p2p，仅无 --query 时生效）")
    p_chats.add_argument("--limit", type=int, default=30, help="返回条数上限（默认 30）")
    p_chats.set_defaults(func=cmd_list_chats)

    p_mem = sub.add_parser("list-members", help="列出指定群聊的成员姓名与 open_id")
    p_mem.add_argument("--target", help="配置文件中的目标别名")
    p_mem.add_argument("--chat-id", help="群聊 chat_id (oc_xxx)")
    p_mem.set_defaults(func=cmd_list_members)

    p_fetch = sub.add_parser("fetch", help="按日期或时间范围拉取群聊/私聊消息并核对名单")
    p_fetch.add_argument("--target", help="配置文件中的目标别名")
    p_fetch.add_argument("--chat-id", help="直接指定群聊 chat_id (oc_xxx)")
    p_fetch.add_argument("--user-id", help="直接指定私聊对象 open_id (ou_xxx)")
    p_fetch.add_argument("--date", help="目标日期 YYYY-MM-DD（默认今天，不可与 --start/--end 同用）")
    p_fetch.add_argument("--start", help="开始时间（ISO 8601 或 YYYY-MM-DD）")
    p_fetch.add_argument("--end", help="结束时间（ISO 8601 或 YYYY-MM-DD）")
    p_fetch.add_argument("--download-images", action="store_true", help="下载消息中的图片并本地压缩")
    p_fetch.add_argument("--max-image-edge", type=int, help="压缩图片长边像素上限（0 表示不压缩，默认 1200）")
    p_fetch.add_argument("--max-pages", type=int, default=DEFAULT_MAX_FETCH_PAGES, help="最大自动拉取分页数（默认 100，每页 50 条）")
    p_fetch.add_argument("--check-members", action="store_true", help="未配置 expected_senders 时自动拉群成员作为应交名单")
    p_fetch.add_argument("--include-bots", action="store_true", help="将群机器人消息也纳入发言人统计（默认过滤机器人）")
    p_fetch.add_argument("--output-dir", help="自定义输出目录（默认落盘至 StudioData/outputs/feishu-message-check/）")
    p_fetch.set_defaults(func=cmd_fetch)

    p_search = sub.add_parser("search", help="跨会话按关键词搜索飞书消息")
    p_search.add_argument("--query", required=True, help="搜索关键词（搭配其他过滤条件时可传空字符串）")
    p_search.add_argument("--date", help="目标日期 YYYY-MM-DD（不可与 --start/--end 同用）")
    p_search.add_argument("--start", help="开始时间（ISO 8601 或 YYYY-MM-DD）")
    p_search.add_argument("--end", help="结束时间（ISO 8601 或 YYYY-MM-DD）")
    p_search.add_argument("--chat-id", help="限定单个或多个 chat_id（逗号分隔）")
    p_search.add_argument("--attachment", choices=("file", "image", "video", "link"), help="按附件类型过滤")
    p_search.add_argument("--limit", type=int, default=20, help="返回条数上限（默认 20）")
    p_search.set_defaults(func=cmd_search)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except LarkCLIError as exc:
        err_out: dict[str, Any] = {
            "ok": False,
            "subtype": exc.subtype,
            "error": str(exc),
            "missing_scopes": exc.missing_scopes,
            "hint": exc.hint,
        }
        if exc.console_url:
            err_out["console_url"] = exc.console_url
        print(json.dumps(err_out, ensure_ascii=False, indent=2))
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
