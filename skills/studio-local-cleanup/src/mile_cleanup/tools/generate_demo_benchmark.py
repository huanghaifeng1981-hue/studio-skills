"""Self-contained synthetic dataset + local mock cluster runner to produce benchmark_demo.html."""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np
import yaml
from PIL import Image

from mile_cleanup.cli import main as cli_main
from mile_cleanup.core.io_color import EXIF_ORIENTATION_TAG
from mile_cleanup.tests_support import build_demo_display_p3_icc


def _create_realistic_demo_photo(
    dst_jpg: Path,
    icc_bytes: bytes,
    *,
    bg_rgb: tuple[int, int, int] = (214, 210, 204),
    orientation: int = 1,
    green_spots: list[tuple[int, int, int, int]] | None = None,
    red_hand_box: tuple[int, int, int, int] | None = None,
    blue_prop_boxes: list[tuple[int, int, int, int]] | None = None,
) -> np.ndarray:
    """Synthesize a clean studio portrait photo with soft vignette, subject silhouette, and seeded items."""
    h, w = 520, 400
    rng = np.random.default_rng(abs(hash(dst_jpg.stem)) % (2**31))

    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    vignette = 1.0 - 0.06 * (((xx - w * 0.45) / w) ** 2 + ((yy - h * 0.45) / h) ** 2)
    canvas = np.empty((h, w, 3), dtype=np.float32)
    for c in range(3):
        canvas[..., c] = bg_rgb[c] * vignette
    grain = rng.normal(0.0, 0.95, size=(h, w, 3)).astype(np.float32)
    img = np.clip(np.rint(canvas + grain), 0, 255).astype(np.uint8)

    # Child portrait silhouette on left [140:440, 28:108]
    cv2.ellipse(img, (68, 205), (32, 38), 0, 0, 360, (226, 192, 174), -1)  # Head
    cv2.rectangle(img, (34, 242), (104, 430), (175, 130, 118), -1)  # Outfit

    # Seed realistic dark backdrop dust / shoe scuff spots (Green GT)
    for x0, y0, x1, y1 in green_spots or []:
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        rx, ry = max(2, (x1 - x0) // 2), max(2, (y1 - y0) // 2)
        cv2.ellipse(img, (cx, cy), (rx, ry), 0, 0, 360, (44, 42, 40), -1)

    # Seed assistant's hand / light stand entering frame edge (Red GT)
    if red_hand_box is not None:
        x0, y0, x1, y1 = red_hand_box
        cv2.rectangle(img, (x0, y0), (x1, y1), (206, 158, 136), -1)
        cv2.rectangle(img, (x0 + 4, y0 + 6), (x1 - 4, y1 - 6), (192, 142, 120), 2)

    # Seed intentional decorative prop buttons / stars on backdrop (Blue Hard-Negative GT)
    for x0, y0, x1, y1 in blue_prop_boxes or []:
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        r = max(6, min(x1 - x0, y1 - y0) // 2)
        cv2.circle(img, (cx, cy), r, (28, 72, 196), -1)
        cv2.circle(img, (cx, cy), max(2, r - 4), (55, 115, 235), 2)

    pil_im = Image.fromarray(img, mode="RGB")
    if orientation == 6:
        pil_im = pil_im.transpose(Image.Transpose.ROTATE_90)
    exif = Image.Exif()
    exif[EXIF_ORIENTATION_TAG] = orientation
    exif[0x010F] = "Phase One"
    exif[0x0110] = "IQ4 150MP"
    pil_im.save(dst_jpg, format="JPEG", quality=98, subsampling=0, icc_profile=icc_bytes, exif=exif.tobytes())
    return img


def _start_demo_mock_server(hazard_map: dict[str, list[dict[str, Any]]]) -> tuple[ThreadingHTTPServer, str]:
    uploads: dict[str, bytes] = {}
    outputs: dict[str, bytes] = {}
    history: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()
    seq = {"n": 0}

    class DemoHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            p = urlparse(self.path)
            if p.path.startswith("/comfy/history/"):
                pid = p.path.rsplit("/", 1)[-1]
                with lock:
                    ent = history.get(pid)
                self._json(200, {pid: ent} if ent else {})
                return
            if p.path == "/comfy/view":
                fname = parse_qs(p.query).get("filename", [""])[0]
                with lock:
                    blob = outputs.get(fname, b"")
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return
            self._json(404, {})

        def do_POST(self) -> None:  # noqa: N802
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln) if ln else b""
            p = urlparse(self.path)

            if p.path == "/birefnet/v1/segment":
                body = json.loads(raw.decode("utf-8"))
                with Image.open(BytesIO(base64.b64decode(body["image_b64"]))) as im:
                    w, h = im.size
                msk = np.zeros((h, w), dtype=np.uint8)
                msk[int(h * 0.25) : int(h * 0.85), int(w * 0.06) : int(w * 0.27)] = 255
                buf = BytesIO()
                Image.fromarray(msk, mode="L").save(buf, format="PNG")
                self._json(200, {"mask_b64": base64.b64encode(buf.getvalue()).decode("ascii")})
                return

            if p.path == "/lama/v1/inpaint":
                body = json.loads(raw.decode("utf-8"))
                with Image.open(BytesIO(base64.b64decode(body["image_b64"]))) as im:
                    arr = np.asarray(im.convert("RGB"), dtype=np.uint8).copy()
                with Image.open(BytesIO(base64.b64decode(body["mask_b64"]))) as mim:
                    m = np.asarray(mim.convert("L"), dtype=np.uint8) > 0
                bg_med = np.median(arr[~m], axis=0).astype(np.uint8)
                arr[m] = bg_med
                buf = BytesIO()
                Image.fromarray(arr, mode="RGB").save(buf, format="PNG")
                self._json(200, {"image_b64": base64.b64encode(buf.getvalue()).decode("ascii")})
                return

            if p.path == "/comfy/upload/image":
                s = raw.find(b"\x89PNG\r\n\x1a\n")
                e = raw.find(b"IEND") + 8
                with lock:
                    seq["n"] += 1
                    fname = f"u_{seq['n']}.png"
                    uploads[fname] = raw[s:e]
                self._json(200, {"name": fname, "subfolder": "", "type": "input"})
                return

            if p.path == "/comfy/prompt":
                body = json.loads(raw.decode("utf-8"))
                wf = body.get("workflow_name", "")
                nodes = body["prompt"]
                with lock:
                    seq["n"] += 1
                    pid = f"p_{seq['n']}"
                    in_blob = uploads[nodes["1"]["inputs"]["image"]]
                with Image.open(BytesIO(in_blob)) as im:
                    w, h = im.size
                    rgb_in = np.asarray(im.convert("RGB"), dtype=np.uint8).copy()
                buf = BytesIO()
                node_types = {str(n.get("class_type", "")) for n in nodes.values() if isinstance(n, dict)}
                if "seg" in wf or "birefnet" in wf or "BiRefNetRMBG" in node_types:
                    msk = np.zeros((h, w), dtype=np.uint8)
                    msk[int(h * 0.25) : int(h * 0.85), int(w * 0.06) : int(w * 0.27)] = 255
                    Image.fromarray(msk, mode="L").save(buf, format="PNG")
                else:
                    with lock:
                        m_blob = uploads[nodes["2"]["inputs"]["image"]]
                    with Image.open(BytesIO(m_blob)) as mim:
                        mb = np.asarray(mim.convert("L"), dtype=np.uint8) > 0
                    # Simulate ComfyUI slightly smoother inpaint
                    rgb_in[mb] = np.median(rgb_in[~mb], axis=0).astype(np.uint8)
                    Image.fromarray(rgb_in, mode="RGB").save(buf, format="PNG")
                out_name = f"{pid}.png"
                with lock:
                    outputs[out_name] = buf.getvalue()
                    history[pid] = {
                        "outputs": {"9": {"images": [{"filename": out_name, "subfolder": "", "type": "output"}]}}
                    }
                self._json(200, {"prompt_id": pid})
                return

            if p.path == "/local_vlm/v1/chat/completions":
                body = json.loads(raw.decode("utf-8"))
                sys_txt = body["messages"][0]["content"]
                img_items = [
                    x for x in body["messages"][1]["content"] if isinstance(x, dict) and x.get("type") == "image_url"
                ]
                b64_img = img_items[-1]["image_url"]["url"].split(",", 1)[1]
                with Image.open(BytesIO(base64.b64decode(b64_img))) as im:
                    arr = np.asarray(im.convert("RGB"), dtype=np.uint8)

                if "256x256" in sys_txt or "二分类复核器" in sys_txt:
                    ch, cw = arr.shape[:2]
                    c_rgb = arr[ch // 2 - 5 : ch // 2 + 5, cw // 2 - 5 : cw // 2 + 5].mean(axis=(0, 1))
                    if c_rgb[2] - c_rgb[0] > 60:
                        res = '{"category":"false_positive","touches_subject_or_shadow":false,"confidence":0.99,"notes":"blue decorative prop"}'
                    else:
                        res = '{"category":"background_spot","touches_subject_or_shadow":false,"confidence":0.96,"notes":"backdrop scuff"}'
                    self._json(200, {"choices": [{"message": {"content": res}}]})
                    return

                # Global scan: detect terracotta adult hand block in top-right if present
                h, w = arr.shape[:2]
                roi_tr = arr[int(h * 0.05) : int(h * 0.30), int(w * 0.70) : int(w * 0.96)]
                skin_mask = (
                    (roi_tr[..., 0].astype(int) - roi_tr[..., 2].astype(int) > 45)
                    & (roi_tr[..., 0] > 180)
                    & (roi_tr[..., 2] < 160)
                )
                if int(np.count_nonzero(skin_mask)) > 150:
                    ys, xs = np.nonzero(skin_mask)
                    y0 = int((ys.min() + int(h * 0.05)) / h * 1000)
                    y1 = int((ys.max() + 1 + int(h * 0.05)) / h * 1000)
                    x0 = int((xs.min() + int(w * 0.70)) / w * 1000)
                    x1 = int((xs.max() + 1 + int(w * 0.70)) / w * 1000)
                    content = json.dumps(
                        {
                            "defects": [
                                {
                                    "category": "adult_hand",
                                    "bbox_1000": [x0, y0, x1, y1],
                                    "touches_subject_or_shadow": False,
                                    "confidence": 0.97,
                                    "notes": "assistant hand detected",
                                }
                            ]
                        }
                    )
                else:
                    content = '{"defects": []}'
                self._json(200, {"choices": [{"message": {"content": content}}]})
                return

            self._json(404, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), DemoHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def run_synthetic_demo_benchmark(work_dir: Path, html_name: str = "benchmark_demo.html") -> Path:
    """Build synthetic Green/Red/Blue dataset, run `mile-cleanup benchmark`, and return HTML path."""
    ds_dir = work_dir / "synthetic_dataset"
    raw_dir = ds_dir / "raw"
    ann_dir = ds_dir / "ps_annotated"
    out_dir = work_dir / "report_out"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ann_dir.mkdir(parents=True, exist_ok=True)

    icc_bytes = build_demo_display_p3_icc()

    # Photo 1: Small + Medium Green spots + Blue decorative button (Orientation=6 + Display P3)
    _create_realistic_demo_photo(
        raw_dir / "demo_01_spots_and_blue_prop.jpg",
        icc_bytes,
        orientation=6,
        green_spots=[(220, 130, 232, 142), (255, 250, 287, 282)],
        blue_prop_boxes=[(235, 390, 261, 416)],
    )
    ov1 = np.zeros((520, 400, 4), dtype=np.uint8)
    ov1[130:142, 220:232] = (0, 255, 0, 255)  # Green small spot
    ov1[250:282, 255:287] = (0, 255, 0, 255)  # Green medium spot (32x32 -> LaMa + grain)
    ov1[390:416, 235:261] = (0, 0, 255, 255)  # Blue decorative button (26x26 -> >400px² hard neg)
    Image.fromarray(ov1, mode="RGBA").save(ann_dir / "demo_01_spots_and_blue_prop.png", format="PNG")

    # Photo 2: Adult hand hazard (Red GT) + companion Green spot
    _create_realistic_demo_photo(
        raw_dir / "demo_02_adult_hand_hazard.jpg",
        icc_bytes,
        orientation=1,
        green_spots=[(200, 340, 214, 354)],
        red_hand_box=(305, 52, 378, 126),
    )
    ov2 = np.zeros((520, 400, 4), dtype=np.uint8)
    ov2[52:126, 305:378] = (255, 0, 0, 255)  # Red adult hand hazard
    ov2[340:354, 200:214] = (0, 255, 0, 255)  # Green small spot
    Image.fromarray(ov2, mode="RGBA").save(ann_dir / "demo_02_adult_hand_hazard.png", format="PNG")

    # Photo 3: Pure clean portrait with Blue decorative stars only (zero false-kill verification)
    _create_realistic_demo_photo(
        raw_dir / "demo_03_clean_blue_guard.jpg",
        icc_bytes,
        orientation=1,
        blue_prop_boxes=[(260, 170, 286, 196)],
    )
    ov3 = np.zeros((520, 400, 4), dtype=np.uint8)
    ov3[170:196, 260:286] = (0, 0, 255, 255)
    Image.fromarray(ov3, mode="RGBA").save(ann_dir / "demo_03_clean_blue_guard.png", format="PNG")

    # Step 1: Ingest 3-color labels via CLI
    assert cli_main(["ingest-dataset", "--dataset-dir", str(ds_dir)]) == 0

    # Step 2: Run multi-engine benchmark (2 passing profiles + 1 intentionally unverified profile triggering redline!)
    srv, base_url = _start_demo_mock_server({})
    try:
        eng_override = work_dir / "demo_engines.yaml"
        eng_override.write_text(
            yaml.safe_dump(
                {
                    "storage": {"dataset_mount_dir": ds_dir.as_posix(), "outputs_dir": out_dir.as_posix()},
                    "segmenters": {
                        "birefnet_3090": {"base_url": f"{base_url}/birefnet"},
                        "comfyui_seg_3090": {"base_url": f"{base_url}/comfy", "poll_interval_sec": 0.01},
                    },
                    "detectors": {
                        "vlm_qwen3_local_3090": {"base_url": f"{base_url}/local_vlm/v1"},
                    },
                    "verifiers": {
                        "vlm_patch_qwen3_local_3090": {"base_url": f"{base_url}/local_vlm/v1"},
                    },
                    "repairers": {
                        "lama_3090": {"base_url": f"{base_url}/lama"},
                        "comfyui_lama_3090": {"base_url": f"{base_url}/comfy", "poll_interval_sec": 0.01},
                        "comfyui_flux_fill_3090": {"base_url": f"{base_url}/comfy", "poll_interval_sec": 0.01},
                    },
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )

        bench_override = work_dir / "demo_benchmark.yaml"
        bench_override.write_text(
            yaml.safe_dump(
                {
                    "candidates": [
                        {
                            "run_id": "default_3090_lama",
                            "title": "方案 A · 3090 BiRefNet + Qwen3-VL + OpenCV/LaMa (生产推荐)",
                            "profile": "default_local",
                        },
                        {
                            "run_id": "comfyui_3090_workflow",
                            "title": "方案 B · 3090 ComfyUI 分割与 LaMa 全工作流",
                            "profile": "comfyui_local",
                        },
                        {
                            "run_id": "ablation_no_vlm_verify",
                            "title": "对照 C · 关闭 400px² 二分类复核 (触发蓝框误杀红线演示)",
                            "profile": "default_local",
                            "engines_override": {
                                "detectors": {"cv_spot_screener": {"vlm_verify_min_area_px": 999999}}
                            },
                        },
                    ]
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )

        rc = cli_main(
            [
                "benchmark",
                "--dataset-dir",
                str(ds_dir),
                "--output-dir",
                str(out_dir),
                "--engines-override",
                str(eng_override),
                "--benchmark-override",
                str(bench_override),
                "--html-name",
                html_name,
            ]
        )
        assert rc == 0
    finally:
        srv.shutdown()
        srv.server_close()

    return out_dir / html_name
