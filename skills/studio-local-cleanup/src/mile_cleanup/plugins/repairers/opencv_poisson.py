"""Local OpenCV Poisson (<=20px) + Harmonic Normalized Convolution (20..150px+ smooth backdrop) repairer.

Supports:
- `seamless_or_telea`: millisecond repair for <=20px tiny dust spots
- `multiscale_seamless`: harmonic diffusion inpainting along the exact irregular mask boundary
  (zero rectangular halo artifacts, zero color bleeding from nearby skin/arms), followed by
  native sensor ring grain restoration.
"""

from __future__ import annotations

import cv2
import numpy as np

from mile_cleanup.core.io_color import inject_ring_grain
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseRepairer, RoiPatch
from mile_cleanup.plugins.repairers.lama_api import compute_default_ring_mask


def _harmonic_smooth_inpaint_rgb(rgb: np.ndarray, mask_u8: np.ndarray) -> np.ndarray:
    """Solve smooth harmonic illumination continuation strictly inside the irregular mask boundary.

    Uses multi-scale normalized Gaussian convolution + iterative boundary-clamped diffusion so
    large studio backdrop stains/seams match surrounding soft lighting gradients with zero
    rectangular seam or neighboring color bleeding.
    """
    mask_bool = mask_u8 > 0
    if not np.any(mask_bool):
        return rgb.copy()

    h, w = mask_bool.shape
    ys, xs = np.nonzero(mask_bool)
    span = max(int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))

    # Downsample very large holes to ~128px max span for fast, silky-smooth harmonic convergence
    scale = 1.0
    if span > 140 and min(h, w) > 96:
        scale = max(0.2, 128.0 / float(span))

    if scale < 0.99:
        sw = max(32, int(round(w * scale)))
        sh = max(32, int(round(h * scale)))
        work_rgb = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
        work_mask = cv2.resize(mask_u8, (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
    else:
        work_rgb = rgb.astype(np.float32).copy()
        work_mask = mask_bool.copy()

    valid_w = (~work_mask).astype(np.float32)
    if not np.any(valid_w > 0):
        return rgb.copy()

    # Step 1: Coarse normalized convolution initialization (eliminates all interior stains instantly)
    init_sigma = max(6.0, min(work_rgb.shape[:2]) * 0.18)
    w_blur = cv2.GaussianBlur(valid_w, (0, 0), sigmaX=init_sigma, sigmaY=init_sigma)
    cur = work_rgb.copy()
    for ch in range(3):
        num = cv2.GaussianBlur(work_rgb[..., ch] * valid_w, (0, 0), sigmaX=init_sigma, sigmaY=init_sigma)
        est = num / np.maximum(w_blur, 1e-6)
        cur[..., ch] = np.where(work_mask, est, work_rgb[..., ch])

    # Step 2: Multi-scale boundary-clamped harmonic smoothing (seamless C2 lighting continuation)
    for sigma, iters in ((12.0, 10), (5.0, 10), (2.0, 8)):
        for _ in range(iters):
            blurred = cv2.GaussianBlur(cur, (0, 0), sigmaX=sigma, sigmaY=sigma)
            cur[work_mask] = blurred[work_mask]

    if scale < 0.99:
        up = cv2.resize(cur, (w, h), interpolation=cv2.INTER_CUBIC)
        out_f = rgb.astype(np.float32).copy()
        out_f[mask_bool] = up[mask_bool]
        # 2 gentle full-res boundary-clamped passes to lock pixel-level edge continuity
        for _ in range(2):
            bl = cv2.GaussianBlur(out_f, (0, 0), sigmaX=2.5, sigmaY=2.5)
            out_f[mask_bool] = bl[mask_bool]
        return np.clip(np.rint(out_f), 0.0, 255.0).astype(np.uint8)

    return np.clip(np.rint(cur), 0.0, 255.0).astype(np.uint8)


@DEFAULT_REGISTRY.register("repairer", "opencv_inpaint")
class OpenCVPoissonRepairer(BaseRepairer):
    """Repairs isolated background spots locally on the ROI patch without external GPU servers."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        extra = self.spec.model_extra or {}
        method = str(extra.get("method", "seamless_or_telea")).lower()
        telea_radius = float(extra.get("telea_radius_px", 4.0))
        restore_grain = bool(extra.get("restore_grain", "multiscale" in method))

        rgb = roi_patch.copy_rgb()
        mask = (roi_patch.copy_mask() > 0).astype(np.uint8) * 255
        if not np.any(mask):
            return rgb

        if "multiscale" in method:
            result_rgb = _harmonic_smooth_inpaint_rgb(rgb, mask)
        else:
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            base_bgr = cv2.inpaint(bgr, mask, telea_radius, cv2.INPAINT_TELEA)
            result_rgb = None
            if "seamless" in method:
                h, w = mask.shape
                ys, xs = np.nonzero(mask)
                x0, x1 = int(xs.min()), int(xs.max()) + 1
                y0, y1 = int(ys.min()), int(ys.max()) + 1
                # Only use seamlessClone for tiny spots (<=28px) far from ROI borders
                if (x1 - x0) <= 28 and (y1 - y0) <= 28 and x0 >= 2 and y0 >= 2 and x1 <= w - 2 and y1 <= h - 2:
                    clone_mask = np.zeros_like(mask)
                    clone_mask[y0 - 1 : y1 + 1, x0 - 1 : x1 + 1] = 255
                    center = ((x0 + x1) // 2, (y0 + y1) // 2)
                    try:
                        cloned_bgr = cv2.seamlessClone(base_bgr, bgr, clone_mask, center, cv2.NORMAL_CLONE)
                        result_rgb = cv2.cvtColor(cloned_bgr, cv2.COLOR_BGR2RGB)
                    except cv2.error:
                        result_rgb = None
            if result_rgb is None:
                result_rgb = cv2.cvtColor(base_bgr, cv2.COLOR_BGR2RGB)

        if restore_grain:
            edit_bool = mask > 0
            ring_bool = compute_default_ring_mask(mask)
            result_rgb = inject_ring_grain(
                orig_patch_rgb=roi_patch.patch_rgb,
                repaired_patch_rgb=result_rgb,
                editable_mask=edit_bool,
                ring_bg_mask=ring_bool,
            )

        return result_rgb
