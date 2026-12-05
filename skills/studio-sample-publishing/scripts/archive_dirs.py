"""Record, create or verify the required theme directories, including empty ones."""
import argparse
import json
from pathlib import Path, PureWindowsPath


def snapshot(template):
    paths = []
    def visit(parent):
        for child in sorted(parent.iterdir()):
            if child.name == "服装图":
                continue
            if child.is_symlink():
                raise ValueError(f"模板含链接：{child}")
            if child.is_dir():
                paths.append(child.relative_to(template).as_posix())
                visit(child)
    visit(template)
    return paths


def check(root, paths, create=False):
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"主题根目录异常：{root}")
    if not isinstance(paths, list) or not paths:
        raise ValueError("目录清单为空或格式错误")
    for entry in paths:
        if not isinstance(entry, str) or PureWindowsPath(entry).drive or "\\" in entry:
            raise ValueError(f"无效相对目录：{entry}")
        current = root
        for part in entry.split("/"):
            if part in ("", ".", "..", "服装图"):
                raise ValueError(f"无效相对目录：{entry}")
            current = current / part
            if current.is_symlink():
                raise ValueError(f"目录位置为链接：{current}")
            if create:
                current.mkdir(exist_ok=True)
            if not current.is_dir():
                raise ValueError(f"缺少目录：{current}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["snapshot", "ensure", "verify"])
    parser.add_argument("root", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "snapshot":
            paths = snapshot(args.root)
            check(args.root, paths)
            with args.manifest.open("x", encoding="utf-8") as stream:
                json.dump(paths, stream, ensure_ascii=False, indent=2)
        else:
            check(args.root, json.loads(args.manifest.read_text(encoding="utf-8")),
                  create=args.action == "ensure")
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
