"""3090 ComfyUI FLUX-Fill / PowerPaint ROI-isolated generative object removal adapter."""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from mile_cleanup.core.io_color import inject_ring_grain
from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_rgb,
    encode_gray_to_png_bytes,
    encode_rgb_to_png_bytes,
    http_request_bounded,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseRepairer, PluginExecutionError, RoiPatch
from mile_cleanup.plugins.repairers.lama_api import compute_default_ring_mask
from mile_cleanup.plugins.segmenters.comfyui_seg import _extract_first_output_image_meta

DEFAULT_REMOVAL_PROMPT = (
    "clean seamless photography studio backdrop, empty natural background, "
    "consistent soft studio lighting and subtle film grain, no hands, no light stand, no clip, no tape"
)
DEFAULT_NEGATIVE_PROMPT = "person, hand, fingers, light stand, clamp, clip, tape, text, watermark, artifacts"


@DEFAULT_REGISTRY.register("repairer", "comfyui_flux_fill")
class ComfyUIFluxFillRepairer(BaseRepairer):
    """Executes ROI-isolated generative object removal (FLUX-Fill / PowerPaint) on local 3090 ComfyUI."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        if not self.spec.base_url:
            raise PluginExecutionError(f"Repairer '{self.plugin_id}' missing base_url")

        base = self.spec.base_url.rstrip("/")
        extra = self.spec.model_extra or {}
        workflow_name = str(extra.get("workflow_name", "flux_fill_object_removal_v1"))
        positive_prompt = str(extra.get("prompt", DEFAULT_REMOVAL_PROMPT))
        negative_prompt = str(extra.get("negative_prompt", DEFAULT_NEGATIVE_PROMPT))
        steps = int(extra.get("steps", 20))
        guidance = float(extra.get("guidance", 30.0))
        poll_interval = float(extra.get("poll_interval_sec", 0.05))
        restore_grain = bool(extra.get("restore_grain", True))
        deadline = time.monotonic() + self.spec.timeout_sec

        patch_png = encode_rgb_to_png_bytes(roi_patch.patch_rgb)
        mask_png = encode_gray_to_png_bytes(roi_patch.local_inpaint_mask)

        # 1. Upload ONLY local ROI crop + local mask (never full-res image)
        up_img = http_request_bounded(
            "POST",
            f"{base}/upload/image",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            files={"image": ("gen_roi_patch.png", patch_png, "image/png")},
        )
        up_msk = http_request_bounded(
            "POST",
            f"{base}/upload/image",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            files={"image": ("gen_roi_mask.png", mask_png, "image/png")},
        )
        try:
            img_name = str(up_img.json()["name"])
            msk_name = str(up_msk.json()["name"])
        except Exception as exc:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' bad /upload/image response: {exc}"
            ) from exc

        # 2. Submit constrained object-removal workflow
        prompt_payload: dict[str, Any] = {
            "workflow_name": workflow_name,
            "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": img_name}},
                "2": {"class_type": "LoadImageMask", "inputs": {"image": msk_name, "channel": "red"}},
                "3": {
                    "class_type": "FluxFillObjectRemoval",
                    "inputs": {
                        "image": ["1", 0],
                        "mask": ["2", 0],
                        "positive_prompt": positive_prompt,
                        "negative_prompt": negative_prompt,
                        "steps": steps,
                        "guidance": guidance,
                    },
                },
                "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0], "filename_prefix": "flux_roi"}},
            },
        }
        pr_resp = http_request_bounded(
            "POST",
            f"{base}/prompt",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=0,
            json_body=prompt_payload,
        )
        try:
            prompt_id = str(pr_resp.json()["prompt_id"])
        except Exception as exc:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' bad /prompt response: {exc}"
            ) from exc

        # 3. Poll /history/{prompt_id} within strict timeout
        img_meta: dict[str, str] | None = None
        while time.monotonic() < deadline:
            hist_resp = http_request_bounded(
                "GET",
                f"{base}/history/{prompt_id}",
                plugin_id=self.plugin_id,
                timeout_sec=max(0.5, deadline - time.monotonic()),
                max_retries=0,
            )
            try:
                hist_json = hist_resp.json()
            except Exception as exc:
                raise PluginExecutionError(
                    f"ComfyUI Flux-Fill '{self.plugin_id}' malformed /history JSON: {exc}"
                ) from exc
            if isinstance(hist_json, dict) and prompt_id in hist_json:
                entry = hist_json[prompt_id]
                if isinstance(entry, dict):
                    img_meta = _extract_first_output_image_meta(entry)
                    if img_meta is not None:
                        break
            time.sleep(poll_interval)

        if img_meta is None:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' timed out waiting for prompt_id={prompt_id}"
            )

        # 4. Download ROI output and restore native sensor ring grain
        view_resp = http_request_bounded(
            "GET",
            f"{base}/view",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            params=img_meta,
        )
        repaired_rgb = decode_image_bytes_to_rgb(view_resp.content, plugin_id=self.plugin_id)
        if repaired_rgb.shape != roi_patch.patch_rgb.shape:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' output shape {repaired_rgb.shape} != "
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
