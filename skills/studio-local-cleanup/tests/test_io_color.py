"""Unit tests for core/io_color.py enforcing Color/ICC/EXIF fidelity and Crop & Stitch Redlines."""

from __future__ import annotations

import ast
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image, ImageCms

from mile_cleanup.core.io_color import (
    EXIF_ORIENTATION_TAG,
    compute_file_digests,
    inject_ring_grain,
    load_full_image_safe,
    passthrough_clean_image,
    prepare_roi_task,
    save_repaired_jpeg_safe,
    stitch_roi_results,
    verify_zero_outside_mask,
)
from mile_cleanup.plugins.base import BaseRepairer, RoiPatch, ZeroOutsideMaskViolationError
from mile_cleanup.schemas import BBoxXYXY, PluginSpecConfig, PrivacyConfig, ProtectionRouteConfig

FORBIDDEN_CV2_IO_FUNCS = {"imread", "imwrite", "imdecode", "imencode"}


def _parse_jpeg_sof_sampling_factors(jpeg_path: Path) -> list[tuple[int, int]]:
    """Parse JPEG SOF0/SOF1/SOF2 marker directly to verify 4:4:4 (1x1, 1x1, 1x1) subsampling."""
    data = jpeg_path.read_bytes()
    assert data[:2] == b"\xff\xd8", "Not a valid JPEG file"
    idx = 2
    n = len(data)
    while idx < n:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < n and data[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        seg_len = int.from_bytes(data[idx : idx + 2], "big")
        seg_body = data[idx + 2 : idx + seg_len]
        # SOF0 (Baseline), SOF1 (Extended), SOF2 (Progressive)
        if marker in (0xC0, 0xC1, 0xC2):
            num_components = seg_body[5]
            factors: list[tuple[int, int]] = []
            for c in range(num_components):
                samp_byte = seg_body[6 + c * 3 + 1]
                h_samp = (samp_byte >> 4) & 0x0F
                v_samp = samp_byte & 0x0F
                factors.append((h_samp, v_samp))
            return factors
        idx += seg_len
    raise AssertionError(f"No SOF frame header found in {jpeg_path}")


class _MockConstantFillRepairer(BaseRepairer):
    """Test repairer filling masked pixels with smooth ambient backdrop color (plastic flat fill)."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        out = roi_patch.copy_rgb()
        mask = roi_patch.local_inpaint_mask > 0
        # Also attempt to scribble outside mask inside plugin output to prove stitcher strips it!
        out[0, 0] = (255, 0, 255)
        out[mask] = (210, 206, 200)
        return out


def test_codebase_bans_cv2_imread_and_imwrite() -> None:
    """Redline #1 static AST check: src/mile_cleanup must never call cv2.imread / cv2.imwrite."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "mile_cleanup"
    py_files = sorted(src_root.rglob("*.py"))
    assert len(py_files) >= 4

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in FORBIDDEN_CV2_IO_FUNCS:
                    violations.append(f"{path.name}:{node.lineno} calls .{node.func.attr}()")

    assert violations == [], f"Forbidden OpenCV image I/O calls found: {violations}"


def test_display_p3_icc_byte_exact_and_444_subsampling(
    tmp_path: Path,
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Verify Display P3 ICC profile is preserved byte-for-byte and exported at 4:4:4 subsampling=0."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)
    expected_icc = p3_orientation6_sample["icc_bytes"]
    assert isinstance(expected_icc, bytes)

    decoded = load_full_image_safe(src_path)
    assert decoded.icc_profile == expected_icc

    prot_cfg = ProtectionRouteConfig()
    x0, y0, x1, y1 = p3_orientation6_sample["small_spot_bbox"]  # type: ignore[misc]
    task = prepare_roi_task(
        decoded,
        defect_id="spot_1",
        defect_bbox=BBoxXYXY(x0=x0, y0=y0, x1=x1, y1=y1),
        protection_cfg=prot_cfg,
        enable_grain_restore=False,
    )

    repairer = _MockConstantFillRepairer(
        plugin_id="mock_local",
        spec=PluginSpecConfig(kind="mock"),
        privacy=PrivacyConfig(),
    )
    repaired_patch = repairer.repair_roi(task.roi_patch)
    stitched_rgb, editable_mask = stitch_roi_results(decoded.rgb, [(task, repaired_patch)])

    out_jpg = tmp_path / "repaired_output.jpg"
    save_repaired_jpeg_safe(decoded, stitched_rgb, editable_mask, out_jpg)

    with Image.open(out_jpg) as saved_img:
        saved_icc = saved_img.info.get("icc_profile")
        assert saved_icc is not None
        assert saved_icc == expected_icc, "ICC profile bytes changed after save!"
        prof = ImageCms.ImageCmsProfile(BytesIO(saved_icc))
        assert "Display P3" in ImageCms.getProfileDescription(prof)

    # Verify true 4:4:4 (1x1, 1x1, 1x1) chroma subsampling in JPEG frame header
    sampling_factors = _parse_jpeg_sof_sampling_factors(out_jpg)
    assert sampling_factors == [(1, 1), (1, 1), (1, 1)]


def test_exif_orientation_6_transposed_once_and_reset_to_1(
    tmp_path: Path,
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Verify EXIF Orientation=6 is transposed physically once, reset to 1, and never double-rotated."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)

    # Confirm raw file on disk has landscape storage dimensions (480x360) and Orientation=6
    with Image.open(src_path) as raw_on_disk:
        assert raw_on_disk.size == (480, 360)
        assert raw_on_disk.getexif()[EXIF_ORIENTATION_TAG] == 6

    decoded = load_full_image_safe(src_path)
    assert decoded.original_orientation == 6
    assert decoded.rgb.shape == (480, 360, 3)  # Upright H=480, W=360

    # Verify asymmetric quadrant markers landed in their true upright corners
    tl_mean = decoded.rgb[25:65, 25:65].mean(axis=(0, 1))
    tr_mean = decoded.rgb[25:65, 295:335].mean(axis=(0, 1))
    bl_mean = decoded.rgb[415:455, 25:65].mean(axis=(0, 1))
    assert tl_mean[0] > 200 and tl_mean[1] < 60 and tl_mean[2] < 60, f"Top-left not Red: {tl_mean}"
    assert tr_mean[1] > 190 and tr_mean[0] < 60 and tr_mean[2] < 70, f"Top-right not Green: {tr_mean}"
    assert bl_mean[2] > 200 and bl_mean[0] < 65 and bl_mean[1] < 100, f"Bottom-left not Blue: {bl_mean}"

    # Perform small edit and save
    x0, y0, x1, y1 = p3_orientation6_sample["small_spot_bbox"]  # type: ignore[misc]
    task = prepare_roi_task(
        decoded,
        defect_id="spot_1",
        defect_bbox=BBoxXYXY(x0=x0, y0=y0, x1=x1, y1=y1),
        protection_cfg=ProtectionRouteConfig(),
    )
    repairer = _MockConstantFillRepairer(
        plugin_id="mock_local",
        spec=PluginSpecConfig(kind="mock"),
        privacy=PrivacyConfig(),
    )
    stitched_rgb, editable_mask = stitch_roi_results(decoded.rgb, [(task, repairer.repair_roi(task.roi_patch))])
    out_jpg = tmp_path / "upright_saved.jpg"
    save_repaired_jpeg_safe(decoded, stitched_rgb, editable_mask, out_jpg)

    # Inspect saved EXIF directly
    with Image.open(out_jpg) as saved_pil:
        assert saved_pil.size == (360, 480)  # PIL .size is (W=360, H=480)
        saved_exif = saved_pil.getexif()
        assert saved_exif[EXIF_ORIENTATION_TAG] == 1, "Orientation tag was not reset to 1!"
        assert saved_exif.get(0x010F) == "Phase One", "Camera Make EXIF tag was lost!"
        assert saved_exif.get(0x0110) == "IQ4 150MP", "Camera Model EXIF tag was lost!"
        saved_sub_ifd = saved_exif.get_ifd(0x8769)
        assert saved_sub_ifd.get(0x8827) == 50, "ExifIFD ISOSpeedRatings was lost!"
        assert saved_sub_ifd.get(0x9003) == "2026:12:05 17:30:00", "ExifIFD DateTimeOriginal was lost!"

    # Re-load through load_full_image_safe to verify zero secondary rotation
    reloaded = load_full_image_safe(out_jpg)
    assert reloaded.original_orientation == 1
    assert reloaded.rgb.shape == (480, 360, 3)
    assert reloaded.rgb[25:65, 25:65].mean(axis=(0, 1))[0] > 200  # Still Red at top-left
    assert reloaded.rgb[25:65, 295:335].mean(axis=(0, 1))[1] > 190  # Still Green at top-right
    assert reloaded.rgb[415:455, 25:65].mean(axis=(0, 1))[2] > 200  # Still Blue at bottom-left


def test_clean_passthrough_preserves_exact_file_md5(
    tmp_path: Path,
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Redline #1: clean images must copy verbatim with 100% identical MD5/SHA-256."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)
    dst_path = tmp_path / "delivered" / "clean_copy.jpg"

    returned_md5 = passthrough_clean_image(src_path, dst_path)
    src_md5, src_sha = compute_file_digests(src_path)
    dst_md5, dst_sha = compute_file_digests(dst_path)

    assert returned_md5 == src_md5
    assert dst_md5 == src_md5
    assert dst_sha == src_sha
    assert dst_path.read_bytes() == src_path.read_bytes()

    with pytest.raises(ValueError, match="differ from source"):
        passthrough_clean_image(src_path, src_path)


def test_crop_and_stitch_isolation_and_zero_outside_mask_enforcement(
    tmp_path: Path,
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Redline #2: repairer sees only local ROI; any 1-pixel outside-mask change aborts write."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)
    decoded = load_full_image_safe(src_path)

    # Decoded reference buffer must be read-only
    with pytest.raises(ValueError):
        decoded.rgb[0, 0] = (0, 0, 0)

    x0, y0, x1, y1 = p3_orientation6_sample["small_spot_bbox"]  # type: ignore[misc]
    task = prepare_roi_task(
        decoded,
        defect_id="spot_small",
        defect_bbox=BBoxXYXY(x0=x0, y0=y0, x1=x1, y1=y1),
        protection_cfg=ProtectionRouteConfig(roi_context_pad_px=32),
    )

    # Repairer only receives local 76x76 crop, NOT the 480x360 full image
    assert task.roi_patch.patch_rgb.shape == (76, 76, 3)
    repairer = _MockConstantFillRepairer(
        plugin_id="mock_local",
        spec=PluginSpecConfig(kind="mock"),
        privacy=PrivacyConfig(),
    )
    repaired_patch = repairer.repair_roi(task.roi_patch)

    stitched_rgb, editable_mask = stitch_roi_results(decoded.rgb, [(task, repaired_patch)])

    # Dark spot at center is repaired to bright backdrop (~210), and outside mask is 100% identical
    assert decoded.rgb[242, 180].mean() < 50
    assert stitched_rgb[242, 180].mean() > 195
    assert np.array_equal(decoded.rgb[~editable_mask], stitched_rgb[~editable_mask])

    # Tamper with a single channel of a single pixel outside the editable mask (+1 gray level)
    tampered = stitched_rgb.copy()
    outside_ys, outside_xs = np.nonzero(~editable_mask)
    ty, tx = int(outside_ys[0]), int(outside_xs[0])
    tampered[ty, tx, 0] = np.uint8((int(tampered[ty, tx, 0]) + 1) % 256)

    with pytest.raises(ZeroOutsideMaskViolationError, match="outside editable_mask"):
        verify_zero_outside_mask(decoded.rgb, tampered, editable_mask)

    aborted_jpg = tmp_path / "must_not_exist.jpg"
    with pytest.raises(ZeroOutsideMaskViolationError):
        save_repaired_jpeg_safe(decoded, tampered, editable_mask, aborted_jpg)
    assert not aborted_jpg.exists(), "Corrupted image must never be written to disk!"


def test_ring_grain_injection_restores_native_high_freq_texture(
    p3_orientation6_sample: dict[str, object],
) -> None:
    """Verify medium spot repair + ring grain injection restores sensor grain without touching outside."""
    src_path = p3_orientation6_sample["src_path"]
    assert isinstance(src_path, Path)
    decoded = load_full_image_safe(src_path)

    x0, y0, x1, y1 = p3_orientation6_sample["medium_spot_bbox"]  # type: ignore[misc]
    task = prepare_roi_task(
        decoded,
        defect_id="spot_medium",
        defect_bbox=BBoxXYXY(x0=x0, y0=y0, x1=x1, y1=y1),
        protection_cfg=ProtectionRouteConfig(edit_dilate_px=2, edit_feather_px=2),
        enable_grain_restore=True,
    )

    repairer = _MockConstantFillRepairer(
        plugin_id="mock_lama",
        spec=PluginSpecConfig(kind="mock"),
        privacy=PrivacyConfig(),
    )
    flat_patch = repairer.repair_roi(task.roi_patch)

    # Measure high-frequency std inside core spot before grain restoration (flat fill ~ 0.0)
    core_slice = np.zeros_like(task.local_effective_edit_mask)
    rb = task.roi_patch.roi_bbox
    core_slice[y0 - rb.y0 + 4 : y1 - rb.y0 - 4, x0 - rb.x0 + 4 : x1 - rb.x0 - 4] = True

    flat_hf = flat_patch.astype(np.float32) - cv2.GaussianBlur(flat_patch.astype(np.float32), (0, 0), 1.2)
    orig_hf = task.roi_patch.patch_rgb.astype(np.float32) - cv2.GaussianBlur(
        task.roi_patch.patch_rgb.astype(np.float32), (0, 0), 1.2
    )
    ring_std = float(np.std(orig_hf[task.local_ring_bg_mask]))
    assert float(np.std(flat_hf[core_slice])) < 0.2
    assert ring_std > 2.0

    grained_patch = inject_ring_grain(
        orig_patch_rgb=task.roi_patch.patch_rgb,
        repaired_patch_rgb=flat_patch,
        editable_mask=task.local_effective_edit_mask,
        ring_bg_mask=task.local_ring_bg_mask,
        sigma=1.2,
        strength=1.0,
        seed=7,
    )
    grained_hf = grained_patch.astype(np.float32) - cv2.GaussianBlur(
        grained_patch.astype(np.float32), (0, 0), 1.2
    )
    restored_std = float(np.std(grained_hf[core_slice]))
    assert 0.65 * ring_std <= restored_std <= 1.35 * ring_std, (
        f"Expected restored grain std near ring_std={ring_std:.2f}, got {restored_std:.2f}"
    )

    # End-to-end stitch with grain restore must still satisfy 100% outside-mask equality
    stitched_rgb, global_mask = stitch_roi_results(decoded.rgb, [(task, flat_patch)])
    assert np.array_equal(decoded.rgb[~global_mask], stitched_rgb[~global_mask])
