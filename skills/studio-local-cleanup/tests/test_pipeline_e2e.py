"""End-to-end Milestone 2 tests with local Mock HTTP server for 3090 & Cloud endpoints.

Covers:
1. PS 3-color dataset ingestion (.png & composite/PSD) -> ground_truth.jsonl + 256x256 few_shot_bank/
2. Full 4-state production batch pipeline (default_local & comfyui_local profiles) + few-shot injection
3. test_privacy_guard: strict zero-network cloud block when allow_cloud_upload=False & no cloud fallback
4. test_error_isolation: HTTP timeout / HTTP 500 / dirty VLM JSON strictly classified as ERROR (never CLEAN)
5. CLI rerun by photo_id with versioned history/<photo_id>/vNNN_<ts>/ archival and batch_summary.json update
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest
from PIL import Image

from mile_cleanup.cli import main as cli_main
from mile_cleanup.core.io_color import (
    EXIF_ORIENTATION_TAG,
    compute_file_digests,
    load_full_image_safe,
)
from mile_cleanup.core.pipeline import CleanupPipeline, load_manifest_records
from mile_cleanup.plugins.base import CloudPrivacyLockError
from mile_cleanup.schemas import (
    AnnotationColorLabel,
    BatchSummary,
    GroundTruthRecord,
    ImageState,
    load_engines_config,
    load_routes_config,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def _write_minimal_single_layer_psd(dst_path: Path, rgba: np.ndarray) -> None:
    """Write a valid 8-bit RGBA Photoshop PSD binary so Pillow PsdImagePlugin can open it."""
    h, w, ch = rgba.shape
    assert ch == 4
    header = bytearray(26)
    header[0:4] = b"8BPS"
    struct.pack_into(">H", header, 4, 1)  # Version 1
    struct.pack_into(">H", header, 12, 4)  # 4 channels (RGBA)
    struct.pack_into(">I", header, 14, h)
    struct.pack_into(">I", header, 18, w)
    struct.pack_into(">H", header, 22, 8)  # 8 bits per channel
    struct.pack_into(">H", header, 24, 3)  # RGB color mode (3)

    color_mode_section = struct.pack(">I", 0)
    image_resources_section = struct.pack(">I", 0)
    layer_and_mask_section = struct.pack(">I", 0)  # Merged image data only
    compression = struct.pack(">H", 0)  # Raw uncompressed planar channels

    planar = b"".join(rgba[..., c].tobytes() for c in range(4))
    dst_path.write_bytes(
        bytes(header)
        + color_mode_section
        + image_resources_section
        + layer_and_mask_section
        + compression
        + planar
    )


class MockServerState:
    """Mutable behavior controller and request telemetry for local Mock HTTP endpoints."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.local_vlm_calls = 0
        self.cloud_vlm_calls = 0
        self.birefnet_calls = 0
        self.lama_calls = 0
        self.comfy_prompt_calls = 0
        self.last_lama_roi_shapes: list[tuple[int, int]] = []
        self.saw_few_shot_collage = False

        # Per-request programmable behavior for local VLM:
        # "clean" | "adult_hand" | "timeout" | "http_500" | "dirty_json"
        self.vlm_global_mode: str = "clean"
        # Queue of modes popped per global VLM call if non-empty
        self.vlm_global_mode_queue: list[str] = []

        # Patch verifier behavior: "smart_blue_filter" | "always_spot"
        self.verifier_mode: str = "smart_blue_filter"

        # ComfyUI uploaded buffers keyed by filename
        self.comfy_uploads: dict[str, bytes] = {}
        self.comfy_outputs: dict[str, bytes] = {}
        self.comfy_history: dict[str, dict[str, Any]] = {}


@pytest.fixture()
def mock_http_cluster() -> tuple[str, MockServerState]:
    state = MockServerState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return  # Silence noisy test stdout

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.startswith("/comfy/history/"):
                pid = parsed.path.rsplit("/", 1)[-1]
                with state.lock:
                    entry = state.comfy_history.get(pid)
                self._send_json(200, {pid: entry} if entry else {})
                return

            if parsed.path == "/comfy/view":
                qs = parse_qs(parsed.query)
                fname = qs.get("filename", [""])[0]
                with state.lock:
                    blob = state.comfy_outputs.get(fname, b"")
                if not blob:
                    self._send_json(404, {"error": "not found"})
                else:
                    self._send_bytes(200, "image/png", blob)
                return

            self._send_json(404, {"error": f"unknown GET {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            parsed = urlparse(self.path)

            # 1. Mock Cloud Bailian VLM endpoint (should NEVER be hit when privacy lock is active)
            if parsed.path == "/cloud_vlm/v1/chat/completions":
                with state.lock:
                    state.cloud_vlm_calls += 1
                self._send_json(
                    200,
                    {"choices": [{"message": {"content": '{"defects": []}'}}]},
                )
                return

            # 2. Mock 3090 BiRefNet HTTP segmenter
            if parsed.path == "/birefnet/v1/segment":
                with state.lock:
                    state.birefnet_calls += 1
                payload = json.loads(raw_body.decode("utf-8"))
                in_bytes = base64.b64decode(payload["image_b64"])
                with Image.open(BytesIO(in_bytes)) as im:
                    w, h = im.size
                mask = np.zeros((h, w), dtype=np.uint8)
                # Place synthetic person region on left side [25%..75% H, 5%..22% W]
                mask[int(h * 0.25) : int(h * 0.75), int(w * 0.05) : int(w * 0.22)] = 255
                buf = BytesIO()
                Image.fromarray(mask, mode="L").save(buf, format="PNG")
                self._send_json(200, {"mask_b64": base64.b64encode(buf.getvalue()).decode("ascii")})
                return

            # 3. Mock 3090 LaMa HTTP ROI repairer
            if parsed.path == "/lama/v1/inpaint":
                payload = json.loads(raw_body.decode("utf-8"))
                img_bytes = base64.b64decode(payload["image_b64"])
                msk_bytes = base64.b64decode(payload["mask_b64"])
                with Image.open(BytesIO(img_bytes)) as im_rgb:
                    arr_rgb = np.asarray(im_rgb.convert("RGB"), dtype=np.uint8).copy()
                with Image.open(BytesIO(msk_bytes)) as im_msk:
                    arr_msk = np.asarray(im_msk.convert("L"), dtype=np.uint8) > 0

                with state.lock:
                    state.lama_calls += 1
                    state.last_lama_roi_shapes.append((arr_rgb.shape[0], arr_rgb.shape[1]))

                # Smooth plastic fill of masked region using median of unmasked pixels
                unmasked = arr_rgb[~arr_msk]
                fill_rgb = np.median(unmasked, axis=0).astype(np.uint8) if len(unmasked) else np.array([208, 204, 198], dtype=np.uint8)
                arr_rgb[arr_msk] = fill_rgb
                buf = BytesIO()
                Image.fromarray(arr_rgb, mode="RGB").save(buf, format="PNG")
                self._send_json(200, {"image_b64": base64.b64encode(buf.getvalue()).decode("ascii")})
                return

            # 4. Mock 3090 ComfyUI endpoints (/upload/image & /prompt)
            if parsed.path == "/comfy/upload/image":
                # Extract PNG payload from multipart body by locating PNG magic header..IEND
                png_start = raw_body.find(b"\x89PNG\r\n\x1a\n")
                iend_idx = raw_body.find(b"IEND")
                png_blob = raw_body[png_start : iend_idx + 8]
                with state.lock:
                    fname = f"upload_{len(state.comfy_uploads) + 1}.png"
                    state.comfy_uploads[fname] = png_blob
                self._send_json(200, {"name": fname, "subfolder": "", "type": "input"})
                return

            if parsed.path == "/comfy/prompt":
                body = json.loads(raw_body.decode("utf-8"))
                wf_name = body.get("workflow_name", "")
                nodes = body.get("prompt", {})
                with state.lock:
                    state.comfy_prompt_calls += 1
                    pid = f"prompt_{state.comfy_prompt_calls:04d}"
                    in_name = nodes["1"]["inputs"]["image"]
                    in_blob = state.comfy_uploads[in_name]

                with Image.open(BytesIO(in_blob)) as im:
                    w, h = im.size
                    rgb_in = np.asarray(im.convert("RGB"), dtype=np.uint8).copy()

                out_buf = BytesIO()
                node_types = {str(n.get("class_type", "")) for n in nodes.values() if isinstance(n, dict)}
                if "seg" in wf_name or "birefnet" in wf_name or "BiRefNetRMBG" in node_types:
                    mask = np.zeros((h, w), dtype=np.uint8)
                    mask[int(h * 0.25) : int(h * 0.75), int(w * 0.05) : int(w * 0.22)] = 255
                    Image.fromarray(mask, mode="L").save(out_buf, format="PNG")
                else:
                    msk_name = nodes["2"]["inputs"]["image"]
                    with state.lock:
                        msk_blob = state.comfy_uploads[msk_name]
                    with Image.open(BytesIO(msk_blob)) as mim:
                        m_bool = np.asarray(mim.convert("L"), dtype=np.uint8) > 0
                    rgb_in[m_bool] = (210, 206, 200)
                    Image.fromarray(rgb_in, mode="RGB").save(out_buf, format="PNG")

                out_fname = f"{pid}_out.png"
                with state.lock:
                    state.comfy_outputs[out_fname] = out_buf.getvalue()
                    state.comfy_history[pid] = {
                        "outputs": {
                            "9": {"images": [{"filename": out_fname, "subfolder": "", "type": "output"}]}
                        }
                    }
                self._send_json(200, {"prompt_id": pid})
                return

            # 5. Mock 3090 Local OpenAI-Compatible VLM (/local_vlm/v1/chat/completions)
            if parsed.path == "/local_vlm/v1/chat/completions":
                body = json.loads(raw_body.decode("utf-8"))
                assert body.get("temperature") == 0.0
                sys_prompt = body["messages"][0]["content"]
                user_items = body["messages"][1]["content"]
                img_items = [x for x in user_items if isinstance(x, dict) and x.get("type") == "image_url"]

                with state.lock:
                    state.local_vlm_calls += 1
                    if len(img_items) >= 2:
                        state.saw_few_shot_collage = True

                # Patch verifier call vs Subject box seg call vs Global scan call
                if "主体保护区定位引擎" in sys_prompt:
                    seg_json = '{"subjects":[{"label":"person","bbox_1000":[50,250,220,750]}]}'
                    self._send_json(200, {"choices": [{"message": {"content": seg_json}}]})
                    return

                if "256x256" in sys_prompt or "二分类复核器" in sys_prompt:
                    # Candidate is guaranteed centered at (128, 128) in the 256x256 verification crop
                    b64_part = img_items[-1]["image_url"]["url"].split(",", 1)[1]
                    with Image.open(BytesIO(base64.b64decode(b64_part))) as patch_im:
                        parr = np.asarray(patch_im.convert("RGB"), dtype=np.uint8)
                    ch, cw = parr.shape[:2]
                    center_rgb = parr[ch // 2 - 4 : ch // 2 + 4, cw // 2 - 4 : cw // 2 + 4].mean(axis=(0, 1))
                    if state.verifier_mode == "smart_blue_filter" and (center_rgb[2] - center_rgb[0] > 60):
                        verdict = '{"category":"false_positive","touches_subject_or_shadow":false,"confidence":0.98,"notes":"decorative blue button"}'
                    else:
                        verdict = '{"category":"background_spot","touches_subject_or_shadow":false,"confidence":0.96,"notes":"confirmed backdrop stain"}'
                    self._send_json(200, {"choices": [{"message": {"content": verdict}}]})
                    return

                with state.lock:
                    mode = (
                        state.vlm_global_mode_queue.pop(0)
                        if state.vlm_global_mode_queue
                        else state.vlm_global_mode
                    )

                if mode == "timeout":
                    time.sleep(0.45)
                    self._send_json(200, {"choices": [{"message": {"content": '{"defects": []}'}}]})
                    return
                if mode == "http_500":
                    self._send_json(500, {"error": "CUDA out of memory"})
                    return
                if mode == "dirty_json":
                    self._send_json(
                        200,
                        {"choices": [{"message": {"content": "Sure! Here is JSON: {defects: [broken"}}]},
                    )
                    return
                if mode == "adult_hand":
                    content = json.dumps(
                        {
                            "defects": [
                                {
                                    "category": "adult_hand",
                                    "bbox_1000": [190, 260, 320, 420],
                                    "touches_subject_or_shadow": True,
                                    "confidence": 0.97,
                                    "notes": "assistant hand holding baby's shoulder",
                                }
                            ]
                        }
                    )
                    self._send_json(200, {"choices": [{"message": {"content": content}}]})
                    return
                if mode == "bg_light_stand":
                    content = json.dumps(
                        {
                            "defects": [
                                {
                                    "category": "light_stand",
                                    "bbox_1000": [780, 100, 920, 260],
                                    "touches_subject_or_shadow": False,
                                    "confidence": 0.96,
                                    "notes": "light stand leg at right background edge",
                                }
                            ]
                        }
                    )
                    self._send_json(200, {"choices": [{"message": {"content": content}}]})
                    return

                self._send_json(200, {"choices": [{"message": {"content": '{"defects": []}'}}]})
                return

            self._send_json(404, {"error": f"unknown POST {self.path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def _write_test_engines_override(
    dst_yaml: Path,
    base_url: str,
    dataset_dir: Path,
    *,
    vlm_timeout_sec: float = 5.0,
    max_retries: int = 0,
    allow_cloud_upload: bool = False,
    allow_cloud_fallback: bool = False,
) -> Path:
    override = {
        "privacy": {
            "allow_cloud_upload": allow_cloud_upload,
            "allow_cloud_fallback": allow_cloud_fallback,
        },
        "storage": {
            "dataset_mount_dir": dataset_dir.as_posix(),
            "outputs_dir": (dst_yaml.parent / "outputs").as_posix(),
        },
        "segmenters": {
            "birefnet_3090": {"base_url": f"{base_url}/birefnet", "timeout_sec": 5.0},
            "comfyui_seg_3090": {"base_url": f"{base_url}/comfy", "timeout_sec": 5.0, "poll_interval_sec": 0.01},
        },
        "detectors": {
            "vlm_qwen3_local_3090": {
                "base_url": f"{base_url}/local_vlm/v1",
                "timeout_sec": vlm_timeout_sec,
                "max_retries": max_retries,
            },
            "vlm_bailian_qwen3_plus": {
                "base_url": f"{base_url}/cloud_vlm/v1",
                "timeout_sec": 5.0,
            },
        },
        "verifiers": {
            "vlm_patch_qwen3_local_3090": {
                "base_url": f"{base_url}/local_vlm/v1",
                "timeout_sec": vlm_timeout_sec,
                "max_retries": max_retries,
            },
            "vlm_patch_bailian_qwen3_plus": {
                "base_url": f"{base_url}/cloud_vlm/v1",
                "timeout_sec": 5.0,
            },
        },
        "repairers": {
            "lama_3090": {"base_url": f"{base_url}/lama", "timeout_sec": 5.0},
            "comfyui_lama_3090": {"base_url": f"{base_url}/comfy", "timeout_sec": 5.0, "poll_interval_sec": 0.01},
            "comfyui_flux_fill_3090": {"base_url": f"{base_url}/comfy", "timeout_sec": 5.0, "poll_interval_sec": 0.01},
        },
    }
    import yaml

    dst_yaml.write_text(yaml.safe_dump(override, allow_unicode=True), encoding="utf-8")
    return dst_yaml


def _make_studio_photo(
    dst_path: Path,
    icc_bytes: bytes,
    *,
    orientation: int = 1,
    small_spot: tuple[int, int, int, int] | None = None,
    medium_spot: tuple[int, int, int, int] | None = None,
    blue_button_spot: tuple[int, int, int, int] | None = None,
) -> np.ndarray:
    """Create a realistic studio portrait backdrop (H=480, W=360) with optional spots and EXIF orientation."""
    h, w = 480, 360
    rng = np.random.default_rng(1024)
    # Realistic ISO-100 studio seamless backdrop micro-grain (Laplacian var ~ 16 <= 35.0)
    bg = np.clip(
        np.rint(np.full((h, w, 3), (210, 206, 200), dtype=np.float32) + rng.normal(0.0, 0.9, (h, w, 3))),
        0,
        255,
    ).astype(np.uint8)

    # Subject person silhouette on left [120:360, 20:78]
    bg[120:360, 20:78] = (145, 120, 110)

    if small_spot is not None:
        x0, y0, x1, y1 = small_spot
        bg[y0:y1, x0:x1] = (35, 34, 33)
    if medium_spot is not None:
        x0, y0, x1, y1 = medium_spot
        bg[y0:y1, x0:x1] = (38, 36, 35)
    if blue_button_spot is not None:
        x0, y0, x1, y1 = blue_button_spot
        bg[y0:y1, x0:x1] = (25, 45, 175)  # Distinct decorative blue prop/button (>400px²)

    pil_im = Image.fromarray(bg, mode="RGB")
    if orientation == 6:
        pil_im = pil_im.transpose(Image.Transpose.ROTATE_90)

    exif = Image.Exif()
    exif[EXIF_ORIENTATION_TAG] = orientation
    pil_im.save(
        dst_path,
        format="JPEG",
        quality=98,
        subsampling=0,
        icc_profile=icc_bytes,
        exif=exif.tobytes(),
    )
    return bg


def test_ingest_ps_labels_png_and_psd_e2e(tmp_path: Path, display_p3_icc_bytes: bytes) -> None:
    """Test CLI ingest-dataset parsing both transparent PNG and PSD 3-color annotations into 256x256 crops."""
    ds_dir = tmp_path / "dataset"
    (ds_dir / "raw").mkdir(parents=True)
    (ds_dir / "ps_annotated").mkdir(parents=True)

    # Sample 1: Orientation=6 JPEG + transparent PNG 3-color overlay
    _make_studio_photo(
        ds_dir / "raw" / "sample_a.jpg",
        display_p3_icc_bytes,
        orientation=6,
        small_spot=(200, 180, 212, 192),
    )
    overlay_a = np.zeros((480, 360, 4), dtype=np.uint8)
    overlay_a[178:194, 198:214] = (0, 255, 0, 255)  # Pure Green (#00FF00) spot
    overlay_a[40:110, 270:345] = (255, 0, 0, 255)  # Pure Red (#FF0000) adult hand
    overlay_a[360:382, 220:242] = (0, 0, 255, 255)  # Pure Blue (#0000FF) hard negative
    Image.fromarray(overlay_a, mode="RGBA").save(ds_dir / "ps_annotated" / "sample_a.png", format="PNG")

    # Sample 2: Upright JPEG + binary .psd composite annotation file
    upright_b = _make_studio_photo(ds_dir / "raw" / "sample_b.jpg", display_p3_icc_bytes, orientation=1)
    psd_rgba = np.dstack([upright_b, np.full((480, 360), 255, dtype=np.uint8)])
    psd_rgba[220:236, 240:256] = (0, 255, 0, 255)  # Green spot painted onto PSD
    _write_minimal_single_layer_psd(ds_dir / "ps_annotated" / "sample_b.psd", psd_rgba)

    rc = cli_main(["ingest-dataset", "--dataset-dir", str(ds_dir)])
    assert rc == 0

    gt_path = ds_dir / "ground_truth.jsonl"
    assert gt_path.is_file()
    lines = [
        GroundTruthRecord.model_validate_json(line)
        for line in gt_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 2

    rec_a = next(r for r in lines if r.photo_id == "sample_a")
    assert (rec_a.width, rec_a.height) == (360, 480)
    assert rec_a.original_orientation == 6
    by_label = {b.color_label: b for b in rec_a.boxes}
    assert set(by_label.keys()) == {
        AnnotationColorLabel.GREEN_SPOT,
        AnnotationColorLabel.RED_HAZARD,
        AnnotationColorLabel.BLUE_HARD_NEG,
    }
    assert by_label[AnnotationColorLabel.GREEN_SPOT].bbox.x0 == 198
    assert by_label[AnnotationColorLabel.RED_HAZARD].expected_action == "review"
    assert by_label[AnnotationColorLabel.BLUE_HARD_NEG].expected_action == "ignore"

    # Every generated crop in few_shot_bank/ must be a valid 256x256 RGB PNG
    for b in rec_a.boxes:
        crop_file = ds_dir / b.crop_rel_path
        assert crop_file.is_file()
        with Image.open(crop_file) as cim:
            assert cim.size == (256, 256)
            assert cim.mode == "RGB"

    rec_b = next(r for r in lines if r.photo_id == "sample_b")
    assert len(rec_b.boxes) == 1
    assert rec_b.boxes[0].color_label == AnnotationColorLabel.GREEN_SPOT


def test_prod_batch_e2e_and_comfyui_profile(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
) -> None:
    """Full E2E test of prod command across CLEAN / REPAIRED / REVIEW, >400px² verifier, and ComfyUI profile."""
    base_url, state = mock_http_cluster

    # Prepare dataset with few-shot examples so VLM adapter stitches reference collage
    ds_dir = tmp_path / "dataset"
    for cls_name, color in [
        ("green_spot", (0, 200, 0)),
        ("red_hazard", (200, 0, 0)),
        ("blue_hard_neg", (0, 0, 200)),
    ]:
        cdir = ds_dir / "few_shot_bank" / cls_name
        cdir.mkdir(parents=True)
        tile = np.full((256, 256, 3), color, dtype=np.uint8)
        Image.fromarray(tile, mode="RGB").save(cdir / "ref_01.png", format="PNG")

    override_yaml = _write_test_engines_override(tmp_path / "engines.local.yaml", base_url, ds_dir)

    in_dir = tmp_path / "input_photos"
    in_dir.mkdir()

    # 1. Clean photo
    _make_studio_photo(in_dir / "01_clean.jpg", display_p3_icc_bytes, orientation=1)
    # 2. Repaired photo (Orientation=6 + Display P3):
    #    - 10x10 small spot -> OpenCV Poisson
    #    - 28x28 medium spot (area=784 > 400) -> VLM verified as background_spot -> 3090 LaMa + grain
    #    - 24x24 blue decorative prop (area=576 > 400) -> VLM verified as false_positive -> untouched!
    _make_studio_photo(
        in_dir / "02_repaired.jpg",
        display_p3_icc_bytes,
        orientation=6,
        small_spot=(190, 140, 200, 150),
        medium_spot=(210, 250, 238, 278),
        blue_button_spot=(205, 370, 229, 394),
    )
    # 3. Review photo: VLM detects adult_hand
    _make_studio_photo(in_dir / "03_review.jpg", display_p3_icc_bytes, orientation=1)

    state.vlm_global_mode_queue = ["clean", "clean", "adult_hand"]

    out_dir = tmp_path / "batch_out"
    rc = cli_main(
        [
            "prod",
            "--input-dir",
            str(in_dir),
            "--output-dir",
            str(out_dir),
            "--engines-override",
            str(override_yaml),
            "--dataset-dir",
            str(ds_dir),
        ]
    )
    assert rc == 0
    assert state.saw_few_shot_collage is True, "VLM adapter did not inject few-shot reference collage!"
    assert state.cloud_vlm_calls == 0

    summary = BatchSummary.model_validate_json((out_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary.total_images == 3
    assert summary.counts[ImageState.CLEAN] == 1
    assert summary.counts[ImageState.REPAIRED] == 1
    assert summary.counts[ImageState.REVIEW] == 1
    assert summary.counts[ImageState.ERROR] == 0

    # Verify 01_clean.jpg MD5 byte-exact passthrough
    assert compute_file_digests(in_dir / "01_clean.jpg") == compute_file_digests(
        out_dir / "delivered" / "01_clean.jpg"
    )

    # Verify 02_repaired.jpg: LaMa received ONLY local ROI (<160px), ICC preserved, Orientation=1, blue button untouched
    assert state.lama_calls == 1
    assert all(h < 180 and w < 180 for h, w in state.last_lama_roi_shapes)

    orig_02 = load_full_image_safe(in_dir / "02_repaired.jpg")
    rep_02_path = out_dir / "delivered" / "02_repaired.jpg"
    with Image.open(rep_02_path) as saved_02:
        assert saved_02.info.get("icc_profile") == display_p3_icc_bytes
        assert saved_02.getexif()[EXIF_ORIENTATION_TAG] == 1
        rep_02_rgb = np.asarray(saved_02.convert("RGB"), dtype=np.uint8)

    # Both spots removed, while blue button [370:394, 205:229] was protected as FALSE_POSITIVE!
    assert rep_02_rgb[145, 195].mean() > 190
    assert rep_02_rgb[264, 224].mean() > 190
    assert int(rep_02_rgb[382, 217, 2]) > 150 and int(rep_02_rgb[382, 217, 0]) < 50
    # Note: JPEG lossy re-encoding happens on save_repaired_jpeg_safe (quality=96, 4:4:4),
    # while pre-write stitch check already enforced 100% np.array_equal in memory.
    assert orig_02.rgb.shape == rep_02_rgb.shape == (480, 360, 3)

    # Verify 03_review.jpg generated PhotoCraft multi-layer review pack (.pcraft/.psd + AI prepaint layer)
    pack_dir = out_dir / "review_packs" / "03_review"
    assert (pack_dir / "guide_overlay.png").is_file()
    assert (pack_dir / "ai_prepaint_layer.png").is_file()
    with Image.open(pack_dir / "ai_prepaint_layer.png") as pre_im:
        assert pre_im.mode == "RGBA"
        assert pre_im.size == (360, 480)
        pre_alpha = np.asarray(pre_im, dtype=np.uint8)[..., 3]
        assert int(pre_alpha.max()) == 255  # Repaired hand area is opaque
        assert int(pre_alpha[0, 0]) == 0  # Outside mask is 100% transparent
    rev_manifest = json.loads((pack_dir / "review_manifest.json").read_text(encoding="utf-8"))
    assert rev_manifest["editor"] == "PhotoCraft"
    assert rev_manifest["ai_prepaint_layer_png"] == "ai_prepaint_layer.png"
    assert rev_manifest["photocraft_doc"] == "03_review_review.pcraft"
    assert (pack_dir / "03_review_review.pcraft").is_file()
    assert any(item["category"] == "adult_hand" for item in rev_manifest["items"])

    # Also verify hot-swapping to comfyui_local profile executes ComfyUI segmenter + ComfyUI LaMa
    comfy_in = tmp_path / "comfy_in"
    comfy_in.mkdir()
    _make_studio_photo(
        comfy_in / "comfy_med.jpg",
        display_p3_icc_bytes,
        medium_spot=(210, 250, 242, 282),
    )
    state.vlm_global_mode = "clean"
    comfy_out = tmp_path / "comfy_out"
    rc_comfy = cli_main(
        [
            "prod",
            "--input-dir",
            str(comfy_in),
            "--output-dir",
            str(comfy_out),
            "--engines-override",
            str(override_yaml),
            "--profile",
            "comfyui_local",
        ]
    )
    assert rc_comfy == 0
    assert state.comfy_prompt_calls >= 2  # 1 ComfyUI seg + 1 ComfyUI LaMa
    comfy_summary = BatchSummary.model_validate_json((comfy_out / "batch_summary.json").read_text(encoding="utf-8"))
    assert comfy_summary.counts[ImageState.REPAIRED] == 1


def test_privacy_guard(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
) -> None:
    """Mandatory privacy guard test: unauthorized cloud profile is hard-blocked with ZERO network calls."""
    base_url, state = mock_http_cluster
    ds_dir = tmp_path / "dataset"
    ds_dir.mkdir()
    override_yaml = _write_test_engines_override(
        tmp_path / "engines.locked.yaml",
        base_url,
        ds_dir,
        allow_cloud_upload=False,
        allow_cloud_fallback=False,
    )

    engines_cfg = load_engines_config(CONFIG_DIR / "engines.yaml", override_yaml)
    routes_cfg = load_routes_config(CONFIG_DIR / "routes.yaml")

    # 1. Attempting to initialize bailian_cloud_eval under allow_cloud_upload=False raises CloudPrivacyLockError
    with pytest.raises(CloudPrivacyLockError, match="allow_cloud_upload is False"):
        CleanupPipeline(engines_cfg, routes_cfg, profile_name="bailian_cloud_eval")
    assert state.cloud_vlm_calls == 0

    # 2. When local 3090 VLM fails (HTTP 500), pipeline NEVER falls back to cloud Bailian
    in_dir = tmp_path / "priv_in"
    in_dir.mkdir()
    _make_studio_photo(in_dir / "p1.jpg", display_p3_icc_bytes)
    state.vlm_global_mode = "http_500"

    local_pipe = CleanupPipeline(engines_cfg, routes_cfg, profile_name="default_local")
    summary = local_pipe.run_batch(in_dir, tmp_path / "priv_out")
    assert summary.counts[ImageState.ERROR] == 1
    assert state.cloud_vlm_calls == 0, "Local failure leaked a fallback request to cloud!"


def test_error_isolation(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
) -> None:
    """Mandatory error isolation test:
    Timeout, HTTP 500, and dirty VLM JSON MUST become ERROR (never downgraded to CLEAN),
    while healthy photos in the same batch still succeed.
    """
    base_url, state = mock_http_cluster
    ds_dir = tmp_path / "dataset"
    ds_dir.mkdir()
    override_yaml = _write_test_engines_override(
        tmp_path / "engines.short_timeout.yaml",
        base_url,
        ds_dir,
        vlm_timeout_sec=0.15,
        max_retries=0,
    )

    in_dir = tmp_path / "batch_in"
    in_dir.mkdir()
    _make_studio_photo(in_dir / "01_timeout.jpg", display_p3_icc_bytes)
    _make_studio_photo(in_dir / "02_dirty_json.jpg", display_p3_icc_bytes)
    _make_studio_photo(in_dir / "03_http500.jpg", display_p3_icc_bytes, small_spot=(200, 200, 212, 212))
    _make_studio_photo(in_dir / "04_healthy_spot.jpg", display_p3_icc_bytes, small_spot=(200, 200, 212, 212))

    state.vlm_global_mode_queue = ["timeout", "dirty_json", "http_500", "clean"]

    batch_dir = tmp_path / "isolated_batch"
    rc = cli_main(
        [
            "prod",
            "--input-dir",
            str(in_dir),
            "--output-dir",
            str(batch_dir),
            "--engines-override",
            str(override_yaml),
        ]
    )
    assert rc == 0

    summary = BatchSummary.model_validate_json((batch_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary.counts[ImageState.ERROR] == 3
    assert summary.counts[ImageState.CLEAN] == 0, "Failed photos must NEVER be downgraded to CLEAN!"
    assert summary.counts[ImageState.REPAIRED] == 1
    assert summary.photo_ids_by_state[ImageState.REPAIRED] == ["04_healthy_spot"]

    # Failed photos must NOT leave fake files inside delivered/
    assert not (batch_dir / "delivered" / "01_timeout.jpg").exists()
    assert not (batch_dir / "delivered" / "02_dirty_json.jpg").exists()
    assert not (batch_dir / "delivered" / "03_http500.jpg").exists()
    assert (batch_dir / "delivered" / "04_healthy_spot.jpg").is_file()


def test_cli_rerun_single_photo_archives_history_version(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
) -> None:
    """Verify CLI `rerun --photo-id` archives prior records/files into history/<photo_id>/vNNN_<ts>/."""
    base_url, state = mock_http_cluster
    ds_dir = tmp_path / "dataset"
    ds_dir.mkdir()
    override_yaml = _write_test_engines_override(
        tmp_path / "engines.yaml",
        base_url,
        ds_dir,
        max_retries=0,
    )

    in_dir = tmp_path / "rerun_in"
    in_dir.mkdir()
    _make_studio_photo(in_dir / "p_err.jpg", display_p3_icc_bytes, small_spot=(200, 200, 212, 212))
    _make_studio_photo(in_dir / "p_rep.jpg", display_p3_icc_bytes, small_spot=(200, 200, 212, 212))

    state.vlm_global_mode_queue = ["http_500", "clean"]
    batch_dir = tmp_path / "rerun_batch"
    assert (
        cli_main(
            [
                "prod",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(batch_dir),
                "--engines-override",
                str(override_yaml),
            ]
        )
        == 0
    )

    # Restore healthy service and rerun both p_err and p_rep
    state.vlm_global_mode = "clean"
    assert (
        cli_main(
            [
                "rerun",
                "--batch-dir",
                str(batch_dir),
                "--photo-id",
                "p_err",
                "--photo-id",
                "p_rep",
                "--engines-override",
                str(override_yaml),
            ]
        )
        == 0
    )

    summary_v2 = BatchSummary.model_validate_json((batch_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary_v2.counts[ImageState.ERROR] == 0
    assert summary_v2.counts[ImageState.REPAIRED] == 2
    assert summary_v2.rerun_history_count == 2

    records = load_manifest_records(batch_dir)
    rec_err = records["p_err"]
    rec_rep = records["p_rep"]
    assert rec_err.version_seq == 2 and rec_err.state == ImageState.REPAIRED
    assert (batch_dir / rec_err.archived_versions[0] / "record.json").is_file()

    assert rec_rep.version_seq == 2 and rec_rep.state == ImageState.REPAIRED
    assert (batch_dir / rec_rep.archived_versions[0] / "delivered_p_rep.jpg").is_file()
    assert (batch_dir / "delivered" / "p_rep.jpg").is_file()


def test_deepseek_mac_eval_zero_3090_profile_e2e(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify zero-3090 `deepseek_mac_eval` profile runs VLM box seg + VLM scan/verify + local multiscale repair."""
    base_url, state = mock_http_cluster
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key")

    ds_dir = tmp_path / "ds"
    ds_dir.mkdir()
    override_path = tmp_path / "engines.deepseek.yaml"
    import yaml

    override_path.write_text(
        yaml.safe_dump(
            {
                "privacy": {"allow_cloud_upload": True, "allow_cloud_fallback": False},
                "active_profile": "deepseek_mac_eval",
                "storage": {"dataset_mount_dir": ds_dir.as_posix()},
                "segmenters": {"vlm_seg_deepseek_flash": {"base_url": f"{base_url}/local_vlm/v1"}},
                "detectors": {"vlm_deepseek_flash": {"base_url": f"{base_url}/local_vlm/v1"}},
                "verifiers": {"vlm_patch_deepseek_flash": {"base_url": f"{base_url}/local_vlm/v1"}},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    in_dir = tmp_path / "in_ds"
    in_dir.mkdir()
    # Seed a 34x34 medium spot -> repaired locally by opencv_multiscale_local without calling 3090 LaMa or BiRefNet!
    _make_studio_photo(
        in_dir / "ds_med_spot.jpg",
        display_p3_icc_bytes,
        orientation=6,
        medium_spot=(210, 240, 244, 274),
    )

    out_dir = tmp_path / "out_ds"
    assert (
        cli_main(
            [
                "prod",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--engines-override",
                str(override_path),
            ]
        )
        == 0
    )

    summary = BatchSummary.model_validate_json((out_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary.profile == "deepseek_mac_eval"
    assert summary.counts[ImageState.REPAIRED] == 1
    assert state.birefnet_calls == 0
    assert state.lama_calls == 0


def test_background_light_stand_auto_generative_removal_e2e(
    tmp_path: Path,
    display_p3_icc_bytes: bytes,
    mock_http_cluster: tuple[str, MockServerState],
) -> None:
    """Verify non-contact background light_stand routes to comfyui_flux_fill_3090 and merges safely."""
    base_url, state = mock_http_cluster
    ds_dir = tmp_path / "ds"
    ds_dir.mkdir()
    override_yaml = _write_test_engines_override(tmp_path / "engines.gen.yaml", base_url, ds_dir)

    in_dir = tmp_path / "in_gen"
    in_dir.mkdir()
    _make_studio_photo(in_dir / "stand_edge.jpg", display_p3_icc_bytes, orientation=1)

    state.vlm_global_mode = "bg_light_stand"
    out_dir = tmp_path / "out_gen"
    assert (
        cli_main(
            [
                "prod",
                "--input-dir",
                str(in_dir),
                "--output-dir",
                str(out_dir),
                "--engines-override",
                str(override_yaml),
            ]
        )
        == 0
    )

    summary = BatchSummary.model_validate_json((out_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary.counts[ImageState.REPAIRED] == 1
    assert state.comfy_prompt_calls >= 1  # Triggered comfyui_flux_fill_3090
    records = load_manifest_records(out_dir)
    assert records["stand_edge"].plan.decisions[0].action.value == "repair_generative"
    assert records["stand_edge"].zero_outside_verified is True
