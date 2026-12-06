"""3090 ComfyUI FLUX.1-Fill-dev (FP8) ROI-isolated generative object removal adapter."""

from __future__ import annotations

import time
import uuid
from typing import Any

import numpy as np
from PIL import Image

from mile_cleanup.core.io_color import inject_ring_grain
from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_rgb,
    encode_rgb_to_png_bytes,
    http_request_bounded,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseRepairer, PluginExecutionError, RoiPatch
from mile_cleanup.plugins.repairers.lama_api import compute_default_ring_mask
from mile_cleanup.plugins.segmenters.comfyui_seg import (
    _extract_first_output_image_meta,
    _raise_if_comfyui_execution_error,
)

DEFAULT_REMOVAL_PROMPT = (
    "clean natural photography background matching surrounding texture, lighting and depth of field, "
    "seamless continuation of environment, consistent film grain, "
    "no people, no passerby, no vehicles, no hands, no light stand, no clutter"
)
DEFAULT_NEGATIVE_PROMPT = (
    "person, passerby, vehicle, scooter, car, hand, fingers, light stand, clamp, clip, tape, text, watermark, artifacts"
)


def _compute_flux_infer_size(height: int, width: int, max_edge: int) -> tuple[int, int]:
    """Compute (target_h, target_w) aligned to multiples of 16 within max_edge for FLUX VAE."""
    scale = 1.0
    longest = max(height, width)
    if longest > max_edge:
        scale = max_edge / float(longest)
    th = max(64, int(round((height * scale) / 16.0)) * 16)
    tw = max(64, int(round((width * scale) / 16.0)) * 16)
    return th, tw


@DEFAULT_REGISTRY.register("repairer", "comfyui_flux_fill")
class ComfyUIFluxFillRepairer(BaseRepairer):
    """Executes ROI-isolated FLUX.1-Fill-dev (FP8) object removal on a local 3090 ComfyUI server."""

    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        if not self.spec.base_url:
            raise PluginExecutionError(f"Repairer '{self.plugin_id}' missing base_url")

        base = self.spec.base_url.rstrip("/")
        extra = self.spec.model_extra or {}
        unet_name = str(extra.get("unet_name", "flux1-fill-dev-fp8.safetensors"))
        weight_dtype = str(extra.get("weight_dtype", "fp8_e4m3fn"))
        clip_name1 = str(extra.get("clip_name1", "clip_l.safetensors"))
        clip_name2 = str(extra.get("clip_name2", "t5xxl_fp8_e4m3fn.safetensors"))
        vae_name = str(extra.get("vae_name", "ae.safetensors"))
        positive_prompt = str(extra.get("prompt", DEFAULT_REMOVAL_PROMPT))
        steps = int(extra.get("steps", 20))
        guidance = float(extra.get("guidance", 30.0))
        seed = int(extra.get("seed", 42))
        max_infer_edge = int(extra.get("max_infer_edge", 1024))
        poll_interval = float(extra.get("poll_interval_sec", 0.2))
        restore_grain = bool(extra.get("restore_grain", True))
        deadline = time.monotonic() + self.spec.timeout_sec

        orig_h, orig_w = roi_patch.patch_rgb.shape[:2]
        infer_h, infer_w = _compute_flux_infer_size(orig_h, orig_w, max_infer_edge)

        if (infer_h, infer_w) != (orig_h, orig_w):
            infer_rgb = np.asarray(
                Image.fromarray(roi_patch.patch_rgb, mode="RGB").resize((infer_w, infer_h), Image.Resampling.LANCZOS),
                dtype=np.uint8,
            )
            infer_mask_u8 = np.asarray(
                Image.fromarray(np.where(roi_patch.local_inpaint_mask > 0, 255, 0).astype(np.uint8), mode="L").resize(
                    (infer_w, infer_h), Image.Resampling.NEAREST
                ),
                dtype=np.uint8,
            )
        else:
            infer_rgb = roi_patch.patch_rgb
            infer_mask_u8 = np.where(roi_patch.local_inpaint_mask > 0, 255, 0).astype(np.uint8)

        patch_png = encode_rgb_to_png_bytes(infer_rgb)
        mask_rgb = np.stack([infer_mask_u8, infer_mask_u8, infer_mask_u8], axis=-1)
        mask_png = encode_rgb_to_png_bytes(mask_rgb)
        token = uuid.uuid4().hex[:10]

        # 1. Upload ONLY local ROI crop + local mask (never full-res image)
        up_img = http_request_bounded(
            "POST",
            f"{base}/upload/image",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            files={"image": (f"mile_flux_roi_{token}.png", patch_png, "image/png")},
        )
        up_msk = http_request_bounded(
            "POST",
            f"{base}/upload/image",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            files={"image": (f"mile_flux_msk_{token}.png", mask_png, "image/png")},
        )
        try:
            img_name = str(up_img.json()["name"])
            msk_name = str(up_msk.json()["name"])
        except Exception as exc:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' bad /upload/image response: {exc}"
            ) from exc

        # 2. Submit official ComfyUI FLUX.1-Fill-dev FP8 API workflow graph
        prompt_payload: dict[str, Any] = {
            "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": img_name}},
                "2": {"class_type": "LoadImageMask", "inputs": {"image": msk_name, "channel": "red"}},
                "3": {
                    "class_type": "UNETLoader",
                    "inputs": {"unet_name": unet_name, "weight_dtype": weight_dtype},
                },
                "4": {"class_type": "DifferentialDiffusion", "inputs": {"model": ["3", 0]}},
                "5": {
                    "class_type": "DualCLIPLoader",
                    "inputs": {"clip_name1": clip_name1, "clip_name2": clip_name2, "type": "flux"},
                },
                "6": {"class_type": "VAELoader", "inputs": {"vae_name": vae_name}},
                "7": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["5", 0], "text": positive_prompt}},
                "8": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["5", 0], "text": ""}},
                "9": {
                    "class_type": "FluxGuidance",
                    "inputs": {"conditioning": ["7", 0], "guidance": guidance},
                },
                "10": {
                    "class_type": "InpaintModelConditioning",
                    "inputs": {
                        "positive": ["9", 0],
                        "negative": ["8", 0],
                        "vae": ["6", 0],
                        "pixels": ["1", 0],
                        "mask": ["2", 0],
                        "noise_mask": True,
                    },
                },
                "11": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": ["4", 0],
                        "positive": ["10", 0],
                        "negative": ["10", 1],
                        "latent_image": ["10", 2],
                        "seed": seed,
                        "steps": steps,
                        "cfg": 1.0,
                        "sampler_name": "euler",
                        "scheduler": "normal",
                        "denoise": 1.0,
                    },
                },
                "12": {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["6", 0]}},
                "13": {
                    "class_type": "SaveImage",
                    "inputs": {"images": ["12", 0], "filename_prefix": "mile_flux_fill_out"},
                },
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
                    _raise_if_comfyui_execution_error(entry, plugin_id=self.plugin_id, prompt_id=prompt_id)
                    img_meta = _extract_first_output_image_meta(entry)
                    if img_meta is not None:
                        break
            time.sleep(poll_interval)

        if img_meta is None:
            raise PluginExecutionError(
                f"ComfyUI Flux-Fill '{self.plugin_id}' timed out waiting for prompt_id={prompt_id}"
            )

        # 4. Download ROI output, resize back to exact ROI shape, lock outside-mask pixels, restore ring grain
        view_resp = http_request_bounded(
            "GET",
            f"{base}/view",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            params=img_meta,
        )
        repaired_rgb = decode_image_bytes_to_rgb(view_resp.content, plugin_id=self.plugin_id)
        if repaired_rgb.shape[:2] != (orig_h, orig_w):
            repaired_rgb = np.asarray(
                Image.fromarray(repaired_rgb, mode="RGB").resize((orig_w, orig_h), Image.Resampling.LANCZOS),
                dtype=np.uint8,
            )

        edit_bool = roi_patch.local_inpaint_mask > 0
        # Enforce strict zero-diff outside editable mask before grain injection
        merged = roi_patch.patch_rgb.copy()
        merged[edit_bool] = repaired_rgb[edit_bool]
        repaired_rgb = merged

        if restore_grain:
            ring_bool = compute_default_ring_mask(roi_patch.local_inpaint_mask)
            repaired_rgb = inject_ring_grain(
                orig_patch_rgb=roi_patch.patch_rgb,
                repaired_patch_rgb=repaired_rgb,
                editable_mask=edit_bool,
                ring_bg_mask=ring_bool,
            )

        return repaired_rgb
