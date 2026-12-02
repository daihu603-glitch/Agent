"""Reproducible supersampled geometric A icon, drawn locally with Pillow."""
from pathlib import Path
from PIL import Image, ImageDraw


def build():
    size = 1024
    image = Image.new("RGBA", (size, size))
    mask = Image.new("L", image.size)
    ImageDraw.Draw(mask).rounded_rectangle((32, 32, 992, 992), radius=220, fill=255)
    draw = ImageDraw.Draw(image)
    for y in range(size):
        t = y / size
        draw.line((0, y, size, y), fill=(int(24 + 20*t), int(40 + 20*t), int(76 + 35*t), 255))
    image.putalpha(mask)
    draw = ImageDraw.Draw(image)
    draw.polygon([(220, 792), (446, 252), (568, 252), (355, 792)], fill="#eef6ff")
    draw.polygon([(568, 252), (804, 792), (658, 792), (500, 418)], fill="#90c8ff")
    draw.polygon([(397, 612), (619, 612), (672, 732), (345, 732)], fill="#ad9cff")
    draw.rounded_rectangle((710, 230, 794, 314), radius=24, fill="#b5efda")
    image = image.resize((256, 256), Image.Resampling.LANCZOS)
    folder = Path(__file__).resolve().parent
    image.save(folder / "agent.png")
    image.save(folder / "agent.ico", sizes=[(16,16), (24,24), (32,32), (48,48), (64,64), (128,128), (256,256)])


if __name__ == "__main__":
    build()
