"""Install repository skills safely with automatic backup. Python 3.9+."""
from __future__ import annotations
import argparse
import os
import shutil
from datetime import datetime
from pathlib import Path

IGNORE_PATTERNS = ('__pycache__', '*.pyc', '*.pyo', '.DS_Store')


def parse_args() -> argparse.Namespace:
    default_home = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Execute installation (default: preview only)')
    parser.add_argument('--link', action='store_true', help='Link directly to skills in this repository')
    destinations = parser.add_mutually_exclusive_group()
    destinations.add_argument('--target', type=Path, help='Target skills directory (default: Codex)')
    destinations.add_argument('--both', action='store_true', help='Link skills into both Codex and Zcode')
    parser.set_defaults(codex_target=default_home / 'skills')
    parser.add_argument('--skill', action='append', dest='skills', help='Install only specified skill ID (repeatable)')
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    repo_root = Path(__file__).resolve().parents[1]
    skills_dir = repo_root / 'skills'
    if not skills_dir.is_dir():
        raise SystemExit(f'Skills directory missing: {skills_dir}')

    all_sources = {
        p.name: p
        for p in sorted(skills_dir.iterdir())
        if p.is_dir() and (p / 'SKILL.md').is_file()
    }

    if args.skills:
        missing = [name for name in args.skills if name not in all_sources]
        if missing:
            raise SystemExit(f"Skill not found: {', '.join(missing)}")
        sources = [all_sources[name] for name in dict.fromkeys(args.skills)]
    else:
        sources = list(all_sources.values())

    target_roots = [args.target or args.codex_target]
    if args.both:
        target_roots.append(Path.home() / '.zcode' / 'skills')
    target_roots = list(dict.fromkeys(root.resolve() for root in target_roots))

    # Validate both platforms before writing any links.
    resolved_targets: list[Path] = []
    for target_root in target_roots:
        validate_targets(skills_dir.resolve(), target_root, sources, resolved_targets)
    if not sources:
        print('No skills found in skills/ yet.')
        return

    for target_root in target_roots:
        install(target_root, sources, apply=args.apply, link=args.link or args.both)

    if not args.apply:
        print('Preview only. Run with --apply to install.')


def validate_targets(
    source_root: Path, target_root: Path, sources: list[Path], resolved_targets: list[Path]
) -> None:
    target_root_resolved = target_root.resolve()
    if (
        target_root_resolved == source_root
        or source_root in target_root_resolved.parents
        or target_root_resolved in source_root.parents
    ):
        raise SystemExit(f'Source and target overlap: {target_root}')

    if target_root.exists() and not target_root.is_dir():
        raise SystemExit(f'Target must be a directory: {target_root}')

    for source in sources:
        target = target_root / source.name
        resolved = target.resolve()
        if target.is_symlink() and resolved == source.resolve():
            continue
        if resolved == source_root or source_root in resolved.parents or resolved in source_root.parents:
            raise SystemExit(f'Source and target overlap: {target}')
        if target.is_symlink() and not target.is_dir():
            raise SystemExit(f'Broken or non-directory skill link: {target}')
        if target.exists() and not target.is_dir():
            raise SystemExit(f'Skill target must be a directory: {target}')
        if target.is_symlink() and any(p.is_symlink() for p in resolved.rglob('*')):
            raise SystemExit(f'Nested links require manual review: {resolved}')
        if any(
            resolved == other or resolved in other.parents or other in resolved.parents
            for other in resolved_targets
        ):
            raise SystemExit(f'Skill destinations overlap: {target}')
        resolved_targets.append(resolved)


def install(target_root: Path, sources: list[Path], *, apply: bool, link: bool) -> None:
    backup_root = target_root.parent / 'skill-backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    ignore = shutil.ignore_patterns(*IGNORE_PATTERNS)

    for source in sources:
        target = target_root / source.name
        print(f'{source.name} -> {target}')
        if target.is_symlink() and target.resolve() == source.resolve():
            print('  Already linked to repository')
            continue
        if not apply:
            continue

        target_root.mkdir(parents=True, exist_ok=True)
        if link:
            backup = backup_root / source.name
            has_target = target.exists() or target.is_symlink()
            if has_target:
                backup_root.mkdir(parents=True, exist_ok=True)
                target.rename(backup)
                print(f'  Backup: {backup}')
            try:
                target.symlink_to(source.resolve(), target_is_directory=True)
            except OSError:
                if has_target:
                    backup.rename(target)
                raise
            continue

        if target.is_symlink():
            resolved = target.resolve(strict=True)
            backup_root.mkdir(parents=True, exist_ok=True)
            shutil.copytree(resolved, backup_root / source.name)
            print(f'  Backup: {backup_root / source.name}')
            shutil.copytree(source, resolved, dirs_exist_ok=True, ignore=ignore)
            continue

        if target.exists():
            backup_root.mkdir(parents=True, exist_ok=True)
            target.rename(backup_root / source.name)
            print(f'  Backup: {backup_root / source.name}')

        shutil.copytree(source, target, ignore=ignore)


if __name__ == '__main__':
    main()
