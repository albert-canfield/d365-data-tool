"""Render the app icon with the standard library only and write PNG, ICO and ICNS files.

    python packaging/make_icons.py            # writes packaging/icons/

The drawing uses signed distance functions, so every size is rendered directly with
anti-aliased edges (no resampling library needed).
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent / "icons"
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICNS_TYPES = (  # (OSType, pixel size)
    (b"icp4", 16),
    (b"icp5", 32),
    (b"icp6", 64),
    (b"ic07", 128),
    (b"ic08", 256),
    (b"ic09", 512),
    (b"ic10", 1024),
    (b"ic11", 32),
    (b"ic12", 64),
    (b"ic13", 256),
    (b"ic14", 512),
)

TOP = (47, 111, 237)
BOTTOM = (24, 58, 158)
WHITE = (255, 255, 255)
CAP = (205, 221, 255)
BAND = (41, 92, 205)


def _png(width: int, height: int, rgba: bytearray) -> bytes:
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw += rgba[y * stride : (y + 1) * stride]

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def _cover(d: float, px: float) -> float:
    """Coverage of a pixel whose centre is `d` (in icon units) from an edge; px = one pixel."""
    return min(1.0, max(0.0, 0.5 - d / px))


def _rounded_rect(x: float, y: float, cx: float, cy: float, hw: float, hh: float, r: float):
    qx = abs(x - cx) - hw + r
    qy = abs(y - cy) - hh + r
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def _ellipse(x: float, y: float, cx: float, cy: float, rx: float, ry: float) -> float:
    """First-order distance estimate: (k - 1) / |grad k|, accurate near the outline."""
    u, v = (x - cx) / rx, (y - cy) / ry
    k = math.hypot(u, v)
    if k == 0:
        return -min(rx, ry)
    g = math.hypot(u / rx, v / ry) / k
    return (k - 1.0) / g


def _lower_arc(x: float, y: float, cx: float, cy: float, rx: float, ry: float, w: float) -> float:
    """Distance to a stroke along the lower half of an ellipse (the visible band edge)."""
    if y < cy + ry * 0.35 or abs(x - cx) > rx:
        return 1.0
    return abs(_ellipse(x, y, cx, cy, rx, ry)) - w / 2


def _blend(dst: list[float], color: tuple[int, int, int], a: float) -> None:
    if a <= 0:
        return
    for i in range(3):
        dst[i] = dst[i] * (1 - a) + color[i] * a
    dst[3] = dst[3] * (1 - a) + 255 * a


def render(size: int) -> bytes:
    px = 1.0 / size
    margin = 0.0 if size <= 64 else 0.08  # small sizes use the full square to stay legible
    half = 0.5 - margin
    radius = half * 0.45
    cx, rx, ry = 0.5, 0.24, 0.075
    top, bottom = 0.30, 0.68
    out = bytearray(size * size * 4)
    for j in range(size):
        y = (j + 0.5) * px
        t = min(1.0, max(0.0, (y - margin) / (2 * half)))
        bg = tuple(int(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
        for i in range(size):
            x = (i + 0.5) * px
            pix = [0.0, 0.0, 0.0, 0.0]
            a = _cover(_rounded_rect(x, y, 0.5, 0.5, half, half, radius), px)
            if a <= 0:
                continue
            _blend(pix, bg, a)
            body = min(
                _rounded_rect(x, y, cx, (top + bottom) / 2, rx, (bottom - top) / 2, 0.0),
                _ellipse(x, y, cx, bottom, rx, ry),
            )
            _blend(pix, WHITE, _cover(body, px) * a)
            for band_y in (top + (bottom - top) / 3, top + 2 * (bottom - top) / 3):
                d = _lower_arc(x, y, cx, band_y, rx, ry, 0.022)
                _blend(pix, BAND, _cover(d, px) * _cover(body, px) * a)
            _blend(pix, CAP, _cover(_ellipse(x, y, cx, top, rx, ry), px) * a)
            ring = abs(_ellipse(x, y, cx, top, rx, ry)) - 0.011
            _blend(pix, WHITE, _cover(ring, px) * a)
            k = (j * size + i) * 4
            out[k : k + 4] = bytes(int(round(min(255.0, max(0.0, v)))) for v in pix)
    return _png(size, size, out)


def ico(pngs: dict[int, bytes]) -> bytes:
    sizes = sorted(s for s in pngs if s in ICO_SIZES)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries, blobs = b"", b""
    for s in sizes:
        data = pngs[s]
        dim = 0 if s >= 256 else s
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return header + entries + blobs


def icns(pngs: dict[int, bytes]) -> bytes:
    body = b""
    for kind, s in ICNS_TYPES:
        data = pngs[s]
        body += kind + struct.pack(">I", 8 + len(data)) + data
    return b"icns" + struct.pack(">I", 8 + len(body)) + body


def icns_with_iconutil(pngs: dict[int, bytes], target: Path) -> bool:
    tool = shutil.which("iconutil")
    if not tool:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "d365.iconset"
        iconset.mkdir()
        for base in (16, 32, 128, 256, 512):
            (iconset / f"icon_{base}x{base}.png").write_bytes(pngs[base])
            (iconset / f"icon_{base}x{base}@2x.png").write_bytes(pngs[base * 2])
        got = subprocess.run(
            [tool, "-c", "icns", str(iconset), "-o", str(target)], capture_output=True
        )
        return got.returncode == 0


def main(out: Path = OUT) -> None:
    out.mkdir(parents=True, exist_ok=True)
    sizes = sorted({*ICO_SIZES, *(s for _, s in ICNS_TYPES)})
    pngs = {}
    for s in sizes:
        pngs[s] = render(s)
        print(f"rendered {s}x{s}", file=sys.stderr)
    (out / "d365.png").write_bytes(pngs[1024])
    (out / "d365-256.png").write_bytes(pngs[256])
    (out / "d365.ico").write_bytes(ico(pngs))
    target = out / "d365.icns"
    if not icns_with_iconutil(pngs, target):
        target.write_bytes(icns(pngs))
    print(f"wrote icons to {out}", file=sys.stderr)


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT)
