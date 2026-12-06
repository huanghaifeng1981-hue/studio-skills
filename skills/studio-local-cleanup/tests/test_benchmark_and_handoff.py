"""Milestone 3 unit & integration tests: PS Review Pack (JSX + Alpha + Preview) & Benchmark Arena."""

from __future__ import annotations

import base64
import json
import re
import subprocess
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

from mile_cleanup.plugins.handoff.photocraft_review_pack import (
    PhotoCraftReviewPackExporter,
    find_photocraft_cli,
)
from mile_cleanup.schemas import (
    BBoxXYXY,
    BenchmarkSuiteReport,
    DefectAction,
    DefectCategory,
    DefectRouteDecision,
    DetectedDefect,
    ImageRoutePlan,
    ImageState,
    PluginSpecConfig,
    PrivacyConfig,
)
from mile_cleanup.tools.generate_demo_benchmark import run_synthetic_demo_benchmark


def test_photocraft_review_pack_exports_multilayer_pcraft_psd_and_alpha(
    tmp_path: Path,
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Verify review pack outputs red-box preview, Alpha mask PNG, and headless 4-layer .pcraft/.psd."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)
    expected_icc = p3_orientation6_sample["icc_bytes"]

    hand_defect = DetectedDefect(
        defect_id="hand_01",
        category=DefectCategory.ADULT_HAND,
        bbox=BBoxXYXY(x0=250, y0=40, x1=330, y1=120),
        confidence=0.98,
        source_plugin="vlm_qwen3_local_3090",
    )
    spot_defect = DetectedDefect(
        defect_id="spot_01",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=174, y0=236, x1=186, y1=248),
        confidence=0.92,
        source_plugin="cv_spot_screener",
    )
    plan = ImageRoutePlan(
        state=ImageState.REVIEW,
        decisions=[
            DefectRouteDecision(
                defect=hand_defect,
                action=DefectAction.REVIEW,
                reason_code="generative_blocked_near_subject:adult_hand",
            ),
            DefectRouteDecision(
                defect=spot_defect,
                action=DefectAction.REPAIR_SMALL,
                reason_code="auto_repair_small:max_side=12<=20",
            ),
        ],
        summary_reason="routed_to_review(1):generative_blocked_near_subject:adult_hand",
    )

    prepaint_rgba = np.zeros((480, 360, 4), dtype=np.uint8)
    prepaint_rgba[40:120, 250:330] = (210, 206, 200, 255)

    exporter = PhotoCraftReviewPackExporter(
        plugin_id="photocraft_review_pack",
        spec=PluginSpecConfig(kind="photocraft_pack", export_psd_copy=True),
        privacy=PrivacyConfig(),
    )
    pack_dir = tmp_path / "review_pack_out"
    manifest_path = exporter.export_review_pack(
        source_path=src_path,
        output_dir=pack_dir,
        plan=plan,
        guide_masks={"ai_prepaint_rgba": prepaint_rgba},
    )

    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["editor"] == "PhotoCraft"
    assert manifest["red_box_preview_jpg"] == "red_box_preview.jpg"
    assert manifest["guide_overlay_png"] == "guide_overlay.png"
    assert manifest["alpha_selection_png"] == "hazard_alpha_selection.png"
    assert manifest["ai_prepaint_layer_png"] == "ai_prepaint_layer.png"

    # 1. Red-box preview JPG exists, is upright (360x480), and preserves Display P3 ICC
    with Image.open(pack_dir / "red_box_preview.jpg") as prev_im:
        assert prev_im.size == (360, 480)
        assert prev_im.info.get("icc_profile") == expected_icc

    # 2. Alpha selection PNG is grayscale 360x480, bright white inside hazard bbox and 0 far away
    with Image.open(pack_dir / "hazard_alpha_selection.png") as alpha_im:
        assert alpha_im.mode == "L"
        assert alpha_im.size == (360, 480)
        alpha_arr = np.asarray(alpha_im, dtype=np.uint8)
    assert int(alpha_arr[80, 290]) == 255  # Inside adult_hand box
    assert int(alpha_arr[400, 100]) == 0  # Clean far background

    # 3. When photocraft-cli is installed on host, verify real 4-layer .pcraft and .psd structure
    cli_bin = find_photocraft_cli()
    if cli_bin is not None:
        pcraft_path = pack_dir / manifest["photocraft_doc"]
        psd_path = pack_dir / manifest["psd_compat_doc"]
        assert pcraft_path.is_file()
        assert psd_path.is_file()

        info_res = subprocess.run(
            [str(cli_bin), "info", str(pcraft_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        doc_info = json.loads(info_res.stdout)
        assert (doc_info["width"], doc_info["height"]) == (360, 480)
        layer_names = [l["name"] for l in doc_info["layers"]]
        assert len(layer_names) == 4
        assert any("红框穿帮定位参考层" in n for n in layer_names)
        assert any("人工局部清理层" in n for n in layer_names)
        pre_layer = next(l for l in doc_info["layers"] if "预修候选层" in l["name"])
        assert pre_layer["hasMask"] is True


def test_benchmark_arena_stratified_metrics_and_static_html(tmp_path: Path) -> None:
    """Verify full benchmark CLI run, <1% blue false-kill redline gate, and embedded 1:1 Base64 HTML crops."""
    html_path = run_synthetic_demo_benchmark(tmp_path / "bench_work", html_name="benchmark_demo.html")
    assert html_path.is_file()

    metrics_json = html_path.parent / "benchmark_metrics.json"
    assert metrics_json.is_file()
    report = BenchmarkSuiteReport.model_validate_json(metrics_json.read_text(encoding="utf-8"))
    assert report.total_gt_images == 3
    assert len(report.results) == 3

    by_id = {r.run_id: r for r in report.results}

    # Candidate A (default_3090_lama) & Candidate B (comfyui_3090_workflow) must PASS all redlines
    for safe_id in ("default_3090_lama", "comfyui_3090_workflow"):
        m = by_id[safe_id]
        assert m.red_precision == 1.0
        assert m.red_recall == 1.0
        assert m.green_hit_rate == 1.0
        assert m.blue_false_kills == 0
        assert m.blue_false_kill_rate == 0.0
        assert m.blue_redline_passed is True
        assert m.zero_outside_mask_rate == 1.0
        assert m.icc_preserved_rate == 1.0
        assert m.overall_passed is True
        assert m.timing_mean_ms.total_ms > 0.0

    # Candidate C (ablation_no_vlm_verify) intentionally skips >400px² patch verification -> kills blue buttons -> BLOCKED!
    bad = by_id["ablation_no_vlm_verify"]
    assert bad.blue_false_kills >= 1
    assert bad.blue_false_kill_rate >= 0.01
    assert bad.blue_redline_passed is False
    assert bad.overall_passed is False

    # Inspect generated self-contained HTML dashboard structure & embedded Base64 1:1 PNGs
    html_text = html_path.read_text(encoding="utf-8")
    assert "PASS · 准予上线" in html_text
    assert "BLOCKED · 红线拦截" in html_text
    assert "触发 &ge; 1.0% 误杀红线!" in html_text
    assert "FALSE KILL · 蓝框误杀告警!" in html_text

    embedded_b64_pngs = re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html_text)
    # 6 GT boxes * (2 orig versions + 3 engines * 2 [out + heatmap]) >= 40 embedded 1:1 PNGs
    assert len(embedded_b64_pngs) >= 40
    with Image.open(BytesIO(base64.b64decode(embedded_b64_pngs[0]))) as sample_crop:
        assert sample_crop.size == (160, 160)
        assert sample_crop.mode == "RGB"
