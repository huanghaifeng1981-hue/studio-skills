"""Reserve one four-digit theme number in an existing shared registry."""
import argparse
import re
from pathlib import Path
from uuid import UUID


def reserve(registry, number, task_id):
    if not re.fullmatch(r"[0-9]{4}", number):
        raise ValueError("编号须为四位数字")
    owner = str(UUID(task_id))
    slot = registry / number
    marker = slot / owner
    try:
        slot.mkdir()
    except FileExistsError:
        if slot.is_symlink() or not slot.is_dir():
            raise ValueError("编号位置异常，请核实")
        entries = list(slot.iterdir())
        if entries == [marker] and not marker.is_symlink() and marker.is_dir():
            return True
        if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
            if str(UUID(entries[0].name)) == entries[0].name:
                return False
        raise ValueError("预留记录不完整，请复查原编号")
    marker.mkdir()
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("number")
    parser.add_argument("task_id")
    args = parser.parse_args()
    try:
        owned = reserve(args.registry, args.number, args.task_id)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"预留状态待核实：{exc}\n")
    if not owned:
        parser.exit(2, "编号已由其他任务预留\n")
    print("已核实本任务拥有该编号")
