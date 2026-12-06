"""Ingest Photoshop 3-color annotation layers (.png / .psd) into ground_truth.jsonl and few_shot_bank/.

Color Semantics (SPEC.md Section 5):
- Pure Green (#00FF00): auto-repairable isolated background spot -> few_shot_bank/green_spot/
- Pure Red   (#FF0000): high-risk manual review hazard          -> few_shot_bank/red_hazard/
- Pure Blue  (#0000FF): hard-negative protected detail          -> few_shot_bank/blue_hard_neg/
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps, PsdImagePlugin

from mile_cleanup.core.io_color import EXIF_ORIENTATION_TAG, load_full_image_safe
from mile_cleanup.schemas import (
    AnnotationColorLabel,
    BBoxXYXY,
    DefectCategory,
    GroundTruthBox,
    GroundTruthRecord,
)

RAW_EXTENSIONS = (".jpg", ".jpeg", ".JPG", ".JPEG", ".png", ".PNG")
ANNOTATED_EXTENSIONS = (".png", ".PNG", ".pcraft", ".PCRAFT", ".psd", ".PSD")
FEW_SHOT_CROP_SIZE = 256


@dataclass(frozen=True)
class ColorRule:
    label: AnnotationColorLabel
    expected_category: DefectCategory
    expected_action: str
    primary_channel: int  # 0=R, 1=G, 2=B


COLOR_RULES: tuple[ColorRule, ...] = (
    ColorRule(
        label=AnnotationColorLabel.GREEN_SPOT,
        expected_category=DefectCategory.BACKGROUND_SPOT,
        expected_action="auto_repair",
        primary_channel=1,
    ),
    ColorRule(
        label=AnnotationColorLabel.RED_HAZARD,
        expected_category=DefectCategory.ADULT_HAND,
        expected_action="review",
        primary_channel=0,
    ),
    ColorRule(
        label=AnnotationColorLabel.BLUE_HARD_NEG,
        expected_category=DefectCategory.FALSE_POSITIVE,
        expected_action="ignore",
        primary_channel=2,
    ),
)


def _extract_psd_overlay_rgba(psd_path: Path, target_hw: tuple[int, int]) -> np.ndarray | None:
    """Composite non-background transparent annotation layers from a PSD file if present."""
    target_h, target_w = target_hw
    with Image.open(psd_path) as img:
        if not isinstance(img, PsdImagePlugin.PsdImageFile):
            return None
        layers = getattr(img, "layers", None)
        if not layers:
            return None

        canvas_w, canvas_h = img.size
        overlay = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        found_transparent_layer = False

        # PsdImageFile.layers is list of (name, mode, bbox(l, t, r, b), ...)
        # Frame index 1..N via seek(i) accesses individual layers in Pillow.
        for layer_idx, layer_info in enumerate(layers, start=1):
            bbox = layer_info[2]  # (left, top, right, bottom)
            try:
                img.seek(layer_idx)
                layer_im = img.convert("RGBA")
            except Exception:
                continue

            arr = np.asarray(layer_im, dtype=np.uint8)
            if arr.size == 0:
                continue
            alpha = arr[..., 3]
            # Skip solid full-canvas background layer (e.g. duplicated base photo)
            is_full_canvas = (bbox[2] - bbox[0] == canvas_w) and (bbox[3] - bbox[1] == canvas_h)
            if is_full_canvas and int(np.min(alpha)) >= 250:
                continue
            if int(np.max(alpha)) == 0:
                continue

            tile = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
            tile.paste(layer_im, (bbox[0], bbox[1]))
            overlay = Image.alpha_composite(overlay, tile)
            found_transparent_layer = True

        if not found_transparent_layer:
            return None

        rgba = np.asarray(overlay, dtype=np.uint8)
        if rgba.shape[:2] == (target_h, target_w):
            return rgba
        if rgba.shape[:2] == (target_w, target_h):
            # Apply 90° CW rotation if PSD was saved before EXIF transpose alignment
            rotated = Image.fromarray(rgba, mode="RGBA").transpose(Image.Transpose.ROTATE_270)
            return np.asarray(rotated, dtype=np.uint8)
        resized = Image.fromarray(rgba, mode="RGBA").resize((target_w, target_h), Image.Resampling.NEAREST)
        return np.asarray(resized, dtype=np.uint8)


def _load_annotation_strokes_rgba(
    ann_path: Path,
    upright_raw_rgb: np.ndarray,
    original_orientation: int,
) -> np.ndarray:
    """Load annotation file (.png, .pcraft, or .psd) into HxWx4 RGBA where A>0 marks painted strokes."""
    target_h, target_w = upright_raw_rgb.shape[:2]

    if ann_path.suffix.lower() == ".pcraft":
        import subprocess
        import tempfile
        from mile_cleanup.plugins.handoff.photocraft_review_pack import find_photocraft_cli

        cli_bin = find_photocraft_cli()
        if cli_bin is None:
            raise FileNotFoundError(
                f"Cannot parse .pcraft annotation '{ann_path.name}' without photocraft-cli installed."
            )
        with tempfile.TemporaryDirectory() as td:
            tmp_psd = Path(td) / f"{ann_path.stem}.psd"
            res = subprocess.run(
                [str(cli_bin), "convert", str(ann_path), str(tmp_psd)],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            if res.returncode != 0 or not tmp_psd.is_file():
                raise RuntimeError(f"photocraft-cli failed converting {ann_path.name}: {res.stderr}")
            return _load_annotation_strokes_rgba(tmp_psd, upright_raw_rgb, original_orientation)

    if ann_path.suffix.lower() == ".psd":
        psd_rgba = _extract_psd_overlay_rgba(ann_path, (target_h, target_w))
        if psd_rgba is not None:
            return psd_rgba

    with Image.open(ann_path) as ann_img:
        ann_orient = int(ann_img.getexif().get(EXIF_ORIENTATION_TAG, 1))
        if ann_orient != 1:
            ann_img = ImageOps.exif_transpose(ann_img)
        elif original_orientation != 1 and ann_img.size == (target_h, target_w):
            # Annotation exported from un-transposed raw image without EXIF tag: match orientation
            fake_exif_img = ann_img.copy()
            ex = fake_exif_img.getexif()
            ex[EXIF_ORIENTATION_TAG] = original_orientation
            fake_exif_img.info["exif"] = ex.tobytes()
            ann_img = ImageOps.exif_transpose(fake_exif_img)

        rgba = np.asarray(ann_img.convert("RGBA"), dtype=np.uint8).copy()

    if rgba.shape[:2] != (target_h, target_w):
        raise ValueError(
            f"Annotation image {ann_path.name} shape {rgba.shape[:2]} does not match "
            f"upright raw image shape {(target_h, target_w)}"
        )

    alpha = rgba[..., 3]
    # Case 1: Transparent overlay layer (contains transparent background pixels)
    if int(np.min(alpha)) < 200:
        stroke_mask = alpha >= 128
        out = rgba.copy()
        out[~stroke_mask, 3] = 0
        out[stroke_mask, 3] = 255
        return out

    # Case 2: Flattened composite PNG/PSD over raw photo -> isolate pixels changed significantly from raw
    diff = np.max(np.abs(rgba[..., :3].astype(np.int16) - upright_raw_rgb.astype(np.int16)), axis=-1)
    changed_mask = diff >= 35
    out = rgba.copy()
    out[~changed_mask, 3] = 0
    out[changed_mask, 3] = 255
    return out


def _crop_256_with_context(
    upright_rgb: np.ndarray,
    bbox: BBoxXYXY,
    crop_size: int = FEW_SHOT_CROP_SIZE,
) -> np.ndarray:
    """Extract a 256x256 RGB reference patch centered on bbox from the clean raw image.

    - If bbox fits comfortably inside 256x256, take a native 1:1 256x256 crop (shifted inside image bounds).
    - If bbox exceeds ~220px, take a square context window (max_side * 1.35) and downsample to 256x256.
    """
    h, w = upright_rgb.shape[:2]
    cx, cy = bbox.center

    if bbox.max_side <= int(crop_size * 0.85) and w >= crop_size and h >= crop_size:
        half = crop_size // 2
        x0 = int(round(cx)) - half
        y0 = int(round(cy)) - half
        x0 = max(0, min(x0, w - crop_size))
        y0 = max(0, min(y0, h - crop_size))
        return upright_rgb[y0 : y0 + crop_size, x0 : x0 + crop_size].copy()

    win_side = max(crop_size, int(round(bbox.max_side * 1.35)))
    win_side = min(win_side, max(h, w))
    half = win_side // 2
    x0 = max(0, int(round(cx)) - half)
    y0 = max(0, int(round(cy)) - half)
    x1 = min(w, x0 + win_side)
    y1 = min(h, y0 + win_side)
    x0 = max(0, x1 - win_side)
    y0 = max(0, y1 - win_side)

    sub = upright_rgb[y0:y1, x0:x1]
    pil_sub = Image.fromarray(sub, mode="RGB")
    if pil_sub.size != (crop_size, crop_size):
        pil_sub = pil_sub.resize((crop_size, crop_size), Image.Resampling.LANCZOS)
    return np.asarray(pil_sub, dtype=np.uint8).copy()


def _extract_color_boxes(
    strokes_rgba: np.ndarray,
    rule: ColorRule,
    *,
    primary_min: int = 230,
    other_max: int = 30,
    min_component_pixels: int = 3,
    morph_close_px: int = 3,
) -> list[tuple[BBoxXYXY, int]]:
    """Extract connected-component bounding boxes for a pure primary color (#00FF00 / #FF0000 / #0000FF)."""
    active = strokes_rgba[..., 3] > 0
    rgb = strokes_rgba[..., :3]
    p_ch = rule.primary_channel
    o1, o2 = (ch for ch in (0, 1, 2) if ch != p_ch)

    color_mask = (
        active
        & (rgb[..., p_ch] >= primary_min)
        & (rgb[..., o1] <= other_max)
        & (rgb[..., o2] <= other_max)
    )
    if not np.any(color_mask):
        return []

    mask_u8 = color_mask.astype(np.uint8) * 255
    if morph_close_px > 0:
        ksize = 2 * morph_close_px + 1
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize))
        closed_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, kernel)
    else:
        closed_u8 = mask_u8

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(closed_u8, connectivity=8)
    extracted: list[tuple[BBoxXYXY, int]] = []
    for lbl in range(1, num_labels):
        comp_mask = labels == lbl
        true_px = int(np.count_nonzero(color_mask & comp_mask))
        if true_px < min_component_pixels:
            continue
        x = int(stats[lbl, cv2.CC_STAT_LEFT])
        y = int(stats[lbl, cv2.CC_STAT_TOP])
        bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        extracted.append((BBoxXYXY(x0=x, y0=y, x1=x + bw, y1=y + bh), true_px))

    # Deterministic top-to-bottom, left-to-right ordering
    extracted.sort(key=lambda item: (item[0].y0, item[0].x0))
    return extracted


def _discover_pairs(raw_dir: Path, annotated_dir: Path) -> list[tuple[str, Path, Path]]:
    raw_by_stem: dict[str, Path] = {}
    for p in sorted(raw_dir.iterdir()):
        if p.is_file() and p.suffix in RAW_EXTENSIONS and not p.name.startswith("."):
            raw_by_stem.setdefault(p.stem, p)

    ann_by_stem: dict[str, Path] = {}
    for p in sorted(annotated_dir.iterdir()):
        if p.is_file() and p.suffix in ANNOTATED_EXTENSIONS and not p.name.startswith("."):
            ann_by_stem.setdefault(p.stem, p)

    common_stems = sorted(raw_by_stem.keys() & ann_by_stem.keys())
    return [(stem, raw_by_stem[stem], ann_by_stem[stem]) for stem in common_stems]


def resolve_source_jpg_dir(dataset_dir: Path) -> Path:
    """Resolve source JPG folder: prefer `source_jpg/` (unambiguous for photographers), fallback to `raw/`."""
    preferred = dataset_dir / "source_jpg"
    if preferred.is_dir():
        return preferred
    legacy = dataset_dir / "raw"
    if legacy.is_dir():
        return legacy
    raise FileNotFoundError(
        f"Dataset source image directory missing: expected '{preferred}' (or legacy '{legacy}')"
    )


def ingest_ps_dataset(
    dataset_dir: Path,
    *,
    primary_min: int = 230,
    other_max: int = 30,
    min_component_pixels: int = 3,
) -> list[GroundTruthRecord]:
    """Parse all paired (source_jpg/ or raw/, ps_annotated/) samples into ground_truth.jsonl and few_shot_bank/."""
    raw_dir = resolve_source_jpg_dir(dataset_dir)
    ann_dir = dataset_dir / "ps_annotated"
    bank_dir = dataset_dir / "few_shot_bank"
    gt_jsonl_path = dataset_dir / "ground_truth.jsonl"

    if not ann_dir.is_dir():
        raise FileNotFoundError(f"Dataset ps_annotated/ directory missing: {ann_dir}")

    for rule in COLOR_RULES:
        (bank_dir / rule.label.value).mkdir(parents=True, exist_ok=True)

    pairs = _discover_pairs(raw_dir, ann_dir)
    records: list[GroundTruthRecord] = []

    for photo_id, raw_path, ann_path in pairs:
        decoded = load_full_image_safe(raw_path)
        strokes_rgba = _load_annotation_strokes_rgba(
            ann_path=ann_path,
            upright_raw_rgb=decoded.rgb,
            original_orientation=decoded.original_orientation,
        )

        gt_boxes: list[GroundTruthBox] = []
        for rule in COLOR_RULES:
            comps = _extract_color_boxes(
                strokes_rgba,
                rule,
                primary_min=primary_min,
                other_max=other_max,
                min_component_pixels=min_component_pixels,
            )
            for idx, (bbox, px_count) in enumerate(comps, start=1):
                box_id = f"{photo_id}_{rule.label.value}_{idx:03d}"
                crop_rel = f"few_shot_bank/{rule.label.value}/{box_id}.png"
                crop_abs = dataset_dir / crop_rel
                crop_rgb = _crop_256_with_context(decoded.rgb, bbox, FEW_SHOT_CROP_SIZE)
                Image.fromarray(crop_rgb, mode="RGB").save(crop_abs, format="PNG")

                gt_boxes.append(
                    GroundTruthBox(
                        box_id=box_id,
                        color_label=rule.label,
                        expected_category=rule.expected_category,
                        expected_action=rule.expected_action,
                        bbox=bbox,
                        pixel_count=px_count,
                        crop_rel_path=crop_rel,
                    )
                )

        records.append(
            GroundTruthRecord(
                photo_id=photo_id,
                raw_filename=raw_path.name,
                annotated_filename=ann_path.name,
                width=decoded.width,
                height=decoded.height,
                original_orientation=decoded.original_orientation,
                boxes=gt_boxes,
            )
        )

    # Atomic write of ground_truth.jsonl
    tmp_jsonl = dataset_dir / f".tmp_gt_{os.getpid()}.jsonl"
    try:
        lines = [rec.model_dump_json() for rec in records]
        payload = ("\n".join(lines) + "\n") if lines else ""
        tmp_jsonl.write_text(payload, encoding="utf-8")
        os.replace(tmp_jsonl, gt_jsonl_path)
    finally:
        if tmp_jsonl.exists():
            tmp_jsonl.unlink(missing_ok=True)

    return records
