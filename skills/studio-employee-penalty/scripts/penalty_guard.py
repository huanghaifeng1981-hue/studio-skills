"""跨机器占号及本地卡片身份核验。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata

from png_card_cropper import write_png


def shared_number_dir(cfg):
    root = Path(cfg.get("smb_share_root", "")).expanduser()
    if not root.is_absolute():
        raise ValueError("请配置所有登记电脑共用的 SMB 共享根目录 smb_share_root")
    if os.name == "nt":
        mounted = root.is_dir() and root.is_absolute() and str(root).startswith("\\\\") and root == Path(root.anchor)
    elif sys.platform == "darwin":
        mounts = subprocess.check_output(["/sbin/mount", "-t", "smbfs"], text=True)
        mounted = any(line.endswith(")") and f" on {root.resolve()} (" in line for line in mounts.splitlines())
    else:
        mounted = False
    if not mounted:
        raise RuntimeError("共用 SMB 根目录未挂载，已阻止扣款写入")
    key = hashlib.sha256((cfg["base_token"] + "/" + cfg["table_id"]).encode()).hexdigest()
    directory = root / "StudioData" / "penalty-numbers" / key
    if not directory.is_dir():
        raise RuntimeError("共享占号目录未初始化，请核对登记电脑是否连接了指定共享")
    return directory


def reserve_numbers(directory, records, numbers, plan_key):
    visible = {r.get("number") for r in records}
    reserved = {p.name for p in directory.iterdir() if re.fullmatch(r"[0-9]{4}", p.name)}
    if reserved - visible:
        raise RuntimeError("共享编号尚未全部在线上可见，请先核对回执，禁止继续登记")
    try:
        (directory / ("plan-" + plan_key)).mkdir()
    except FileExistsError as exc:
        raise RuntimeError("这份确认计划已被登记进程占用，请先核对回执") from exc
    for number in numbers:
        try:
            (directory / number).mkdir()
        except FileExistsError as exc:
            raise RuntimeError("编号已被其他登记进程占用，请先核对回执") from exc


def read_lines(image_path, work):
    if sys.platform == "darwin":
        binary = work / "card-text"
        if not binary.exists():
            subprocess.run(["/usr/bin/clang", "-fobjc-arc", "-framework", "Foundation",
                            "-framework", "Vision", str(Path(__file__).with_name("card_text.m")),
                            "-o", str(binary)], check=True, capture_output=True)
        return json.loads(subprocess.check_output([str(binary), str(image_path)], encoding="utf-8"))
    result = subprocess.run(["tesseract", str(image_path), "stdout", "-l", "chi_sim+eng"],
                            check=True, capture_output=True, encoding="utf-8")
    return result.stdout.splitlines()


def verify_card_text(header, body, record, ambiguous=False):
    def compact(value):
        return "".join(unicodedata.normalize("NFKC", str(value)).split())

    lines = [compact(s) for s in body]
    dept = compact(record["department"])
    date = dt.date.fromisoformat(record["date"])
    dates = {date.isoformat(), date.strftime("%Y/%m/%d"), f"{date.year}/{date.month}/{date.day}"}
    amount = f"{float(record['amount']):.2f}"
    money = {amount, "¥" + amount}
    reason = compact(record["reason"])
    # 允许缘由换行，必须匹配若干完整连续行。
    reason_found = any("".join(lines[i:j]) == reason for i in range(len(lines))
                       for j in range(i + 1, len(lines) + 1))
    if not (dept and dept in {compact(s) for s in header}
            and compact(record["employee"]) in lines and dates.intersection(lines)
            and money.intersection(lines) and reason and reason_found):
        raise ValueError("截图中的栏头、姓名、日期、金额或缘由未通过本地文字核验")
    if ambiguous and (not record.get("number") or record["number"] not in lines):
        raise ValueError("多条记录卡面相同，需在看板卡片显示扣款编号后再裁切")


def check_crop(source, column, index, record, ambiguous):
    y0, y1 = column.cards[index]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        header = source.crop(column.x0, column.y0, column.x1, column.cards[0][0])
        body = source.crop(column.x0, y0, column.x1, y1)
        for name, part in [("header", header), ("body", body)]:
            write_png(part, work / (name + ".png"))
        verify_card_text(read_lines(work / "header.png", work), read_lines(work / "body.png", work),
                         record, ambiguous)
