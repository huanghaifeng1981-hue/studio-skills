"""Local OpenCV multi-scale DoG + Median Residual millisecond background spot screener."""

from __future__ import annotations

import cv2
import numpy as np

from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseDetector
from mile_cleanup.schemas import BBoxXYXY, DefectCategory, DetectedDefect


@DEFAULT_REGISTRY.register("detector", "opencv_dog_median")
class OpenCVSpotScreener(BaseDetector):
    """Fast local screener detecting isolated 2px..150px spots across fine and coarse scales."""

    def _detect_impl(self, rgb: np.ndarray, subject_mask: np.ndarray | None = None) -> list[DetectedDefect]:
        extra = self.spec.model_extra or {}
        sigma_low = float(extra.get("dog_sigma_low", 1.2))
        sigma_high = float(extra.get("dog_sigma_high", 4.0))
        median_ksize = int(extra.get("median_ksize", 15))
        if median_ksize % 2 == 0:
            median_ksize += 1
        residual_thresh = float(extra.get("residual_threshold", 10.0))
        min_area = int(extra.get("min_candidate_area_px", 4))
        max_area = int(extra.get("max_candidate_area_px", 22500))
        max_aspect_ratio = float(extra.get("max_aspect_ratio", 5.0))

        h, w = rgb.shape[:2]
        # Use max-channel deviation across RGB as well as luma so colored spots (e.g. blue/red stains
        # whose luma might partially match gray backdrop) and neutral dark dust are both captured cleanly.
        gray_u8 = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        gray_f = gray_u8.astype(np.float32)

        # 1. Fine scale (2px..14px dust): DoG + local 15x15 median residual
        g_low = cv2.GaussianBlur(gray_f, (0, 0), sigmaX=sigma_low, sigmaY=sigma_low)
        g_high = cv2.GaussianBlur(gray_f, (0, 0), sigmaX=sigma_high, sigmaY=sigma_high)
        dog_abs = np.abs(g_high - g_low)

        med_fine_u8 = cv2.medianBlur(gray_u8, median_ksize)
        med_fine_abs = np.abs(med_fine_u8.astype(np.float32) - gray_f)
        fine_mask = (med_fine_abs >= residual_thresh) & (dog_abs >= residual_thresh * 0.45)

        # 2. Coarse scale (14px..150px solid stains/props): 1/8 downsampled 31x31 median background model
        # (~248px effective receptive field) so solid medium spots are filled whole rather than hollow corners.
        small_w = max(8, w // 8)
        small_h = max(8, h // 8)
        small_rgb = cv2.resize(rgb, (small_w, small_h), interpolation=cv2.INTER_AREA)
        coarse_ksize = min(31, small_w if small_w % 2 == 1 else small_w - 1, small_h if small_h % 2 == 1 else small_h - 1)
        if coarse_ksize >= 3:
            bg_small = cv2.medianBlur(small_rgb, coarse_ksize)
            bg_coarse_rgb = cv2.resize(bg_small, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            coarse_rgb_diff = np.max(np.abs(bg_coarse_rgb - rgb.astype(np.float32)), axis=-1)
            coarse_mask = coarse_rgb_diff >= (residual_thresh * 2.2)
        else:
            coarse_rgb_diff = med_fine_abs
            coarse_mask = np.zeros_like(fine_mask)

        cand_mask = fine_mask | coarse_mask

        # Exclude subject interior + 12px boundary so coarse backdrop blur near subject edge doesn't false-trigger
        if subject_mask is not None and np.any(subject_mask):
            k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25))
            subj_dilated = cv2.dilate(subject_mask.astype(np.uint8), k, iterations=1).astype(bool)
            cand_mask &= ~subj_dilated

        # Exclude 3px outer frame border artifacts
        if h > 8 and w > 8:
            cand_mask[:3, :] = False
            cand_mask[-3:, :] = False
            cand_mask[:, :3] = False
            cand_mask[:, -3:] = False

        if not np.any(cand_mask):
            return []

        close_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        closed_u8 = cv2.morphologyEx(cand_mask.astype(np.uint8) * 255, cv2.MORPH_CLOSE, close_k)

        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(closed_u8, connectivity=8)
        defects: list[DetectedDefect] = []
        combined_strength = np.maximum(med_fine_abs, coarse_rgb_diff)

        for lbl in range(1, num_labels):
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            if area < min_area or area > max_area:
                continue
            x = int(stats[lbl, cv2.CC_STAT_LEFT])
            y = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            aspect = max(bw, bh) / float(max(1, min(bw, bh)))
            if aspect > max_aspect_ratio:
                continue

            peak_diff = float(np.max(combined_strength[y : y + bh, x : x + bw]))
            conf = float(np.clip(peak_diff / (residual_thresh * 4.0), 0.35, 0.99))
            defects.append(
                DetectedDefect(
                    defect_id=f"cv_spot_{len(defects) + 1:03d}",
                    category=DefectCategory.BACKGROUND_SPOT,
                    bbox=BBoxXYXY(x0=x, y0=y, x1=x + bw, y1=y + bh),
                    confidence=conf,
                    source_plugin=self.plugin_id,
                    touches_subject_or_shadow=False,
                    notes=f"cc_area={area}",
                )
            )

        return defects
