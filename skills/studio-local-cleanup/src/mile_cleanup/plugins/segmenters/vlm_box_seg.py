"""Zero-3090 fallback segmenter using OpenAI-compatible VLM (e.g. deepseek-flash / qwen3-vl-plus)
to locate subject persons and main props when local BiRefNet / ComfyUI GPU is unavailable.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from mile_cleanup.plugins._http_utils import (
    encode_rgb_to_jpeg_data_url,
    http_request_bounded,
    resize_rgb_max_edge,
)
from mile_cleanup.plugins.base import DEFAULT_REGISTRY, BaseSegmenter, PluginExecutionError
from mile_cleanup.plugins.detectors.openai_vl import (
    _extract_chat_content,
    _parse_strict_json_object,
    _resolve_api_key,
)

SUBJECT_BOX_SYSTEM_PROMPT = (
    "你是摄影画面主体保护区定位引擎。请框出画面中所有被拍摄的人物主体（儿童/婴儿/人物全身含头发衣服）"
    "以及画面中所有摆放的核心装饰道具与玩偶（如毛绒玩具、小羊、兔子、座椅、木马、大摆件）。注意：严禁把画面边缘入镜的摄影助理扶护手、"
    "灯架、大力夹框进主体！只允许输出严格 JSON："
    '{"subjects":[{"label":"person","bbox_1000":[x0,y0,x1,y1]}]}，坐标为 0-1000 整数；若纯空景无人物则输出 {"subjects":[]}。'
)


@DEFAULT_REGISTRY.register("segmenter", "openai_compat_vlm_seg")
class OpenAICompatVLMBoxSegmenter(BaseSegmenter):
    """Generates protective subject+prop mask from VLM bounding boxes when 3090 BiRefNet is offline."""

    def _segment_impl(self, rgb: np.ndarray) -> np.ndarray:
        self.enforce_privacy_gate()
        if not self.spec.base_url:
            raise PluginExecutionError(f"VLM segmenter '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        model_name = str(extra.get("model", "deepseek-flash"))
        max_edge = int(extra.get("max_image_edge", 1280))
        max_retries = int(extra.get("max_retries", 1))

        api_key = _resolve_api_key(self.spec.api_key_env, is_cloud=self.is_cloud, plugin_id=self.plugin_id)
        orig_h, orig_w = rgb.shape[:2]
        resized_rgb = resize_rgb_max_edge(rgb, max_edge)

        body: dict[str, Any] = {
            "model": model_name,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": SUBJECT_BOX_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "请输出画面中所有被摄人物与主道具的 subjects 外接框 JSON："},
                        {"type": "image_url", "image_url": {"url": encode_rgb_to_jpeg_data_url(resized_rgb)}},
                    ],
                },
            ],
        }

        url = f"{self.spec.base_url.rstrip('/')}/chat/completions"
        resp = http_request_bounded(
            "POST",
            url,
            plugin_id=self.plugin_id,
            timeout_sec=self.spec.timeout_sec,
            max_retries=max_retries,
            headers={"Authorization": f"Bearer {api_key}"},
            json_body=body,
        )

        try:
            resp_json = resp.json()
        except Exception as exc:
            raise PluginExecutionError(
                f"VLM segmenter '{self.plugin_id}' HTTP response is not valid JSON: {exc}"
            ) from exc

        raw_content = _extract_chat_content(resp_json, plugin_id=self.plugin_id)
        parsed = _parse_strict_json_object(raw_content, plugin_id=self.plugin_id)

        raw_subjects = parsed.get("subjects")
        if not isinstance(raw_subjects, list):
            raise PluginExecutionError(f"VLM segmenter '{self.plugin_id}' JSON missing list field 'subjects'")

        mask = np.zeros((orig_h, orig_w), dtype=bool)
        for idx, item in enumerate(raw_subjects, start=1):
            if not isinstance(item, dict):
                raise PluginExecutionError(f"VLM segmenter '{self.plugin_id}' item #{idx} is not an object")
            box_1000 = item.get("bbox_1000")
            if not isinstance(box_1000, list) or len(box_1000) != 4:
                raise PluginExecutionError(
                    f"VLM segmenter '{self.plugin_id}' item #{idx} invalid bbox_1000: {box_1000!r}"
                )
            nx0, ny0, nx1, ny1 = (float(v) for v in box_1000)
            if nx1 <= nx0 or ny1 <= ny0 or nx0 < 0.0 or ny0 < 0.0 or nx1 > 1000.0 or ny1 > 1000.0:
                raise PluginExecutionError(
                    f"VLM segmenter '{self.plugin_id}' out-of-range bbox_1000: {box_1000!r}"
                )
            px0 = max(0, min(int(round(nx0 / 1000.0 * orig_w)), orig_w - 1))
            py0 = max(0, min(int(round(ny0 / 1000.0 * orig_h)), orig_h - 1))
            px1 = max(px0 + 1, min(int(round(nx1 / 1000.0 * orig_w)), orig_w))
            py1 = max(py0 + 1, min(int(round(ny1 / 1000.0 * orig_h)), orig_h))
            mask[py0:py1, px0:px1] = True

        return mask
