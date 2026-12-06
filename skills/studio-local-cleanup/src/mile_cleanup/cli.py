"""Command-line interface for mile-local-cleanup V0.2 (ingest-dataset / prod / rerun)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from mile_cleanup.core.evaluator import run_benchmark_suite
from mile_cleanup.core.pipeline import CleanupPipeline, load_manifest_records
from mile_cleanup.schemas import (
    BenchmarkCandidateSpec,
    BenchmarkSuiteConfig,
    ImageState,
    load_benchmark_suite_config,
    load_engines_config,
    load_routes_config,
)
from mile_cleanup.tools.ingest_ps_labels import ingest_ps_dataset

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENGINES_YAML = PACKAGE_ROOT / "config" / "engines.yaml"
DEFAULT_ROUTES_YAML = PACKAGE_ROOT / "config" / "routes.yaml"
DEFAULT_BENCHMARK_YAML = PACKAGE_ROOT / "config" / "benchmark_profiles.yaml"


def _add_common_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--engines",
        type=Path,
        default=DEFAULT_ENGINES_YAML,
        help="Base engines.yaml path (default: package config/engines.yaml)",
    )
    parser.add_argument(
        "--engines-override",
        type=Path,
        default=None,
        help="Optional local override YAML (e.g. StudioData/config/studio-local-cleanup/engines.local.yaml)",
    )
    parser.add_argument(
        "--routes",
        type=Path,
        default=DEFAULT_ROUTES_YAML,
        help="Base routes.yaml path (default: package config/routes.yaml)",
    )
    parser.add_argument(
        "--routes-override",
        type=Path,
        default=None,
        help="Optional local routes override YAML",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help="Active engine profile name override (e.g. default_local / comfyui_local)",
    )
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=None,
        help="Explicit dataset directory (for few_shot_bank or label ingestion)",
    )


def _resolve_few_shot_bank(engines_cfg: object, explicit_dataset_dir: Path | None) -> Path | None:
    if explicit_dataset_dir is not None:
        bank = explicit_dataset_dir / "few_shot_bank"
        return bank if bank.is_dir() else None
    storage = getattr(engines_cfg, "storage", None)
    if storage is not None:
        cand = Path(storage.dataset_mount_dir).expanduser() / "few_shot_bank"
        if cand.is_dir():
            return cand
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mile-cleanup",
        description="米乐摄影局部清理自动化管线 (mile-local-cleanup V0.2)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. ingest-dataset (with alias ingest-labels)
    p_ingest = sub.add_parser(
        "ingest-dataset",
        aliases=["ingest-labels"],
        help="解析 PS 三色标注层 (.png/.psd) 生成 ground_truth.jsonl 与 256x256 few_shot_bank/",
    )
    _add_common_config_args(p_ingest)

    # 2. prod (with alias run)
    p_prod = sub.add_parser(
        "prod",
        aliases=["run"],
        help="执行生产批处理局部净片流水线并输出 batch_summary.json",
    )
    p_prod.add_argument("--input-dir", type=Path, required=True, help="飞思转档全尺寸 JPG 输入目录")
    p_prod.add_argument("--output-dir", type=Path, required=True, help="批次输出目录")
    p_prod.add_argument(
        "--backdrop-polish",
        action="store_true",
        help="开启棚拍纯色无缝背景纸整纸精修（自动消除地面水平折痕/鞋印并做边缘保持匀光，人物主体严格零改动）",
    )
    _add_common_config_args(p_prod)

    # 3. rerun
    p_rerun = sub.add_parser(
        "rerun",
        help="按 photo_id 单张或多张重跑并自动归档旧版本至 history/<photo_id>/",
    )
    p_rerun.add_argument("--batch-dir", type=Path, required=True, help="既有批次输出目录")
    p_rerun.add_argument(
        "--photo-id",
        action="append",
        dest="photo_ids",
        default=[],
        help="指定要重跑的 photo_id（可重复传入多次）",
    )
    p_rerun.add_argument(
        "--all-errors",
        action="store_true",
        help="自动选中当前批次 manifest.jsonl 中所有状态为 error 的 photo_id 重跑",
    )
    p_rerun.add_argument("--input-dir", type=Path, default=None, help="可选源图目录兜底")
    p_rerun.add_argument(
        "--backdrop-polish",
        action="store_true",
        help="开启棚拍纯色无缝背景纸整纸精修（人物主体严格零改动）",
    )
    _add_common_config_args(p_rerun)

    # 4. benchmark
    p_bench = sub.add_parser(
        "benchmark",
        help="在同一批标准样本库上运行多引擎赛马对比并生成单文件静态 HTML 看板",
    )
    p_bench.add_argument("--output-dir", type=Path, required=True, help="赛马评测输出目录")
    p_bench.add_argument(
        "--benchmark-config",
        type=Path,
        default=DEFAULT_BENCHMARK_YAML,
        help="赛马配置模板 YAML (default: config/benchmark_profiles.yaml)",
    )
    p_bench.add_argument(
        "--benchmark-override",
        type=Path,
        default=None,
        help="可选赛马候选覆盖 YAML",
    )
    p_bench.add_argument(
        "--profiles",
        nargs="*",
        default=None,
        help="快捷指定参赛 profile 列表（传入时覆盖 benchmark_profiles.yaml 中的 candidates）",
    )
    p_bench.add_argument(
        "--html-name",
        type=str,
        default="benchmark_report.html",
        help="生成的静态 HTML 看板文件名 (例如 benchmark_demo.html)",
    )
    _add_common_config_args(p_bench)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    engines_cfg = load_engines_config(args.engines, args.engines_override)
    routes_cfg = load_routes_config(args.routes, args.routes_override)

    if args.command in ("ingest-dataset", "ingest-labels"):
        ds_dir = engines_cfg.storage.resolve_dataset_dir(args.dataset_dir)
        records = ingest_ps_dataset(ds_dir)
        total_boxes = sum(len(r.boxes) for r in records)
        out = {
            "command": "ingest-dataset",
            "dataset_dir": str(ds_dir),
            "paired_images": len(records),
            "total_boxes": total_boxes,
            "ground_truth_jsonl": str(ds_dir / "ground_truth.jsonl"),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "benchmark":
        ds_dir = engines_cfg.storage.resolve_dataset_dir(args.dataset_dir)
        suite_cfg = load_benchmark_suite_config(args.benchmark_config, args.benchmark_override)
        if args.profiles:
            custom_cands = [
                BenchmarkCandidateSpec(
                    run_id=prof,
                    title=f"Profile: {prof}",
                    profile=prof,
                )
                for prof in args.profiles
            ]
            suite_cfg = BenchmarkSuiteConfig(
                version=suite_cfg.version,
                gates=suite_cfg.gates,
                cost_model=suite_cfg.cost_model,
                visual_report=suite_cfg.visual_report,
                candidates=custom_cands,
            )
        report = run_benchmark_suite(
            dataset_dir=ds_dir,
            output_dir=args.output_dir,
            base_engines_cfg=engines_cfg,
            base_routes_cfg=routes_cfg,
            suite_cfg=suite_cfg,
            html_filename=args.html_name,
        )
        print(report.model_dump_json(indent=2))
        return 0

    few_shot_dir = _resolve_few_shot_bank(engines_cfg, args.dataset_dir)
    pipeline = CleanupPipeline(
        engines_cfg=engines_cfg,
        routes_cfg=routes_cfg,
        profile_name=args.profile,
        few_shot_bank_dir=few_shot_dir,
        backdrop_polish=bool(getattr(args, "backdrop_polish", False)),
    )

    if args.command in ("prod", "run"):
        summary = pipeline.run_batch(input_dir=args.input_dir, batch_dir=args.output_dir)
        print(summary.model_dump_json(indent=2))
        return 0

    if args.command == "rerun":
        target_ids = list(dict.fromkeys(args.photo_ids))
        if args.all_errors:
            existing = load_manifest_records(args.batch_dir)
            for pid, rec in existing.items():
                if rec.state == ImageState.ERROR and pid not in target_ids:
                    target_ids.append(pid)
        if not target_ids:
            raise SystemExit("No photo_id specified for rerun (pass --photo-id <ID> or --all-errors).")

        summary = pipeline.rerun_photos(
            batch_dir=args.batch_dir,
            photo_ids=target_ids,
            fallback_input_dir=args.input_dir,
        )
        print(summary.model_dump_json(indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
