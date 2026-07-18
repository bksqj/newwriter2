import re
import textwrap
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
CARD_SIZE = (1080, 1080)
FOOTER_HEIGHT = 100
BG_COLOR = (18, 18, 34)
ACCENT_COLOR = (231, 76, 60)
TEXT_COLOR = (255, 255, 255)
FOOTER_COLOR = (170, 170, 190)

# DejaVu Sans не рисует цветные эмодзи (получается "квадратик"-заглушка),
# поэтому их нужно убрать из текста карточки.
_EMOJI_PATTERN = re.compile(
    "[" "\U0001f300-\U0001faff" "\U00002600-\U000027bf" "\U0001f1e6-\U0001f1ff" "]+",
    flags=re.UNICODE,
)


def _extract_headline(text: str, max_len: int = 180) -> str:
    text = _EMOJI_PATTERN.sub("", text).strip()
    first_line = text.strip().split("\n")[0]
    sentence_end = first_line.find(". ")
    headline = first_line[: sentence_end + 1] if 20 < sentence_end < max_len else first_line
    headline = headline.strip()
    if len(headline) > max_len:
        headline = headline[:max_len].rsplit(" ", 1)[0] + "…"
    return headline


def _fit_text(draw, text, max_width, max_height, start_size=92, min_size=40):
    size = start_size
    wrapped = text
    font = ImageFont.truetype(FONT_PATH, size)
    while size >= min_size:
        font = ImageFont.truetype(FONT_PATH, size)
        wrapped = textwrap.fill(text, width=max(10, int(max_width / (size * 0.55))))
        bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=14)
        if bbox[2] - bbox[0] <= max_width and bbox[3] - bbox[1] <= max_height:
            break
        size -= 6
    return font, wrapped


def generate_card(text: str, footer: str = "") -> bytes:
    headline = _extract_headline(text)

    img = Image.new("RGB", CARD_SIZE, BG_COLOR)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, CARD_SIZE[0], 14], fill=ACCENT_COLOR)

    padding = 90
    content_height = CARD_SIZE[1] - FOOTER_HEIGHT
    max_width = CARD_SIZE[0] - padding * 2
    max_height = content_height - padding * 2

    font, wrapped = _fit_text(draw, headline, max_width, max_height)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=14)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    x = (CARD_SIZE[0] - text_w) / 2 - bbox[0]
    y = (content_height - text_h) / 2 - bbox[1]

    draw.multiline_text((x, y), wrapped, font=font, fill=TEXT_COLOR, spacing=14, align="center")

    if footer:
        footer_font = ImageFont.truetype(FONT_PATH, 30)
        fbbox = draw.textbbox((0, 0), footer, font=footer_font)
        fx = (CARD_SIZE[0] - (fbbox[2] - fbbox[0])) / 2 - fbbox[0]
        draw.text((fx, CARD_SIZE[1] - FOOTER_HEIGHT + 30), footer, font=footer_font, fill=FOOTER_COLOR)

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
