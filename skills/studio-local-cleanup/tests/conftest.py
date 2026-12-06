"""Shared pytest fixtures dynamically synthesizing Display P3 ICC + EXIF Orientation=6 JPEGs."""

from __future__ import annotations

import struct
import zlib
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms

EXIF_ORIENTATION_TAG = 0x0112
EXIF_MAKE_TAG = 0x010F
EXIF_MODEL_TAG = 0x0110


def _s15fixed16(val: float) -> bytes:
    return struct.pack(">i", int(round(val * 65536.0)))


def _build_xyz_tag(x: float, y: float, z: float) -> bytes:
    return b"XYZ " + b"\x00\x00\x00\x00" + _s15fixed16(x) + _s15fixed16(y) + _s15fixed16(z)


def _build_curv_gamma_tag(gamma: float) -> bytes:
    # ICC 'curv' tag with count=1 encodes gamma as u8Fixed8Number
    u8f8 = int(round(gamma * 256.0))
    return b"curv" + b"\x00\x00\x00\x00" + struct.pack(">I", 1) + struct.pack(">H", u8f8) + b"\x00\x00"


def _build_desc_tag(ascii_name: str) -> bytes:
    raw = ascii_name.encode("ascii") + b"\x00"
    # ICC v2 'desc' type: sig(4) + reserved(4) + ascii_len(4) + ascii_bytes + unicode(8) + scriptcode(70)
    body = b"desc" + b"\x00\x00\x00\x00" + struct.pack(">I", len(raw)) + raw
    body += b"\x00" * (4 + 4 + 2 + 1 + 67)
    return body


def _build_text_tag(text: str) -> bytes:
    return b"text" + b"\x00\x00\x00\x00" + text.encode("ascii") + b"\x00"


def synthesize_portable_display_p3_icc() -> bytes:
    """Build a valid ICC v2.4 Display P3 profile from scratch as a cross-platform fallback."""
    tags: list[tuple[bytes, bytes]] = [
        (b"desc", _build_desc_tag("Display P3")),
        (b"cprt", _build_text_tag("Copyright Mile Studio Test Profile")),
        (b"wtpt", _build_xyz_tag(0.95045, 1.00000, 1.08905)),  # D50 PCS white point
        # Bradford-adapted Display P3 primaries to D50 PCS
        (b"rXYZ", _build_xyz_tag(0.51512, 0.24120, -0.00105)),
        (b"gXYZ", _build_xyz_tag(0.29198, 0.69225, 0.04189)),
        (b"bXYZ", _build_xyz_tag(0.15710, 0.06657, 0.78407)),
        (b"rTRC", _build_curv_gamma_tag(2.2)),
        (b"gTRC", _build_curv_gamma_tag(2.2)),
        (b"bTRC", _build_curv_gamma_tag(2.2)),
    ]

    tag_count = len(tags)
    offset = 128 + 4 + tag_count * 12
    directory = bytearray(struct.pack(">I", tag_count))
    data_blob = bytearray()

    for sig, payload in tags:
        padded_len = (len(payload) + 3) & ~3
        padded = payload + b"\x00" * (padded_len - len(payload))
        directory.extend(sig)
        directory.extend(struct.pack(">II", offset, len(payload)))
        data_blob.extend(padded)
        offset += padded_len

    total_size = offset
    header = bytearray(128)
    struct.pack_into(">I", header, 0, total_size)
    header[4:8] = b"appl"
    struct.pack_into(">I", header, 8, 0x02400000)  # ICC v2.4
    header[12:16] = b"mntr"
    header[16:20] = b"RGB "
    header[20:24] = b"XYZ "
    struct.pack_into(">6H", header, 24, 2026, 12, 5, 0, 0, 0)
    header[36:40] = b"acsp"
    header[40:44] = b"APPL"
    # PCS Illuminant D50 at bytes 68..80
    header[68:80] = _s15fixed16(0.9642) + _s15fixed16(1.0000) + _s15fixed16(0.8249)
    header[80:84] = b"mile"
    # Profile ID checksum hint
    _ = zlib.crc32(bytes(directory) + bytes(data_blob))

    return bytes(header) + bytes(directory) + bytes(data_blob)


def load_or_build_display_p3_icc() -> bytes:
    """Load macOS native ColorSync Display P3.icc if available, otherwise build portable ICC."""
    macos_p3 = Path("/System/Library/ColorSync/Profiles/Display P3.icc")
    if macos_p3.is_file():
        icc_bytes = macos_p3.read_bytes()
    else:
        icc_bytes = synthesize_portable_display_p3_icc()

    # Self-verify with Pillow ImageCms so broken ICC bytes can never enter tests
    prof = ImageCms.ImageCmsProfile(BytesIO(icc_bytes))
    desc = ImageCms.getProfileDescription(prof).strip()
    assert "Display P3" in desc, f"Expected Display P3 profile description, got: {desc!r}"
    return icc_bytes


@pytest.fixture(scope="session")
def display_p3_icc_bytes() -> bytes:
    return load_or_build_display_p3_icc()


@pytest.fixture()
def p3_orientation6_sample(tmp_path: Path, display_p3_icc_bytes: bytes) -> dict[str, object]:
    """Synthesize an asymmetric portrait image stored raw as landscape with EXIF Orientation=6.

    Target upright geometry: H=480, W=360
      - Top-Left [20:70, 20:70]: bright RED (235, 30, 30)
      - Top-Right [20:70, 290:340]: bright GREEN (30, 220, 45)
      - Bottom-Left [410:460, 20:70]: bright BLUE (35, 75, 235)
      - Background: warm studio backdrop (210, 206, 200) + realistic sensor grain (std ~ 4.0)
      - Isolated background dark spot at [236:248, 174:186] (12x12)
      - Medium background dark spot at [310:350, 210:250] (40x40)
    """
    upright_h, upright_w = 480, 360
    rng = np.random.default_rng(20261205)

    base = np.empty((upright_h, upright_w, 3), dtype=np.float32)
    base[..., 0] = 210.0
    base[..., 1] = 206.0
    base[..., 2] = 200.0
    grain = rng.normal(loc=0.0, scale=4.0, size=(upright_h, upright_w, 3)).astype(np.float32)
    upright_rgb = np.clip(np.rint(base + grain), 0, 255).astype(np.uint8)

    # Asymmetric quadrant markers to prove exact single transpose without double rotation
    upright_rgb[20:70, 20:70] = (235, 30, 30)  # Top-Left: Red
    upright_rgb[20:70, 290:340] = (30, 220, 45)  # Top-Right: Green
    upright_rgb[410:460, 20:70] = (35, 75, 235)  # Bottom-Left: Blue

    # Seed two synthetic background spots
    upright_rgb[236:248, 174:186] = (38, 36, 35)  # 12x12 small spot
    upright_rgb[310:350, 210:250] = (42, 40, 38)  # 40x40 medium spot

    # Orientation=6 means stored sensor image needs 90° CW rotation to become upright;
    # so raw stored pixels are rotated 90° CCW relative to upright -> size (W=480, H=360).
    upright_pil = Image.fromarray(upright_rgb, mode="RGB")
    raw_stored_pil = upright_pil.transpose(Image.Transpose.ROTATE_90)
    assert raw_stored_pil.size == (480, 360)  # (width=480, height=360) before transpose

    exif = Image.Exif()
    exif[EXIF_ORIENTATION_TAG] = 6
    exif[EXIF_MAKE_TAG] = "Phase One"
    exif[EXIF_MODEL_TAG] = "IQ4 150MP"
    exif_sub_ifd = exif.get_ifd(0x8769)
    exif_sub_ifd[0x8827] = 50  # ISOSpeedRatings = 50
    exif_sub_ifd[0x9003] = "2026:12:05 17:30:00"  # DateTimeOriginal

    src_jpg = tmp_path / "c1_handoff_p3_orient6.jpg"
    raw_stored_pil.save(
        src_jpg,
        format="JPEG",
        quality=98,
        subsampling=0,
        icc_profile=display_p3_icc_bytes,
        exif=exif.tobytes(),
    )

    return {
        "src_path": src_jpg,
        "icc_bytes": display_p3_icc_bytes,
        "upright_shape": (upright_h, upright_w, 3),
        "small_spot_bbox": (174, 236, 186, 248),
        "medium_spot_bbox": (210, 310, 250, 350),
    }
