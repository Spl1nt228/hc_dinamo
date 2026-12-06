import asyncio
import logging
import os
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from schedule import MONTH_DATES, Match

SIZE = (1080, 760)
INK = "#ecf7ff"
MUTED = "#a4c3e2"
LOG = logging.getLogger(__name__)


class PosterMaker:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.logos: dict[str, Image.Image] = {}

    async def logo(self, url: str) -> Image.Image | None:
        if not url or urlparse(url).hostname != "hcdinamo.by":
            return None
        if url in self.logos:
            return self.logos[url]

        original = re.sub(r"/\d+_\d+_\d+/", "/", url.replace("/resize_cache/", "/"))
        for candidate in dict.fromkeys((original, url)):
            try:
                response = await self.client.get(candidate, timeout=4)
                response.raise_for_status()
                with Image.open(BytesIO(response.content)) as image:
                    logo = image.convert("RGBA")
                self.logos[url] = logo.crop(logo.getbbox())
                return self.logos[url]
            except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
                continue
        LOG.info("Эмблема недоступна: %s", url)
        return None

    async def make(self, match: Match) -> bytes:
        logos = await asyncio.gather(self.logo(match.home_logo), self.logo(match.away_logo))
        return await asyncio.to_thread(draw_poster, match, *logos)


@lru_cache(maxsize=64)
def font(size: int) -> ImageFont.FreeTypeFont:
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    path = windows / "segoeuib.ttf"
    if not path.is_file():
        path = Path(__file__).resolve().parent / "fonts" / "DejaVuSans-Bold.ttf"
    return ImageFont.truetype(str(path), size)


def fitted_text(draw, text: str, point, width: int, size: int, color: str, anchor: str = "mm") -> None:
    face = font(size)
    while size > 12 and draw.textlength(text, font=face) > width:
        size -= 1
        face = font(size)
    draw.text(point, text, fill=color, font=face, anchor=anchor)


@lru_cache(maxsize=2)
def background(home: bool) -> Image.Image:
    gradient = Image.linear_gradient("L").resize(SIZE)
    ice = ImageOps.colorize(gradient, "#0a203f", "#061025")
    glow = Image.new("RGBA", SIZE)
    light = ImageDraw.Draw(glow)
    light.ellipse((0, 56, 770, 564), fill=(22, 112, 213, 135) if home else (36, 105, 185, 117))
    light.ellipse((530, 130, 1150, 584), fill=(14, 67, 138, 100) if home else (103, 66, 126, 100))
    glow = glow.filter(ImageFilter.GaussianBlur(90))
    ice.paste(glow, mask=glow.getchannel("A"))
    texture = Image.effect_noise(SIZE, 22).convert("RGB")
    return Image.blend(ice, texture, 0.035)


def draw_poster(match: Match, left: Image.Image | None, right: Image.Image | None) -> bytes:
    image = background(match.dinamo_home).copy()
    draw = ImageDraw.Draw(image, "RGBA")
    accent = "#79dcff" if match.dinamo_home else "#ffc58a"

    draw.rounded_rectangle((60, 120, 1020, 532), radius=124, outline=(154, 212, 254, 48), width=2)
    draw.line((540, 121, 540, 530), fill=(217, 122, 146, 61), width=2)
    draw.line((413, 120, 413, 532), fill=(128, 203, 255, 38), width=2)
    draw.line((667, 120, 667, 532), fill=(128, 203, 255, 38), width=2)
    draw.ellipse((477, 263, 603, 389), outline=(217, 122, 146, 75), width=2)
    draw.text((540, 326), "VS", font=font(32), fill=INK, anchor="mm")

    draw.rounded_rectangle((60, 58, 66, 83), radius=3, fill=accent)
    draw.text((82, 70), "ДИНАМО-МИНСК", font=font(27), fill=INK, anchor="lm")
    draw.rounded_rectangle((742, 46, 1020, 94), radius=24, fill=(119, 191, 249, 31), outline=(164, 220, 255, 86))
    draw.text((881, 69), match.venue_type.upper(), font=font(19), fill=accent, anchor="mm")

    teams = [(274, match.home_team, left, "ХОЗЯЕВА"), (806, match.away_team, right, "ГОСТИ")]
    for x, name, logo, role in teams:
        draw.ellipse((x - 105, 151, x + 105, 361), outline=(196, 228, 255, 94), width=2)
        draw.ellipse((x - 94, 162, x + 94, 350), fill="#e8f2fd")
        if logo and logo.getbbox():
            scaled = ImageOps.contain(logo, (150, 150), Image.Resampling.LANCZOS)
            image.paste(scaled, (x - scaled.width // 2, 256 - scaled.height // 2), scaled)
        else:
            initials = "".join(word[0] for word in name.replace("-", " ").split()[:3]).upper()
            draw.text((x, 256), initials, fill="#124675", font=font(58), anchor="mm")
        fitted_text(draw, name, (x, 416), 382, 43, INK)
        draw.text((x, 465), role, font=font(20), fill=MUTED, anchor="mm")

    draw.rounded_rectangle((60, 560, 1020, 708), radius=26, fill="#e8f2fd")
    draw.line((366, 587, 366, 680), fill="#b4cde6", width=2)
    draw.line((608, 587, 608, 680), fill="#b4cde6", width=2)
    details = [
        (89, "ДАТА", f"{match.day.day} {MONTH_DATES[match.day.month - 1]}".upper(), 251, 34),
        (395, match.clock_label.upper(), match.status or match.clock, 184, 50 if match.starts_at else 23),
        (637, "АРЕНА", match.arena or "Уточняется", 344, 37),
    ]
    for x, label, value, width, size in details:
        fitted_text(draw, label, (x, 604), width, 19, "#365b7a", anchor="lm")
        fitted_text(draw, value, (x, 653), width, size, "#092746", anchor="lm")

    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue()
