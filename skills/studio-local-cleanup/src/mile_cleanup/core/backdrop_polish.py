"""Studio seamless backdrop polishing: horizontal crease + shoe-scuff removal & edge-preserving smoothing.

Designed specifically for solid/seamless studio paper backdrops (e.g. white KT board, colored paper
with intentional diagonal window light). Always strictly locks subject pixels (0 diff on subject)
and preserves large-step light-beam / shadow boundaries while ironing out subtle paper creases,
shoe scuffs, and uneven smudges.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from mile_cleanup.plugins.base import BaseRepairer, RoiPatch
from mile_cleanup.schemas import BBoxXYXY


@dataclass(frozen=True, slots=True)
class BackdropPolishConfig:
    """Tunable parameters for studio seamless backdrop crease/scuff removal and smoothing."""

    floor_start_ratio: float = 0.65
    floor_end_ratio: float = 0.96
    crease_max_step: float = 14.0
    beam_min_step: float = 16.0
    beam_grad_threshold: float = 7.5
    crease_min_width_ratio: float = 0.08
    scuff_dark_ridge_threshold: float = 2.0
    scuff_min_area_px: int = 12
    enable_float32_smooth: bool = True
    smooth_bilateral_sigma_color: float = 10.0
    smooth_bilateral_sigma_space: float = 21.0
    beam_edge_protect_strength: float = 0.85
    grain_sigma: float = 1.2
    grain_seed: int = 42
    max_smooth_edge: int = 2048


def _compute_beam_edge_fields(gray_f32: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return (beam_grad, v_step) distinguishing large-scale window light from subtle paper creases."""
    coarse = cv2.GaussianBlur(gray_f32, (31, 31), 9.0)
    gx = cv2.Sobel(coarse, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(coarse, cv2.CV_32F, 0, 1, ksize=3)
    beam_grad = np.sqrt(gx * gx + gy * gy)

    v_above = cv2.GaussianBlur(np.roll(gray_f32, 12, axis=0), (15, 7), 3.0)
    v_below = cv2.GaussianBlur(np.roll(gray_f32, -12, axis=0), (15, 7), 3.0)
    v_step = np.abs(v_above - v_below)
    return beam_grad, v_step


def detect_floor_crease_and_scuff_mask(
    rgb: np.ndarray,
    subject_mask: np.ndarray,
    cfg: BackdropPolishConfig | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Detect horizontal paper creases and dark shoe scuffs on the lower studio backdrop.

    Returns:
        (floor_inpaint_mask_u8, bg_alpha_f32) where floor_inpaint_mask_u8 is 255 on detected
        floor creases/scuffs strictly outside the subject, and bg_alpha_f32 is 0.0 on subject
        pixels ramping smoothly to 1.0 in the background.
    """
    cfg = cfg or BackdropPolishConfig()
    h, w = rgb.shape[:2]
    subj_bool = subject_mask.astype(bool)

    subj_dil = cv2.dilate(subj_bool.astype(np.uint8) * 255, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    bg_alpha = 1.0 - (cv2.GaussianBlur(subj_dil.astype(np.float32), (11, 11), 3.0) / 255.0)
    bg_alpha[subj_bool] = 0.0

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    beam_grad, v_step = _compute_beam_edge_fields(gray)
    is_strong_beam_edge = (beam_grad > cfg.beam_grad_threshold) | (v_step > cfg.beam_min_step)

    y_start = int(h * cfg.floor_start_ratio)
    y_end = int(h * cfg.floor_end_ratio)

    # 1. Horizontal paper crease detection on horizontally-averaged strips
    strip_w = max(21, int(round(w * 0.06)) | 1)
    h_smooth = cv2.blur(gray, (strip_w, 1))
    gy_h = np.abs(cv2.Sobel(h_smooth, cv2.CV_32F, 0, 1, ksize=3))
    gx_h = np.abs(cv2.Sobel(h_smooth, cv2.CV_32F, 1, 0, ksize=3))

    crease_raw = (gy_h > 2.2) & (gy_h > gx_h * 1.5) & (v_step < cfg.crease_max_step) & (bg_alpha > 0.95)
    crease_raw[:y_start, :] = False
    crease_raw[y_end:, :] = False

    crease_mask = crease_raw.astype(np.uint8) * 255
    close_w = max(25, int(round(w * 0.06)) | 1)
    crease_mask = cv2.morphologyEx(crease_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (close_w, 5)))
    min_crease_w = max(40, int(round(w * cfg.crease_min_width_ratio)))
    num_c, lab_c, st_c, _ = cv2.connectedComponentsWithStats(crease_mask, connectivity=8)
    clean_crease = np.zeros_like(crease_mask)
    for idx in range(1, num_c):
        if st_c[idx, cv2.CC_STAT_WIDTH] >= min_crease_w:
            clean_crease[lab_c == idx] = 255
    clean_crease = cv2.dilate(clean_crease, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 11)))

    # 2. Dark shoe-scuff / floor mark detection (vertical 1D dark ridge strictly away from strong beam edges)
    v_med_1d = cv2.GaussianBlur(gray, (1, 17), 5.0)
    dark_ridge = v_med_1d - gray
    scuff_raw = (dark_ridge > cfg.scuff_dark_ridge_threshold) & (~is_strong_beam_edge) & (bg_alpha > 0.95)
    scuff_raw[:y_start, :] = False

    scuff_mask = scuff_raw.astype(np.uint8) * 255
    scuff_mask = cv2.morphologyEx(scuff_mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    num_s, lab_s, st_s, _ = cv2.connectedComponentsWithStats(scuff_mask, connectivity=8)
    clean_scuff = np.zeros_like(scuff_mask)
    for idx in range(1, num_s):
        if st_s[idx, cv2.CC_STAT_AREA] >= cfg.scuff_min_area_px:
            clean_scuff[lab_s == idx] = 255
    clean_scuff = cv2.dilate(clean_scuff, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))

    combined = cv2.bitwise_or(clean_crease, clean_scuff)
    combined[bg_alpha < 0.9] = 0
    return combined, bg_alpha


def _float32_edge_preserving_smooth(
    step1_rgb: np.ndarray,
    subj_bool: np.ndarray,
    cfg: BackdropPolishConfig,
) -> np.ndarray:
    """Smooth backdrop in float32 RGB while preserving straight window-light edges and preventing banding."""
    h, w = step1_rgb.shape[:2]
    longest = max(h, w)
    scale = 1.0 if longest <= cfg.max_smooth_edge else (cfg.max_smooth_edge / float(longest))

    if scale < 1.0:
        sh, sw = max(64, int(round(h * scale))), max(64, int(round(w * scale)))
        work_rgb = cv2.resize(step1_rgb, (sw, sh), interpolation=cv2.INTER_AREA)
        work_subj = cv2.resize(subj_bool.astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
    else:
        work_rgb = step1_rgb
        work_subj = subj_bool

    # Fill subject temporarily with nearest backdrop colors so subject never bleeds into backdrop smoothing
    bg_filled = cv2.inpaint(work_rgb, work_subj.astype(np.uint8) * 255, 5, cv2.INPAINT_TELEA).astype(np.float32)

    smooth_f32 = cv2.bilateralFilter(
        bg_filled, d=21, sigmaColor=cfg.smooth_bilateral_sigma_color, sigmaSpace=cfg.smooth_bilateral_sigma_space
    )
    smooth_f32 = cv2.bilateralFilter(
        smooth_f32,
        d=25,
        sigmaColor=max(4.0, cfg.smooth_bilateral_sigma_color * 0.8),
        sigmaSpace=cfg.smooth_bilateral_sigma_space + 4.0,
    )

    # Protect intentional beam / shadow boundaries on the post-inpaint backdrop
    gray_work = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    beam_grad, _ = _compute_beam_edge_fields(gray_work)
    beam_protect = np.clip((beam_grad - 4.0) / 7.0, 0.0, 1.0)
    beam_protect = cv2.GaussianBlur(beam_protect, (15, 15), 4.0)[..., None]

    strength = float(np.clip(cfg.beam_edge_protect_strength, 0.0, 1.0))
    blended = smooth_f32 * (1.0 - beam_protect * strength) + work_rgb.astype(np.float32) * (beam_protect * strength)

    if scale < 1.0:
        blended = cv2.resize(blended, (w, h), interpolation=cv2.INTER_LINEAR)

    if cfg.grain_sigma > 0.0:
        rng = np.random.default_rng(cfg.grain_seed)
        grain = rng.normal(0.0, cfg.grain_sigma, size=(h, w, 1)).astype(np.float32)
        blended = np.clip(blended + grain, 0.0, 255.0)
    else:
        blended = np.clip(blended, 0.0, 255.0)

    return blended


def polish_studio_backdrop(
    rgb: np.ndarray,
    subject_mask: np.ndarray,
    repairer: BaseRepairer,
    cfg: BackdropPolishConfig | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Run full studio seamless backdrop polish (floor crease/scuff inpaint + float32 smoothing + grain).

    Guarantees 0 pixel modification on subject_mask.

    Returns:
        (polished_rgb_u8, editable_bg_mask_bool)
    """
    cfg = cfg or BackdropPolishConfig()
    h, w = rgb.shape[:2]
    subj_bool = subject_mask.astype(bool)

    floor_mask, bg_alpha = detect_floor_crease_and_scuff_mask(rgb, subj_bool, cfg=cfg)

    y0 = max(0, int(h * (cfg.floor_start_ratio - 0.03)))
    y1 = h
    step1_rgb = rgb.copy()
    sub_mask = floor_mask[y0:y1, 0:w]
    if sub_mask.max() > 0:
        roi = RoiPatch(
            roi_bbox=BBoxXYXY(x0=0, y0=y0, x1=w, y1=y1),
            patch_rgb=rgb[y0:y1, 0:w].copy(),
            local_inpaint_mask=sub_mask.copy(),
        )
        step1_rgb[y0:y1, 0:w] = repairer.repair_roi(roi)

    if cfg.enable_float32_smooth:
        blended_bg = _float32_edge_preserving_smooth(step1_rgb, subj_bool, cfg=cfg)
        alpha3 = bg_alpha[..., None]
        final_rgb = np.clip(
            np.round(rgb.astype(np.float32) * (1.0 - alpha3) + blended_bg * alpha3),
            0,
            255,
        ).astype(np.uint8)
    else:
        final_rgb = step1_rgb

    # Hard safety lock: subject pixels are 100% untouched
    final_rgb[subj_bool] = rgb[subj_bool]
    editable_bg_mask = ~subj_bool
    return final_rgb, editable_bg_mask
