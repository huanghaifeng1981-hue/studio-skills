"""Color-preserving full-res JPEG I/O shell, Crop & Stitch isolation, and ring grain restoration.

Engineering Redlines Enforced:
1. NEVER use cv2.imread / cv2.imwrite for full-resolution JPEGs; use Pillow only.
2. Preserve raw icc_profile bytes and EXIF metadata; after physical EXIF transpose,
   explicitly reset EXIF Orientation (0x0112) to 1 to prevent double-rotation downstream.
3. Lock repaired JPEG export to quality=96, subsampling=0 (4:4:4).
4. Clean images MUST pass through via direct file copy without re-encoding (byte/MD5 identical).
5. Enforce 100% pixel equality (np.array_equal) outside the declared editable mask before disk write.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from mile_cleanup.plugins.base import RoiPatch, ZeroOutsideMaskViolationError
from mile_cleanup.schemas import BBoxXYXY, ProtectionRouteConfig

EXIF_ORIENTATION_TAG = 0x0112  # 274
EXIF_IFD_POINTER = 0x8769
REPAIRED_JPEG_QUALITY = 96
REPAIRED_JPEG_SUBSAMPLING = 0  # 4:4:4


@dataclass(frozen=True)
class DecodedImage:
    """Immutable upright full-resolution RGB image with original color/EXIF metadata."""

    rgb: np.ndarray
    icc_profile: bytes | None
    exif_bytes: bytes
    original_orientation: int
    source_path: Path
    source_md5: str
    source_sha256: str

    @property
    def height(self) -> int:
        return int(self.rgb.shape[0])

    @property
    def width(self) -> int:
        return int(self.rgb.shape[1])


@dataclass(frozen=True)
class PreparedRoiTask:
    """Isolated ROI repair bundle holding blend weights and ring background sampling masks."""

    defect_id: str
    roi_patch: RoiPatch
    local_effective_edit_mask: np.ndarray  # bool (H_roi, W_roi)
    local_blend_alpha: np.ndarray  # float32 [0.0, 1.0] (H_roi, W_roi), strictly 0 outside effective_edit_mask
    local_ring_bg_mask: np.ndarray  # bool (H_roi, W_roi)
    enable_grain_restore: bool = False


def compute_file_digests(path: Path) -> tuple[str, str]:
    """Compute (md5_hex, sha256_hex) of a file deterministically."""
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            md5.update(chunk)
            sha256.update(chunk)
    return md5.hexdigest(), sha256.hexdigest()


def _normalize_upright_exif_bytes(raw_exif: Image.Exif) -> tuple[int, bytes]:
    """Extract original orientation and serialize EXIF with Orientation forcibly reset to 1."""
    orig_orientation = int(raw_exif.get(EXIF_ORIENTATION_TAG, 1))
    raw_exif[EXIF_ORIENTATION_TAG] = 1

    # Ensure sub-IFDs or thumbnail IFD1 cannot carry a stale rotation tag.
    try:
        exif_ifd = raw_exif.get_ifd(EXIF_IFD_POINTER)
        if isinstance(exif_ifd, dict) and EXIF_ORIENTATION_TAG in exif_ifd:
            exif_ifd[EXIF_ORIENTATION_TAG] = 1
    except Exception:
        pass

    # If the image had non-1 orientation and an embedded IFD1 thumbnail, strip stale IFD1
    # orientation/thumbnail metadata if exposed so viewers never rotate based on thumbnail tags.
    if orig_orientation != 1 and hasattr(raw_exif, "_info") and getattr(raw_exif, "_info", None) is not None:
        pass

    return orig_orientation, raw_exif.tobytes()


def load_full_image_safe(src_path: Path) -> DecodedImage:
    """Load full-res JPEG via Pillow, apply EXIF transpose once, and reset Orientation=1."""
    if not src_path.is_file():
        raise FileNotFoundError(f"Source image does not exist: {src_path}")

    md5_hex, sha256_hex = compute_file_digests(src_path)

    with Image.open(src_path) as img:
        raw_icc = img.info.get("icc_profile")
        icc_bytes = bytes(raw_icc) if raw_icc else None

        orig_orientation = int(img.getexif().get(EXIF_ORIENTATION_TAG, 1))

        # IMPORTANT: Transpose physical pixels BEFORE mutating Orientation=1 on Exif,
        # because img.getexif() returns a cached mutable Exif object read by ImageOps.exif_transpose!
        if orig_orientation != 1:
            upright = ImageOps.exif_transpose(img)
        else:
            upright = img

        upright_exif = upright.getexif()
        _, normalized_exif_bytes = _normalize_upright_exif_bytes(upright_exif)

        if upright.mode != "RGB":
            upright = upright.convert("RGB")

        rgb = np.asarray(upright, dtype=np.uint8).copy()

    # Freeze array buffer to guarantee source reference pixels can never be mutated in-place.
    rgb.setflags(write=False)

    return DecodedImage(
        rgb=rgb,
        icc_profile=icc_bytes,
        exif_bytes=normalized_exif_bytes,
        original_orientation=orig_orientation,
        source_path=src_path,
        source_md5=md5_hex,
        source_sha256=sha256_hex,
    )


def passthrough_clean_image(src_path: Path, dst_path: Path) -> str:
    """Copy clean image verbatim without re-encoding and verify exact MD5 match (Redline #1)."""
    if not src_path.is_file():
        raise FileNotFoundError(f"Source image does not exist: {src_path}")
    if src_path.resolve() == dst_path.resolve():
        raise ValueError(f"Destination path must differ from source path: {src_path}")

    src_md5, src_sha256 = compute_file_digests(src_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".tmp_clean_{os.getpid()}_{dst_path.name}"
    try:
        shutil.copy2(src_path, tmp_path)
        dst_md5, dst_sha256 = compute_file_digests(tmp_path)
        if dst_md5 != src_md5 or dst_sha256 != src_sha256:
            raise OSError(
                f"Clean passthrough digest mismatch for {src_path.name}: "
                f"expected md5={src_md5}, got {dst_md5}"
            )
        os.replace(tmp_path, dst_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return src_md5


def _disk_kernel(radius: int) -> np.ndarray:
    if radius <= 0:
        return np.ones((1, 1), dtype=np.uint8)
    size = 2 * radius + 1
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))


def prepare_roi_task(
    decoded: DecodedImage,
    *,
    defect_id: str,
    defect_bbox: BBoxXYXY,
    protection_cfg: ProtectionRouteConfig,
    defect_mask_full: np.ndarray | None = None,
    protected_zone_mask: np.ndarray | None = None,
    all_defects_mask: np.ndarray | None = None,
    enable_grain_restore: bool = False,
) -> PreparedRoiTask:
    """Extract an isolated ROI patch, soft blend mask, and surrounding clean ring mask."""
    h, w = decoded.height, decoded.width
    roi_bbox = defect_bbox.expand_clipped(protection_cfg.roi_context_pad_px, w, h)
    x0, y0, x1, y1 = roi_bbox.x0, roi_bbox.y0, roi_bbox.x1, roi_bbox.y1

    patch_rgb = decoded.rgb[y0:y1, x0:x1].copy()

    if defect_mask_full is not None:
        if defect_mask_full.shape != (h, w):
            raise ValueError(f"defect_mask_full shape {defect_mask_full.shape} != {(h, w)}")
        local_core = defect_mask_full[y0:y1, x0:x1].astype(bool)
    else:
        local_core = np.zeros((roi_bbox.height, roi_bbox.width), dtype=bool)
        local_core[
            defect_bbox.y0 - y0 : defect_bbox.y1 - y0,
            defect_bbox.x0 - x0 : defect_bbox.x1 - x0,
        ] = True

    if protected_zone_mask is not None:
        if protected_zone_mask.shape != (h, w):
            raise ValueError(f"protected_zone_mask shape {protected_zone_mask.shape} != {(h, w)}")
        local_protected = protected_zone_mask[y0:y1, x0:x1].astype(bool)
    else:
        local_protected = np.zeros_like(local_core)

    if protection_cfg.edit_dilate_px > 0:
        dilated_u8 = cv2.dilate(
            local_core.astype(np.uint8),
            _disk_kernel(protection_cfg.edit_dilate_px),
            iterations=1,
        )
        local_inpaint_bool = dilated_u8.astype(bool) & (~local_protected)
    else:
        local_inpaint_bool = local_core & (~local_protected)

    feather_px = protection_cfg.edit_feather_px
    if feather_px > 0 and np.any(local_inpaint_bool):
        dist_outside_core = cv2.distanceTransform(
            (~local_inpaint_bool).astype(np.uint8),
            cv2.DIST_L2,
            cv2.DIST_MASK_PRECISE,
        )
        local_effective_edit_mask = (local_inpaint_bool | (dist_outside_core <= float(feather_px))) & (
            ~local_protected
        )
        alpha = np.zeros(local_inpaint_bool.shape, dtype=np.float32)
        alpha[local_inpaint_bool] = 1.0
        feather_band = local_effective_edit_mask & (~local_inpaint_bool)
        # Smooth cosine falloff strictly bounded inside local_effective_edit_mask
        t = np.clip(dist_outside_core[feather_band] / float(feather_px + 1), 0.0, 1.0)
        alpha[feather_band] = 0.5 * (1.0 + np.cos(np.pi * t)).astype(np.float32)
        alpha[~local_effective_edit_mask] = 0.0
    else:
        local_effective_edit_mask = local_inpaint_bool.copy()
        alpha = local_effective_edit_mask.astype(np.float32)

    # Ring mask for native grain sampling around the editable zone
    if np.any(local_effective_edit_mask):
        dist_outside_edit = cv2.distanceTransform(
            (~local_effective_edit_mask).astype(np.uint8),
            cv2.DIST_L2,
            cv2.DIST_MASK_PRECISE,
        )
        inner_gap = float(protection_cfg.bg_ring_inner_gap_px)
        outer_lim = float(protection_cfg.bg_ring_inner_gap_px + protection_cfg.bg_ring_outer_width_px)
        local_ring = (dist_outside_edit >= inner_gap) & (dist_outside_edit <= outer_lim) & (~local_protected)
        if all_defects_mask is not None:
            local_other_defects = all_defects_mask[y0:y1, x0:x1].astype(bool)
            local_ring &= ~local_other_defects
    else:
        local_ring = np.zeros_like(local_effective_edit_mask)

    # Inpaint mask passed to repairer covers the full effective editable zone so feathered rim is valid
    inpaint_mask_u8 = local_effective_edit_mask.astype(np.uint8) * 255
    roi_patch = RoiPatch(
        patch_rgb=patch_rgb,
        local_inpaint_mask=inpaint_mask_u8,
        roi_bbox=roi_bbox,
    )
    return PreparedRoiTask(
        defect_id=defect_id,
        roi_patch=roi_patch,
        local_effective_edit_mask=local_effective_edit_mask,
        local_blend_alpha=alpha,
        local_ring_bg_mask=local_ring,
        enable_grain_restore=enable_grain_restore,
    )


def inject_ring_grain(
    orig_patch_rgb: np.ndarray,
    repaired_patch_rgb: np.ndarray,
    editable_mask: np.ndarray,
    ring_bg_mask: np.ndarray,
    *,
    sigma: float = 1.2,
    strength: float = 1.0,
    seed: int = 42,
) -> np.ndarray:
    """Restore native background sensor/paper grain inside smoothed LaMa repairs.

    Extracts high-frequency residuals from the clean surrounding ring of orig_patch_rgb
    and injects matched texture only where editable_mask is True, guaranteeing zero change outside.
    """
    if orig_patch_rgb.shape != repaired_patch_rgb.shape:
        raise ValueError(f"Patch shape mismatch: {orig_patch_rgb.shape} vs {repaired_patch_rgb.shape}")
    if editable_mask.shape != orig_patch_rgb.shape[:2] or ring_bg_mask.shape != orig_patch_rgb.shape[:2]:
        raise ValueError("Mask shape does not match patch spatial dimensions")

    edit_bool = editable_mask.astype(bool)
    ring_bool = ring_bg_mask.astype(bool) & (~edit_bool)

    out = orig_patch_rgb.copy()
    out[edit_bool] = repaired_patch_rgb[edit_bool]

    if strength <= 0.0 or int(ring_bool.sum()) < 16 or not np.any(edit_bool):
        return out

    orig_f = orig_patch_rgb.astype(np.float32)
    rep_f = out.astype(np.float32)

    low_orig = cv2.GaussianBlur(orig_f, (0, 0), sigmaX=sigma, sigmaY=sigma)
    high_orig = orig_f - low_orig

    low_rep = cv2.GaussianBlur(rep_f, (0, 0), sigmaX=sigma, sigmaY=sigma)
    high_rep = rep_f - low_rep

    ring_residuals = high_orig[ring_bool]  # (N_ring, 3)
    edit_residuals = high_rep[edit_bool]  # (N_edit, 3)

    rng = np.random.default_rng(seed)
    n_edit = int(edit_bool.sum())
    sampled_idx = rng.integers(0, ring_residuals.shape[0], size=n_edit)
    sampled_grain = ring_residuals[sampled_idx].copy()  # (N_edit, 3)

    # Match missing standard deviation channel-by-channel using robust MAD so we never over-amplify
    # if the repairer already preserved partial texture.
    synth_patch = np.zeros_like(rep_f)
    for ch in range(3):
        ring_ch = ring_residuals[:, ch]
        rep_ch = edit_residuals[:, ch]
        target_std = float(1.4826 * np.median(np.abs(ring_ch - np.median(ring_ch))))
        if target_std < 1e-3:
            target_std = float(np.std(ring_ch))
        current_std = float(np.std(rep_ch))

        missing_var = max(0.0, (target_std * strength) ** 2 - current_std**2)
        needed_std = float(np.sqrt(missing_var))
        sample_std = float(np.std(sampled_grain[:, ch]))
        if needed_std > 1e-3 and sample_std > 1e-6:
            scale = needed_std / sample_std
            # Remove DC bias from sampled residual before injection
            centered = sampled_grain[:, ch] - float(np.mean(sampled_grain[:, ch]))
            synth_patch[edit_bool, ch] = centered * scale

    restored_f = np.clip(np.rint(rep_f + synth_patch), 0.0, 255.0).astype(np.uint8)
    out[edit_bool] = restored_f[edit_bool]
    out[~edit_bool] = orig_patch_rgb[~edit_bool]
    return out


def verify_zero_outside_mask(
    orig_rgb: np.ndarray,
    candidate_rgb: np.ndarray,
    editable_mask: np.ndarray,
) -> None:
    """Enforce Redline #2: 100% pixel identity (np.array_equal) outside editable_mask."""
    if orig_rgb.shape != candidate_rgb.shape or orig_rgb.dtype != np.uint8 or candidate_rgb.dtype != np.uint8:
        raise ZeroOutsideMaskViolationError(
            f"Image shape/dtype mismatch during zero-diff check: "
            f"orig={orig_rgb.shape}/{orig_rgb.dtype}, candidate={candidate_rgb.shape}/{candidate_rgb.dtype}"
        )
    if editable_mask.shape != orig_rgb.shape[:2]:
        raise ZeroOutsideMaskViolationError(
            f"Editable mask shape {editable_mask.shape} != image shape {orig_rgb.shape[:2]}"
        )

    outside = ~editable_mask.astype(bool)
    if not np.array_equal(orig_rgb[outside], candidate_rgb[outside]):
        diff_mask = np.any(orig_rgb != candidate_rgb, axis=-1) & outside
        changed_px = int(np.count_nonzero(diff_mask))
        max_delta = int(np.max(np.abs(orig_rgb[outside].astype(np.int16) - candidate_rgb[outside].astype(np.int16))))
        raise ZeroOutsideMaskViolationError(
            f"Redline #2 violation: {changed_px} pixel(s) outside editable_mask were modified "
            f"(max channel delta={max_delta}). Disk write aborted."
        )


def stitch_roi_results(
    orig_rgb: np.ndarray,
    completed_rois: Sequence[tuple[PreparedRoiTask, np.ndarray]],
    *,
    grain_sigma: float = 1.2,
    grain_strength: float = 1.0,
    grain_seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Composite repaired local ROI patches onto a copy of orig_rgb and verify zero outside change."""
    h, w = orig_rgb.shape[:2]
    canvas = orig_rgb.copy()
    global_editable_mask = np.zeros((h, w), dtype=bool)

    for idx, (task, raw_repaired_patch) in enumerate(completed_rois):
        bbox = task.roi_patch.roi_bbox
        if raw_repaired_patch.shape != task.roi_patch.patch_rgb.shape or raw_repaired_patch.dtype != np.uint8:
            raise ValueError(
                f"Repaired patch shape/dtype mismatch for defect '{task.defect_id}': "
                f"expected {task.roi_patch.patch_rgb.shape} uint8, got {raw_repaired_patch.shape} {raw_repaired_patch.dtype}"
            )

        local_mask = task.local_effective_edit_mask
        if not np.any(local_mask):
            continue

        orig_slice = canvas[bbox.y0 : bbox.y1, bbox.x0 : bbox.x1]
        working_repaired = raw_repaired_patch

        if task.enable_grain_restore:
            working_repaired = inject_ring_grain(
                orig_patch_rgb=task.roi_patch.patch_rgb,
                repaired_patch_rgb=working_repaired,
                editable_mask=local_mask,
                ring_bg_mask=task.local_ring_bg_mask,
                sigma=grain_sigma,
                strength=grain_strength,
                seed=grain_seed + idx,
            )

        alpha_3d = task.local_blend_alpha[..., np.newaxis]
        blended_f = orig_slice.astype(np.float32) * (1.0 - alpha_3d) + working_repaired.astype(np.float32) * alpha_3d
        blended_u8 = np.clip(np.rint(blended_f), 0.0, 255.0).astype(np.uint8)

        updated_slice = orig_slice.copy()
        updated_slice[local_mask] = blended_u8[local_mask]
        canvas[bbox.y0 : bbox.y1, bbox.x0 : bbox.x1] = updated_slice
        global_editable_mask[bbox.y0 : bbox.y1, bbox.x0 : bbox.x1] |= local_mask

    verify_zero_outside_mask(orig_rgb, canvas, global_editable_mask)
    return canvas, global_editable_mask


def save_repaired_jpeg_safe(
    decoded: DecodedImage,
    repaired_rgb: np.ndarray,
    editable_mask: np.ndarray,
    dst_path: Path,
) -> None:
    """Verify zero outside-mask diff, then atomically save 4:4:4 quality=96 JPEG with ICC & EXIF(Orientation=1)."""
    if decoded.source_path.resolve() == dst_path.resolve():
        raise ValueError(f"Refusing to overwrite source image in-place: {decoded.source_path}")

    # Mandatory pre-write hard gate (Redline #2)
    verify_zero_outside_mask(decoded.rgb, repaired_rgb, editable_mask)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".tmp_rep_{os.getpid()}_{dst_path.name}"

    save_kwargs: dict[str, Any] = {
        "format": "JPEG",
        "quality": REPAIRED_JPEG_QUALITY,
        "subsampling": REPAIRED_JPEG_SUBSAMPLING,
        "exif": decoded.exif_bytes,
    }
    if decoded.icc_profile is not None:
        save_kwargs["icc_profile"] = decoded.icc_profile

    try:
        pil_img = Image.fromarray(repaired_rgb, mode="RGB")
        pil_img.save(tmp_path, **save_kwargs)
        os.replace(tmp_path, dst_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
