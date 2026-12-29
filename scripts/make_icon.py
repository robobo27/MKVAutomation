"""Generate multi-resolution Windows .ico file for MKVAutomation."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]


def build_base_icon(size: int = 256) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    s = size / 64.0

    draw.rounded_rectangle(
        [2 * s, 2 * s, 61 * s, 61 * s],
        radius=int(14 * s),
        fill=(30, 36, 56, 255),
        outline=(99, 102, 241, 255),
        width=max(2, int(2 * s)),
    )
    draw.ellipse(
        [12 * s, 12 * s, 51 * s, 51 * s],
        fill=(129, 140, 248, 255),
        outline=(224, 231, 255, 255),
        width=max(2, int(2 * s)),
    )
    draw.ellipse(
        [24 * s, 24 * s, 39 * s, 39 * s],
        fill=(30, 36, 56, 255),
        outline=(199, 210, 254, 255),
        width=max(2, int(2 * s)),
    )
    draw.ellipse([29 * s, 29 * s, 34 * s, 34 * s], fill=(15, 18, 24, 255))
    return img


def main() -> None:
    out_path = REPO_ROOT / "assets" / "mkvautomation.ico"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = build_base_icon(256)
    img.save(
        out_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated icon: {out_path}")


if __name__ == "__main__":
    main()
