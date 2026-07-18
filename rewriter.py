import re

from google import genai

from config import GEMINI_API_KEY

_client = genai.Client(api_key=GEMINI_API_KEY)
# gemini-flash-latest указывал на gemini-3.5-flash с лимитом всего 20 запросов/день
# на бесплатном тире — сюрприз, вскрывшийся только в проде. gemini-2.5-flash и
# gemini-2.5-flash-lite вообще недоступны этому ключу (404 "no longer available
# to new users"), gemini-2.0-flash* уже исчерпаны. gemini-flash-lite-latest —
# единственный вариант, который реально ответил на момент проверки. Если снова
# начнёт падать с 429/404 — смотри /admin → Квота Gemini и список моделей через
# GET generativelanguage.googleapis.com/v1beta/models?key=...
_MODEL = "gemini-flash-lite-latest"

_TAGS = ["Политика", "Экономика", "Происшествия", "Общество", "Мир", "Спорт", "Технологии", "Культура"]

_PROMPT_TEMPLATE = """\
Перепиши следующую новость своими словами для публикации в другом Telegram-канале.
{translate_instruction}
Требования:
- сохрани все факты, цифры и смысл без искажений
- не копируй формулировки дословно, перефразируй
- убери упоминания источника, ссылки, подписи вида "Подписаться" и т.п.
- нейтральный новостной стиль, без кликбейта
- добавь 1-3 уместных по смыслу эмодзи по тексту (не в каждом предложении), чтобы текст читался живее
- не используй markdown-разметку (никаких **, __, `, #, списков через "-") — только обычный текст
- не добавляй ничего от себя, чего не было в оригинале

Текст новости:
\"\"\"
{text}
\"\"\"

Верни переписанный текст без пояснений и без кавычек, а последней отдельной строкой —
тему новости строго в формате "ТЕГ: <слово>", где <слово> — одно из: {tags}.
"""

_TAG_LINE = re.compile(r"^\s*ТЕГ:\s*(\S+)\s*$", re.MULTILINE)
_MARKDOWN_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MARKDOWN_ITALIC_UNDERSCORE = re.compile(r"__(.+?)__")
_MARKDOWN_CODE = re.compile(r"`(.+?)`")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s*", re.MULTILINE)


def _strip_markdown(text: str) -> str:
    text = _MARKDOWN_BOLD.sub(r"\1", text)
    text = _MARKDOWN_ITALIC_UNDERSCORE.sub(r"\1", text)
    text = _MARKDOWN_CODE.sub(r"\1", text)
    text = _MARKDOWN_HEADING.sub("", text)
    return text


def _is_russian(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return True
    cyrillic = sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() == "ё")
    return cyrillic / len(letters) > 0.3


async def rewrite_text(text: str) -> tuple[str, str | None]:
    if not text.strip():
        return text, None

    translate_instruction = (
        "" if _is_russian(text) else "Текст на иностранном языке — переведи его на русский язык.\n"
    )
    prompt = _PROMPT_TEMPLATE.format(
        text=text, translate_instruction=translate_instruction, tags=", ".join(_TAGS)
    )
    response = await _client.aio.models.generate_content(model=_MODEL, contents=prompt)
    raw = response.text.strip()

    match = _TAG_LINE.search(raw)
    tag = match.group(1).strip(".,!?") if match else None
    if tag not in _TAGS:
        tag = None
    body = _TAG_LINE.sub("", raw).strip()
    body = _strip_markdown(body).strip()

    return body, tag
