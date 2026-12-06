"""3090 ComfyUI segmentation workflow adapter."""

from __future__ import annotations

import time
import uuid
from typing import Any

import numpy as np

from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_gray,
    encode_rgb_to_png_bytes,
    http_request_bounded,
    resize_mask_to_hw,
    resize_rgb_max_edge,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseSegmenter, PluginExecutionError


def _extract_first_output_image_meta(history_entry: dict[str, Any]) -> dict[str, str] | None:
    outputs = history_entry.get("outputs")
    if not isinstance(outputs, dict):
        return None
    for node_out in outputs.values():
        if isinstance(node_out, dict):
            images = node_out.get("images")
            if isinstance(images, list) and images:
                first = images[0]
                if isinstance(first, dict) and "filename" in first:
                    return {
                        "filename": str(first["filename"]),
                        "subfolder": str(first.get("subfolder", "")),
                        "type": str(first.get("type", "output")),
                    }
    return None


def _raise_if_comfyui_execution_error(history_entry: dict[str, Any], *, plugin_id: str, prompt_id: str) -> None:
    status = history_entry.get("status")
    if isinstance(status, dict) and str(status.get("status_str", "")).lower() == "error":
        messages = status.get("messages", [])
        raise PluginExecutionError(
            f"ComfyUI plugin '{plugin_id}' execution error for prompt_id={prompt_id}: {messages}"
        )


@DEFAULT_REGISTRY.register("segmenter", "comfyui_seg")
class ComfyUISegmenter(BaseSegmenter):
    """Executes a BiRefNet subject+prop segmentation workflow on a local 3090 ComfyUI instance."""

    def _segment_impl(self, rgb: np.ndarray) -> np.ndarray:
        if not self.spec.base_url:
            raise PluginExecutionError(f"Segmenter '{self.plugin_id}' missing base_url")

        base = self.spec.base_url.rstrip("/")
        extra = self.spec.model_extra or {}
        birefnet_model = str(extra.get("birefnet_model", "BiRefNet-general"))
        sensitivity = float(extra.get("sensitivity", 1.0))
        mask_blur = int(extra.get("mask_blur", 0))
        mask_offset = int(extra.get("mask_offset", 0))
        max_infer_edge = int(extra.get("max_infer_edge", 1024))
        poll_interval = float(extra.get("poll_interval_sec", 0.1))
        deadline = time.monotonic() + self.spec.timeout_sec

        infer_rgb = resize_rgb_max_edge(rgb, max_infer_edge)
        png_bytes = encode_rgb_to_png_bytes(infer_rgb)
        upload_filename = f"mile_seg_{uuid.uuid4().hex[:10]}.png"

        # 1. Upload resized input frame
        up_resp = http_request_bounded(
            "POST",
            f"{base}/upload/image",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            files={"image": (upload_filename, png_bytes, "image/png")},
        )
        try:
            uploaded_name = str(up_resp.json()["name"])
        except Exception as exc:
            raise PluginExecutionError(
                f"ComfyUI segmenter '{self.plugin_id}' bad /upload/image response: {exc}"
            ) from exc

        # 2. Submit verified ComfyUI-RMBG BiRefNetRMBG API graph
        # Output slot 2 of BiRefNetRMBG is MASK_IMAGE (RGB grayscale mask ready for SaveImage)
        prompt_payload = {
            "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": uploaded_name}},
                "2": {
                    "class_type": "BiRefNetRMBG",
                    "inputs": {
                        "image": ["1", 0],
                        "model": birefnet_model,
                        "sensitivity": sensitivity,
                        "mask_blur": mask_blur,
                        "mask_offset": mask_offset,
                        "invert_output": False,
                        "refine_foreground": False,
                        "unload_model": False,
                        "background": "Alpha",
                        "background_color": "#222222",
                    },
                },
                "3": {
                    "class_type": "SaveImage",
                    "inputs": {"images": ["2", 2], "filename_prefix": "mile_seg_mask"},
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
                f"ComfyUI segmenter '{self.plugin_id}' bad /prompt response: {exc}"
            ) from exc

        # 3. Bounded polling of /history/{prompt_id}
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
                    f"ComfyUI segmenter '{self.plugin_id}' malformed /history JSON: {exc}"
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
                f"ComfyUI segmenter '{self.plugin_id}' timed out waiting for prompt_id={prompt_id}"
            )

        # 4. Fetch output mask PNG
        view_resp = http_request_bounded(
            "GET",
            f"{base}/view",
            plugin_id=self.plugin_id,
            timeout_sec=max(1.0, deadline - time.monotonic()),
            max_retries=1,
            params=img_meta,
        )
        mask_gray = decode_image_bytes_to_gray(view_resp.content, plugin_id=self.plugin_id)
        return resize_mask_to_hw(mask_gray, rgb.shape[:2])
