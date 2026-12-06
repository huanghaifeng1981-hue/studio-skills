"""Portable Display P3 ICC synthesizer shared by demo generator and tests."""

from __future__ import annotations

import struct
from pathlib import Path


def _s15fixed16(val: float) -> bytes:
    return struct.pack(">i", int(round(val * 65536.0)))


def _xyz_tag(x: float, y: float, z: float) -> bytes:
    return b"XYZ " + b"\x00\x00\x00\x00" + _s15fixed16(x) + _s15fixed16(y) + _s15fixed16(z)


def _curv_gamma_tag(gamma: float) -> bytes:
    u8f8 = int(round(gamma * 256.0))
    return b"curv" + b"\x00\x00\x00\x00" + struct.pack(">I", 1) + struct.pack(">H", u8f8) + b"\x00\x00"


def _desc_tag(ascii_name: str) -> bytes:
    raw = ascii_name.encode("ascii") + b"\x00"
    body = b"desc" + b"\x00\x00\x00\x00" + struct.pack(">I", len(raw)) + raw
    return body + b"\x00" * 78


def _text_tag(text: str) -> bytes:
    return b"text" + b"\x00\x00\x00\x00" + text.encode("ascii") + b"\x00"


def build_demo_display_p3_icc() -> bytes:
    """Load system Display P3.icc on macOS if present, otherwise synthesize standard ICC v2.4 Display P3."""
    macos_p3 = Path("/System/Library/ColorSync/Profiles/Display P3.icc")
    if macos_p3.is_file():
        return macos_p3.read_bytes()

    tags = [
        (b"desc", _desc_tag("Display P3")),
        (b"cprt", _text_tag("Copyright Mile Studio")),
        (b"wtpt", _xyz_tag(0.95045, 1.00000, 1.08905)),
        (b"rXYZ", _xyz_tag(0.51512, 0.24120, -0.00105)),
        (b"gXYZ", _xyz_tag(0.29198, 0.69225, 0.04189)),
        (b"bXYZ", _xyz_tag(0.15710, 0.06657, 0.78407)),
        (b"rTRC", _curv_gamma_tag(2.2)),
        (b"gTRC", _curv_gamma_tag(2.2)),
        (b"bTRC", _curv_gamma_tag(2.2)),
    ]
    offset = 128 + 4 + len(tags) * 12
    directory = bytearray(struct.pack(">I", len(tags)))
    blob = bytearray()
    for sig, payload in tags:
        pad_len = (len(payload) + 3) & ~3
        directory.extend(sig)
        directory.extend(struct.pack(">II", offset, len(payload)))
        blob.extend(payload + b"\x00" * (pad_len - len(payload)))
        offset += pad_len

    header = bytearray(128)
    struct.pack_into(">I", header, 0, offset)
    header[4:8] = b"appl"
    struct.pack_into(">I", header, 8, 0x02400000)
    header[12:16] = b"mntr"
    header[16:20] = b"RGB "
    header[20:24] = b"XYZ "
    struct.pack_into(">6H", header, 24, 2026, 12, 5, 0, 0, 0)
    header[36:40] = b"acsp"
    header[40:44] = b"APPL"
    header[68:80] = _s15fixed16(0.9642) + _s15fixed16(1.0000) + _s15fixed16(0.8249)
    header[80:84] = b"mile"
    return bytes(header) + bytes(directory) + bytes(blob)
