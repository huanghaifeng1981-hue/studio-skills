"""Subject hard protection zone (50px Euclidean expansion) and local background texture metrics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import cv2
import numpy as np

from mile_cleanup.schemas import BBoxXYXY, DetectedDefect, MaskMetrics, ProtectionRouteConfig


@dataclass(frozen=True)
class ProtectedZoneResult:
    """Merged subject mask, 50px Euclidean protected zone, and exact distance fields."""

    subject_mask: np.ndarray  # bool (H, W)
    protected_zone_mask: np.ndarray  # bool (H, W)
    dist_to_subject_map: np.ndarray  # float32 (H, W), +inf if subject_mask is empty
    dist_to_protected_zone_map: np.ndarray  # float32 (H, W), +inf if protected_zone_mask is empty


def build_protected_zone(
    image_shape_hw: tuple[int, int],
    subject_masks: Sequence[np.ndarray],
    expand_px: int = 50,
) -> ProtectedZoneResult:
    """Merge person + main prop masks and expand outward by expand_px via exact L2 distance transform."""
    h, w = image_shape_hw
    if h <= 0 or w <= 0:
        raise ValueError(f"Invalid image_shape_hw: {image_shape_hw}")
    if expand_px < 0:
        raise ValueError(f"expand_px must be >= 0, got {expand_px}")

    merged_subject = np.zeros((h, w), dtype=bool)
    for m in subject_masks:
        if m.shape != (h, w):
            raise ValueError(f"Subject mask shape {m.shape} does not match image shape {(h, w)}")
        merged_subject |= m.astype(bool)

    if not np.any(merged_subject):
        inf_map = np.full((h, w), np.inf, dtype=np.float32)
        return ProtectedZoneResult(
            subject_mask=merged_subject,
            protected_zone_mask=np.zeros((h, w), dtype=bool),
            dist_to_subject_map=inf_map,
            dist_to_protected_zone_map=inf_map.copy(),
        )

    dist_to_subject = cv2.distanceTransform(
        (~merged_subject).astype(np.uint8),
        cv2.DIST_L2,
        cv2.DIST_MASK_PRECISE,
    )
    protected_zone = merged_subject | (dist_to_subject <= float(expand_px))

    if np.all(protected_zone):
        dist_to_protected = np.zeros((h, w), dtype=np.float32)
    else:
        dist_to_protected = cv2.distanceTransform(
            (~protected_zone).astype(np.uint8),
            cv2.DIST_L2,
            cv2.DIST_MASK_PRECISE,
        )

    return ProtectedZoneResult(
        subject_mask=merged_subject,
        protected_zone_mask=protected_zone,
        dist_to_subject_map=dist_to_subject,
        dist_to_protected_zone_map=dist_to_protected,
    )


def bbox_min_gap_px(a: BBoxXYXY, b: BBoxXYXY) -> float:
    """Compute exact Euclidean gap in pixels between two axis-aligned bounding boxes (0.0 if touching/overlapping)."""
    dx = max(0, a.x0 - b.x1, b.x0 - a.x1)
    dy = max(0, a.y0 - b.y1, b.y0 - a.y1)
    return float(np.hypot(dx, dy))


def compute_local_bg_laplacian_var(
    rgb: np.ndarray,
    defect_bbox: BBoxXYXY,
    protection_cfg: ProtectionRouteConfig,
    *,
    defect_mask_full: np.ndarray | None = None,
    all_defects_mask_full: np.ndarray | None = None,
    protected_zone_mask: np.ndarray | None = None,
) -> float:
    """Compute grayscale Laplacian variance on the clean ring surrounding a defect.

    Excludes the defect itself (plus edit/inner gap margin), other defects, and the protected zone
    so that the sharp edge of the dark spot itself does not contaminate background texture estimation.
    Returns +inf conservatively if clean ring pixels are fewer than min_valid_bg_ring_pixels.
    """
    h, w = rgb.shape[:2]
    total_margin = (
        protection_cfg.edit_dilate_px
        + protection_cfg.edit_feather_px
        + protection_cfg.bg_ring_inner_gap_px
        + protection_cfg.bg_ring_outer_width_px
        + 6
    )
    win = defect_bbox.expand_clipped(total_margin, w, h)
    x0, y0, x1, y1 = win.x0, win.y0, win.x1, win.y1

    roi_rgb = rgb[y0:y1, x0:x1]
    gray = cv2.cvtColor(roi_rgb, cv2.COLOR_RGB2GRAY)
    # Use standard discrete 4-neighbor Laplacian (ksize=1) matching the 35.0 studio backdrop threshold
    lap = cv2.Laplacian(gray, cv2.CV_64F, ksize=1)

    if defect_mask_full is not None:
        local_defect = defect_mask_full[y0:y1, x0:x1].astype(bool)
    else:
        local_defect = np.zeros((win.height, win.width), dtype=bool)
        local_defect[
            defect_bbox.y0 - y0 : defect_bbox.y1 - y0,
            defect_bbox.x0 - x0 : defect_bbox.x1 - x0,
        ] = True

    dist_from_defect = cv2.distanceTransform(
        (~local_defect).astype(np.uint8),
        cv2.DIST_L2,
        cv2.DIST_MASK_PRECISE,
    )
    inner_r = float(
        protection_cfg.edit_dilate_px + protection_cfg.edit_feather_px + protection_cfg.bg_ring_inner_gap_px
    )
    outer_r = inner_r + float(protection_cfg.bg_ring_outer_width_px)

    ring = (dist_from_defect >= inner_r) & (dist_from_defect <= outer_r)

    if all_defects_mask_full is not None:
        local_all = all_defects_mask_full[y0:y1, x0:x1].astype(bool)
        other_defects = local_all & (~local_defect)
        if np.any(other_defects):
            dist_other = cv2.distanceTransform(
                (~other_defects).astype(np.uint8),
                cv2.DIST_L2,
                cv2.DIST_MASK_PRECISE,
            )
            ring &= dist_other >= float(protection_cfg.bg_ring_inner_gap_px)

    if protected_zone_mask is not None:
        local_prot = protected_zone_mask[y0:y1, x0:x1].astype(bool)
        ring &= ~local_prot

    # Exclude 1px border of window where Laplacian border reflection might sit
    if ring.shape[0] > 2 and ring.shape[1] > 2:
        ring[0, :] = False
        ring[-1, :] = False
        ring[:, 0] = False
        ring[:, -1] = False

    if int(np.count_nonzero(ring)) < protection_cfg.min_valid_bg_ring_pixels:
        return float("inf")

    return float(np.var(lap[ring]))


def evaluate_defects_metrics(
    rgb: np.ndarray,
    defects: Sequence[DetectedDefect],
    protected_zone: ProtectedZoneResult,
    protection_cfg: ProtectionRouteConfig,
    *,
    isolation_min_gap_px: float = 12.0,
    defect_masks_by_id: Mapping[str, np.ndarray] | None = None,
) -> dict[str, MaskMetrics]:
    """Compute full MaskMetrics (distances, edit-zone collision, Laplacian variance, isolation) for each defect."""
    h, w = rgb.shape[:2]
    all_defects_mask = np.zeros((h, w), dtype=bool)
    for d in defects:
        if defect_masks_by_id and d.defect_id in defect_masks_by_id:
            all_defects_mask |= defect_masks_by_id[d.defect_id].astype(bool)
        else:
            all_defects_mask[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1] = True

    edit_radius = float(protection_cfg.edit_dilate_px + protection_cfg.edit_feather_px)
    results: dict[str, MaskMetrics] = {}

    for idx, d in enumerate(defects):
        d_mask_full = defect_masks_by_id.get(d.defect_id) if defect_masks_by_id else None
        if d_mask_full is not None:
            ys, xs = np.nonzero(d_mask_full)
            if len(ys) == 0:
                sub_dists = protected_zone.dist_to_subject_map[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1]
                prot_dists = protected_zone.dist_to_protected_zone_map[
                    d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1
                ]
                intersects_prot = bool(
                    np.any(protected_zone.protected_zone_mask[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1])
                )
            else:
                sub_dists = protected_zone.dist_to_subject_map[ys, xs]
                prot_dists = protected_zone.dist_to_protected_zone_map[ys, xs]
                intersects_prot = bool(np.any(protected_zone.protected_zone_mask[ys, xs]))
        else:
            sub_dists = protected_zone.dist_to_subject_map[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1]
            prot_dists = protected_zone.dist_to_protected_zone_map[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1]
            intersects_prot = bool(
                np.any(protected_zone.protected_zone_mask[d.bbox.y0 : d.bbox.y1, d.bbox.x0 : d.bbox.x1])
            )

        min_dist_subject = float(np.min(sub_dists))
        min_dist_prot = float(np.min(prot_dists))
        edit_touches_prot = intersects_prot or (min_dist_prot <= edit_radius)

        is_isolated = True
        for jdx, other in enumerate(defects):
            if idx == jdx:
                continue
            if bbox_min_gap_px(d.bbox, other.bbox) <= isolation_min_gap_px:
                is_isolated = False
                break

        bg_lap_var = compute_local_bg_laplacian_var(
            rgb=rgb,
            defect_bbox=d.bbox,
            protection_cfg=protection_cfg,
            defect_mask_full=d_mask_full,
            all_defects_mask_full=all_defects_mask,
            protected_zone_mask=protected_zone.protected_zone_mask,
        )

        results[d.defect_id] = MaskMetrics(
            dist_to_subject_px=min_dist_subject,
            dist_to_protected_zone_px=min_dist_prot,
            intersects_protected_zone=intersects_prot,
            edit_mask_touches_protected_zone=edit_touches_prot,
            local_bg_laplacian_var=bg_lap_var,
            is_isolated=is_isolated,
        )

    return results
