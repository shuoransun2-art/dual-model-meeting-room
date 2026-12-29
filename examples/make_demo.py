"""Generate synthetic meeting attachments without accounts or network access."""

import argparse
import csv
from pathlib import Path

from PIL import Image, ImageDraw


def make_demo(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    labels = {1: "首标记", 580_000: "中标记", 1_160_000: "尾标记"}
    image = Image.new("RGB", (480, 320), "#faf8f5")
    draw = ImageDraw.Draw(image)
    draw.ellipse((48, 42, 158, 152), fill="#e23c42")
    draw.polygon(((360, 168), (294, 278), (426, 278)), fill="#2558b8")
    with (output / "shapes.png").open("xb") as stream:
        image.save(stream, format="PNG")
    with (output / "large-demo.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("record", "label", "value", "padding"))
        for row in range(1, 1_160_001):
            value = row % 1009
            writer.writerow((row, labels.get(row, "synthetic"), value, "x" * 84))
            if row in labels:
                print(f"{labels[row]}  CSV 第 {row + 1} 行  value={value}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/demo"))
    make_demo(parser.parse_args().output)
