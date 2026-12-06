"""3090 BiRefNet HTTP segmentation adapter (person + main prop mask)."""

from __future__ import annotations

import base64

import numpy as np

from mile_cleanup.plugins._http_utils import (
    decode_image_bytes_to_gray,
    encode_rgb_to_png_bytes,
    http_request_bounded,
    resize_mask_to_hw,
    resize_rgb_max_edge,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseSegmenter, PluginExecutionError


@DEFAULT_REGISTRY.register("segmenter", "birefnet_http")
class BiRefNetHttpSegmenter(BaseSegmenter):
    """Calls a local 3090 BiRefNet HTTP service and restores full-resolution boolean mask."""

    def _segment_impl(self, rgb: np.ndarray) -> np.ndarray:
        if not self.spec.base_url:
            raise PluginExecutionError(f"Segmenter '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        endpoint_path = str(extra.get("endpoint_path", "/v1/segment"))
        max_infer_edge = int(extra.get("max_infer_edge", 1024))
        max_retries = int(extra.get("max_retries", 1))
        targets = list(extra.get("targets", ["person", "main_prop"]))

        infer_rgb = resize_rgb_max_edge(rgb, max_infer_edge)
        img_b64 = base64.b64encode(encode_rgb_to_png_bytes(infer_rgb)).decode("ascii")

        url = f"{self.spec.base_url.rstrip('/')}/{endpoint_path.lstrip('/')}"
        resp = http_request_bounded(
            "POST",
            url,
            plugin_id=self.plugin_id,
            timeout_sec=self.spec.timeout_sec,
            max_retries=max_retries,
            json_body={"image_b64": img_b64, "targets": targets},
        )

        content_type = resp.headers.get("content-type", "").lower()
        if "image/" in content_type:
            raw_mask_bytes = resp.content
        else:
            try:
                payload = resp.json()
            except Exception as exc:
                raise PluginExecutionError(
                    f"Segmenter '{self.plugin_id}' received malformed JSON from {url}: {exc}"
                ) from exc
            if not isinstance(payload, dict) or "mask_b64" not in payload:
                raise PluginExecutionError(
                    f"Segmenter '{self.plugin_id}' JSON missing 'mask_b64' field"
                )
            try:
                raw_mask_bytes = base64.b64decode(payload["mask_b64"])
            except Exception as exc:
                raise PluginExecutionError(
                    f"Segmenter '{self.plugin_id}' invalid base64 in 'mask_b64': {exc}"
                ) from exc

        mask_gray = decode_image_bytes_to_gray(raw_mask_bytes, plugin_id=self.plugin_id)
        return resize_mask_to_hw(mask_gray, rgb.shape[:2])
