"""PhotoCraft headless review pack exporter generating ready-to-open multi-layer .pcraft & .psd files.

Uses `photocraft-cli` (from PhotoCraft.app) headlessly to assemble a 4-layer review document
with full Display P3 ICC preservation so retouchers can double-click and edit immediately:
  Layer 4 (Top):    AI_红框穿帮定位参考层 (修完隐藏)          [85% opacity]
  Layer 3:          AI_人工局部清理层                          [blank editable layer]
  Layer 2 (Opt.):   AI_预修候选层 (满意直接合并 / 可擦蒙版微调) [100% opacity + white Reveal-All mask]
  Layer 1 (Base):   Background                                [upright original image]
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from mile_cleanup.core.io_color import load_full_image_safe
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseHandoffExporter, PluginExecutionError
from mile_cleanup.schemas import DefectAction, ImageRoutePlan

DEFAULT_MACOS_PHOTOCRAFT_CLI = Path("/Applications/PhotoCraft.app/Contents/MacOS/photocraft-cli")


def find_photocraft_cli(configured_path: str | None = None) -> Path | None:
    """Locate photocraft-cli binary from explicit config, env var, PATH, or default macOS app bundle."""
    candidates: list[str] = []
    if configured_path:
        candidates.append(configured_path)
    env_cli = os.environ.get("PHOTOCRAFT_CLI", "").strip()
    if env_cli:
        candidates.append(env_cli)
    in_path = shutil.which("photocraft-cli")
    if in_path:
        candidates.append(in_path)
    candidates.append(str(DEFAULT_MACOS_PHOTOCRAFT_CLI))

    for raw in candidates:
        p = Path(raw).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def assemble_photocraft_multilayer_doc(
    *,
    cli_bin: Path,
    base_upright_image: Path,
    overlay_png: Path,
    out_pcraft: Path,
    prepaint_png: Path | None = None,
    out_psd: Path | None = None,
    timeout_sec: float = 30.0,
) -> None:
    """Run headless `photocraft-cli run` to build a multi-layer .pcraft (and optional .psd) review file."""
    cmd: list[str] = [str(cli_bin), "run", str(base_upright_image), "--no-gpu"]

    if prepaint_png is not None and prepaint_png.is_file():
        cmd.extend(
            [
                "--cmd",
                "file.placeEmbedded",
                "--params",
                json.dumps({"path": str(prepaint_png.resolve())}, ensure_ascii=False),
                "--cmd",
                "layer.rasterize.smartObject",
                "--cmd",
                "layer.setProps",
                "--params",
                json.dumps(
                    {"name": "AI_预修候选层 (满意直接合并 / 可擦蒙版微调)", "opacity": 1.0},
                    ensure_ascii=False,
                ),
                "--cmd",
                "layer.layerMask.revealAll",
            ]
        )

    cmd.extend(
        [
            "--cmd",
            "layer.new.layer",
            "--params",
            json.dumps({"name": "AI_人工局部清理层"}, ensure_ascii=False),
            "--cmd",
            "file.placeEmbedded",
            "--params",
            json.dumps({"path": str(overlay_png.resolve())}, ensure_ascii=False),
            "--cmd",
            "layer.rasterize.smartObject",
            "--cmd",
            "layer.setProps",
            "--params",
            json.dumps(
                {"name": "AI_红框穿帮定位参考层 (修完隐藏)", "opacity": 0.85},
                ensure_ascii=False,
            ),
            "--out",
            str(out_pcraft),
        ]
    )

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
    if res.returncode != 0 or not out_pcraft.is_file():
        raise PluginExecutionError(
            f"photocraft-cli run failed (exit={res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
        )

    if out_psd is not None:
        conv = subprocess.run(
            [str(cli_bin), "convert", str(out_pcraft), str(out_psd)],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if conv.returncode != 0 or not out_psd.is_file():
            raise PluginExecutionError(
                f"photocraft-cli convert to PSD failed (exit={conv.returncode}): "
                f"{conv.stderr.strip() or conv.stdout.strip()}"
            )


@DEFAULT_REGISTRY.register("handoff", "photocraft_pack")
class PhotoCraftReviewPackExporter(BaseHandoffExporter):
    """Exports source copy, red-box preview, Alpha mask PNG, and ready-to-open .pcraft/.psd document."""

    def _export_review_pack_impl(
        self,
        source_path: Path,
        output_dir: Path,
        plan: ImageRoutePlan,
        guide_masks: dict[str, np.ndarray] | None = None,
    ) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        extra = self.spec.model_extra or {}
        configured_cli = extra.get("cli_path")
        export_psd_copy = bool(extra.get("export_psd_copy", True))
        require_cli = bool(extra.get("require_photocraft_cli", False))

        # 1. Copy untouched original JPEG preserving byte-exact ICC & EXIF
        copied_source = output_dir / source_path.name
        if source_path.resolve() != copied_source.resolve():
            shutil.copy2(source_path, copied_source)

        decoded = load_full_image_safe(source_path)
        h, w = decoded.height, decoded.width

        overlay_rgba = np.zeros((h, w, 4), dtype=np.uint8)
        preview_bgr = cv2.cvtColor(decoded.rgb, cv2.COLOR_RGB2BGR)
        hazard_alpha = np.zeros((h, w), dtype=np.uint8)

        # Draw optional translucent blue contour for 50px subject protected zone
        if guide_masks and "protected_zone" in guide_masks:
            pz = guide_masks["protected_zone"].astype(np.uint8) * 255
            if pz.shape == (h, w) and np.any(pz):
                contours, _ = cv2.findContours(pz, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(overlay_rgba, contours, -1, (0, 120, 255, 150), thickness=2)
                cv2.drawContours(preview_bgr, contours, -1, (255, 140, 0), thickness=1)

        for idx, dec in enumerate(plan.decisions, start=1):
            if dec.action == DefectAction.IGNORE:
                continue
            b = dec.defect.bbox
            rx0, ry0 = max(0, b.x0 - 2), max(0, b.y0 - 2)
            rx1, ry1 = min(w - 1, b.x1 + 2), min(h - 1, b.y1 + 2)

            if dec.action == DefectAction.REVIEW:
                overlay_color = (255, 0, 0, 235)
                preview_color_bgr = (0, 0, 255)
                thickness = 4
                sx0, sy0 = max(0, b.x0 - 4), max(0, b.y0 - 4)
                sx1, sy1 = min(w, b.x1 + 4), min(h, b.y1 + 4)
                hazard_alpha[sy0:sy1, sx0:sx1] = 255
            else:
                overlay_color = (0, 255, 0, 200)
                preview_color_bgr = (0, 220, 0)
                thickness = 2

            cv2.rectangle(overlay_rgba, (rx0, ry0), (rx1, ry1), overlay_color, thickness=thickness)
            cv2.rectangle(preview_bgr, (rx0, ry0), (rx1, ry1), preview_color_bgr, thickness=thickness)

            label_txt = f"#{idx} {dec.defect.category.value}"
            ty = max(18, ry0 - 6)
            cv2.putText(
                preview_bgr,
                label_txt,
                (rx0, ty),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                preview_color_bgr,
                2,
                cv2.LINE_AA,
            )

        if np.any(hazard_alpha):
            hazard_alpha = cv2.GaussianBlur(hazard_alpha, (5, 5), sigmaX=1.2)

        overlay_filename = "guide_overlay.png"
        preview_filename = "red_box_preview.jpg"
        alpha_filename = "hazard_alpha_selection.png"
        prepaint_filename: str | None = None

        overlay_path = output_dir / overlay_filename
        Image.fromarray(overlay_rgba, mode="RGBA").save(overlay_path, format="PNG")

        preview_rgb = cv2.cvtColor(preview_bgr, cv2.COLOR_BGR2RGB)
        preview_save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": 92, "subsampling": 0}
        if decoded.icc_profile is not None:
            preview_save_kwargs["icc_profile"] = decoded.icc_profile
        Image.fromarray(preview_rgb, mode="RGB").save(output_dir / preview_filename, **preview_save_kwargs)
        Image.fromarray(hazard_alpha, mode="L").save(output_dir / alpha_filename, format="PNG")

        prepaint_path: Path | None = None
        if guide_masks and "ai_prepaint_rgba" in guide_masks:
            pre_rgba = guide_masks["ai_prepaint_rgba"]
            if pre_rgba.shape == (h, w, 4) and pre_rgba.dtype == np.uint8:
                prepaint_filename = "ai_prepaint_layer.png"
                prepaint_path = output_dir / prepaint_filename
                Image.fromarray(pre_rgba, mode="RGBA").save(prepaint_path, format="PNG")

        # 2. Headlessly assemble multi-layer .pcraft (and optional .psd) via photocraft-cli
        cli_bin = find_photocraft_cli(str(configured_cli) if configured_cli else None)
        pcraft_filename: str | None = None
        psd_filename: str | None = None

        if cli_bin is None:
            if require_cli:
                raise PluginExecutionError(
                    "photocraft-cli not found; please install PhotoCraft.app or set PHOTOCRAFT_CLI."
                )
        else:
            tmp_upright: Path | None = None
            try:
                # Guarantee base image matches upright overlay dimensions when source had EXIF Orientation != 1
                if decoded.original_orientation != 1:
                    tmp_upright = output_dir / f".tmp_upright_{os.getpid()}.jpg"
                    up_kwargs: dict[str, Any] = {
                        "format": "JPEG",
                        "quality": 98,
                        "subsampling": 0,
                        "exif": decoded.exif_bytes,
                    }
                    if decoded.icc_profile is not None:
                        up_kwargs["icc_profile"] = decoded.icc_profile
                    Image.fromarray(decoded.rgb, mode="RGB").save(tmp_upright, **up_kwargs)
                    base_img_for_cli = tmp_upright
                else:
                    base_img_for_cli = copied_source

                pcraft_filename = f"{source_path.stem}_review.pcraft"
                out_pcraft = output_dir / pcraft_filename
                out_psd: Path | None = None
                if export_psd_copy:
                    psd_filename = f"{source_path.stem}_review.psd"
                    out_psd = output_dir / psd_filename

                assemble_photocraft_multilayer_doc(
                    cli_bin=cli_bin,
                    base_upright_image=base_img_for_cli,
                    overlay_png=overlay_path,
                    out_pcraft=out_pcraft,
                    prepaint_png=prepaint_path,
                    out_psd=out_psd,
                    timeout_sec=self.spec.timeout_sec,
                )
            finally:
                if tmp_upright is not None and tmp_upright.exists():
                    tmp_upright.unlink(missing_ok=True)

        manifest_data: dict[str, Any] = {
            "editor": "PhotoCraft",
            "source_filename": source_path.name,
            "upright_width": w,
            "upright_height": h,
            "original_orientation": decoded.original_orientation,
            "red_box_preview_jpg": preview_filename,
            "guide_overlay_png": overlay_filename,
            "alpha_selection_png": alpha_filename,
            "ai_prepaint_layer_png": prepaint_filename,
            "photocraft_doc": pcraft_filename,
            "psd_compat_doc": psd_filename,
            "photocraft_cli_used": str(cli_bin) if cli_bin else None,
            "summary_reason": plan.summary_reason,
            "items": [
                {
                    "defect_id": dec.defect.defect_id,
                    "category": dec.defect.category.value,
                    "action": dec.action.value,
                    "bbox": dec.defect.bbox.model_dump(),
                    "confidence": dec.defect.confidence,
                    "reason_code": dec.reason_code,
                    "notes": dec.defect.notes,
                }
                for dec in plan.decisions
                if dec.action != DefectAction.IGNORE
            ],
        }

        manifest_path = output_dir / "review_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest_path
