"""Pixel-exact drawing with one-bit glyph masks; no gray antialiasing pixels."""
from functools import lru_cache
import math
from PIL import Image, ImageDraw, ImageFont


class LayoutError(ValueError):
    pass


@lru_cache(maxsize=128)
def font(path, size):
    return ImageFont.truetype(path, size)


def cjk(character):
    code = ord(character)
    return (0x2E80 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFFEF or 0x20000 <= code <= 0x2FA1F)


def text_runs(text, config, bold):
    runs = []
    for char in text:
        path = config.font_path(latin=not cjk(char), bold=bold)
        if runs and runs[-1][1] == path:
            runs[-1] = (runs[-1][0] + char, path)
        else:
            runs.append((char, path))
    return runs


class Painter:
    def __init__(self, config):
        self.config = config
        self.image = Image.new("RGB", (config.width, config.height), config.white)
        self.draw = ImageDraw.Draw(self.image)
        self.text_bounds = []

    def rectangle(self, box, *, fill=None, outline=None):
        x0, y0, x1, y1 = map(int, box)
        self.draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=fill, outline=outline,
                            width=self.config.unit(1))

    def line(self, start, end, fill=None):
        self.draw.line((*start, *end), fill=fill or self.config.black, width=self.config.unit(1))

    def measure(self, text, *, size, bold=False):
        """Exact same mixed-font ink metrics as text(), without drawing or shrinking."""
        pixels = self.config.unit(self.config.font_sizes[size] if isinstance(size, str) else size)
        cursor, bounds = 0, []
        for run, path in text_runs(str(text), self.config, bold):
            selected = font(path, pixels)
            left, top, right, bottom = selected.getbbox(run, anchor="ls")
            bounds.append((cursor + left, top, cursor + right, bottom))
            cursor += selected.getlength(run)
        if not bounds:
            return 0, 0
        return (math.ceil(max(b[2] for b in bounds)) - math.floor(min(b[0] for b in bounds)),
                max(b[3] for b in bounds) - min(b[1] for b in bounds))

    def text(self, text, box, *, size="label", color=None, align="left", latin=False, bold=False, raster_safe=False):
        text = str(text)
        x0, y0, x1, y1 = map(int, box)
        if not (0 <= x0 < x1 <= self.image.width and 0 <= y0 < y1 <= self.image.height):
            raise LayoutError(f"Invalid text box for {text!r}: {box}")
        # Split mixed strings by script so digits/English never use a CJK face.
        runs = text_runs(text, self.config, bold)
        requested = self.config.unit(self.config.font_sizes[size] if isinstance(size, str) else size)
        for pixels in range(requested, self.config.unit(self.config.min_font_size) - 1, -1):
            cursor, glyphs = 0, []
            for run, path in runs:
                selected = font(path, pixels)
                left, top, right, bottom = selected.getbbox(run, anchor="ls")
                glyphs.append((run, selected, cursor, left, top, right, bottom))
                cursor += selected.getlength(run)
            left = math.floor(min((g[2] + g[3] for g in glyphs), default=0))
            top = min((g[4] for g in glyphs), default=0)
            right = math.ceil(max((g[2] + g[5] for g in glyphs), default=0))
            bottom = max((g[6] for g in glyphs), default=0)
            width, height = right - left, bottom - top
            mask = None
            if raster_safe:
                # Monochrome hinting can extend past getbbox() (Arial DeepSeek's k).
                # Measure the actual mask before fitting; preserve the chosen face.
                mask = Image.new("1", (width + pixels, height + pixels))
                drawing = ImageDraw.Draw(mask)
                for run, selected, cursor, *_ in glyphs:
                    drawing.text((cursor - left, -top), run, font=selected, fill=1, anchor="ls")
                ink = mask.getbbox()
                if ink:
                    width, height = max(width, ink[2]), max(height, ink[3])
            if width <= x1 - x0 and height <= y1 - y0:
                break
        else:
            raise LayoutError(f"Text cannot fit: {text!r}, box={box}")
        x = {"left": x0, "center": x0 + (x1 - x0 - width) // 2, "right": x1 - width}[align]
        y = y0 + (y1 - y0 - height) // 2
        if width and height:
            if mask is None:
                mask = Image.new("1", (width, height))
                drawing = ImageDraw.Draw(mask)
                for run, selected, cursor, *_ in glyphs:
                    drawing.text((cursor - left, -top), run, font=selected, fill=1, anchor="ls")
            else:
                mask = mask.crop((0, 0, width, height))
            self.image.paste(color or self.config.black, (x, y, x + width, y + height), mask)
        self.text_bounds.append({"text": text, "box": list(box), "ink": [x, y, x + width, y + height],
                                 "font_size": pixels, "font_runs": [{"text": run, "font": path} for run, path in runs]})
