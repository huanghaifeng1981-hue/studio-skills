"""3090 LaMa HTTP ROI inpainting adapter with native ring grain restoration."""

from __future__ import annotations

import base64

import cv2
import numpy as np

from mile_cleanup.core.io_color import inject_ring_grain
from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_rgb,
    encode_gray_to_png_bytes,
    encode_rgb_to_png_bytes,
    http_request_bounded,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseRepairer, PluginExecutionError, RoiPatch


def compute_default_ring_mask(inpaint_mask_u8: np.ndarray, inner_px: int = 4, width_px: int = 24) -> np.ndarray:
    edit_bool = inpaint_mask_u8 > 0
    if not np.any(edit_bool):
        return np.zeros_like(edit_bool)
    dist = cv2.distanceTransform((~edit_bool).astype(np.uint8), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    return (dist >= float(inner_px)) & (dist <= float(inner_px + width_px))


@DEFAULT_REGISTRY.register("repairer", "lama_http")
class LamaHttpRepairer(BaseRepairer):
    """Sends ONLY the isolated ROI crop + mask to a 3090 LaMa endpoint and restores native grain."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        if not self.spec.base_url:
            raise PluginExecutionError(f"Repairer '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        endpoint_path = str(extra.get("endpoint_path", "/v1/inpaint"))
        max_retries = int(extra.get("max_retries", 1))
        restore_grain = bool(extra.get("restore_grain", True))
        grain_sigma = float(extra.get("grain_sigma", 1.2))
        grain_strength = float(extra.get("grain_strength", 1.0))

        img_b64 = base64.b64encode(encode_rgb_to_png_bytes(roi_patch.patch_rgb)).decode("ascii")
        mask_b64 = base64.b64encode(encode_gray_to_png_bytes(roi_patch.local_inpaint_mask)).decode("ascii")

        url = f"{self.spec.base_url.rstrip('/')}/{endpoint_path.lstrip('/')}"
        resp = http_request_bounded(
            "POST",
            url,
            plugin_id=self.plugin_id,
            timeout_sec=self.spec.timeout_sec,
            max_retries=max_retries,
            json_body={"image_b64": img_b64, "mask_b64": mask_b64},
        )

        content_type = resp.headers.get("content-type", "").lower()
        if "image/" in content_type:
            raw_out_bytes = resp.content
        else:
            try:
                payload = resp.json()
            except Exception as exc:
                raise PluginExecutionError(
                    f"Repairer '{self.plugin_id}' received malformed JSON from {url}: {exc}"
                ) from exc
            if not isinstance(payload, dict) or "image_b64" not in payload:
                raise PluginExecutionError(
                    f"Repairer '{self.plugin_id}' JSON missing 'image_b64' field"
                )
            try:
                raw_out_bytes = base64.b64decode(payload["image_b64"])
            except Exception as exc:
                raise PluginExecutionError(
                    f"Repairer '{self.plugin_id}' invalid base64 in 'image_b64': {exc}"
                ) from exc

        repaired_rgb = decode_image_bytes_to_rgb(raw_out_bytes, plugin_id=self.plugin_id)
        if repaired_rgb.shape != roi_patch.patch_rgb.shape:
            raise PluginExecutionError(
                f"Repairer '{self.plugin_id}' output shape {repaired_rgb.shape} != "
                f"ROI input shape {roi_patch.patch_rgb.shape}"
            )

        if restore_grain:
            edit_bool = roi_patch.local_inpaint_mask > 0
            ring_bool = compute_default_ring_mask(roi_patch.local_inpaint_mask)
            repaired_rgb = inject_ring_grain(
                orig_patch_rgb=roi_patch.patch_rgb,
                repaired_patch_rgb=repaired_rgb,
                editable_mask=edit_bool,
                ring_bg_mask=ring_bool,
                sigma=grain_sigma,
                strength=grain_strength,
            )

        return repaired_rgb
