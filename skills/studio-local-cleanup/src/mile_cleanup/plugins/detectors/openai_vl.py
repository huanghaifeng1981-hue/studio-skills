"""OpenAI-compatible Vision-Language adapters for global hazard scan and 400px²+ patch verification.

Seamlessly supports both:
- Local 3090 Qwen3-VL-8B-Instruct (vLLM / SGLang OpenAI-compatible server)
- Alibaba Cloud Bailian qwen3-vl-plus (strictly gated by allow_cloud_upload privacy lock)

Features:
- Enforces max_image_edge=1280 and temperature=0.0
- Dynamically stitches few-shot reference examples from dataset/few_shot_bank/
- Strict JSON parsing: malformed JSON or invalid coordinates raise PluginExecutionError (-> ERROR state)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from mile_cleanup.plugins._http_utils import (
    encode_rgb_to_jpeg_data_url,
    http_request_bounded,
    resize_rgb_max_edge,
)
from mile_cleanup.plugins.base import (
    DEFAULT_REGISTRY,
    BaseDetector,
    BasePatchVerifier,
    PluginExecutionError,
)
from mile_cleanup.schemas import BBoxXYXY, DefectCategory, DetectedDefect

CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

GLOBAL_SCAN_SYSTEM_PROMPT = (
    "你是米乐摄影全场景（室内棚拍/室外外景，儿童/成人/全家福）转档净片质检视觉引擎。"
    "请先区分画面中的拍摄主角/全家福成员与背景穿帮，仅标出真正需要清理的穿帮与瑕疵："
    "成人扶护手 adult_hand、灯架 light_stand、夹子 clip、地贴胶带 tape、"
    "背景乱入路人/游客 passerby、电瓶车/汽车/自行车等乱入车辆 vehicle、室外垃圾桶/广告牌/杂物 outdoor_clutter、"
    "服装污渍 clothing_stain、道具破损 prop_damage、穿帮阴影 shadow_intrusion、"
    "背景脏点与地面痕迹 background_spot（重点排查无缝背景纸/地面的浅灰鞋印、脚印、踩踏污迹、背景纸折痕/压痕/划痕、散落碎屑）。"
    "严禁把拍摄主角/全家福成员、刻意打光的光斑/窗光边界、人物正常投影、纽扣/发饰/正常背景图案误判为穿帮或污渍。"
    '只允许输出严格 JSON：{"defects":[{"category":"...","bbox_1000":[x0,y0,x1,y1],'
    '"touches_subject_or_shadow":false,"confidence":0.95,"notes":""}]}，坐标为 0-1000 整数。'
)

PATCH_VERIFY_SYSTEM_PROMPT = (
    "你是米乐摄影局部 256x256 候选块二分类复核器。请判断中心候选点是可自动修的纯背景孤立脏点 "
    "(background_spot)、绝不可修的正常细节负样本 (false_positive，如纽扣/波点/钉扣)、还是需人工复核穿帮 "
    '(adult_hand/clip/tape/clothing_stain/prop_damage)。只允许输出严格 JSON：'
    '{"category":"background_spot","touches_subject_or_shadow":false,"confidence":0.95,"notes":""}'
)


def _resolve_api_key(api_key_env: str | None, *, is_cloud: bool, plugin_id: str) -> str:
    """Read API key from environment variable first, falling back to macOS Keychain if on Darwin."""
    if not api_key_env:
        if is_cloud:
            raise PluginExecutionError(f"Cloud VLM plugin '{plugin_id}' requires api_key_env configuration")
        return "EMPTY"
    val = os.environ.get(api_key_env, "").strip()
    if not val and sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", api_key_env, "-w"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0:
                val = res.stdout.strip()
        except Exception:
            val = ""
    if not val:
        if is_cloud:
            raise PluginExecutionError(
                f"Cloud VLM plugin '{plugin_id}' missing API key in env '{api_key_env}' (or macOS Keychain)"
            )
        return "EMPTY"
    return val


def build_few_shot_collage_rgb(
    few_shot_bank_dir: Path | None,
    *,
    max_examples: int = 6,
) -> np.ndarray | None:
    """Stitch up to max_examples 256x256 crops from green_spot/red_hazard/blue_hard_neg with color headers."""
    if few_shot_bank_dir is None or not few_shot_bank_dir.is_dir() or max_examples <= 0:
        return None

    subdirs: list[tuple[str, tuple[int, int, int]]] = [
        ("green_spot", (0, 255, 0)),
        ("red_hazard", (255, 0, 0)),
        ("blue_hard_neg", (0, 0, 255)),
    ]
    per_class = max(1, max_examples // len(subdirs))
    tiles: list[np.ndarray] = []

    for folder_name, bar_rgb in subdirs:
        d = few_shot_bank_dir / folder_name
        if not d.is_dir():
            continue
        files = sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg"))
        for fp in files[:per_class]:
            try:
                with Image.open(fp) as im:
                    crop = np.asarray(im.convert("RGB").resize((128, 128), Image.Resampling.LANCZOS), dtype=np.uint8)
            except Exception:
                continue
            header = np.zeros((12, 128, 3), dtype=np.uint8)
            header[:, :] = bar_rgb
            tiles.append(np.vstack([header, crop]))
            if len(tiles) >= max_examples:
                break
        if len(tiles) >= max_examples:
            break

    if not tiles:
        return None
    return np.hstack(tiles)


def _parse_strict_json_object(raw_text: str, *, plugin_id: str) -> dict[str, Any]:
    cleaned = CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except Exception as exc:
        raise PluginExecutionError(
            f"VLM plugin '{plugin_id}' returned malformed JSON: {exc}; snippet={raw_text[:180]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise PluginExecutionError(
            f"VLM plugin '{plugin_id}' JSON root must be an object, got {type(parsed).__name__}"
        )
    return parsed


def _extract_chat_content(resp_json: Any, *, plugin_id: str) -> str:
    if not isinstance(resp_json, dict):
        raise PluginExecutionError(f"VLM plugin '{plugin_id}' response is not a JSON object")
    choices = resp_json.get("choices")
    if not isinstance(choices, list) or not choices:
        raise PluginExecutionError(f"VLM plugin '{plugin_id}' response missing non-empty 'choices'")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        parts = [str(item.get("text", "")) for item in content if isinstance(item, dict)]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise PluginExecutionError(f"VLM plugin '{plugin_id}' returned empty message content")
    return content


@DEFAULT_REGISTRY.register("detector", "openai_compat_vlm")
class OpenAICompatVLMDetector(BaseDetector):
    """Full-image 1280px semantic hazard & defect detector using OpenAI chat/completions protocol."""

    def __init__(self, *args: Any, few_shot_bank_dir: Path | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.few_shot_bank_dir = few_shot_bank_dir

    def set_few_shot_bank_dir(self, bank_dir: Path | None) -> None:
        self.few_shot_bank_dir = bank_dir

    def _detect_impl(self, rgb: np.ndarray, subject_mask: np.ndarray | None = None) -> list[DetectedDefect]:
        # Redundant defense-in-depth privacy check right before serialization/network I/O
        self.enforce_privacy_gate()
        if not self.spec.base_url:
            raise PluginExecutionError(f"Detector '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        model_name = str(extra.get("model", "Qwen3-VL-8B-Instruct"))
        max_edge = int(extra.get("max_image_edge", 1280))
        enable_few_shot = bool(extra.get("enable_few_shot", True))
        max_examples = int(extra.get("max_few_shot_examples", 6))
        max_retries = int(extra.get("max_retries", 1))

        api_key = _resolve_api_key(self.spec.api_key_env, is_cloud=self.is_cloud, plugin_id=self.plugin_id)
        orig_h, orig_w = rgb.shape[:2]
        resized_rgb = resize_rgb_max_edge(rgb, max_edge)

        user_content: list[dict[str, Any]] = []
        if enable_few_shot:
            collage = build_few_shot_collage_rgb(self.few_shot_bank_dir, max_examples=max_examples)
            if collage is not None:
                user_content.append(
                    {
                        "type": "text",
                        "text": "参考样本图条（顶部绿条=可修背景脏点，红条=高危人工穿帮，蓝条=防误杀正常细节）：",
                    }
                )
                user_content.append(
                    {"type": "image_url", "image_url": {"url": encode_rgb_to_jpeg_data_url(collage)}}
                )

        user_content.append({"type": "text", "text": "请检查下方待测照片并按严格 JSON 返回 defects 列表："})
        user_content.append(
            {"type": "image_url", "image_url": {"url": encode_rgb_to_jpeg_data_url(resized_rgb)}}
        )

        body: dict[str, Any] = {
            "model": model_name,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": GLOBAL_SCAN_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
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
                f"Detector '{self.plugin_id}' HTTP response is not valid JSON: {exc}"
            ) from exc

        raw_content = _extract_chat_content(resp_json, plugin_id=self.plugin_id)
        parsed = _parse_strict_json_object(raw_content, plugin_id=self.plugin_id)

        raw_defects = parsed.get("defects")
        if not isinstance(raw_defects, list):
            raise PluginExecutionError(f"Detector '{self.plugin_id}' JSON missing list field 'defects'")

        results: list[DetectedDefect] = []
        for idx, item in enumerate(raw_defects, start=1):
            if not isinstance(item, dict):
                raise PluginExecutionError(f"Detector '{self.plugin_id}' defect item #{idx} is not an object")
            cat_str = str(item.get("category", "unknown")).strip().lower()
            try:
                cat = DefectCategory(cat_str)
            except ValueError:
                cat = DefectCategory.UNKNOWN

            box_1000 = item.get("bbox_1000")
            if not isinstance(box_1000, list) or len(box_1000) != 4:
                raise PluginExecutionError(
                    f"Detector '{self.plugin_id}' defect item #{idx} invalid bbox_1000: {box_1000!r}"
                )
            try:
                nx0, ny0, nx1, ny1 = (float(v) for v in box_1000)
            except Exception as exc:
                raise PluginExecutionError(f"Non-numeric bbox_1000 in '{self.plugin_id}': {box_1000!r}") from exc

            if nx1 <= nx0 or ny1 <= ny0 or nx0 < 0.0 or ny0 < 0.0 or nx1 > 1000.0 or ny1 > 1000.0:
                raise PluginExecutionError(
                    f"Detector '{self.plugin_id}' out-of-range bbox_1000: {box_1000!r}"
                )

            px0 = max(0, min(int(round(nx0 / 1000.0 * orig_w)), orig_w - 1))
            py0 = max(0, min(int(round(ny0 / 1000.0 * orig_h)), orig_h - 1))
            px1 = max(px0 + 1, min(int(round(nx1 / 1000.0 * orig_w)), orig_w))
            py1 = max(py0 + 1, min(int(round(ny1 / 1000.0 * orig_h)), orig_h))

            conf = float(np.clip(float(item.get("confidence", 0.9)), 0.0, 1.0))
            touches = bool(item.get("touches_subject_or_shadow", False))
            notes = str(item.get("notes", ""))

            results.append(
                DetectedDefect(
                    defect_id=f"vlm_{idx:03d}",
                    category=cat,
                    bbox=BBoxXYXY(x0=px0, y0=py0, x1=px1, y1=py1),
                    confidence=conf,
                    source_plugin=self.plugin_id,
                    touches_subject_or_shadow=touches,
                    notes=notes,
                )
            )

        return results


@DEFAULT_REGISTRY.register("verifier", "openai_compat_patch_verifier")
class OpenAICompatPatchVerifier(BasePatchVerifier):
    """256x256 candidate crop verifier filtering hard negatives when CV candidate area > 400px²."""

    def __init__(self, *args: Any, few_shot_bank_dir: Path | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.few_shot_bank_dir = few_shot_bank_dir

    def set_few_shot_bank_dir(self, bank_dir: Path | None) -> None:
        self.few_shot_bank_dir = bank_dir

    def _verify_patch_impl(self, patch_rgb: np.ndarray, candidate: DetectedDefect) -> DetectedDefect:
        self.enforce_privacy_gate()
        if not self.spec.base_url:
            raise PluginExecutionError(f"Verifier '{self.plugin_id}' missing base_url")

        extra = self.spec.model_extra or {}
        model_name = str(extra.get("model", "Qwen3-VL-8B-Instruct"))
        patch_size = int(extra.get("patch_size_px", 256))
        enable_few_shot = bool(extra.get("enable_few_shot", True))
        max_retries = int(extra.get("max_retries", 1))

        api_key = _resolve_api_key(self.spec.api_key_env, is_cloud=self.is_cloud, plugin_id=self.plugin_id)
        norm_patch = resize_rgb_max_edge(patch_rgb, patch_size)

        user_content: list[dict[str, Any]] = []
        if enable_few_shot:
            collage = build_few_shot_collage_rgb(self.few_shot_bank_dir, max_examples=4)
            if collage is not None:
                user_content.append(
                    {"type": "image_url", "image_url": {"url": encode_rgb_to_jpeg_data_url(collage)}}
                )

        user_content.append(
            {"type": "text", "text": f"请复核此局部候选切片（初始类别 {candidate.category.value}）："}
        )
        user_content.append(
            {"type": "image_url", "image_url": {"url": encode_rgb_to_jpeg_data_url(norm_patch)}}
        )

        body: dict[str, Any] = {
            "model": model_name,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": PATCH_VERIFY_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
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
            raise PluginExecutionError(f"Verifier '{self.plugin_id}' invalid HTTP JSON: {exc}") from exc

        raw_content = _extract_chat_content(resp_json, plugin_id=self.plugin_id)
        parsed = _parse_strict_json_object(raw_content, plugin_id=self.plugin_id)

        cat_str = str(parsed.get("category", "")).strip().lower()
        if not cat_str:
            raise PluginExecutionError(f"Verifier '{self.plugin_id}' JSON missing 'category'")
        try:
            new_cat = DefectCategory(cat_str)
        except ValueError:
            new_cat = DefectCategory.UNKNOWN

        conf = float(np.clip(float(parsed.get("confidence", candidate.confidence)), 0.0, 1.0))
        touches = bool(parsed.get("touches_subject_or_shadow", candidate.touches_subject_or_shadow))
        notes = str(parsed.get("notes", candidate.notes))

        return candidate.model_copy(
            update={
                "category": new_cat,
                "confidence": conf,
                "touches_subject_or_shadow": touches,
                "notes": notes,
            }
        )
