"""End-to-end production batch pipeline and versioned single-photo rerun orchestrator."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from mile_cleanup.core.backdrop_polish import BackdropPolishConfig, polish_studio_backdrop
from mile_cleanup.core.io_color import (
    PreparedRoiTask,
    load_full_image_safe,
    passthrough_clean_image,
    prepare_roi_task,
    save_repaired_jpeg_safe,
    stitch_roi_results,
)
from mile_cleanup.core.mask_builder import bbox_min_gap_px, build_protected_zone, evaluate_defects_metrics
from mile_cleanup.core.router import DynamicRouter
from mile_cleanup.plugins.base import (
     DEFAULT_REGISTRY,
    BaseDetector,
    BaseHandoffExporter,
    BasePatchVerifier,
    BaseRepairer,
    BaseSegmenter,
    CloudFallbackForbiddenError,
    CloudPrivacyLockError,
    MileCleanupError,
    PluginRegistry,
)
from mile_cleanup.plugins.builtin import ensure_builtin_plugins_registered
from mile_cleanup.schemas import (
    BBoxXYXY,
    BatchSummary,
    DefectAction,
    DefectCategory,
    DetectedDefect,
    EnginesConfig,
    ImageExecutionRecord,
    ImageRoutePlan,
    ImageState,
    PluginFailure,
    RoutesConfig,
    StageTimingBreakdown,
)
from mile_cleanup.tools.ingest_ps_labels import RAW_EXTENSIONS
import cv2
import numpy as np


def _extract_centered_verify_patch(rgb: np.ndarray, bbox: BBoxXYXY, patch_size: int = 256) -> np.ndarray:
    """Extract a patch_size x patch_size RGB crop with bbox strictly centered (reflect-padded at image borders)."""
    cx = int(round((bbox.x0 + bbox.x1) / 2.0))
    cy = int(round((bbox.y0 + bbox.y1) / 2.0))
    win_side = max(patch_size, int(round(bbox.max_side * 1.5)))
    half = win_side // 2
    pad = half + 2
    padded = cv2.copyMakeBorder(rgb, pad, pad, pad, pad, borderType=cv2.BORDER_REFLECT_101)
    pcx, pcy = cx + pad, cy + pad
    crop = padded[pcy - half : pcy - half + win_side, pcx - half : pcx - half + win_side]
    if crop.shape[0] != patch_size or crop.shape[1] != patch_size:
        crop = cv2.resize(crop, (patch_size, patch_size), interpolation=cv2.INTER_AREA)
    return crop.copy()


def _bbox_iou(a: BBoxXYXY, b: BBoxXYXY) -> float:
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    union = float(a.area + b.area) - inter
    return inter / union if union > 0.0 else 0.0


def _bbox_overlap_min_ratio(a: BBoxXYXY, b: BBoxXYXY) -> float:
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    return inter / float(min(a.area, b.area))


def merge_dual_track_defects(
    vlm_defects: Sequence[DetectedDefect],
    cv_defects: Sequence[DetectedDefect],
) -> list[DetectedDefect]:
    """Merge global VLM semantic detections with local CV spot candidates.

    When a local CV spot overlaps significantly with a global VLM box (IoU >= 0.25 or >= 50% of
    smaller box covered), keep the VLM semantic entry so hazards (e.g. adult hand / clip) or
    verified labels are never overridden or double-repaired by local CV spot logic.
    """
    merged: list[DetectedDefect] = list(vlm_defects)
    for cv_d in cv_defects:
        overlaps_vlm = any(
            _bbox_iou(cv_d.bbox, vd.bbox) >= 0.25 or _bbox_overlap_min_ratio(cv_d.bbox, vd.bbox) >= 0.5
            for vd in vlm_defects
        )
        if not overlaps_vlm:
            merged.append(cv_d)
    return merged


class CleanupPipeline:
    """Orchestrates segmentation, dual-track detection, dynamic routing, ROI repair, and ledger I/O."""

    def __init__(
        self,
        engines_cfg: EnginesConfig,
        routes_cfg: RoutesConfig,
        *,
        profile_name: str | None = None,
        few_shot_bank_dir: Path | None = None,
        registry: PluginRegistry | None = None,
        backdrop_polish: bool = False,
        backdrop_polish_cfg: BackdropPolishConfig | None = None,
    ) -> None:
        ensure_builtin_plugins_registered()
        self.engines_cfg = engines_cfg
        self.routes_cfg = routes_cfg
        self.profile_name = profile_name or engines_cfg.active_profile
        self.profile = engines_cfg.get_profile(self.profile_name)
        self.registry = registry or DEFAULT_REGISTRY
        self.few_shot_bank_dir = few_shot_bank_dir
        self.backdrop_polish = backdrop_polish
        self.backdrop_polish_cfg = backdrop_polish_cfg or BackdropPolishConfig()

        # Instantiate active profile plugins upfront -> immediately enforces CloudPrivacyLockError
        # if any bound plugin has is_cloud=True while allow_cloud_upload=False!
        privacy = engines_cfg.privacy
        self.segmenter = self._build_plugin("segmenter", self.profile.segmenter, engines_cfg.segmenters, privacy)
        self.global_detector = self._build_plugin(
            "detector", self.profile.global_detector, engines_cfg.detectors, privacy
        )
        self.spot_screener = self._build_plugin(
            "detector", self.profile.spot_screener, engines_cfg.detectors, privacy
        )
        self.patch_verifier = self._build_plugin(
            "verifier", self.profile.patch_verifier, engines_cfg.verifiers, privacy
        )
        self.small_repairer = self._build_plugin(
            "repairer", self.profile.small_repairer, engines_cfg.repairers, privacy
        )
        self.medium_repairer = self._build_plugin(
            "repairer", self.profile.medium_repairer, engines_cfg.repairers, privacy
        )
        gen_id = self.profile.effective_generative_repairer
        if gen_id == self.profile.medium_repairer:
            self.generative_repairer = self.medium_repairer
        elif gen_id == self.profile.small_repairer:
            self.generative_repairer = self.small_repairer
        else:
            self.generative_repairer = self._build_plugin(
                "repairer", gen_id, engines_cfg.repairers, privacy
            )
        self.handoff_exporter = self._build_plugin(
            "handoff", self.profile.handoff_exporter, engines_cfg.handoff, privacy
        )

        # Inject few-shot bank path into VLM adapters if supported
        if hasattr(self.global_detector, "set_few_shot_bank_dir"):
            self.global_detector.set_few_shot_bank_dir(few_shot_bank_dir)
        if hasattr(self.patch_verifier, "set_few_shot_bank_dir"):
            self.patch_verifier.set_few_shot_bank_dir(few_shot_bank_dir)

        self.router = DynamicRouter(routes_cfg, engines_cfg, profile_name=self.profile_name)
        self._repairers_by_id: dict[str, BaseRepairer] = {
            self.profile.small_repairer: self.small_repairer,  # type: ignore[dict-item]
            self.profile.medium_repairer: self.medium_repairer,  # type: ignore[dict-item]
            gen_id: self.generative_repairer,  # type: ignore[dict-item]
        }

    def _build_plugin(self, category: str, plugin_id: str, table: dict, privacy: object) -> object:
        spec = table[plugin_id]
        return self.registry.create(category=category, plugin_id=plugin_id, spec=spec, privacy=privacy)  # type: ignore[arg-type]

    def process_single_image(
        self,
        src_path: Path,
        batch_dir: Path,
        *,
        version_seq: int = 1,
        archived_versions: list[str] | None = None,
    ) -> ImageExecutionRecord:
        """Process a single source image end-to-end with strict error isolation (never downgrades error to clean)."""
        t0 = time.perf_counter()
        photo_id = src_path.stem
        delivered_dir = batch_dir / "delivered"
        review_packs_root = batch_dir / "review_packs"
        archives = list(archived_versions or [])
        cloud_calls = 0

        t_io0 = time.perf_counter()
        try:
            decoded = load_full_image_safe(src_path)
        except (CloudPrivacyLockError, CloudFallbackForbiddenError):
            raise
        except Exception as exc:
            io_ms = (time.perf_counter() - t_io0) * 1000.0
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            fail = PluginFailure(
                stage="io_load",
                plugin_id="io_color",
                error_type=type(exc).__name__,
                message=str(exc),
            )
            err_plan = ImageRoutePlan(
                state=ImageState.ERROR,
                decisions=[],
                failures=[fail],
                active_profile=self.profile_name,
                summary_reason=f"io_load_error:{type(exc).__name__}",
            )
            return ImageExecutionRecord(
                photo_id=photo_id,
                source_filename=src_path.name,
                source_path=str(src_path.resolve()),
                source_sha256="",
                state=ImageState.ERROR,
                profile=self.profile_name,
                version_seq=version_seq,
                elapsed_ms=elapsed_ms,
                stage_timings=StageTimingBreakdown(io_load_ms=io_ms, total_ms=elapsed_ms),
                zero_outside_verified=False,
                plan=err_plan,
                archived_versions=archives,
            )
        io_ms = (time.perf_counter() - t_io0) * 1000.0

        failures: list[PluginFailure] = []
        subject_mask = None

        # Step 1: Subject + main prop segmentation -> 50px Euclidean protected zone
        t_seg0 = time.perf_counter()
        try:
            assert isinstance(self.segmenter, BaseSegmenter)
            subject_mask = self.segmenter.segment(decoded.rgb)
            pz = build_protected_zone(
                (decoded.height, decoded.width),
                [subject_mask],
                expand_px=self.routes_cfg.protection.subject_expand_px,
            )
        except (CloudPrivacyLockError, CloudFallbackForbiddenError):
            raise
        except Exception as exc:
            failures.append(
                PluginFailure(
                    stage="segment",
                    plugin_id=self.profile.segmenter,
                    error_type=type(exc).__name__,
                    message=str(exc),
                )
            )
            pz = build_protected_zone((decoded.height, decoded.width), [], expand_px=0)
        seg_ms = (time.perf_counter() - t_seg0) * 1000.0

        # Step 2A: Global semantic VLM hazard scan (only if no prior fatal error)
        vlm_defects: list[DetectedDefect] = []
        t_vlm0 = time.perf_counter()
        if not failures:
            try:
                assert isinstance(self.global_detector, BaseDetector)
                if self.global_detector.is_cloud:
                    cloud_calls += 1
                vlm_defects = self.global_detector.detect(decoded.rgb, subject_mask=subject_mask)
            except (CloudPrivacyLockError, CloudFallbackForbiddenError):
                raise
            except Exception as exc:
                failures.append(
                    PluginFailure(
                        stage="detect_global",
                        plugin_id=self.profile.global_detector,
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                )
        vlm_ms = (time.perf_counter() - t_vlm0) * 1000.0

        # Step 2B: Local OpenCV DoG/Median spot screener + >400px² concurrent VLM patch verification
        cv_defects: list[DetectedDefect] = []
        t_cv0 = time.perf_counter()
        if not failures:
            try:
                assert isinstance(self.spot_screener, BaseDetector)
                raw_cv_candidates = self.spot_screener.detect(decoded.rgb, subject_mask=subject_mask)
                screener_extra = self.engines_cfg.detectors[self.profile.spot_screener].model_extra or {}
                verify_min_area = int(screener_extra.get("vlm_verify_min_area_px", 400))
                max_verify_cands = int(screener_extra.get("max_vlm_verify_candidates", 12))
                max_verify_workers = int(screener_extra.get("vlm_verify_workers", 4))

                # Pre-filter local background spot candidates BEFORE spending VLM calls:
                # 1) Drop any local spot falling inside the 50px subject+prop hard protected zone
                #    (subject/prop defects are handled by global semantic VLM, not background dust screener).
                # 2) Drop oversized (>medium_spot_max_side_px) or dense clustered texture speckles.
                bg_eligible: list[DetectedDefect] = []
                max_spot_side = self.routes_cfg.auto_repair.medium_spot_max_side_px
                for cand in raw_cv_candidates:
                    b = cand.bbox
                    if b.max_side > max_spot_side:
                        continue
                    if np.any(pz.protected_zone_mask[b.y0 : b.y1, b.x0 : b.x1]):
                        continue
                    bg_eligible.append(cand)

                # Filter out dense texture clusters (e.g. fabric/fur/wood grain) when require_isolated is True
                if self.routes_cfg.auto_repair.require_isolated and len(bg_eligible) > 1:
                    iso_gap = self.routes_cfg.auto_repair.isolation_min_gap_px
                    isolated_bg: list[DetectedDefect] = []
                    for i, ci in enumerate(bg_eligible):
                        if all(
                            i == j or bbox_min_gap_px(ci.bbox, cj.bbox) > iso_gap
                            for j, cj in enumerate(bg_eligible)
                        ):
                            isolated_bg.append(ci)
                    bg_eligible = isolated_bg

                to_verify: list[DetectedDefect] = []
                direct_small: list[DetectedDefect] = []
                for cand in bg_eligible:
                    if cand.bbox.area > verify_min_area:
                        to_verify.append(cand)
                    else:
                        direct_small.append(cand)

                # Keep top-N highest-confidence candidates for VLM patch verification to bound latency on 30MP+ photos
                if len(to_verify) > max_verify_cands:
                    to_verify.sort(key=lambda c: c.confidence, reverse=True)
                    to_verify = to_verify[:max_verify_cands]

                cv_defects.extend(direct_small)
                assert isinstance(self.patch_verifier, BasePatchVerifier)
                if to_verify:
                    if self.patch_verifier.is_cloud:
                        cloud_calls += len(to_verify)

                    def _verify_one(c: DetectedDefect) -> DetectedDefect:
                        patch_256 = _extract_centered_verify_patch(decoded.rgb, c.bbox, 256)
                        return self.patch_verifier.verify_patch(patch_256, c)  # type: ignore[union-attr]

                    if len(to_verify) == 1 or max_verify_workers <= 1:
                        for c in to_verify:
                            cv_defects.append(_verify_one(c))
                    else:
                        with ThreadPoolExecutor(max_workers=min(max_verify_workers, len(to_verify))) as pool:
                            cv_defects.extend(list(pool.map(_verify_one, to_verify)))
            except (CloudPrivacyLockError, CloudFallbackForbiddenError):
                raise
            except Exception as exc:
                failures.append(
                    PluginFailure(
                        stage="detect_local_or_verify",
                        plugin_id=f"{self.profile.spot_screener}/{self.profile.patch_verifier}",
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                )
        cv_ms = (time.perf_counter() - t_cv0) * 1000.0

        # Step 3: Compute geometric/texture metrics and run DynamicRouter
        all_defects = merge_dual_track_defects(vlm_defects, cv_defects) if not failures else []
        actionable_for_metrics = [d for d in all_defects if d.category != DefectCategory.FALSE_POSITIVE]
        metrics_by_id = (
            evaluate_defects_metrics(
                rgb=decoded.rgb,
                defects=actionable_for_metrics,
                protected_zone=pz,
                protection_cfg=self.routes_cfg.protection,
                isolation_min_gap_px=self.routes_cfg.auto_repair.isolation_min_gap_px,
            )
            if (not failures and actionable_for_metrics)
            else {}
        )

        plan = self.router.evaluate(defects=all_defects, metrics_by_id=metrics_by_id, failures=failures)

        # Step 4: Execute terminal state action with strict exception isolation
        output_path_str: str | None = None
        review_pack_str: str | None = None
        zero_outside_ok = plan.state != ImageState.ERROR
        t_rep0 = time.perf_counter()

        try:
            if plan.state == ImageState.CLEAN:
                dst_file = delivered_dir / src_path.name
                if self.backdrop_polish and pz is not None:
                    polished_rgb, polish_editable = polish_studio_backdrop(
                        decoded.rgb,
                        subject_mask=pz.subject_mask,
                        repairer=self.medium_repairer,
                        cfg=self.backdrop_polish_cfg,
                    )
                    save_repaired_jpeg_safe(decoded, polished_rgb, polish_editable, dst_file)
                    plan = ImageRoutePlan(
                        state=ImageState.REPAIRED,
                        decisions=plan.decisions,
                        failures=plan.failures,
                        active_profile=plan.active_profile,
                        preclean_allowed=plan.preclean_allowed,
                        summary_reason="studio_backdrop_polish",
                    )
                else:
                    passthrough_clean_image(src_path, dst_file)
                output_path_str = str(dst_file.resolve())

            elif plan.state == ImageState.REPAIRED:
                completed_rois: list[tuple[PreparedRoiTask, object]] = []
                for dec in plan.decisions:
                    if dec.action not in (
                        DefectAction.REPAIR_SMALL,
                        DefectAction.REPAIR_MEDIUM,
                        DefectAction.REPAIR_GENERATIVE,
                    ):
                        continue
                    assert dec.resolved_repairer_id is not None
                    repairer = self._repairers_by_id[dec.resolved_repairer_id]
                    task = prepare_roi_task(
                        decoded,
                        defect_id=dec.defect.defect_id,
                        defect_bbox=dec.defect.bbox,
                        protection_cfg=self.routes_cfg.protection,
                        protected_zone_mask=pz.protected_zone_mask,
                        enable_grain_restore=dec.enable_grain_restore,
                    )
                    repaired_roi = repairer.repair_roi(task.roi_patch)
                    completed_rois.append((task, repaired_roi))

                stitched_rgb, global_editable_mask = stitch_roi_results(
                    decoded.rgb,
                    completed_rois,  # type: ignore[arg-type]
                    grain_sigma=self.routes_cfg.auto_repair.grain_gaussian_sigma,
                    grain_strength=self.routes_cfg.auto_repair.grain_strength,
                )
                if self.backdrop_polish and pz is not None:
                    stitched_rgb, polish_editable = polish_studio_backdrop(
                        stitched_rgb,
                        subject_mask=pz.subject_mask,
                        repairer=self.medium_repairer,
                        cfg=self.backdrop_polish_cfg,
                    )
                    global_editable_mask = global_editable_mask | polish_editable
                dst_file = delivered_dir / src_path.name
                save_repaired_jpeg_safe(decoded, stitched_rgb, global_editable_mask, dst_file)
                output_path_str = str(dst_file.resolve())
                # Persist exact lossless editable mask bitmap in a hidden audit folder if benchmark requests it
                audit_mask_dir = batch_dir / ".editable_masks"
                if audit_mask_dir.is_dir():
                    from PIL import Image as _PilImage

                    _PilImage.fromarray(global_editable_mask.astype(np.uint8) * 255, mode="L").save(
                        audit_mask_dir / f"{photo_id}.png", format="PNG"
                    )

            elif plan.state == ImageState.REVIEW:
                assert isinstance(self.handoff_exporter, BaseHandoffExporter)
                pack_dir = review_packs_root / photo_id
                guide_masks: dict[str, np.ndarray] = {"protected_zone": pz.protected_zone_mask}

                # Optional AI prepaint candidate RGBA layer for contact hazards (e.g. adult hand on baby)
                rev_pol = self.routes_cfg.review_policy
                if rev_pol.enable_ai_prepaint_layer_on_review:
                    prepaint_targets = [
                        d
                        for d in plan.decisions
                        if d.action == DefectAction.REVIEW and d.defect.category in rev_pol.ai_prepaint_categories
                    ]
                    if prepaint_targets:
                        try:
                            prepaint_rgba = np.zeros((decoded.height, decoded.width, 4), dtype=np.uint8)
                            assert isinstance(self.generative_repairer, BaseRepairer)
                            for dec in prepaint_targets:
                                task = prepare_roi_task(
                                    decoded,
                                    defect_id=dec.defect.defect_id,
                                    defect_bbox=dec.defect.bbox,
                                    protection_cfg=self.routes_cfg.protection,
                                    protected_zone_mask=None,  # Prepaint is a non-destructive PS candidate layer
                                    enable_grain_restore=True,
                                )
                                rep_patch = self.generative_repairer.repair_roi(task.roi_patch)
                                rb = task.roi_patch.roi_bbox
                                alpha_u8 = np.clip(
                                    np.rint(task.local_blend_alpha * 255.0), 0.0, 255.0
                                ).astype(np.uint8)
                                mask_nz = alpha_u8 > 0
                                dst_slice = prepaint_rgba[rb.y0 : rb.y1, rb.x0 : rb.x1]
                                dst_slice[mask_nz, :3] = rep_patch[mask_nz]
                                dst_slice[mask_nz, 3] = np.maximum(dst_slice[mask_nz, 3], alpha_u8[mask_nz])
                            if np.any(prepaint_rgba[..., 3] > 0):
                                guide_masks["ai_prepaint_rgba"] = prepaint_rgba
                        except (CloudPrivacyLockError, CloudFallbackForbiddenError):
                            raise
                        except Exception:
                            # Graceful degradation: never block PS review pack delivery if optional prepaint fails
                            pass

                self.handoff_exporter.export_review_pack(
                    source_path=src_path,
                    output_dir=pack_dir,
                    plan=plan,
                    guide_masks=guide_masks,
                )
                review_pack_str = str(pack_dir.resolve())

        except (CloudPrivacyLockError, CloudFallbackForbiddenError):
            raise
        except MileCleanupError as exc:
            zero_outside_ok = False
            rep_fail = PluginFailure(
                stage="execute_action",
                plugin_id="repair_or_handoff",
                error_type=type(exc).__name__,
                message=str(exc),
            )
            plan = ImageRoutePlan(
                state=ImageState.ERROR,
                decisions=plan.decisions,
                failures=[*plan.failures, rep_fail],
                active_profile=self.profile_name,
                summary_reason=f"execution_error:{type(exc).__name__}",
            )
            output_path_str = None
            review_pack_str = None
        except Exception as exc:
            zero_outside_ok = False
            rep_fail = PluginFailure(
                stage="execute_action",
                plugin_id="unexpected",
                error_type=type(exc).__name__,
                message=str(exc),
            )
            plan = ImageRoutePlan(
                state=ImageState.ERROR,
                decisions=plan.decisions,
                failures=[*plan.failures, rep_fail],
                active_profile=self.profile_name,
                summary_reason=f"unexpected_error:{type(exc).__name__}",
            )
            output_path_str = None
            review_pack_str = None

        rep_ms = (time.perf_counter() - t_rep0) * 1000.0
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        repaired_cnt = sum(
            1
            for d in plan.decisions
            if d.action in (DefectAction.REPAIR_SMALL, DefectAction.REPAIR_MEDIUM, DefectAction.REPAIR_GENERATIVE)
        )
        review_cnt = sum(1 for d in plan.decisions if d.action == DefectAction.REVIEW)
        ignored_cnt = sum(1 for d in plan.decisions if d.action == DefectAction.IGNORE)

        return ImageExecutionRecord(
            photo_id=photo_id,
            source_filename=src_path.name,
            source_path=str(src_path.resolve()),
            source_sha256=decoded.source_sha256,
            state=plan.state,
            profile=self.profile_name,
            version_seq=version_seq,
            output_path=output_path_str,
            review_pack_dir=review_pack_str,
            elapsed_ms=elapsed_ms,
            repaired_count=repaired_cnt if plan.state == ImageState.REPAIRED else 0,
            review_count=review_cnt,
            ignored_count=ignored_cnt,
            stage_timings=StageTimingBreakdown(
                io_load_ms=round(io_ms, 2),
                segment_ms=round(seg_ms, 2),
                vlm_global_ms=round(vlm_ms, 2),
                cv_screen_verify_ms=round(cv_ms, 2),
                repair_and_save_ms=round(rep_ms, 2),
                total_ms=round(elapsed_ms, 2),
            ),
            cloud_vlm_calls=cloud_calls,
            zero_outside_verified=zero_outside_ok,
            plan=plan,
            archived_versions=archives,
        )

    def run_batch(self, input_dir: Path, batch_dir: Path) -> BatchSummary:
        """Process all photos in input_dir idempotently and write manifest.jsonl + batch_summary.json."""
        if not input_dir.is_dir():
            raise FileNotFoundError(f"Input directory does not exist: {input_dir}")

        batch_dir.mkdir(parents=True, exist_ok=True)
        existing_records = load_manifest_records(batch_dir)

        input_files = sorted(
            p for p in input_dir.iterdir() if p.is_file() and p.suffix in RAW_EXTENSIONS and not p.name.startswith(".")
        )

        for src_path in input_files:
            pid = src_path.stem
            prev = existing_records.get(pid)
            # Idempotent resume: skip already succeeded items unless rerun is explicitly called
            if prev is not None and prev.state in (ImageState.CLEAN, ImageState.REPAIRED, ImageState.REVIEW):
                if (prev.output_path and Path(prev.output_path).is_file()) or (
                    prev.review_pack_dir and Path(prev.review_pack_dir).is_dir()
                ):
                    continue
            rec = self.process_single_image(src_path, batch_dir, version_seq=1)
            existing_records[pid] = rec

        return _persist_ledger_and_summary(batch_dir, self.profile_name, existing_records)

    def rerun_photos(
        self,
        batch_dir: Path,
        photo_ids: Sequence[str],
        *,
        fallback_input_dir: Path | None = None,
    ) -> BatchSummary:
        """Rerun specified photo_ids, archiving prior outputs & records into history/<photo_id>/vNNN_<ts>/."""
        if not batch_dir.is_dir():
            raise FileNotFoundError(f"Batch directory does not exist: {batch_dir}")

        records = load_manifest_records(batch_dir)
        if not photo_ids:
            raise ValueError("At least one photo_id must be provided for rerun")

        for pid in photo_ids:
            prev = records.get(pid)
            src_path: Path | None = None
            next_seq = 1
            archives: list[str] = []

            if prev is not None:
                src_path = Path(prev.source_path)
                archives = list(prev.archived_versions)
                archive_rel = _archive_previous_version(batch_dir, prev)
                archives.append(archive_rel)
                next_seq = prev.version_seq + 1
            elif fallback_input_dir is not None and fallback_input_dir.is_dir():
                for ext in RAW_EXTENSIONS:
                    cand = fallback_input_dir / f"{pid}{ext}"
                    if cand.is_file():
                        src_path = cand
                        break

            if src_path is None or not src_path.is_file():
                raise FileNotFoundError(
                    f"Cannot locate source image for photo_id='{pid}' in manifest or fallback_input_dir"
                )

            new_rec = self.process_single_image(
                src_path=src_path,
                batch_dir=batch_dir,
                version_seq=next_seq,
                archived_versions=archives,
            )
            records[pid] = new_rec

        return _persist_ledger_and_summary(batch_dir, self.profile_name, records)


def _archive_previous_version(batch_dir: Path, prev: ImageExecutionRecord) -> str:
    """Move previous delivered file / review pack and snapshot record.json into history/<photo_id>/vNNN_<ts>/."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ver_tag = f"v{prev.version_seq:03d}_{ts}"
    rel_dir = f"history/{prev.photo_id}/{ver_tag}"
    arch_dir = batch_dir / rel_dir
    arch_dir.mkdir(parents=True, exist_ok=True)

    # Save previous execution record snapshot
    (arch_dir / "record.json").write_text(prev.model_dump_json(indent=2) + "\n", encoding="utf-8")

    # Move previous delivered output so stale artifacts never linger if new state changes to review/error
    if prev.output_path:
        old_out = Path(prev.output_path)
        if old_out.is_file():
            shutil.move(str(old_out), str(arch_dir / f"delivered_{old_out.name}"))

    # Move previous review pack directory if present
    if prev.review_pack_dir:
        old_pack = Path(prev.review_pack_dir)
        if old_pack.is_dir():
            shutil.move(str(old_pack), str(arch_dir / "review_pack"))

    return rel_dir


def load_manifest_records(batch_dir: Path) -> dict[str, ImageExecutionRecord]:
    manifest_path = batch_dir / "manifest.jsonl"
    if not manifest_path.is_file():
        return {}
    records: dict[str, ImageExecutionRecord] = {}
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        rec = ImageExecutionRecord.model_validate_json(s)
        records[rec.photo_id] = rec
    return records


def _persist_ledger_and_summary(
    batch_dir: Path,
    profile_name: str,
    records_by_id: dict[str, ImageExecutionRecord],
) -> BatchSummary:
    ordered = [records_by_id[k] for k in sorted(records_by_id.keys())]

    manifest_path = batch_dir / "manifest.jsonl"
    tmp_manifest = batch_dir / f".tmp_manifest_{os.getpid()}.jsonl"
    try:
        payload = ("\n".join(r.model_dump_json() for r in ordered) + "\n") if ordered else ""
        tmp_manifest.write_text(payload, encoding="utf-8")
        os.replace(tmp_manifest, manifest_path)
    finally:
        if tmp_manifest.exists():
            tmp_manifest.unlink(missing_ok=True)

    counts: dict[ImageState, int] = {st: 0 for st in ImageState}
    ids_by_state: dict[ImageState, list[str]] = {st: [] for st in ImageState}
    total_ms = 0.0
    rerun_archives = 0

    for r in ordered:
        counts[r.state] += 1
        ids_by_state[r.state].append(r.photo_id)
        total_ms += r.elapsed_ms
        rerun_archives += len(r.archived_versions)

    summary = BatchSummary(
        batch_dir=str(batch_dir.resolve()),
        profile=profile_name,
        total_images=len(ordered),
        counts=counts,
        photo_ids_by_state=ids_by_state,
        total_elapsed_ms=round(total_ms, 2),
        rerun_history_count=rerun_archives,
    )

    summary_path = batch_dir / "batch_summary.json"
    tmp_summary = batch_dir / f".tmp_summary_{os.getpid()}.json"
    try:
        tmp_summary.write_text(summary.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_summary, summary_path)
    finally:
        if tmp_summary.exists():
            tmp_summary.unlink(missing_ok=True)

    return summary
