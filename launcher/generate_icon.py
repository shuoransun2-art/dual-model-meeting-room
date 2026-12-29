"""Generate a clean macOS .icns icon using Warm Ivory, Cobalt Blue, and Violet."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw


def draw_icon(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(size * 0.08)
    radius = int(size * 0.22)

    # Warm ivory macOS squircle card
    d.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(250, 248, 245, 255),
        outline=(212, 207, 196, 255),
        width=max(2, size // 64),
    )

    # Left Cobalt Blue dialog shape (GPT)
    r1 = int(size * 0.21)
    cx1, cy1 = int(size * 0.37), int(size * 0.48)
    d.ellipse([cx1 - r1, cy1 - r1, cx1 + r1, cy1 + r1], fill=(37, 88, 184, 235))

    # Right Violet dialog shape (Gemini) overlapping cleanly
    r2 = int(size * 0.21)
    cx2, cy2 = int(size * 0.63), int(size * 0.52)
    d.ellipse([cx2 - r2, cy2 - r2, cx2 + r2, cy2 + r2], fill=(109, 66, 199, 225))

    # Subtle warm ivory center bridge dot
    r3 = int(size * 0.065)
    cx3, cy3 = int(size * 0.50), int(size * 0.50)
    d.ellipse([cx3 - r3, cy3 - r3, cx3 + r3, cy3 + r3], fill=(250, 248, 245, 240))
    return img


def build_icns(output_icns: Path) -> None:
    output_icns.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "AppIcon.iconset"
        iconset.mkdir()
        sizes = [16, 32, 64, 128, 256, 512]
        for s in sizes:
            draw_icon(s).save(iconset / f"icon_{s}x{s}.png")
            draw_icon(s * 2).save(iconset / f"icon_{s}x{s}@2x.png")
        res = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(output_icns)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"iconutil failed: {res.stderr}")


if __name__ == "__main__":
    dst = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("AppIcon.icns")
    build_icns(dst)
    print(f"Generated icon: {dst}")
