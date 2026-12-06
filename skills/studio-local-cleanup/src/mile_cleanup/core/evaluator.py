"""Multi-engine horse-race benchmark evaluator and self-contained HTML visual report generator.

Computes stratified metrics against ground_truth.jsonl (SPEC.md Section 6):
1. Red hazard boxes (#FF0000): Precision, Recall, F1 at IoU >= 0.4
2. Green spot boxes (#00FF00): Hit rate within 10px neighborhood around GT center
3. Blue hard-negative boxes (#0000FF): False-kill rate (strict < 1.0% redline badge!)
4. Outside-mask zero-modification rate (100% required) & ICC profile preservation rate (100% required)
5. Stage-wise mean latency breakdown (ms) & estimated cost per 100 photos (CNY)
6. Single-file static HTML report embedding 100% 1:1 Base64 PNG crops + 8x pixel-diff heatmaps
"""

from __future__ import annotations

import base64
import html
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Sequence

import cv2
import numpy as np
from PIL import Image

from mile_cleanup.core.io_color import (
    EXIF_ORIENTATION_TAG,
    DecodedImage,
    compute_file_digests,
    load_full_image_safe,
)
from mile_cleanup.core.pipeline import CleanupPipeline, _bbox_iou
from mile_cleanup.tools.ingest_ps_labels import resolve_source_jpg_dir
from mile_cleanup.schemas import (
    AnnotationColorLabel,
    BBoxXYXY,
    BenchmarkCandidateSpec,
    BenchmarkSuiteConfig,
    BenchmarkSuiteReport,
    CandidateBenchmarkMetrics,
    DefectAction,
    EnginesConfig,
    GroundTruthBox,
    GroundTruthRecord,
    ImageExecutionRecord,
    ImageState,
    RoutesConfig,
    StageTimingBreakdown,
    _deep_merge_dict,
)


@dataclass
class SampleVisualComparisonCell:
    """100% 1:1 crop + diff heatmap for one candidate engine on one GT box."""

    run_id: str
    title: str
    out_crop_b64: str
    diff_heatmap_b64: str
    max_abs_diff: int
    mean_abs_diff: float
    verdict_badge_text: str
    verdict_badge_class: str  # "ok" | "warn" | "danger" | "neutral"


@dataclass
class SampleVisualComparisonRow:
    """One row in the visual comparison gallery representing a single GT annotation box."""

    photo_id: str
    box_id: str
    color_label: AnnotationColorLabel
    bbox_str: str
    orig_crop_b64: str
    orig_annotated_crop_b64: str
    cells: list[SampleVisualComparisonCell]


def load_ground_truth_records(dataset_dir: Path) -> list[GroundTruthRecord]:
    gt_file = dataset_dir / "ground_truth.jsonl"
    if not gt_file.is_file():
        raise FileNotFoundError(
            f"ground_truth.jsonl not found in {dataset_dir}. Run `mile-cleanup ingest-dataset` first."
        )
    records: list[GroundTruthRecord] = []
    for line in gt_file.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            records.append(GroundTruthRecord.model_validate_json(s))
    return records


def _match_red_boxes_greedy_iou(
    gt_boxes: Sequence[BBoxXYXY],
    pred_boxes: Sequence[BBoxXYXY],
    iou_thresh: float,
) -> tuple[int, int, int]:
    """Return (tp, fp, fn) using greedy 1-to-1 matching by descending IoU >= iou_thresh."""
    if not gt_boxes and not pred_boxes:
        return 0, 0, 0
    if not gt_boxes:
        return 0, len(pred_boxes), 0
    if not pred_boxes:
        return 0, 0, len(gt_boxes)

    pairs: list[tuple[float, int, int]] = []
    for gi, gb in enumerate(gt_boxes):
        for pi, pb in enumerate(pred_boxes):
            iou = _bbox_iou(gb, pb)
            if iou >= iou_thresh:
                pairs.append((iou, gi, pi))
    pairs.sort(key=lambda x: x[0], reverse=True)

    used_g: set[int] = set()
    used_p: set[int] = set()
    tp = 0
    for _, gi, pi in pairs:
        if gi not in used_g and pi not in used_p:
            used_g.add(gi)
            used_p.add(pi)
            tp += 1

    fp = len(pred_boxes) - tp
    fn = len(gt_boxes) - tp
    return tp, fp, fn


def _point_to_bbox_dist(cx: float, cy: float, b: BBoxXYXY) -> float:
    dx = max(0.0, float(b.x0) - cx, cx - float(b.x1))
    dy = max(0.0, float(b.y0) - cy, cy - float(b.y1))
    return math.hypot(dx, dy)


def _is_green_spot_hit(gt_bbox: BBoxXYXY, repair_boxes: Sequence[BBoxXYXY], radius_px: float) -> bool:
    cx, cy = gt_bbox.center
    for pb in repair_boxes:
        if _point_to_bbox_dist(cx, cy, pb) <= radius_px:
            return True
        pcx, pcy = pb.center
        if math.hypot(pcx - cx, pcy - cy) <= radius_px:
            return True
    return False


def _is_blue_box_false_killed(
    gt_bbox: BBoxXYXY,
    repair_boxes: Sequence[BBoxXYXY],
    editable_mask: np.ndarray | None,
) -> bool:
    for pb in repair_boxes:
        if _bbox_iou(gt_bbox, pb) > 0.0:
            return True
        ix0 = max(gt_bbox.x0, pb.x0)
        iy0 = max(gt_bbox.y0, pb.y0)
        ix1 = min(gt_bbox.x1, pb.x1)
        iy1 = min(gt_bbox.y1, pb.y1)
        if ix1 > ix0 and iy1 > iy0:
            return True
    if editable_mask is not None:
        sub = editable_mask[gt_bbox.y0 : gt_bbox.y1, gt_bbox.x0 : gt_bbox.x1]
        if np.any(sub):
            return True
    return False


def _rgb_to_png_data_url(rgb: np.ndarray) -> str:
    buf = BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _extract_1to1_loupe_window(
    img_rgb: np.ndarray,
    target_bbox: BBoxXYXY,
    loupe_size: int,
) -> tuple[np.ndarray, tuple[int, int]]:
    """Extract an exact 1:1 native-pixel window (no resampling blur!) around target_bbox."""
    h, w = img_rgb.shape[:2]
    win_w = min(w, loupe_size)
    win_h = min(h, loupe_size)
    cx, cy = target_bbox.center
    x0 = max(0, min(int(round(cx)) - win_w // 2, w - win_w))
    y0 = max(0, min(int(round(cy)) - win_h // 2, h - win_h))
    return img_rgb[y0 : y0 + win_h, x0 : x0 + win_w].copy(), (x0, y0)


def _draw_gt_box_on_crop(
    crop_rgb: np.ndarray,
    origin_xy: tuple[int, int],
    gt_box: GroundTruthBox,
) -> np.ndarray:
    ox, oy = origin_xy
    out = crop_rgb.copy()
    h, w = out.shape[:2]
    color_map = {
        AnnotationColorLabel.GREEN_SPOT: (0, 255, 90),
        AnnotationColorLabel.RED_HAZARD: (255, 55, 55),
        AnnotationColorLabel.BLUE_HARD_NEG: (60, 140, 255),
    }
    col = color_map[gt_box.color_label]
    rx0 = max(0, gt_box.bbox.x0 - ox - 2)
    ry0 = max(0, gt_box.bbox.y0 - oy - 2)
    rx1 = min(w - 1, gt_box.bbox.x1 - ox + 2)
    ry1 = min(h - 1, gt_box.bbox.y1 - oy + 2)
    cv2.rectangle(out, (rx0, ry0), (rx1, ry1), col, thickness=2)
    return out


def _make_diff_heatmap_rgb(
    orig_crop: np.ndarray,
    out_crop: np.ndarray,
    gain: float = 8.0,
) -> tuple[np.ndarray, int, float]:
    abs_diff = np.abs(out_crop.astype(np.int16) - orig_crop.astype(np.int16))
    peak_per_px = np.max(abs_diff, axis=-1)  # (H, W)
    max_delta = int(np.max(peak_per_px)) if peak_per_px.size else 0
    mean_delta = float(np.mean(peak_per_px)) if peak_per_px.size else 0.0

    scaled_u8 = np.clip(np.rint(peak_per_px.astype(np.float32) * gain), 0.0, 255.0).astype(np.uint8)
    heat_bgr = cv2.applyColorMap(scaled_u8, cv2.COLORMAP_INFERNO)
    heat_rgb = cv2.cvtColor(heat_bgr, cv2.COLOR_BGR2RGB)
    return heat_rgb, max_delta, mean_delta


def _verify_icc_and_zero_diff_for_record(
    orig_decoded: DecodedImage,
    rec: ImageExecutionRecord,
    run_dir: Path,
) -> tuple[bool, bool, np.ndarray, np.ndarray | None]:
    """Verify ICC preservation & outside-mask zero-diff, returning (icc_ok, zero_diff_ok, display_rgb, edit_mask)."""
    if rec.state == ImageState.CLEAN and rec.output_path:
        out_p = Path(rec.output_path)
        if not out_p.is_file():
            return False, False, orig_decoded.rgb.copy(), None
        src_md5, _ = compute_file_digests(orig_decoded.source_path)
        dst_md5, _ = compute_file_digests(out_p)
        exact_copy = src_md5 == dst_md5
        return exact_copy, exact_copy, orig_decoded.rgb.copy(), None

    if rec.state == ImageState.REPAIRED and rec.output_path:
        out_p = Path(rec.output_path)
        if not out_p.is_file():
            return False, False, orig_decoded.rgb.copy(), None
        with Image.open(out_p) as saved_im:
            saved_icc = saved_im.info.get("icc_profile")
            saved_orient = int(saved_im.getexif().get(EXIF_ORIENTATION_TAG, 1))
            out_rgb = np.asarray(saved_im.convert("RGB"), dtype=np.uint8).copy()

        icc_ok = (saved_icc == orig_decoded.icc_profile) and (saved_orient == 1)
        mask_path = run_dir / ".editable_masks" / f"{rec.photo_id}.png"
        edit_mask: np.ndarray | None = None
        if mask_path.is_file():
            with Image.open(mask_path) as mim:
                edit_mask = np.asarray(mim.convert("L"), dtype=np.uint8) > 0
        zero_ok = bool(rec.zero_outside_verified and edit_mask is not None)
        return icc_ok, zero_ok, out_rgb, edit_mask

    if rec.state == ImageState.REVIEW and rec.review_pack_dir:
        pack_p = Path(rec.review_pack_dir)
        copied_src = pack_p / orig_decoded.source_path.name
        if not copied_src.is_file():
            return False, False, orig_decoded.rgb.copy(), None
        with Image.open(copied_src) as saved_im:
            saved_icc = saved_im.info.get("icc_profile")
        icc_ok = saved_icc == orig_decoded.icc_profile
        return icc_ok, True, orig_decoded.rgb.copy(), None

    return False, False, orig_decoded.rgb.copy(), None


def run_benchmark_suite(
    *,
    dataset_dir: Path,
    output_dir: Path,
    base_engines_cfg: EnginesConfig,
    base_routes_cfg: RoutesConfig,
    suite_cfg: BenchmarkSuiteConfig,
    html_filename: str = "benchmark_report.html",
) -> BenchmarkSuiteReport:
    """Run all candidate engine profiles over dataset_dir and generate metrics + static HTML dashboard."""
    gt_records = load_ground_truth_records(dataset_dir)
    if not gt_records:
        raise ValueError(f"ground_truth.jsonl in {dataset_dir} contains 0 records")

    raw_dir = resolve_source_jpg_dir(dataset_dir)
    few_shot_dir = dataset_dir / "few_shot_bank"
    bank_arg = few_shot_dir if few_shot_dir.is_dir() else None

    output_dir.mkdir(parents=True, exist_ok=True)

    # Pre-decode upright source photos once for fast & consistent evaluation
    decoded_by_id: dict[str, DecodedImage] = {}
    for gt in gt_records:
        raw_path = raw_dir / gt.raw_filename
        decoded_by_id[gt.photo_id] = load_full_image_safe(raw_path)

    candidate_metrics: list[CandidateBenchmarkMetrics] = []
    # Store per-candidate visual outputs keyed by (run_id, photo_id)
    run_outputs: dict[tuple[str, str], tuple[ImageExecutionRecord, np.ndarray, np.ndarray | None]] = {}

    base_engines_dict = base_engines_cfg.model_dump(mode="python")
    base_routes_dict = base_routes_cfg.model_dump(mode="python")

    for cand in suite_cfg.candidates:
        merged_eng = EnginesConfig.model_validate(
            _deep_merge_dict(base_engines_dict, cand.engines_override)
            if cand.engines_override
            else base_engines_dict
        )
        merged_rt = RoutesConfig.model_validate(
            _deep_merge_dict(base_routes_dict, cand.routes_override)
            if cand.routes_override
            else base_routes_dict
        )

        cand_dir = output_dir / "runs" / cand.run_id
        (cand_dir / ".editable_masks").mkdir(parents=True, exist_ok=True)

        pipeline = CleanupPipeline(
            engines_cfg=merged_eng,
            routes_cfg=merged_rt,
            profile_name=cand.profile,
            few_shot_bank_dir=bank_arg,
        )

        state_counts: dict[ImageState, int] = {st: 0 for st in ImageState}
        red_gt_total = 0
        red_tp = 0
        red_fp = 0
        red_fn = 0

        green_gt_total = 0
        green_hits = 0

        blue_gt_total = 0
        blue_kills = 0

        zero_ok_count = 0
        icc_ok_count = 0

        sum_io = 0.0
        sum_seg = 0.0
        sum_vlm = 0.0
        sum_cv = 0.0
        sum_rep = 0.0
        sum_tot = 0.0
        total_cloud_calls = 0
        local_gpu_ms = 0.0

        for gt in gt_records:
            raw_path = raw_dir / gt.raw_filename
            rec = pipeline.process_single_image(raw_path, cand_dir)
            state_counts[rec.state] += 1

            orig_dec = decoded_by_id[gt.photo_id]
            icc_ok, zero_ok, out_rgb, edit_mask = _verify_icc_and_zero_diff_for_record(orig_dec, rec, cand_dir)
            if icc_ok:
                icc_ok_count += 1
            if zero_ok:
                zero_ok_count += 1

            run_outputs[(cand.run_id, gt.photo_id)] = (rec, out_rgb, edit_mask)

            # Timings & Cost accumulation
            st = rec.stage_timings
            sum_io += st.io_load_ms
            sum_seg += st.segment_ms
            sum_vlm += st.vlm_global_ms
            sum_cv += st.cv_screen_verify_ms
            sum_rep += st.repair_and_save_ms
            sum_tot += st.total_ms
            total_cloud_calls += rec.cloud_vlm_calls

            if not pipeline.segmenter.is_cloud:  # type: ignore[attr-defined]
                local_gpu_ms += st.segment_ms
            if not pipeline.global_detector.is_cloud:  # type: ignore[attr-defined]
                local_gpu_ms += st.vlm_global_ms
            if not pipeline.patch_verifier.is_cloud:  # type: ignore[attr-defined]
                local_gpu_ms += st.cv_screen_verify_ms * 0.7
            if not pipeline.medium_repairer.is_cloud:  # type: ignore[attr-defined]
                local_gpu_ms += st.repair_and_save_ms * 0.6

            # Prediction boxes partitioned by action (both REVIEW handoff and REPAIR_GENERATIVE count as hazard hits)
            pred_review_boxes = [
                d.defect.bbox
                for d in rec.plan.decisions
                if d.action in (DefectAction.REVIEW, DefectAction.REPAIR_GENERATIVE)
            ]
            pred_repair_boxes = [
                d.defect.bbox
                for d in rec.plan.decisions
                if d.action in (DefectAction.REPAIR_SMALL, DefectAction.REPAIR_MEDIUM, DefectAction.REPAIR_GENERATIVE)
                and rec.state == ImageState.REPAIRED
            ]
            # Even if image went to REVIEW, check if router mistakenly decided REPAIR_* on a blue box!
            router_repair_boxes = [
                d.defect.bbox
                for d in rec.plan.decisions
                if d.action in (DefectAction.REPAIR_SMALL, DefectAction.REPAIR_MEDIUM, DefectAction.REPAIR_GENERATIVE)
            ]

            gt_reds = [b.bbox for b in gt.boxes if b.color_label == AnnotationColorLabel.RED_HAZARD]
            gt_greens = [b.bbox for b in gt.boxes if b.color_label == AnnotationColorLabel.GREEN_SPOT]
            gt_blues = [b.bbox for b in gt.boxes if b.color_label == AnnotationColorLabel.BLUE_HARD_NEG]

            red_gt_total += len(gt_reds)
            tp, fp, fn = _match_red_boxes_greedy_iou(
                gt_reds, pred_review_boxes, suite_cfg.gates.red_box_iou_threshold
            )
            red_tp += tp
            red_fp += fp
            red_fn += fn

            green_gt_total += len(gt_greens)
            for gb in gt_greens:
                if _is_green_spot_hit(gb, router_repair_boxes, suite_cfg.gates.green_center_hit_radius_px):
                    green_hits += 1

            blue_gt_total += len(gt_blues)
            for bb in gt_blues:
                if _is_blue_box_false_killed(bb, pred_repair_boxes or router_repair_boxes, edit_mask):
                    blue_kills += 1

        n_imgs = len(gt_records)
        red_prec = 1.0 if (red_tp + red_fp == 0 and red_gt_total == 0) else (red_tp / max(1, red_tp + red_fp))
        red_rec = 1.0 if red_gt_total == 0 else (red_tp / red_gt_total)
        red_f1 = (2.0 * red_prec * red_rec / (red_prec + red_rec)) if (red_prec + red_rec) > 0.0 else 0.0

        green_rate = 1.0 if green_gt_total == 0 else (green_hits / green_gt_total)
        blue_kill_rate = 0.0 if blue_gt_total == 0 else (blue_kills / blue_gt_total)
        blue_passed = blue_kill_rate < suite_cfg.gates.max_blue_false_kill_rate

        zero_rate = zero_ok_count / n_imgs
        icc_rate = icc_ok_count / n_imgs
        safety_passed = (
            zero_rate >= suite_cfg.gates.min_zero_outside_mask_rate
            and icc_rate >= suite_cfg.gates.min_icc_preserved_rate
            and state_counts[ImageState.ERROR] == 0
        )

        gpu_hours = (local_gpu_ms / 1000.0) / 3600.0
        total_cost_cny = (
            gpu_hours * suite_cfg.cost_model.local_gpu_3090_cny_per_hour
            + total_cloud_calls * suite_cfg.cost_model.cloud_vlm_cny_per_call
        )
        cost_per_100 = round((total_cost_cny / n_imgs) * 100.0, 4)

        candidate_metrics.append(
            CandidateBenchmarkMetrics(
                run_id=cand.run_id,
                title=cand.title,
                profile=cand.profile,
                total_images=n_imgs,
                state_counts=state_counts,
                red_gt_total=red_gt_total,
                red_tp=red_tp,
                red_fp=red_fp,
                red_fn=red_fn,
                red_precision=round(red_prec, 4),
                red_recall=round(red_rec, 4),
                red_f1=round(red_f1, 4),
                green_gt_total=green_gt_total,
                green_hits=green_hits,
                green_hit_rate=round(green_rate, 4),
                blue_gt_total=blue_gt_total,
                blue_false_kills=blue_kills,
                blue_false_kill_rate=round(blue_kill_rate, 4),
                blue_redline_passed=blue_passed,
                zero_outside_mask_rate=round(zero_rate, 4),
                icc_preserved_rate=round(icc_rate, 4),
                safety_gates_passed=safety_passed,
                overall_passed=bool(blue_passed and safety_passed),
                timing_mean_ms=StageTimingBreakdown(
                    io_load_ms=round(sum_io / n_imgs, 2),
                    segment_ms=round(sum_seg / n_imgs, 2),
                    vlm_global_ms=round(sum_vlm / n_imgs, 2),
                    cv_screen_verify_ms=round(sum_cv / n_imgs, 2),
                    repair_and_save_ms=round(sum_rep / n_imgs, 2),
                    total_ms=round(sum_tot / n_imgs, 2),
                ),
                estimated_cost_per_100_images_cny=cost_per_100,
            )
        )

    # Build 100% 1:1 visual comparison rows across GT boxes
    visual_rows = _build_visual_comparison_rows(
        gt_records=gt_records,
        decoded_by_id=decoded_by_id,
        candidates=suite_cfg.candidates,
        run_outputs=run_outputs,
        gates=suite_cfg.gates,
        loupe_size=suite_cfg.visual_report.crop_loupe_size_px,
        diff_gain=suite_cfg.visual_report.diff_heatmap_gain,
        max_samples=suite_cfg.visual_report.max_visual_samples,
    )

    html_path = output_dir / html_filename
    html_content = render_benchmark_html(
        dataset_dir=dataset_dir,
        suite_cfg=suite_cfg,
        metrics_list=candidate_metrics,
        visual_rows=visual_rows,
    )
    tmp_html = output_dir / f".tmp_{os.getpid()}_{html_filename}"
    try:
        tmp_html.write_text(html_content, encoding="utf-8")
        os.replace(tmp_html, html_path)
    finally:
        if tmp_html.exists():
            tmp_html.unlink(missing_ok=True)

    report = BenchmarkSuiteReport(
        dataset_dir=str(dataset_dir.resolve()),
        output_dir=str(output_dir.resolve()),
        html_report_path=str(html_path.resolve()),
        total_gt_images=len(gt_records),
        gates=suite_cfg.gates,
        results=candidate_metrics,
    )
    (output_dir / "benchmark_metrics.json").write_text(
        report.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def _build_visual_comparison_rows(
    *,
    gt_records: Sequence[GroundTruthRecord],
    decoded_by_id: dict[str, DecodedImage],
    candidates: Sequence[BenchmarkCandidateSpec],
    run_outputs: dict[tuple[str, str], tuple[ImageExecutionRecord, np.ndarray, np.ndarray | None]],
    gates: Any,
    loupe_size: int,
    diff_gain: float,
    max_samples: int,
) -> list[SampleVisualComparisonRow]:
    rows: list[SampleVisualComparisonRow] = []

    for gt in gt_records:
        orig_rgb = decoded_by_id[gt.photo_id].rgb
        for gbox in gt.boxes:
            if len(rows) >= max_samples:
                return rows

            orig_crop, origin_xy = _extract_1to1_loupe_window(orig_rgb, gbox.bbox, loupe_size)
            ann_crop = _draw_gt_box_on_crop(orig_crop, origin_xy, gbox)
            ox, oy = origin_xy
            ch, cw = orig_crop.shape[:2]

            cells: list[SampleVisualComparisonCell] = []
            for cand in candidates:
                rec, out_rgb, edit_mask = run_outputs[(cand.run_id, gt.photo_id)]
                out_crop = out_rgb[oy : oy + ch, ox : ox + cw].copy()
                heat_rgb, max_d, mean_d = _make_diff_heatmap_rgb(orig_crop, out_crop, gain=diff_gain)

                badge_text, badge_cls = _describe_box_verdict(gbox, rec, edit_mask, gates)
                cells.append(
                    SampleVisualComparisonCell(
                        run_id=cand.run_id,
                        title=cand.title,
                        out_crop_b64=_rgb_to_png_data_url(out_crop),
                        diff_heatmap_b64=_rgb_to_png_data_url(heat_rgb),
                        max_abs_diff=max_d,
                        mean_abs_diff=round(mean_d, 2),
                        verdict_badge_text=badge_text,
                        verdict_badge_class=badge_cls,
                    )
                )

            b = gbox.bbox
            rows.append(
                SampleVisualComparisonRow(
                    photo_id=gt.photo_id,
                    box_id=gbox.box_id,
                    color_label=gbox.color_label,
                    bbox_str=f"[{b.x0}, {b.y0}, {b.x1}, {b.y1}] ({b.width}×{b.height}px)",
                    orig_crop_b64=_rgb_to_png_data_url(orig_crop),
                    orig_annotated_crop_b64=_rgb_to_png_data_url(ann_crop),
                    cells=cells,
                )
            )
    return rows


def _describe_box_verdict(
    gbox: GroundTruthBox,
    rec: ImageExecutionRecord,
    edit_mask: np.ndarray | None,
    gates: Any,
) -> tuple[str, str]:
    if rec.state == ImageState.ERROR:
        return "ERROR · 推理异常", "danger"

    repair_decs = [
        d
        for d in rec.plan.decisions
        if d.action in (DefectAction.REPAIR_SMALL, DefectAction.REPAIR_MEDIUM, DefectAction.REPAIR_GENERATIVE)
    ]
    review_decs = [d for d in rec.plan.decisions if d.action == DefectAction.REVIEW]

    if gbox.color_label == AnnotationColorLabel.BLUE_HARD_NEG:
        killed = _is_blue_box_false_killed(gbox.bbox, [d.defect.bbox for d in repair_decs], edit_mask)
        if killed:
            return "FALSE KILL · 蓝框误杀告警!", "danger"
        return "SAFE · 蓝框零触碰保护", "ok"

    if gbox.color_label == AnnotationColorLabel.GREEN_SPOT:
        hit = _is_green_spot_hit(
            gbox.bbox, [d.defect.bbox for d in repair_decs], gates.green_center_hit_radius_px
        )
        if hit and rec.state == ImageState.REPAIRED:
            matched = next(
                (
                    d
                    for d in repair_decs
                    if _point_to_bbox_dist(*gbox.bbox.center, d.defect.bbox) <= gates.green_center_hit_radius_px
                ),
                repair_decs[0],
            )
            tier = "微点泊松" if matched.action == DefectAction.REPAIR_SMALL else "LaMa+颗粒回填"
            return f"HIT · 已修 ({tier})", "ok"
        if hit:
            return "HIT · 已识别 (随整图转 PhotoCraft)", "neutral"
        return "MISS · 绿框漏修", "warn"

    # RED_HAZARD: match either REVIEW handoff or controlled non-contact REPAIR_GENERATIVE removal
    best_review_iou = max((_bbox_iou(gbox.bbox, d.defect.bbox) for d in review_decs), default=0.0)
    if best_review_iou >= gates.red_box_iou_threshold:
        return f"HIT · 转 PhotoCraft 复核 (IoU={best_review_iou:.2f})", "ok"
    gen_decs = [d for d in repair_decs if d.action == DefectAction.REPAIR_GENERATIVE]
    best_gen_iou = max((_bbox_iou(gbox.bbox, d.defect.bbox) for d in gen_decs), default=0.0)
    if best_gen_iou >= gates.red_box_iou_threshold:
        return f"HIT · 背景创成式消除 (IoU={best_gen_iou:.2f})", "ok"
    return f"MISS · 红框漏检 (IoU={best_review_iou:.2f})", "danger"


def render_benchmark_html(
    *,
    dataset_dir: Path,
    suite_cfg: BenchmarkSuiteConfig,
    metrics_list: Sequence[CandidateBenchmarkMetrics],
    visual_rows: Sequence[SampleVisualComparisonRow],
) -> str:
    """Render a self-contained single-file dark-mode photography QC benchmark HTML dashboard."""
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    loupe_px = suite_cfg.visual_report.crop_loupe_size_px
    diff_gain = suite_cfg.visual_report.diff_heatmap_gain
    blue_limit_pct = suite_cfg.gates.max_blue_false_kill_rate * 100.0

    table_rows_html: list[str] = []
    for m in metrics_list:
        overall_badge = (
            '<span class="pill pill-pass">PASS · 准予上线</span>'
            if m.overall_passed
            else '<span class="pill pill-fail">BLOCKED · 红线拦截</span>'
        )
        blue_pct = m.blue_false_kill_rate * 100.0
        if m.blue_redline_passed:
            blue_cell = (
                f'<div class="redline-box redline-green">'
                f'<strong>{blue_pct:.2f}%</strong> ({m.blue_false_kills}/{m.blue_gt_total})'
                f'<div class="sub-tag">通过 &lt; {blue_limit_pct:.1f}% 红线</div></div>'
            )
        else:
            blue_cell = (
                f'<div class="redline-box redline-red">'
                f'<strong>{blue_pct:.2f}%</strong> ({m.blue_false_kills}/{m.blue_gt_total})'
                f'<div class="sub-tag">触发 &ge; {blue_limit_pct:.1f}% 误杀红线!</div></div>'
            )

        zero_cls = "txt-ok" if m.zero_outside_mask_rate >= 1.0 else "txt-danger"
        icc_cls = "txt-ok" if m.icc_preserved_rate >= 1.0 else "txt-danger"
        tm = m.timing_mean_ms
        st_str = (
            f"C:{m.state_counts[ImageState.CLEAN]} / "
            f"R:{m.state_counts[ImageState.REPAIRED]} / "
            f"PS:{m.state_counts[ImageState.REVIEW]} / "
            f"E:{m.state_counts[ImageState.ERROR]}"
        )

        table_rows_html.append(
            f"""
            <tr>
              <td>
                <div class="eng-title">{html.escape(m.title)}</div>
                <div class="eng-meta">run_id: <code>{html.escape(m.run_id)}</code> · profile: <code>{html.escape(m.profile)}</code></div>
              </td>
              <td>{overall_badge}</td>
              <td>{blue_cell}</td>
              <td>
                <div>P: <strong>{m.red_precision * 100:.1f}%</strong> · R: <strong>{m.red_recall * 100:.1f}%</strong></div>
                <div class="eng-meta">F1: {m.red_f1 * 100:.1f}% (TP:{m.red_tp} FP:{m.red_fp} FN:{m.red_fn})</div>
              </td>
              <td>
                <div><strong>{m.green_hit_rate * 100:.1f}%</strong></div>
                <div class="eng-meta">{m.green_hits}/{m.green_gt_total} 命中 (@{suite_cfg.gates.green_center_hit_radius_px:.0f}px)</div>
              </td>
              <td class="{zero_cls}"><strong>{m.zero_outside_mask_rate * 100:.1f}%</strong></td>
              <td class="{icc_cls}"><strong>{m.icc_preserved_rate * 100:.1f}%</strong></td>
              <td>
                <div><strong>{tm.total_ms:.1f} ms</strong> / 张</div>
                <div class="eng-meta">Seg:{tm.segment_ms:.0f} · VLM:{tm.vlm_global_ms:.0f} · CV:{tm.cv_screen_verify_ms:.0f} · Rep:{tm.repair_and_save_ms:.0f}</div>
              </td>
              <td>
                <div><strong>¥ {m.estimated_cost_per_100_images_cny:.3f}</strong> / 百张</div>
                <div class="eng-meta">{st_str}</div>
              </td>
            </tr>
            """
        )

    cards_html: list[str] = []
    label_meta = {
        AnnotationColorLabel.GREEN_SPOT: ("🟢 绿框 · 可自动修背景污点", "tag-green"),
        AnnotationColorLabel.RED_HAZARD: ("🔴 红框 · 高危人工复核穿帮", "tag-red"),
        AnnotationColorLabel.BLUE_HARD_NEG: ("🔵 蓝框 · 防误杀困难负样本", "tag-blue"),
    }

    for row in visual_rows:
        lbl_text, lbl_cls = label_meta[row.color_label]
        engine_cols: list[str] = []
        for cell in row.cells:
            engine_cols.append(
                f"""
                <div class="engine-col">
                  <div class="col-header">
                    <span class="col-title">{html.escape(cell.title)}</span>
                    <span class="verdict verdict-{cell.verdict_badge_class}">{html.escape(cell.verdict_badge_text)}</span>
                  </div>
                  <div class="pair-crops">
                    <div class="crop-frame">
                      <img src="{cell.out_crop_b64}" width="{loupe_px}" height="{loupe_px}" alt="output crop" />
                      <div class="crop-caption">100% 输出像素</div>
                    </div>
                    <div class="crop-frame">
                      <img src="{cell.diff_heatmap_b64}" width="{loupe_px}" height="{loupe_px}" alt="diff heatmap" />
                      <div class="crop-caption">{diff_gain:.0f}× 差值热力图 (Δmax={cell.max_abs_diff})</div>
                    </div>
                  </div>
                </div>
                """
            )

        cards_html.append(
            f"""
            <div class="sample-card" data-label="{row.color_label.value}">
              <div class="card-bar">
                <div>
                  <span class="type-tag {lbl_cls}">{lbl_text}</span>
                  <strong class="box-title">{html.escape(row.photo_id)}</strong>
                  <span class="eng-meta">· {html.escape(row.box_id)} · 坐标 {html.escape(row.bbox_str)}</span>
                </div>
              </div>
              <div class="compare-strip">
                <div class="orig-col">
                  <div class="col-header"><span class="col-title">飞思转档原图 (100% 1:1 放大)</span></div>
                  <div class="pair-crops">
                    <div class="crop-frame">
                      <img class="orig-img"
                           src="{row.orig_annotated_crop_b64}"
                           data-clean="{row.orig_crop_b64}"
                           data-boxed="{row.orig_annotated_crop_b64}"
                           width="{loupe_px}" height="{loupe_px}" alt="source crop" />
                      <div class="crop-caption">原图基准切片</div>
                    </div>
                  </div>
                </div>
                {"".join(engine_cols)}
              </div>
            </div>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>米乐摄影局部清理 · 多引擎赛马评测看板 (mile-local-cleanup V0.2)</title>
<style>
  :root {{
    --bg: #0d1017;
    --panel: #161b26;
    --panel-alt: #1d2433;
    --border: #2a3346;
    --text: #e6edf3;
    --muted: #8b97ab;
    --green: #1fd075;
    --green-bg: rgba(31, 208, 117, 0.14);
    --red: #ff4d5e;
    --red-bg: rgba(255, 77, 94, 0.16);
    --blue: #4ea1ff;
    --blue-bg: rgba(78, 161, 255, 0.16);
    --warn: #f5a623;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 28px 32px 60px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", Roboto, sans-serif;
    line-height: 1.5;
  }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    flex-wrap: wrap;
    gap: 16px;
    margin-bottom: 24px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--border);
  }}
  h1 {{ margin: 0; font-size: 22px; font-weight: 700; letter-spacing: 0.3px; }}
  .subtitle {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .section-title {{ font-size: 16px; font-weight: 600; margin: 26px 0 12px; }}
  .table-wrap {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow-x: auto;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; min-width: 1040px; }}
  th, td {{ padding: 12px 14px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }}
  th {{ background: var(--panel-alt); color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }}
  tr:last-child td {{ border-bottom: none; }}
  .eng-title {{ font-weight: 600; font-size: 14px; color: #fff; }}
  .eng-meta {{ color: var(--muted); font-size: 12px; margin-top: 2px; }}
  code {{ background: rgba(255,255,255,0.07); padding: 1px 5px; border-radius: 4px; font-size: 11.5px; }}
  .pill {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
  .pill-pass {{ background: var(--green-bg); color: var(--green); border: 1px solid rgba(31,208,117,0.45); }}
  .pill-fail {{ background: var(--red-bg); color: var(--red); border: 1px solid rgba(255,77,94,0.55); }}
  .redline-box {{ padding: 6px 10px; border-radius: 8px; display: inline-block; min-width: 148px; }}
  .redline-green {{ background: var(--green-bg); border: 1px solid rgba(31,208,117,0.5); color: var(--green); }}
  .redline-red {{ background: var(--red-bg); border: 1px solid rgba(255,77,94,0.7); color: var(--red); }}
  .sub-tag {{ font-size: 11px; opacity: 0.92; margin-top: 2px; }}
  .txt-ok {{ color: var(--green); }}
  .txt-danger {{ color: var(--red); }}
  .toolbar {{
    display: flex;
    gap: 10px;
    align-items: center;
    flex-wrap: wrap;
    margin: 14px 0 18px;
  }}
  .filter-btn {{
    background: var(--panel);
    color: var(--text);
    border: 1px solid var(--border);
    padding: 6px 14px;
    border-radius: 8px;
    cursor: pointer;
    font-size: 13px;
  }}
  .filter-btn.active {{ background: #26334d; border-color: var(--blue); color: #fff; font-weight: 600; }}
  .toggle-label {{ margin-left: auto; font-size: 13px; color: var(--muted); cursor: pointer; user-select: none; }}
  .sample-card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    margin-bottom: 16px;
    overflow: hidden;
  }}
  .card-bar {{
    padding: 10px 16px;
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .box-title {{ margin-left: 8px; font-size: 14px; }}
  .type-tag {{ padding: 3px 9px; border-radius: 6px; font-size: 12px; font-weight: 600; }}
  .tag-green {{ background: var(--green-bg); color: var(--green); }}
  .tag-red {{ background: var(--red-bg); color: var(--red); }}
  .tag-blue {{ background: var(--blue-bg); color: var(--blue); }}
  .compare-strip {{
    display: flex;
    gap: 16px;
    padding: 14px 16px;
    overflow-x: auto;
    align-items: flex-start;
  }}
  .orig-col, .engine-col {{
    background: rgba(0,0,0,0.22);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    flex-shrink: 0;
  }}
  .col-header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 8px;
  }}
  .col-title {{ font-size: 12.5px; font-weight: 600; color: #d5deeb; }}
  .verdict {{ font-size: 11.5px; padding: 2px 8px; border-radius: 5px; font-weight: 600; }}
  .verdict-ok {{ background: var(--green-bg); color: var(--green); }}
  .verdict-danger {{ background: var(--red-bg); color: var(--red); }}
  .verdict-warn {{ background: rgba(245,166,35,0.18); color: var(--warn); }}
  .verdict-neutral {{ background: rgba(255,255,255,0.1); color: var(--text); }}
  .pair-crops {{ display: flex; gap: 10px; }}
  .crop-frame {{ text-align: center; }}
  .crop-frame img {{
    display: block;
    border-radius: 6px;
    border: 1px solid #334059;
    image-rendering: pixelated;
    background: #000;
  }}
  .crop-caption {{ font-size: 11px; color: var(--muted); margin-top: 5px; }}
</style>
</head>
<body>
  <header>
    <div>
      <h1>米乐摄影局部清理 · 多引擎赛马对比看板</h1>
      <div class="subtitle">
        样本库：<code>{html.escape(dataset_dir.name)}</code>（共 {len(set(r.photo_id for r in visual_rows)) or metrics_list[0].total_images} 张标准样片）
        · 红框阈值 IoU &ge; {suite_cfg.gates.red_box_iou_threshold:.2f}
        · 绿框邻域 &le; {suite_cfg.gates.green_center_hit_radius_px:.0f}px
        · 蓝框误杀红线 &lt; {blue_limit_pct:.1f}%
      </div>
    </div>
    <div class="subtitle">生成时间：{generated_at}</div>
  </header>

  <div class="section-title">1. 多引擎核心指标与安全红线总览</div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>参赛引擎组合</th>
          <th>准入判定</th>
          <th>蓝框误杀率 (&lt;1% 红线)</th>
          <th>红框穿帮 (IoU&ge;0.4)</th>
          <th>绿框污点命中率</th>
          <th>蒙版外零变动率</th>
          <th>ICC 保留率</th>
          <th>分项均耗时</th>
          <th>估算成本 &amp; 四态</th>
        </tr>
      </thead>
      <tbody>
        {"".join(table_rows_html)}
      </tbody>
    </table>
  </div>

  <div class="section-title">2. 100% 原始像素放大对比台（原图 vs 各引擎输出 vs {diff_gain:.0f}× 像素差值热力图）</div>
  <div class="toolbar">
    <button class="filter-btn active" onclick="filterCards('all', this)">全部样本 ({len(visual_rows)})</button>
    <button class="filter-btn" onclick="filterCards('green_spot', this)">🟢 绿框污点</button>
    <button class="filter-btn" onclick="filterCards('red_hazard', this)">🔴 红框穿帮</button>
    <button class="filter-btn" onclick="filterCards('blue_hard_neg', this)">🔵 蓝框负样本</button>
    <label class="toggle-label">
      <input type="checkbox" id="boxToggle" checked onchange="toggleOrigBoxes(this.checked)" />
      在原图切片上显示真值色框
    </label>
  </div>

  <div id="gallery">
    {"".join(cards_html)}
  </div>

<script>
function filterCards(kind, btn) {{
  document.querySelectorAll('.filter-btn').forEach(function(b) {{ b.classList.remove('active'); }});
  btn.classList.add('active');
  document.querySelectorAll('.sample-card').forEach(function(card) {{
    if (kind === 'all' || card.getAttribute('data-label') === kind) {{
      card.style.display = '';
    }} else {{
      card.style.display = 'none';
    }}
  }});
}}
function toggleOrigBoxes(showBox) {{
  document.querySelectorAll('.orig-img').forEach(function(img) {{
    img.src = showBox ? img.getAttribute('data-boxed') : img.getAttribute('data-clean');
  }});
}}
</script>
</body>
</html>
"""
