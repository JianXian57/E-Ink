"""Exact, lossless BWR bitplanes, following epdiy.cn processImageData(BWR).

Rows run top to bottom, pixels left to right, most significant bit first.
White=(1,1), black=(0,1), red=(0,0), ordered as BW then red plane.
No BLE, dashboard, collector, resizing or dithering dependencies.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path

from PIL import Image
from sender.common import ROOT, write_json
from sender.rle_codec import encode_chunks, decode

WIDTH, HEIGHT = 400, 300
WHITE, BLACK, RED = (255, 255, 255), (0, 0, 0), (255, 0, 0)
PALETTE = {WHITE, BLACK, RED}


@dataclass(frozen=True)
class EncodedImage:
    width: int
    height: int
    bw: bytes
    red: bytes
    source_sha256: str

    @property
    def size_bytes(self):
        return len(self.bw) + len(self.red)


def load_png(path):
    with Image.open(path) as source:
        if source.format != "PNG" or source.size != (WIDTH, HEIGHT):
            raise ValueError(f"Expected a {WIDTH}x{HEIGHT} PNG; no automatic resizing is allowed")
        if getattr(source, "n_frames", 1) != 1 or source.mode not in {"RGB", "RGBA", "P"}:
            raise ValueError("Expected a single-frame RGB/RGBA/palette PNG")
        rgba = source.convert("RGBA")
        if rgba.getextrema()[3] != (255, 255):
            raise ValueError("Transparent pixels are not allowed")
        image = rgba.convert("RGB")
        colors = image.getcolors(maxcolors=4)
        if colors is None or not {color for _, color in colors}.issubset(PALETTE):
            raise ValueError("PNG must contain only exact black, white and red pixels")
        return image


def encode_png(path):
    path = Path(path)
    image = load_png(path)
    row_bytes = (image.width + 7) // 8
    bw, red = bytearray(row_bytes * image.height), bytearray(row_bytes * image.height)
    pixels = image.load()
    for y in range(image.height):
        for x in range(image.width):
            value = pixels[x, y]
            offset, mask = y * row_bytes + x // 8, 1 << (7 - x % 8)
            if value == WHITE:
                bw[offset] |= mask
            if value != RED:
                red[offset] |= mask
    encoded = EncodedImage(image.width, image.height, bytes(bw), bytes(red),
                           hashlib.sha256(path.read_bytes()).hexdigest())
    if decode_image(encoded).tobytes() != image.tobytes():
        raise ValueError("Internal round-trip check failed")
    return encoded


def decode_image(encoded):
    row_bytes = (encoded.width + 7) // 8
    if len(encoded.bw) != row_bytes * encoded.height or len(encoded.red) != len(encoded.bw):
        raise ValueError("Invalid bitplane lengths")
    image = Image.new("RGB", (encoded.width, encoded.height), WHITE)
    pixels = image.load()
    for y in range(encoded.height):
        for x in range(encoded.width):
            offset, mask = y * row_bytes + x // 8, 1 << (7 - x % 8)
            pixels[x, y] = RED if not encoded.red[offset] & mask else (WHITE if encoded.bw[offset] & mask else BLACK)
    return image


def export_encoded(path, folder):
    encoded = encode_png(path)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bw.bin").write_bytes(encoded.bw)
    (folder / "red.bin").write_bytes(encoded.red)
    decode_image(encoded).save(folder / "roundtrip.png")
    compression = {}
    for name, plane in (("bw", encoded.bw), ("red", encoded.red)):
        chunks = encode_chunks(plane, limit=242)
        packed = b"".join(chunks)
        if decode(packed, maximum=len(plane)) != plane:
            raise ValueError("RLE stream round-trip mismatch")
        (folder / f"{name}.rle").write_bytes(packed)
        compression[name] = {"uncompressed_bytes": len(plane), "rle_bytes": len(packed),
                             "packets": len(chunks), "payload_limit": 242,
                             "stream_and_each_packet_roundtrip_identical": True}
    write_json(folder / "encoding.json", {
        "source_sha256": encoded.source_sha256, "size": [encoded.width, encoded.height],
        "encoding": "epdiy-bwr-two-planes-msb-row-major", "plane_order": ["bw", "red"],
        "plane_bytes": [len(encoded.bw), len(encoded.red)],
        "pixel_codes_bw_red": {"white": [1, 1], "black": [0, 1], "red": [0, 0]},
        "roundtrip_pixel_identical": True,
        "compression": compression,
    })
    return encoded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", nargs="?", default=ROOT / "output/dashboard.png")
    parser.add_argument("--output", default=ROOT / "output/ble_encoded")
    args = parser.parse_args()
    encoded = export_encoded(args.image, args.output)
    print(f"Encoded {encoded.width}x{encoded.height}: {len(encoded.bw)} + {len(encoded.red)} bytes; round-trip identical")


if __name__ == "__main__":
    main()
