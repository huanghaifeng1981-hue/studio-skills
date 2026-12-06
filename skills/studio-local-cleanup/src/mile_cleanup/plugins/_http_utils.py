"""Shared Pillow in-memory codecs and bounded-retry HTTP helper for plugins.

Strictly avoids cv2.imread / cv2.imwrite / cv2.imdecode / cv2.imencode (Redline #1).
"""

from __future__ import annotations

import base64
import time
from io import BytesIO
from typing import Any

import httpx
import numpy as np
from PIL import Image

from mile_cleanup.plugins.base import PluginExecutionError

TRANSIENT_HTTP_STATUS = {502, 503, 504}


def encode_rgb_to_png_bytes(rgb: np.ndarray) -> bytes:
    buf = BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def encode_gray_to_png_bytes(gray_u8: np.ndarray) -> bytes:
    buf = BytesIO()
    Image.fromarray(gray_u8, mode="L").save(buf, format="PNG")
    return buf.getvalue()


def encode_rgb_to_jpeg_data_url(rgb: np.ndarray, quality: int = 92) -> str:
    buf = BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=quality, subsampling=0)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def decode_image_bytes_to_gray(raw_bytes: bytes, *, plugin_id: str) -> np.ndarray:
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            return np.asarray(img.convert("L"), dtype=np.uint8).copy()
    except Exception as exc:
        raise PluginExecutionError(f"Plugin '{plugin_id}' failed to decode mask image bytes: {exc}") from exc


def decode_image_bytes_to_rgb(raw_bytes: bytes, *, plugin_id: str) -> np.ndarray:
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            return np.asarray(img.convert("RGB"), dtype=np.uint8).copy()
    except Exception as exc:
        raise PluginExecutionError(f"Plugin '{plugin_id}' failed to decode RGB image bytes: {exc}") from exc


def resize_rgb_max_edge(rgb: np.ndarray, max_edge: int) -> np.ndarray:
    h, w = rgb.shape[:2]
    longest = max(h, w)
    if longest <= max_edge:
        return rgb.copy()
    scale = max_edge / float(longest)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    pil_resized = Image.fromarray(rgb, mode="RGB").resize((new_w, new_h), Image.Resampling.LANCZOS)
    return np.asarray(pil_resized, dtype=np.uint8).copy()


def resize_mask_to_hw(mask_u8: np.ndarray, target_hw: tuple[int, int]) -> np.ndarray:
    th, tw = target_hw
    if mask_u8.shape == (th, tw):
        return mask_u8 >= 128
    pil_m = Image.fromarray(mask_u8, mode="L").resize((tw, th), Image.Resampling.BILINEAR)
    return np.asarray(pil_m, dtype=np.uint8) >= 128


def http_request_bounded(
    method: str,
    url: str,
    *,
    plugin_id: str,
    timeout_sec: float,
    max_retries: int = 1,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    """Execute HTTP request with strict timeout and bounded retries on transient errors only."""
    if max_retries < 0 or max_retries > 2:
        max_retries = min(max(max_retries, 0), 2)

    timeout = httpx.Timeout(timeout_sec)
    last_exc: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                resp = client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                    data=data,
                    files=files,
                    params=params,
                )
            if resp.status_code in TRANSIENT_HTTP_STATUS and attempt < max_retries:
                time.sleep(0.05 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                snippet = resp.text[:240]
                raise PluginExecutionError(
                    f"Plugin '{plugin_id}' HTTP {resp.status_code} from {url}: {snippet}"
                )
            return resp
        except httpx.TimeoutException as exc:
            # Never retry full timeouts blindly; fail deterministically into ERROR state.
            raise PluginExecutionError(
                f"Plugin '{plugin_id}' timed out after {timeout_sec}s calling {url}: {exc}"
            ) from exc
        except PluginExecutionError:
            raise
        except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise PluginExecutionError(
                f"Plugin '{plugin_id}' connection failed after {attempt + 1} attempt(s) to {url}: {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            raise PluginExecutionError(f"Plugin '{plugin_id}' HTTP error calling {url}: {exc}") from exc

    raise PluginExecutionError(f"Plugin '{plugin_id}' failed calling {url}: {last_exc}")
