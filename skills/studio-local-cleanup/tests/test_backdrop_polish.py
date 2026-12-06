"""Unit tests for studio seamless backdrop crease/scuff removal and edge-preserving polish."""

from __future__ import annotations

import cv2
import numpy as np

from mile_cleanup.core.backdrop_polish import (
    BackdropPolishConfig,
    detect_floor_crease_and_scuff_mask,
    polish_studio_backdrop,
)
from mile_cleanup.plugins.base import BaseRepairer, RoiPatch
from mile_cleanup.schemas import PluginSpecConfig, PrivacyConfig


class _DummyTeleaRepairer(BaseRepairer):
    """Minimal local repairer using OpenCV Telea inpainting."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        return cv2.inpaint(roi_patch.patch_rgb, roi_patch.local_inpaint_mask, 5, cv2.INPAINT_TELEA)


def _make_synthetic_studio_backdrop() -> tuple[np.ndarray, np.ndarray]:
    """Build a 480x360 synthetic blue backdrop with diagonal light beam, horizontal floor crease, shoe scuff, and subject."""
    h, w = 480, 360
    yy, xx = np.mgrid[0:h, 0:w]
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[..., 0] = 45
    rgb[..., 1] = 105
    rgb[..., 2] = 175

    # Intentional diagonal bright window-light beam (step ~60 gray levels)
    in_beam = (xx + 0.55 * yy > 270) & (xx + 0.55 * yy < 410) & (yy > 140) & (yy < 430)
    rgb[in_beam, 0] = 130
    rgb[in_beam, 1] = 170
    rgb[in_beam, 2] = 220

    # Horizontal paper crease across floor (y=360, modest 7-level step)
    rgb[360:363, 20:340] = np.clip(rgb[360:363, 20:340].astype(np.int16) - 8, 0, 255).astype(np.uint8)

    # Dark shoe scuff on lower floor
    rgb[395:402, 70:115] = np.clip(rgb[395:402, 70:115].astype(np.int16) - 24, 0, 255).astype(np.uint8)

    # Subject blob in upper-center
    subj = ((xx - 180) ** 2 + (yy - 210) ** 2) < (70**2)
    rgb[subj] = np.array([220, 175, 145], dtype=np.uint8)
    return rgb, subj


def test_backdrop_polish_locks_subject_removes_crease_and_preserves_beam() -> None:
    rgb, subj = _make_synthetic_studio_backdrop()
    cfg = BackdropPolishConfig(grain_sigma=0.5)

    floor_mask, bg_alpha = detect_floor_crease_and_scuff_mask(rgb, subj, cfg=cfg)
    assert np.all(bg_alpha[subj] == 0.0)
    assert floor_mask[360:363, 40:300].max() == 255  # Horizontal crease detected
    assert floor_mask[395:402, 70:115].max() == 255  # Dark shoe scuff detected
    assert np.all(floor_mask[subj] == 0)  # Never enters subject

    repairer = _DummyTeleaRepairer(
        plugin_id="dummy_repairer",
        spec=PluginSpecConfig(kind="dummy", is_cloud=False),
        privacy=PrivacyConfig(allow_cloud_upload=False, allow_cloud_fallback=False),
    )
    polished, editable_bg = polish_studio_backdrop(rgb, subj, repairer=repairer, cfg=cfg)

    # 1. Hard guarantee: subject pixels 100% untouched
    assert np.array_equal(polished[subj], rgb[subj])
    assert np.array_equal(editable_bg, ~subj)

    # 2. Shoe scuff contrast reduced dramatically
    scuff_before = abs(float(rgb[398, 90, 0]) - float(rgb[380, 90, 0]))
    scuff_after = abs(float(polished[398, 90, 0]) - float(polished[380, 90, 0]))
    assert scuff_after < scuff_before * 0.5

    # 3. Diagonal window-light beam contrast clearly preserved (not washed out)
    beam_contrast_after = float(polished[260, 200, 0]) - float(polished[260, 40, 0])
    assert beam_contrast_after > 50.0
