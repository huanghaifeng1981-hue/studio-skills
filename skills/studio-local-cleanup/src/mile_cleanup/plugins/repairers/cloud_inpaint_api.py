"""Cloud HTTP ROI-isolated generative object removal adapter (strictly privacy-locked)."""

from __future__ import annotations

import base64

import numpy as np

from mile_cleanup.core.io_color import inject_ring_grain
from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_rgb,
    encode_gray_to_png_bytes,
    encode_rgb_to_png_bytes,
    http_request_bounded,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseRepairer, PluginExecutionError, RoiPatch
from mile_cleanup.plugins.detectors.openai_vl import _resolve_api_key
from mile_cleanup.plugins.repairers.comfyui_flux_fill import DEFAULT_NEGATIVE_PROMPT, DEFAULT_REMOVAL_PROMPT
from mile_cleanup.plugins.repairers.lama_api import compute_default_ring_mask


@DEFAULT_REGISTRY.register("repairer", "cloud_inpaint_http")
class CloudGenerativeInpaintRepairer(BaseRepairer):
    """Sends ONLY the isolated ROI crop + mask to an authorized cloud generative removal endpoint."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        self.enforce_privacy_gate()
        if not self.spec.base_url:
            raise PluginExecutionError(f"Cloud repairer '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        endpoint_path = str(extra.get("endpoint_path", "/v1/inpaint"))
        prompt = str(extra.get("prompt", DEFAULT_REMOVAL_PROMPT))
        negative_prompt = str(extra.get("negative_prompt", DEFAULT_NEGATIVE_PROMPT))
        restore_grain = bool(extra.get("restore_grain", True))
        max_retries = int(extra.get("max_retries", 1))

        api_key = _resolve_api_key(self.spec.api_key_env, is_cloud=self.is_cloud, plugin_id=self.plugin_id)
        img_b64 = base64.b64encode(encode_rgb_to_png_bytes(roi_patch.patch_rgb)).decode("ascii")
        mask_b64 = base64.b64encode(encode_gray_to_png_bytes(roi_patch.local_inpaint_mask)).decode("ascii")

        url = f"{self.spec.base_url.rstrip('/')}/{endpoint_path.lstrip('/')}"
        resp = http_request_bounded(
            "POST",
            url,
            plugin_id=self.plugin_id,
            timeout_sec=self.spec.timeout_sec,
            max_retries=max_retries,
            headers={"Authorization": f"Bearer {api_key}"},
            json_body={
                "image_b64": img_b64,
                "mask_b64": mask_b64,
                "prompt": prompt,
                "negative_prompt": negative_prompt,
            },
        )

        content_type = resp.headers.get("content-type", "").lower()
        if "image/" in content_type:
            raw_bytes = resp.content
        else:
            try:
                payload = resp.json()
            except Exception as exc:
                raise PluginExecutionError(
                    f"Cloud repairer '{self.plugin_id}' malformed JSON from {url}: {exc}"
                ) from exc
            if not isinstance(payload, dict) or "image_b64" not in payload:
                raise PluginExecutionError(
                    f"Cloud repairer '{self.plugin_id}' JSON missing 'image_b64'"
                )
            raw_bytes = base64.b64decode(payload["image_b64"])

        repaired_rgb = decode_image_bytes_to_rgb(raw_bytes, plugin_id=self.plugin_id)
        if repaired_rgb.shape != roi_patch.patch_rgb.shape:
            raise PluginExecutionError(
                f"Cloud repairer '{self.plugin_id}' output shape {repaired_rgb.shape} != "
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
            )

        return repaired_rgb
