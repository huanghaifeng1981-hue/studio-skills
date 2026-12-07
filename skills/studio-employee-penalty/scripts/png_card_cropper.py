#!/usr/bin/env python3
"""零依赖纯 Python PNG 读写与飞书多维表格看板卡片精准裁切工具。

支持 8-bit RGB (color_type=2) 与 RGBA (color_type=6) 标准非交错 PNG（覆盖 Chrome CDP
Page.captureScreenshot 输出格式），内置尺寸上限、CRC32 与 IEND 完整性校验。
通过检测看板浅色部门列与纯白卡片的像素边界，将指定部门列中的单张卡片连同顶部部门栏头
精准裁切/拼接为独立 PNG，并阻断列数异常或首屏截断残卡。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PNG_DIMENSION = 16384
MAX_PNG_PIXELS = 64_000_000


@dataclass
class PngImage:
    width: int
    height: int
    channels: int  # 3 (RGB) or 4 (RGBA)
    rows: List[bytearray]  # 每行长度 width * channels

    def get_rgb(self, x: int, y: int) -> Tuple[int, int, int]:
        row = self.rows[y]
        off = x * self.channels
        return row[off], row[off + 1], row[off + 2]

    def crop(self, x0: int, y0: int, x1: int, y1: int) -> "PngImage":
        x0 = max(0, min(self.width, x0))
        x1 = max(x0, min(self.width, x1))
        y0 = max(0, min(self.height, y0))
        y1 = max(y0, min(self.height, y1))
        c = self.channels
        cropped_rows = [
            bytearray(self.rows[y][x0 * c : x1 * c]) for y in range(y0, y1)
        ]
        return PngImage(width=x1 - x0, height=y1 - y0, channels=c, rows=cropped_rows)

    @staticmethod
    def vstack(images: Sequence["PngImage"]) -> "PngImage":
        if not images:
            raise ValueError("images 不能为空")
        width = images[0].width
        channels = images[0].channels
        rows: List[bytearray] = []
        for img in images:
            if img.width != width or img.channels != channels:
                raise ValueError("拼接图片宽度或通道数不一致")
            rows.extend(bytearray(r) for r in img.rows)
        return PngImage(width=width, height=len(rows), channels=channels, rows=rows)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def read_png(path: str | Path) -> PngImage:
    data = Path(path).read_bytes()
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise ValueError(f"不是有效的 PNG 文件: {path}")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    saw_ihdr = False
    saw_iend = False
    idat_chunks: List[bytes] = []

    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("PNG 数据块被截断")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 8 + length
        if chunk_end + 4 > len(data):
            raise ValueError(f"PNG 数据块 {chunk_type!r} 长度越界")
        chunk_data = data[pos + 8 : chunk_end]
        expected_crc = struct.unpack(">I", data[chunk_end : chunk_end + 4])[0]
        actual_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValueError(f"PNG 数据块 {chunk_type!r} CRC 校验失败")
        pos = chunk_end + 4

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("IHDR 长度无效")
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if width <= 0 or height <= 0:
                raise ValueError(f"PNG 尺寸无效: {width}x{height}")
            if width > MAX_PNG_DIMENSION or height > MAX_PNG_DIMENSION or width * height > MAX_PNG_PIXELS:
                raise ValueError(
                    f"PNG 尺寸超出安全上限 ({width}x{height}，最大 {MAX_PNG_DIMENSION} 且总像素 <= {MAX_PNG_PIXELS})"
                )
            if bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
                raise ValueError(
                    f"仅支持 8-bit 非交错 RGB/RGBA PNG，当前 bit_depth={bit_depth}, "
                    f"color_type={color_type}, interlace={interlace}"
                )
            saw_ihdr = True
        elif chunk_type == b"IDAT":
            if not saw_ihdr:
                raise ValueError("IDAT 出现在 IHDR 之前")
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            saw_iend = True
            break

    if not saw_ihdr or not saw_iend:
        raise ValueError("PNG 缺少 IHDR 或 IEND 结束标记")

    channels = 3 if color_type == 2 else 4
    stride = width * channels
    expected = height * (stride + 1)

    # 限制解压最大长度，避免压缩炸弹占用过多内存
    decompressor = zlib.decompressobj()
    raw = decompressor.decompress(b"".join(idat_chunks), expected + 1)
    if len(raw) > expected or decompressor.unconsumed_tail:
        raise ValueError("PNG 解压数据超出 IHDR 声明尺寸")
    raw += decompressor.flush()
    if len(raw) != expected:
        raise ValueError(f"PNG 解压长度不匹配: {len(raw)} != {expected}")

    rows: List[bytearray] = []
    prev_row = bytearray(stride)
    idx = 0
    for _ in range(height):
        flt = raw[idx]
        idx += 1
        cur = bytearray(raw[idx : idx + stride])
        idx += stride

        if flt == 0:
            pass
        elif flt == 1:  # Sub
            for i in range(channels, stride):
                cur[i] = (cur[i] + cur[i - channels]) & 0xFF
        elif flt == 2:  # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev_row[i]) & 0xFF
        elif flt == 3:  # Average
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                up = prev_row[i]
                cur[i] = (cur[i] + ((left + up) >> 1)) & 0xFF
        elif flt == 4:  # Paeth
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                up = prev_row[i]
                up_left = prev_row[i - channels] if i >= channels else 0
                cur[i] = (cur[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"不支持的 PNG 滤波类型: {flt}")

        rows.append(cur)
        prev_row = cur

    return PngImage(width=width, height=height, channels=channels, rows=rows)


def _make_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def write_png(img: PngImage, path: str | Path) -> Path:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    color_type = 2 if img.channels == 3 else 6
    ihdr = struct.pack(">IIBBBBB", img.width, img.height, 8, color_type, 0, 0, 0)

    raw_buf = bytearray()
    for row in img.rows:
        raw_buf.append(0)  # Filter None
        raw_buf.extend(row)
    compressed = zlib.compress(bytes(raw_buf), level=6)

    payload = (
        PNG_SIGNATURE
        + _make_chunk(b"IHDR", ihdr)
        + _make_chunk(b"IDAT", compressed)
        + _make_chunk(b"IEND", b"")
    )
    out_path.write_bytes(payload)
    return out_path


def _is_pure_white(r: int, g: int, b: int, threshold: int = 253) -> bool:
    return r >= threshold and g >= threshold and b >= threshold


def _is_kanban_tinted_bg(r: int, g: int, b: int) -> bool:
    """判断是否为浅色模式下飞书看板部门列的浅色背景（非纯白、高亮浅色）。"""
    if _is_pure_white(r, g, b, threshold=253):
        return False
    return min(r, g, b) >= 220 and max(r, g, b) >= 240


def _contiguous_spans(mask: Sequence[bool], min_len: int) -> List[Tuple[int, int]]:
    spans: List[Tuple[int, int]] = []
    start = None
    for i, flag in enumerate(mask):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= min_len:
                spans.append((start, i))
            start = None
    if start is not None and len(mask) - start >= min_len:
        spans.append((start, len(mask)))
    return spans


@dataclass
class KanbanColumnBox:
    x0: int
    x1: int
    y0: int
    y1: int
    cards: List[Tuple[int, int]]  # 每张卡片的 (card_y0, card_y1)


def detect_kanban_columns(
    img: PngImage,
    min_left_ratio: float = 0.22,
    top_scan_ratio: float = 0.14,
) -> List[KanbanColumnBox]:
    """在浅色模式飞书看板视图整页截图中检测所有可见部门列及其中的卡片纵坐标区间。"""
    w, h = img.width, img.height
    x_start = int(w * min_left_ratio)
    # 兼容高画布（如长截图或高分辨率屏），工具栏高度封顶 350px
    y_scan_top = min(int(h * top_scan_ratio), 350)
    y_scan_bottom = min(h, max(500, int(h * 0.45)))

    # 1. 找到看板列顶部横线：寻找横向出现浅色列块的起始 y
    header_y = None
    min_col_span = max(80, int(w * 0.08))
    for y in range(y_scan_top, y_scan_bottom):
        row_mask = [
            _is_kanban_tinted_bg(*img.get_rgb(x, y)) for x in range(x_start, w)
        ]
        spans = _contiguous_spans(row_mask, min_len=min_col_span)
        if spans:
            header_y = y
            break

    if header_y is None:
        raise RuntimeError(
            "未在截图中检测到浅色模式飞书看板部门列，请确认页面已加载到浅色模式看板视图"
        )

    # 2. 在 header_y..header_y+28 处确定所有可见列的 [x0, x1]
    col_mask = [False] * w
    for x in range(x_start, w):
        non_white = 0
        samples = 0
        for yy in range(header_y, min(h, header_y + 28), 3):
            samples += 1
            if not _is_pure_white(*img.get_rgb(x, yy), threshold=253):
                non_white += 1
        if samples > 0 and non_white / samples >= 0.5:
            col_mask[x] = True

    raw_col_spans = _contiguous_spans(col_mask, min_len=max(100, int(w * 0.09)))
    if not raw_col_spans:
        raise RuntimeError("未检测到有效的看板列横坐标区间")

    columns: List[KanbanColumnBox] = []
    for cx0, cx1 in raw_col_spans:
        col_w = cx1 - cx0
        cy0 = header_y
        while cy0 > max(0, header_y - 20):
            mid_x = (cx0 + cx1) // 2
            if _is_pure_white(*img.get_rgb(mid_x, cy0 - 1), threshold=253):
                break
            cy0 -= 1

        inner_x0 = cx0 + max(12, int(col_w * 0.08))
        inner_x1 = cx1 - max(12, int(col_w * 0.08))
        step_x = max(1, (inner_x1 - inner_x0) // 40)

        card_row_mask: List[bool] = []
        cy1 = cy0
        for y in range(cy0, h):
            edge_l = img.get_rgb(cx0 + 4, y)
            edge_r = img.get_rgb(cx1 - 5, y)
            if _is_pure_white(*edge_l, 253) and _is_pure_white(*edge_r, 253) and y > cy0 + 40:
                if y - cy1 > 8:
                    break
            else:
                cy1 = y

            white_cnt = 0
            total_cnt = 0
            for x in range(inner_x0, inner_x1, step_x):
                total_cnt += 1
                if _is_pure_white(*img.get_rgb(x, y), threshold=252):
                    white_cnt += 1
            card_row_mask.append(total_cnt > 0 and (white_cnt / total_cnt) >= 0.60)

        gap_row_mask: List[bool] = []
        for y in range(cy0, cy0 + len(card_row_mask)):
            bg_cnt = 0
            total_cnt = 0
            for x in range(inner_x0, inner_x1, step_x):
                total_cnt += 1
                if _is_kanban_tinted_bg(*img.get_rgb(x, y)):
                    bg_cnt += 1
            gap_row_mask.append(total_cnt > 0 and (bg_cnt / total_cnt) >= 0.85)

        cards: List[Tuple[int, int]] = []
        in_seg = False
        seg_start = 0
        min_card_h = max(60, int(col_w * 0.35))
        for idx, is_gap in enumerate(gap_row_mask):
            if not is_gap and not in_seg:
                in_seg = True
                seg_start = idx
            elif is_gap and in_seg:
                in_seg = False
                seg_len = idx - seg_start
                if seg_len >= min_card_h:
                    white_rows = sum(1 for k in range(seg_start, idx) if card_row_mask[k])
                    if white_rows / seg_len >= 0.45:
                        cards.append((cy0 + seg_start, cy0 + idx))
        if in_seg:
            seg_len = len(gap_row_mask) - seg_start
            if seg_len >= min_card_h:
                white_rows = sum(
                    1 for k in range(seg_start, len(gap_row_mask)) if card_row_mask[k]
                )
                if white_rows / seg_len >= 0.45:
                    cards.append((cy0 + seg_start, cy0 + len(gap_row_mask)))

        columns.append(KanbanColumnBox(x0=cx0, x1=cx1, y0=cy0, y1=cy1, cards=cards))

    return columns


def crop_kanban_card(
    img: PngImage,
    column_index: int,
    card_index: int = 0,
    outer_pad: int = 4,
    bottom_pad: int = 8,
    columns: Optional[Sequence[KanbanColumnBox]] = None,
    expected_column_count: Optional[int] = None,
    reject_truncated: bool = True,
) -> PngImage:
    """裁切指定部门列的第 card_index 张卡片，并始终保留顶部部门栏头。

    安全校验：
    - 若传入 expected_column_count 且检测到的列数不相等，直接报错防止隐藏列/滚动导致错位；
    - 若目标卡片底边紧贴整图底边（疑似首屏截断残卡），直接报错拒绝输出残卡；
    - 裁切边界严格限制在卡片框与相邻卡片缝隙内，不混入下一张卡片的像素。
    """
    cols = list(columns) if columns is not None else detect_kanban_columns(img)
    if expected_column_count is not None and len(cols) != expected_column_count:
        raise RuntimeError(
            f"检测到 {len(cols)} 个看板列，与配置预期 {expected_column_count} 列不一致"
            "（可能存在隐藏列、筛选或横向滚动），已阻断裁切以防错裁他人卡片"
        )
    if column_index < 0 or column_index >= len(cols):
        raise IndexError(f"column_index={column_index} 超出检测到的列数 {len(cols)}")

    col = cols[column_index]
    if card_index < 0 or card_index >= len(col.cards):
        raise IndexError(
            f"列 {column_index} 检测到 {len(col.cards)} 张卡片，无法截取第 {card_index} 张"
        )

    x0 = max(0, col.x0 - outer_pad)
    x1 = min(img.width, col.x1 + outer_pad)
    y0 = max(0, col.y0 - outer_pad)
    first_card_y0 = col.cards[0][0]
    target_y0, target_y1 = col.cards[card_index]

    if reject_truncated and target_y1 >= img.height - 6:
        raise RuntimeError(
            f"列 {column_index} 第 {card_index} 张卡片底边 ({target_y1}) 紧贴截图底边 ({img.height})，"
            "疑似被首屏截断为残卡，请滚动该列后再截图"
        )

    # 严格限制底边绝不越过下一张卡片顶边（哪怕缝隙只有 1px）
    if card_index + 1 < len(col.cards):
        next_y0 = col.cards[card_index + 1][0]
        safe_bottom = min(target_y1 + bottom_pad, next_y0)
    else:
        safe_bottom = min(img.height, target_y1 + bottom_pad)

    if card_index == 0:
        return img.crop(x0, y0, x1, safe_bottom)

    # 非第 1 张卡片：将顶部部门栏头与目标卡片垂直无缝拼接，严格不越过相邻卡片边界
    prev_y1 = col.cards[card_index - 1][1]
    header_bottom = max(y0 + 1, first_card_y0 - 1)
    header_part = img.crop(x0, y0, x1, header_bottom)

    card_top = max(prev_y1, target_y0 - 1)
    card_part = img.crop(x0, card_top, x1, safe_bottom)
    return PngImage.vstack([header_part, card_part])
