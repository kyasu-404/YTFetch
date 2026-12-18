"""Build the YTFetch waveform and download mark."""

from PIL import Image, ImageDraw
from pathlib import Path

src = Path(__file__).resolve().parents[1] / "src"
im = Image.new("RGBA", (512, 512))
draw = ImageDraw.Draw(im)
draw.rounded_rectangle((0, 0, 511, 511), 123, "#08786a")
for x, y, end in [(84, 207, 301), (170, 135, 359), (342, 135, 265), (428, 207, 265)]:
    draw.rounded_rectangle((x - 21, y, x + 21, end), 21, "#ffffff")
draw.rounded_rectangle((234, 78, 278, 401), 22, "#8effd7")
draw.line([(183, 344), (256, 416), (329, 344)], "#8effd7", width=43, joint="curve")
for x in [183, 329]:
    draw.ellipse((x - 21, 323, x + 21, 365), fill="#8effd7")
im.save(src / "app.ico", sizes=[(i, i) for i in [16, 24, 32, 48, 64, 128, 256]])
im.resize((34, 34), Image.Resampling.LANCZOS).save(src / "logo.png")
