import html
import io
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")

if not TOKEN:
    raise SystemExit("Не задана переменная окружения BOT_TOKEN")
if not DATABASE_URL:
    raise SystemExit("Не задана переменная окружения DATABASE_URL")

app = FastAPI(title="Каталог ювелірних виробів")

STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Скрываем внутренний код/штрихкод с витрины для покупателей
CODE_LINE_RE = re.compile(
    r"^[ \t]*(?:код|штрихкод)[ \t]*[:\-]?[ \t]*[\d ]+[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# Строка с ценой: с ключевым словом "Ціна" или с суммой и валютой ("9644 грн", "5 743 ₴" и т.п.)
PRICE_LINE_RE = re.compile(
    r".*\bц[іi]н[аиу]\b.*",
    re.IGNORECASE,
)
PRICE_ONLY_LINE_RE = re.compile(
    r"^\s*[^\w\dа-яіїєґ]*"
    r"(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,]\d+)?"
    r"\s*(?:грнн|грн\.?|uah|₴)\b[^\w\dа-яіїєґ]*$",
    re.IGNORECASE,
)

# Извлечение цены: поддерживает как "Ціна 9644" без валюты, так и с "грн / грн. / ₴ / uah"
PRICE_LABELED_RE = re.compile(
    r"\bцін[аиу][ \t]*[:\-]?[ \t]*(\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)
PRICE_CURRENCY_RE = re.compile(
    r"(\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"[ \t]*(?:грнн|грн\.?|uah|₴)",
    re.IGNORECASE,
)

# Извлечение веса: например "Вага 2.35 г." или "2,35 г"
WEIGHT_EXTRACT_RE = re.compile(
    r"(?:\bваг[аиу][ \t]*[:\-]?[ \t]*"
    r"(\d+(?:[.,]\d+)?)[ \t]*(?:грн|г\.?|гр\.?|грам[а-яіїєґ]*|g)\b"
    r"|(?:ваг[аиу][ \t]*[:\-]?[ \t]*)?"
    r"(\d+(?:[.,]\d+)?)[ \t]*(?:г\.?|гр\.?|грам[а-яіїєґ]*|g)\b)",
    re.IGNORECASE,
)

# Извлечение размера: например "Розмір 17.5", "Размер 18", "Розмір 50 см"
SIZE_EXTRACT_RE = re.compile(
    r"\b(?:розмір|размер|р-р|розм\.?)[ \t]*[:\-]?[ \t]*(\d+(?:[.,]\d+)?(?:\s*(?:см|мм))?)",
    re.IGNORECASE,
)

# Извлечение пробы: "проба 585", "проб. 925", "585 проба" или одиночная проба металла
HALLMARK_LABEL_RE = re.compile(
    r"\bпроб[а-яіїєґ]*[ \t]*[.:\-]?[ \t]*(333|375|500|583|585|750|900|916|956|958|999|800|830|875|925)(?![\d])",
    re.IGNORECASE,
)

# Строки, которые полностью дублируют плашки-характеристики
WEIGHT_LINE_RE = re.compile(
    r"^[ \t]*(?:вага|вес)[ \t]*[.:\-]?[ \t]*\d+(?:[.,]\d+)?[ \t]*(?:грн|г\.?|гр\.?|грам[а-яіїєґ]*|g)?[ \t.,;]*$",
    re.IGNORECASE,
)
SIZE_LINE_RE = re.compile(
    r"^[ \t]*(?:розмір|размер|р-р|розм\.?)[ \t]*[.:\-]?[ \t]*\d+(?:[.,]\d+)?[ \t]*(?:см|мм)?[ \t.,;]*$",
    re.IGNORECASE,
)
HALLMARK_LINE_RE = re.compile(
    r"^[ \t]*(?:проба|проби|проб\.?)?[ \t]*[.:\-]?[ \t]*(?:333|375|500|583|585|750|900|916|956|958|999|800|830|875|925)[ \t.,;]*$",
    re.IGNORECASE,
)
# Встроенные упоминания веса/размера внутри строки описания
WEIGHT_INLINE_RE = re.compile(
    r"(?:\bвага|\bвес)[ \t]*[.:\-]?[ \t]*\d+(?:[.,]\d+)?[ \t]*(?:грн|г\.?|гр\.?|грам[а-яіїєґ]*|g)\b",
    re.IGNORECASE,
)
SIZE_INLINE_RE = re.compile(
    r"\b(?:розмір|размер|р-р|розм\.?)[ \t]*[.:\-]?[ \t]*\d+(?:[.,]\d+)?(?:[ \t]*(?:см|мм))?",
    re.IGNORECASE,
)

# Определение металла по тексту/пробе: Золото / Срібло
GOLD_WORD_RE = re.compile(r"\bзолот[а-яіїєґ]*\b", re.IGNORECASE)
SILVER_WORD_RE = re.compile(r"\b(?:сріб[а-яіїєґ]*|серебр[а-яіїєґ]*)\b", re.IGNORECASE)

GOLD_HALLMARK_RE = re.compile(
    r"(?:\bпроб[аиу]?[ \t]*[:\-]?[ \t]*)?\b(?:333|375|500|583|585|750|900|916|956|958|999)(?![\d])",
    re.IGNORECASE,
)
SILVER_HALLMARK_RE = re.compile(
    r"(?:\bпроб[аиу]?[ \t]*[:\-]?[ \t]*)?\b(?:800|830|875)(?![\d])|\bпроб[аиу]?[ \t]*[:\-]?[ \t]*925(?![\d])",
    re.IGNORECASE,
)
SILVER_925_STANDALONE_RE = re.compile(
    r"(?<!ціна\s)(?<!ціна:\s)(?<!\d\s)(?<!\d)\b925\b(?![\d\s]*(?:грнн|грн\.?|uah|₴))",
    re.IGNORECASE,
)

# Телефон в описании товара (все номера начинаются на 067)
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?38[\s\-]?)?(0\d{2})[\s\-]?(\d{3})[\s\-]?(\d{2})[\s\-]?(\d{2})(?!\d)"
)

# Порог цены за грамм для запасного определения металла: < 1000 грн/г -> срібло, >= 1000 грн/г -> золото
PRICE_PER_GRAM_THRESHOLD = 1000.0

# Допустимые режимы сортировки
VALID_SORTS = {"new", "price_asc", "price_desc"}

# Подкатегории (обручки проверяем раньше каблучок)
SUBCATEGORIES = [
    ("obruchky", "Обручки"),
    ("kabluchky", "Каблучки"),
    ("lantsyuhy", "Ланцюги"),
    ("braslety", "Браслети"),
    ("serezhky", "Сережки"),
    ("pidvisky", "Підвіски"),
    ("monety-zlytky", "Монети/Злитки"),
]

SUBCAT_PATTERNS = [
    ("obruchky", re.compile(r"\bобруч[а-яіїєґ]*\b", re.IGNORECASE)),
    ("kabluchky", re.compile(r"\b(?:каблуч[а-яіїєґ]*|кільц[а-яіїєґ]*|колец[а-яіїєґ]*|кольц[а-яіїєґ]*|перст[а-яіїєґ]*|печатк[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("lantsyuhy", re.compile(r"\b(?:ланцю[а-яіїєґ]*|цеп[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("braslety", re.compile(r"\bбраслет[а-яіїєґ]*\b", re.IGNORECASE)),
    ("serezhky", re.compile(r"\b(?:сереж[а-яіїєґ]*|серьг[а-яіїєґ]*|пусет[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("pidvisky", re.compile(r"\b(?:підвіс[а-яіїєґ]*|подвес[а-яіїєґ]*|кулон[а-яіїєґ]*|хрест[а-яіїєґ]*|крест[а-яіїєґ]*|ладанк[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("monety-zlytky", re.compile(r"\b(?:монет[а-яіїєґ]*|злит(?:ок|к[а-яіїєґ]*)|слит(?:ок|к[а-яіїєґ]*))\b", re.IGNORECASE)),
]

# Маленькие SVG-иконки для категорий
SUBCAT_ICONS = {
    "all": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2" y="2" width="5" height="5" rx="1.2"/><rect x="9" y="2" width="5" height="5" rx="1.2"/><rect x="2" y="9" width="5" height="5" rx="1.2"/><rect x="9" y="9" width="5" height="5" rx="1.2"/></svg>',
    "obruchky": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="6.2" cy="9.2" r="4.2"/><circle cx="9.8" cy="9.2" r="4.2"/></svg>',
    "kabluchky": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="9.5" r="4.5"/><path d="M6 3.5L8 2l2 1.5-2 1.5-2-1.5Z"/></svg>',
    "lantsyuhy": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M5.5 10.5L10.5 5.5"/><rect x="2.5" y="7.5" width="5" height="6" rx="2.5" transform="rotate(-45 5 10.5)"/><rect x="8.5" y="2.5" width="5" height="6" rx="2.5" transform="rotate(-45 11 5.5)"/></svg>',
    "braslety": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><ellipse cx="8" cy="8.5" rx="5.8" ry="4.2"/><path d="M6.5 4.5h3"/></svg>',
    "serezhky": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="3.8" r="1.6"/><path d="M8 5.4v2.2"/><path d="M8 7.6l2.6 3.2L8 14l-2.6-3.2L8 7.6Z"/></svg>',
    "pidvisky": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="3.5" r="1.5"/><path d="M8 5.2L4.5 9.8 8 14l3.5-4.2L8 5.2Z"/></svg>',
    "monety-zlytky": '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="5.5"/><circle cx="8" cy="8" r="2.4"/></svg>',
}

# Офіційний логотип «Перший Ломбард» (lombard1.com.ua) у шапці
FIRST_PAWNSHOP_LOGO_SVG = (
    '<img src="/static/logo-first.svg" alt="Перший Ломбард" '
    'width="112" height="44">' 
)

# Кэш фотографий из Telegram в памяти (до 250 фото, TTL 24 часа)
PHOTO_CACHE_MAX = 250
PHOTO_CACHE_TTL = 86400.0
_photo_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_variant_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_photo_lock = threading.Lock()

# Кэш товаров из БД в памяти (TTL 45 секунд)
ITEMS_CACHE_TTL = 45.0
_items_cache: list[dict] = []
_items_cache_ts: float = 0.0
_items_lock = threading.Lock()


class CatalogDatabaseError(Exception):
    """Ошибка при обращении к базе данных каталога."""


def get_db_connection():
    conn = psycopg2.connect(
        DATABASE_URL,
        cursor_factory=psycopg2.extras.DictCursor,
        connect_timeout=8,
    )
    conn.autocommit = True
    return conn


def _normalize_barcode(raw_code: object) -> str:
    s = str(raw_code or "").strip()
    digits = re.sub(r"\D+", "", s)
    if digits:
        return digits.lstrip("0") or "0"
    return s.lower()


def _remove_price_lines(text: str) -> str:
    out_lines: list[str] = []
    for line in text.split("\n"):
        if PRICE_LINE_RE.search(line):
            continue
        if PRICE_ONLY_LINE_RE.match(line):
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def clean_caption_for_catalog(raw_caption: str, strip_prices: bool = True) -> str:
    if not raw_caption:
        return ""
    text = raw_caption.replace("\r\n", "\n").replace("\r", "\n")
    text = CODE_LINE_RE.sub("", text)
    if strip_prices:
        text = _remove_price_lines(text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
    return text


def _parse_num(raw_num: str) -> float | None:
    cleaned = raw_num.replace("\u00a0", "").replace(" ", "")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def parse_price_value(caption: str) -> float | None:
    if not caption:
        return None
    m = PRICE_LABELED_RE.search(caption) or PRICE_CURRENCY_RE.search(caption)
    if not m:
        return None
    return _parse_num(m.group(1))


def parse_weight_value(caption: str) -> float | None:
    if not caption:
        return None
    m = WEIGHT_EXTRACT_RE.search(caption)
    if not m:
        return None
    return _parse_num(m.group(1) or m.group(2))


def parse_size_value(caption: str) -> str:
    if not caption:
        return ""
    m = SIZE_EXTRACT_RE.search(caption)
    if not m:
        return ""
    raw = re.sub(r"\s+", " ", m.group(1).strip()).replace(".", ",")
    num = _parse_num(raw)
    # Большие значения (40–55) — это длина ланцюга, а не размер кільця
    if num is not None and num >= 30:
        return f"Довжина {raw} см"
    return f"Розмір {raw}"


def parse_hallmark_value(caption: str) -> str:
    if not caption:
        return ""
    text = _strip_price_mentions(caption)
    m = HALLMARK_LABEL_RE.search(text)
    if m:
        return m.group(1)
    m = GOLD_HALLMARK_RE.search(text) or SILVER_HALLMARK_RE.search(text)
    if m:
        digits = re.search(r"\d{3}", m.group(0))
        if digits:
            return digits.group(0)
    if re.search(r"(?<!\d)925(?!\d)", text):
        return "925"
    return ""


def format_weight(weight_num: float | None) -> str:
    if weight_num is None:
        return ""
    text = f"{weight_num:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


CONTACT_EMOJI_CLASS = r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50\u2B55\uFE0F]"
CONTACT_EMOJI_RE = re.compile(CONTACT_EMOJI_CLASS)
TIME_RANGE_RE = re.compile(r"(\d{1,2})\s*[:.]\s*(\d{2})\s*[-–—]\s*(\d{1,2})\s*[:.]\s*(\d{2})")


def _normalize_caption_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"грнн", "грн", text, flags=re.IGNORECASE)
    # Битый значок внутри слова: «Г🕖рафік роботи» → «Графік роботи»
    text = re.sub(rf"Г[\s{CONTACT_EMOJI_CLASS}]*рафік", "Графік", text)
    # Пробелы вокруг значков и в адресе: «🔥Каблучка🔥» → «🔥 Каблучка 🔥», «м.Кривий Ріг,вул.» → «м. Кривий Ріг, вул.»
    emoji_cls = CONTACT_EMOJI_CLASS
    text = re.sub(rf"({emoji_cls})(?=[0-9A-Za-zА-Яа-яІіЇїЄєҐґ])", r"\1 ", text)
    text = re.sub(rf"(?<=[0-9A-Za-zА-Яа-яІіЇїЄєҐґ])({emoji_cls})", r" \1", text)
    text = re.sub(r"\bм\.(?=[А-Яа-яІіЇїЄєҐґA-Za-z])", "м. ", text)
    text = re.sub(r"\bвул\.(?=[А-Яа-яІіЇїЄєҐґA-Za-z])", "вул. ", text)
    text = re.sub(r"(?<=\w)\(", " (", text)
    text = re.sub(r",(?=[А-Яа-яІіЇїЄєҐґA-Za-z(])", ", ", text)
    text = re.sub(
        r"\bпроб\.[ \t]*([\d]{3})\b",
        r"проба \1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bпроб[а-яіїєґ]*[ \t]*[:\-][ \t]*([\d]{3})\b",
        r"проба \1",
        text,
        flags=re.IGNORECASE,
    )
    lines: list[str] = []
    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        line = re.sub(r"\s+([,.;:])", r"\1", line)
        line = re.sub(r"([,;])[ \t]*[,;]+", r"\1", line)
        line = line.strip(" ,;")
        if line:
            lines.append(line)
    return "\n".join(lines)


def _linkify_phones(html_text: str) -> str:
    """Делает телефоны в описании кликабельными (tel:), сохраняя текст как есть."""
    def repl(match: re.Match) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 12 and digits.startswith("38"):
            digits = digits[2:]
        if len(digits) != 10:
            return raw
        return f'<a class="card-phone" href="tel:+38{digits}">{raw}</a>'

    return PHONE_RE.sub(repl, html_text)


TYPE_BY_SUBCAT = {
    "kabluchky": "Каблучка",
    "serezhky": "Сережки",
    "lantsyuhy": "Ланцюг",
    "braslety": "Браслет",
    "obruchky": "Обручка",
    "pidvisky": "Підвіс",
    "monety-zlytky": "Злиток",
}
TYPE_FIRE_RE = re.compile(r"🔥\s*([^🔥\n]+?)\s*🔥")
CODE_PREFIX_RE = re.compile(
    r"^\s*(?:штрих[\s\-]?код|код|артикул|barcode|code)\b[\s:№#\-]*\d+\s*",
    re.IGNORECASE,
)
BARCODE_ONLY_RE = re.compile(r"^\s*\d{8,}\s*$")
ADDRESS_LABEL_RE = re.compile(r"\s*(?:Адреса|Адрес)\s*:\s*", re.IGNORECASE)
PHONE_LABEL_RE = re.compile(r"\s*(?:Телефон|Тел\.?)\s*:\s*", re.IGNORECASE)
ADDRESS_HINT_RE = re.compile(
    r"🌍|(?:^|[\s,;])(?:Адреса|Адрес)\b|(?:^|\s)м\.\s*[А-ЯІЇЄҐA-Z]|(?:^|\s)вул\.",
    re.IGNORECASE,
)


def _extract_product_type(caption: str, subcat: str) -> str:
    """Берёт название изделия из описания: «🔥 Каблучка 🔥» → «Каблучка»."""
    if caption:
        m = TYPE_FIRE_RE.search(caption)
        if m:
            name = re.sub(r"\s+", " ", m.group(1)).strip(" .,;:-")
            if name:
                return name
        for line in caption.split("\n"):
            low = line.lower()
            if not line.strip() or "ціна" in low or "грн" in low:
                continue
            if ADDRESS_HINT_RE.search(line) or PHONE_RE.search(line):
                break
            if any(p.search(line) for _, p in SUBCAT_PATTERNS):
                part = re.split(r"[,.;]", line, maxsplit=1)[0].strip(" .,;:-")
                if part and len(part) <= 40:
                    return part
    return TYPE_BY_SUBCAT.get(subcat, "")


def _prepare_display_caption(text: str) -> str:
    """Оставляет в описании адрес и всё, что ниже; убирает код/штрихкод."""
    if not text:
        return ""
    lines: list[str] = []
    for raw_line in text.split("\n"):
        line = CODE_PREFIX_RE.sub("", raw_line.strip(), count=1).strip(" ,;:-")
        line = ADDRESS_LABEL_RE.sub("\n🌍 ", line)
        line = PHONE_LABEL_RE.sub("\n☎️ ", line)
        for part in line.split("\n"):
            part = CODE_PREFIX_RE.sub("", part.strip(), count=1).strip(" ,;:-")
            if not part or BARCODE_ONLY_RE.match(part):
                continue
            lines.append(part)
    addr_idx = next((i for i, line in enumerate(lines) if ADDRESS_HINT_RE.search(line)), None)
    if addr_idx is not None:
        lines = lines[addr_idx:]
    return _normalize_caption_text("\n".join(lines))


def _clean_contact_line(line: str) -> str:
    s = CONTACT_EMOJI_RE.sub("", line)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(?:Адреса|Адрес)\s*:?\s*", "", s, flags=re.IGNORECASE)
    return s.strip()


def _format_address(raw_address: str) -> str:
    s = _clean_contact_line(raw_address)
    if not s:
        return ""
    s = re.sub(r"\bм\.(?=[А-Яа-яІіЇїЄєҐґA-Za-z])", "м. ", s)
    s = re.sub(r"\bвул\.(?=[А-Яа-яІіЇїЄєҐґA-Za-z])", "вул. ", s)
    s = re.sub(r"(?<=\w)\(", " (", s)
    s = re.sub(r",\s*", ", ", s)
    # Дом к номеру через запятую: «вул. Шевченка 190» → «вул. Шевченка, 190»
    s = re.sub(
        r"(вул\.\s+[^,()]+?)\s+(\d+[А-Яа-яІіЇїЄєҐґA-Za-z]?)(?=[\s,()]|$)",
        r"\1, \2",
        s,
    )
    s = re.sub(r"\s+([,.;:])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;")
    return s


def _format_schedule(raw_schedule: str) -> str:
    s = _clean_contact_line(raw_schedule)
    if not s:
        return ""
    m = TIME_RANGE_RE.search(s)
    if not m:
        return s
    start = f"{int(m.group(1))}:{m.group(2)}"
    end = f"{int(m.group(3))}:{m.group(4)}"
    return f"Графік роботи: {start}–{end}"


def _format_phone(raw_phone: str) -> tuple[str, str]:
    """Возвращает (текст для показа, href) в едином формате."""
    m = PHONE_RE.search(raw_phone or "")
    if not m:
        return "", ""
    digits = re.sub(r"\D", "", m.group(0))
    if len(digits) == 12 and digits.startswith("38"):
        digits = digits[2:]
    if len(digits) != 10:
        return "", ""
    display = f"{digits[:3]} {digits[3:6]} {digits[6:8]} {digits[8:]}"
    return display, f"tel:+38{digits}"


def _extract_contact_fields(caption: str) -> dict:
    """Разбирает описание на отдельные поля: адрес, график, телефон и остаток."""
    address = ""
    schedule = ""
    phone_display = ""
    phone_href = ""
    extra: list[str] = []

    for raw_line in (caption or "").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        phone_match = PHONE_RE.search(line)
        if phone_match:
            if not phone_display:
                phone_display, phone_href = _format_phone(phone_match.group(0))
            continue
        if TIME_RANGE_RE.search(line) or re.search(r"\b(?:Графік|Щодня|Щоденно)\b", line, re.IGNORECASE):
            if not schedule:
                schedule = _format_schedule(line)
            continue
        if ADDRESS_HINT_RE.search(line) or "🌍" in line:
            if not address:
                address = _format_address(line)
            continue
        cleaned = _clean_contact_line(line)
        if cleaned:
            extra.append(cleaned)

    return {
        "address": address,
        "schedule": schedule,
        "phone_display": phone_display,
        "phone_href": phone_href,
        "extra": extra,
    }


def _strip_duplicate_specs(
    text: str,
    weight_num: float | None,
    size_label: str,
    hallmark: str,
) -> str:
    """Убирает из описания строки и куски, дублирующие плашки характеристик."""
    if not text:
        return ""
    out_lines: list[str] = []
    for line in text.split("\n"):
        if weight_num is not None and WEIGHT_LINE_RE.match(line):
            continue
        if size_label and SIZE_LINE_RE.match(line):
            continue
        if hallmark and HALLMARK_LINE_RE.match(line) and not re.search(r"[а-яіїєґa-z]{4,}", HALLMARK_LINE_RE.sub("", line, count=1), re.IGNORECASE):
            continue
        if hallmark:
            plain_line = re.sub(r"[^\w\s]", "", line).strip().lower()
            plain_line = re.sub(r"\s+", " ", plain_line)
            if plain_line in (hallmark, f"проба {hallmark}", f"проби {hallmark}", f"проб {hallmark}"):
                continue
        # Убираем строки-значки без текста (например «🔴», «🔵»)
        if not re.search(r"[0-9A-Za-zА-Яа-яІіЇїЄєҐґ]", line):
            continue
        if weight_num is not None:
            line = WEIGHT_INLINE_RE.sub("", line)
        if size_label:
            line = SIZE_INLINE_RE.sub("", line)
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = re.sub(r"\s+([,.;:])", r"\1", line)
        line = re.sub(r"^[ \t]*[,;:\-]+[ \t]*", "", line)
        line = re.sub(r"[ \t]*[,;:\-]+[ \t]*$", "", line)
        line = line.strip()
        # После удаления характеристик строка могла остаться одним значком («🔴»)
        if line and re.search(r"[0-9A-Za-zА-Яа-яІіЇїЄєҐґ]", line):
            out_lines.append(line)
    return "\n".join(out_lines)


def _strip_price_mentions(text: str) -> str:
    cleaned = PRICE_LABELED_RE.sub(" ", text)
    cleaned = PRICE_CURRENCY_RE.sub(" ", cleaned)
    return cleaned


def detect_metal(caption: str, price_num: float | None = None) -> str:
    if not caption:
        return ""

    no_price_text = _strip_price_mentions(caption)
    m_gold_hallmark = GOLD_HALLMARK_RE.search(no_price_text)
    m_silver_hallmark = SILVER_HALLMARK_RE.search(no_price_text)
    if m_gold_hallmark and not m_silver_hallmark:
        return "gold"
    if m_silver_hallmark and not m_gold_hallmark:
        return "silver"
    if m_gold_hallmark and m_silver_hallmark:
        return "gold" if m_gold_hallmark.start() <= m_silver_hallmark.start() else "silver"

    has_gold_word = bool(GOLD_WORD_RE.search(caption))
    has_silver_word = bool(SILVER_WORD_RE.search(caption))
    if has_gold_word and not has_silver_word:
        return "gold"
    if has_silver_word and not has_gold_word:
        return "silver"

    if SILVER_925_STANDALONE_RE.search(no_price_text):
        return "silver"

    weight = parse_weight_value(caption)
    if price_num is not None and weight is not None and weight > 0:
        price_per_gram = price_num / weight
        return "silver" if price_per_gram < PRICE_PER_GRAM_THRESHOLD else "gold"

    return ""


def detect_subcategory(caption: str) -> str:
    if not caption:
        return ""
    for slug, pattern in SUBCAT_PATTERNS:
        if pattern.search(caption):
            return slug
    return ""


def format_price_badge(price_num: float | None) -> str:
    if price_num is None:
        return ""
    if price_num.is_integer():
        formatted = f"{int(price_num):,}".replace(",", " ")
    else:
        formatted = f"{price_num:,.2f}".replace(",", " ")
    return f"{formatted} грн"


def _build_search_blob(
    display_cap: str,
    base_cap: str,
    price_num: float | None,
    weight_num: float | None,
    size_label: str,
    hallmark: str = "",
) -> str:
    parts = [display_cap, base_cap]
    if hallmark:
        parts.extend([f"проба {hallmark}", hallmark])
    if price_num is not None:
        badge = format_price_badge(price_num)
        raw_int = str(int(price_num)) if price_num.is_integer() else f"{price_num:g}"
        parts.extend([badge, raw_int, raw_int.replace(".", ",")])
    if weight_num is not None:
        w_dot = f"{weight_num:g}"
        w_comma = w_dot.replace(".", ",")
        parts.extend([f"вага {w_comma} г", f"{w_comma} г", w_dot, w_comma])
    if size_label:
        parts.extend([size_label, size_label.replace(",", ".")])
    return " ".join(p for p in parts if p).lower()


def _query_all_items_from_db() -> list[dict]:
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, photo, caption, updated_at
                FROM posts
                ORDER BY updated_at DESC
                """
            )
            rows = cur.fetchall()
    except Exception as exc:
        raise CatalogDatabaseError("Не вдалося завантажити товари з бази даних") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    items = []
    seen_codes: set[str] = set()

    for r in rows:
        norm_code = _normalize_barcode(r["code"])
        if norm_code and norm_code in seen_codes:
            continue
        if norm_code:
            seen_codes.add(norm_code)

        raw_cap = r["caption"] or ""
        base_cap = clean_caption_for_catalog(raw_cap, strip_prices=False)
        price_num = parse_price_value(base_cap)
        metal = detect_metal(base_cap, price_num)
        subcat = detect_subcategory(base_cap)
        weight_num = parse_weight_value(base_cap)
        size_label = parse_size_value(base_cap)
        hallmark = parse_hallmark_value(base_cap)
        product_type = _extract_product_type(base_cap, subcat)
        display_cap = _normalize_caption_text(clean_caption_for_catalog(raw_cap, strip_prices=True))
        display_cap = _strip_duplicate_specs(display_cap, weight_num, size_label, hallmark)
        display_cap = _prepare_display_caption(display_cap)
        contact_fields = _extract_contact_fields(display_cap)
        full_cap = _normalize_caption_text(clean_caption_for_catalog(raw_cap, strip_prices=False))
        full_cap = _strip_duplicate_specs(full_cap, weight_num, size_label, hallmark)
        search_blob = _build_search_blob(display_cap, full_cap, price_num, weight_num, size_label, hallmark)

        items.append(
            {
                "code": r["code"],
                "photo": r["photo"],
                "caption": display_cap,
                "contact_address": contact_fields["address"],
                "contact_schedule": contact_fields["schedule"],
                "contact_phone_display": contact_fields["phone_display"],
                "contact_phone_href": contact_fields["phone_href"],
                "contact_extra": contact_fields["extra"],
                "full_caption": full_cap,
                "search_blob": search_blob,
                "metal": metal,
                "subcat": subcat,
                "price_num": price_num,
                "weight_num": weight_num,
                "size_label": size_label,
                "hallmark": hallmark,
                "product_type": product_type,
                "updated_at": float(r["updated_at"] or 0.0),
            }
        )
    return items


def fetch_all_items() -> list[dict]:
    global _items_cache, _items_cache_ts
    now = time.time()

    with _items_lock:
        if _items_cache and (now - _items_cache_ts) < ITEMS_CACHE_TTL:
            return _items_cache

    try:
        fresh_items = _query_all_items_from_db()
    except CatalogDatabaseError:
        with _items_lock:
            if _items_cache:
                return _items_cache
        raise

    with _items_lock:
        _items_cache = fresh_items
        _items_cache_ts = time.time()
    return fresh_items


def json_loads_bytes(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8", errors="replace"))


def _detect_image_mime(content: bytes, header_ctype: str | None) -> str:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header_ctype and header_ctype.lower().startswith("image/"):
        return header_ctype.split(";")[0].strip()
    return "image/jpeg"


def _download_telegram_photo(file_id: str) -> tuple[bytes, str]:
    safe_id = urllib.parse.quote(file_id, safe="")
    get_file_url = f"https://api.telegram.org/bot{TOKEN}/getFile?file_id={safe_id}"

    req = urllib.request.Request(get_file_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json_loads_bytes(resp.read())

    if not data.get("ok") or not data.get("result", {}).get("file_path"):
        raise FileNotFoundError("Telegram getFile не вернул file_path")

    file_path = data["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{TOKEN}/{urllib.parse.quote(file_path)}"
    file_req = urllib.request.Request(file_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(file_req, timeout=20) as file_resp:
        content = file_resp.read()
        header_ctype = file_resp.headers.get("Content-Type")

    content_type = _detect_image_mime(content, header_ctype)
    return content, content_type


@app.get("/photo/{file_id}")
def get_photo(
    file_id: str,
    w: int | None = Query(None, ge=32, le=3000),
    f: str | None = Query(None, pattern="^(webp|jpeg)$"),
):
    if not file_id or len(file_id) > 256:
        raise HTTPException(status_code=400, detail="Некорректный file_id")

    now = time.time()
    variant_key = f"{file_id}|{w or 0}|{f or ''}" if (w or f) else ""
    if variant_key:
        with _photo_lock:
            cached = _variant_cache.get(variant_key)
            if cached is not None:
                ts, content, ctype = cached
                if now - ts < PHOTO_CACHE_TTL:
                    _variant_cache.move_to_end(variant_key)
                    return Response(
                        content=content,
                        media_type=ctype,
                        headers={"Cache-Control": "public, max-age=604800"},
                    )
                _variant_cache.pop(variant_key, None)

    with _photo_lock:
        cached = _photo_cache.get(file_id)
        original = None
        if cached is not None:
            ts, content, ctype = cached
            if now - ts < PHOTO_CACHE_TTL:
                _photo_cache.move_to_end(file_id)
                original = (content, ctype)
            else:
                _photo_cache.pop(file_id, None)

    if original is None:
        try:
            content, ctype = _download_telegram_photo(file_id)
        except Exception:
            raise HTTPException(status_code=404, detail="Фото недоступно")
        with _photo_lock:
            _photo_cache[file_id] = (now, content, ctype)
            _photo_cache.move_to_end(file_id)
            while len(_photo_cache) > PHOTO_CACHE_MAX:
                _photo_cache.popitem(last=False)
        original = (content, ctype)

    content, ctype = original
    if w or f:
        content, ctype = _optimize_image(content, ctype, w, f or "webp")
        with _photo_lock:
            _variant_cache[variant_key] = (now, content, ctype)
            _variant_cache.move_to_end(variant_key)
            while len(_variant_cache) > PHOTO_CACHE_MAX * 2:
                _variant_cache.popitem(last=False)
        return Response(
            content=content,
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=604800"},
        )

    return Response(
        content=content,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _optimize_image(content: bytes, ctype: str, width: int | None, fmt: str) -> tuple[bytes, str]:
    try:
        with Image.open(io.BytesIO(content)) as img:
            img = ImageOps.exif_transpose(img)
            if getattr(img, "is_animated", False):
                img.seek(0)
            if img.mode not in ("RGB", "L"):
                rgb = Image.new("RGB", img.size, (255, 255, 255))
                if img.mode in ("RGBA", "LA", "P"):
                    rgba = img.convert("RGBA")
                    rgb.paste(rgba, mask=rgba.split()[-1])
                else:
                    rgb.paste(img.convert("RGB"))
                img = rgb
            if width and img.width > width:
                height = max(1, round(img.height * width / img.width))
                img = img.resize((width, height), Image.LANCZOS)
            out = io.BytesIO()
            if fmt == "webp":
                img.save(out, format="WEBP", quality=78, method=4)
                return out.getvalue(), "image/webp"
            img.save(out, format="JPEG", quality=80, optimize=True)
            return out.getvalue(), "image/jpeg"
    except Exception:
        return content, ctype


def build_url(
    metal: str = "",
    cat: str = "",
    q: str = "",
    sort: str = "new",
    prob: str = "",
    wmin: str = "",
    wmax: str = "",
    pmin: str = "",
    pmax: str = "",
    size: str = "",
) -> str:
    params = {}
    if metal:
        params["metal"] = metal
    if cat:
        params["cat"] = cat
    if q:
        params["q"] = q
    if prob:
        params["prob"] = prob
    if wmin:
        params["wmin"] = wmin
    if wmax:
        params["wmax"] = wmax
    if pmin:
        params["pmin"] = pmin
    if pmax:
        params["pmax"] = pmax
    if size:
        params["size"] = size
    if sort in VALID_SORTS and sort != "new":
        params["sort"] = sort
    if not params:
        return "/"
    return "/?" + urllib.parse.urlencode(params)


def _render_db_error_page() -> HTMLResponse:
    error_html = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Ювелірна вітрина — Перший Ломбард</title>
<link rel="stylesheet" href="/static/catalog.css?v=22">
</head>
<body>
  <header>
    <div class="header-inner">
      <div class="brand">
        <div class="brand-logo">{FIRST_PAWNSHOP_LOGO_SVG}</div>
        <h1>Ювелірна вітрина</h1>
      </div>
    </div>
  </header>
  <main class="grid">
    <div class="empty">
      <div class="empty-title">Вітрина тимчасово оновлюється</div>
      <div class="empty-sub" style="margin-bottom: 16px;">Не вдалося отримати дані з бази. Спробуйте оновити сторінку через кілька секунд.</div>
      <a class="tab-btn active" href="/">Оновити сторінку</a>
    </div>
  </main>
</body>
</html>
"""
    return HTMLResponse(content=error_html, status_code=503)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.head("/health")
def health_check_head():
    return Response(status_code=200)


@app.get("/", response_class=HTMLResponse)
def catalog_page(
    metal: str = Query(default="", max_length=20),
    cat: str = Query(default="", max_length=30),
    q: str = Query(default="", max_length=120),
    sort: str = Query(default="new", max_length=20),
    prob: str = Query(default="", max_length=10),
    wmin: str = Query(default="", max_length=12),
    wmax: str = Query(default="", max_length=12),
    pmin: str = Query(default="", max_length=14),
    pmax: str = Query(default="", max_length=14),
    size: str = Query(default="", max_length=30),
):
    try:
        all_items = fetch_all_items()
    except CatalogDatabaseError:
        return _render_db_error_page()

    metal_clean = metal if metal in ("gold", "silver") else ""
    valid_cats = {slug for slug, _ in SUBCATEGORIES}
    cat_clean = cat if cat in valid_cats else ""
    sort_clean = sort if sort in VALID_SORTS else "new"
    query_clean = (q or "").strip().lower()
    query_tokens = [tok for tok in query_clean.split() if tok]

    # Нормализация числовых фильтров
    def _range_num(raw: str) -> float | None:
        raw = (raw or "").strip().replace(",", ".")
        if not raw:
            return None
        try:
            val = float(raw)
        except ValueError:
            return None
        return val if val > 0 else None

    weight_min = _range_num(wmin)
    weight_max = _range_num(wmax)
    price_min = _range_num(pmin)
    price_max = _range_num(pmax)
    if weight_min is not None and weight_max is not None and weight_min > weight_max:
        weight_min, weight_max = weight_max, weight_min
    if price_min is not None and price_max is not None and price_min > price_max:
        price_min, price_max = price_max, price_min

    available_probs = sorted({it["hallmark"] for it in all_items if it.get("hallmark")})
    prob_clean = prob.strip() if prob.strip() in available_probs else ""

    def _size_sort_key(s: str) -> float:
        m = re.search(r"\d+(?:[.,]\d+)?", s)
        return _parse_num(m.group(0)) or 0.0 if m else 0.0

    available_sizes = sorted(
        {it["size_label"] for it in all_items if it.get("size_label")},
        key=_size_sort_key,
    )
    size_clean = size.strip() if size.strip() in available_sizes else ""

    # Строки для сохранения состояния фильтров в ссылках
    filter_state = {
        "q": q,
        "sort": sort_clean,
        "prob": prob_clean,
        "wmin": wmin.strip() if weight_min is not None else "",
        "wmax": wmax.strip() if weight_max is not None else "",
        "pmin": pmin.strip() if price_min is not None else "",
        "pmax": pmax.strip() if price_max is not None else "",
        "size": size_clean,
    }

    total_all = len(all_items)
    total_gold = sum(1 for it in all_items if it["metal"] == "gold")
    total_silver = sum(1 for it in all_items if it["metal"] == "silver")

    by_metal = [
        it for it in all_items
        if not metal_clean or it["metal"] == metal_clean
    ]

    def _passes_non_cat_filters(it: dict) -> bool:
        if query_tokens and not all(tok in it["search_blob"] for tok in query_tokens):
            return False
        if prob_clean and it.get("hallmark") != prob_clean:
            return False
        if size_clean and it.get("size_label") != size_clean:
            return False
        if weight_min is not None or weight_max is not None:
            w = it.get("weight_num")
            if w is None:
                return False
            if weight_min is not None and w < weight_min:
                return False
            if weight_max is not None and w > weight_max:
                return False
        if price_min is not None or price_max is not None:
            p = it.get("price_num")
            if p is None:
                return False
            if price_min is not None and p < price_min:
                return False
            if price_max is not None and p > price_max:
                return False
        return True

    # Счётчики категорий считаем с учётом активных фильтров (кроме самой категории)
    base_items = [it for it in by_metal if _passes_non_cat_filters(it)]
    subcat_counts = {slug: 0 for slug, _ in SUBCATEGORIES}
    for it in base_items:
        if it["subcat"] in subcat_counts:
            subcat_counts[it["subcat"]] += 1

    items = [it for it in base_items if not cat_clean or it["subcat"] == cat_clean]

    if sort_clean == "price_asc":
        items.sort(key=lambda x: (x["price_num"] is None, x["price_num"] or 0.0, -x["updated_at"]))
    elif sort_clean == "price_desc":
        items.sort(key=lambda x: (x["price_num"] is None, -(x["price_num"] or 0.0), -x["updated_at"]))
    else:
        items.sort(key=lambda x: -x["updated_at"])

    total_count = len(items)

    # Вкладки металлов: нулевая вкладка «Срібло» остаётся, но неактивна
    metal_tabs = [
        ("", "Всі вироби", total_all, ""),
        ("gold", "Золото", total_gold, "tab-gold"),
        ("silver", "Срібло", total_silver, "tab-silver"),
    ]
    metal_html_parts = []
    for m_slug, m_label, m_cnt, extra_cls in metal_tabs:
        active_cls = "active" if metal_clean == m_slug else ""
        cls_attr = f"tab-btn {extra_cls} {active_cls}".strip()
        if m_cnt == 0:
            # Пустые вкладки металлов не показываем
            continue
        href = html.escape(build_url(metal=m_slug, cat=cat_clean, **filter_state))
        metal_html_parts.append(
            f'<a class="{cls_attr}" href="{href}">'
            f'<span>{html.escape(m_label)}</span>'
            f'<span class="pill-count">{m_cnt}</span>'
            f'</a>'
        )
    metal_nav_html = "\n".join(metal_html_parts)

    subcat_html_parts = []
    all_sub_active = "active" if not cat_clean else ""
    all_sub_href = html.escape(build_url(metal=metal_clean, cat="", **filter_state))
    all_icon = SUBCAT_ICONS["all"]
    subcat_html_parts.append(
        f'<a class="chip-btn {all_sub_active}" href="{all_sub_href}">'
        f'<span class="cat-icon">{all_icon}</span>'
        f'<span>Усі категорії <span>({len(base_items)})</span></span>'
        f'</a>'
    )

    for slug, title in SUBCATEGORIES:
        active_cls = "active" if cat_clean == slug else ""
        href = html.escape(build_url(metal=metal_clean, cat=slug, **filter_state))
        cnt = subcat_counts.get(slug, 0)
        icon_svg = SUBCAT_ICONS.get(slug, "")
        subcat_html_parts.append(
            f'<a class="chip-btn {active_cls}" href="{href}">'
            f'<span class="cat-icon">{icon_svg}</span>'
            f'<span>{html.escape(title)} <span>({cnt})</span></span>'
            f'</a>'
        )
    subcat_nav_html = "\n".join(subcat_html_parts)
    has_any_filter = bool(
        query_tokens
        or prob_clean
        or size_clean
        or weight_min is not None
        or weight_max is not None
        or price_min is not None
        or price_max is not None
    )
    subcat_note_html = (
        '<div class="subcat-note">Кількість — з урахуванням фільтрів</div>'
        if has_any_filter
        else ""
    )

    cards_html_parts = []
    for idx, it in enumerate(items):
        photo_base = f"/photo/{urllib.parse.quote(it['photo'], safe='')}"
        photo_url = f"{photo_base}?w=640&f=webp"
        photo_srcset = (
            f"{photo_base}?w=360&f=webp 360w, "
            f"{photo_base}?w=640&f=webp 640w, "
            f"{photo_base}?w=1000&f=webp 1000w"
        )
        lightbox_url = f"{photo_base}?w=1400&f=webp"
        img_loading = "eager" if idx < 4 else "lazy"
        img_fetchprio = ' fetchpriority="high"' if idx < 2 else ''
        contact_rows = []
        contact_address = it.get("contact_address") or ""
        contact_schedule = it.get("contact_schedule") or ""
        contact_phone_display = it.get("contact_phone_display") or ""
        contact_phone_href = it.get("contact_phone_href") or ""
        if contact_address:
            # Скобки с районом/ориентиром не разрываем: перенос только перед ними
            addr_match = re.match(r"^(.*?)\s*(\([^()]*\))\s*$", contact_address)
            if addr_match:
                addr_main = html.escape(addr_match.group(1).rstrip())
                addr_note = html.escape(addr_match.group(2).replace(" ", "\u00a0"))
                address_html = f'{addr_main} <span class="contact-note">{addr_note}</span>'
            else:
                address_html = html.escape(contact_address)
            contact_rows.append(
                f'<div class="contact-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s-6.5-5.4-6.5-10.4A6.5 6.5 0 0 1 12 4a6.5 6.5 0 0 1 6.5 6.6C18.5 15.6 12 21 12 21Z"/><circle cx="12" cy="10.5" r="2.3"/></svg></span>'
                f'<span class="contact-text">{address_html}</span></div>'
            )
        elif contact_phone_display:
            contact_rows.append(
                '<div class="contact-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s-6.5-5.4-6.5-10.4A6.5 6.5 0 0 1 12 4a6.5 6.5 0 0 1 6.5 6.6C18.5 15.6 12 21 12 21Z"/><circle cx="12" cy="10.5" r="2.3"/></svg></span>'
                '<span class="contact-text">Адресу уточнюйте за телефоном</span></div>'
            )
        if contact_schedule:
            contact_rows.append(
                f'<div class="contact-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg></span>'
                f'<span class="contact-text">{html.escape(contact_schedule)}</span></div>'
            )
        else:
            contact_rows.append(
                '<div class="contact-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg></span>'
                '<span class="contact-text">Графік уточнюйте за телефоном</span></div>'
            )
        for extra_line in it.get("contact_extra") or []:
            contact_rows.append(f'<div class="contact-row"><span class="contact-text">{html.escape(extra_line)}</span></div>')
        if contact_phone_display and contact_phone_href:
            contact_rows.append(
                '<div class="contact-row contact-phone-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5h3l1.5 4-2 1.5a12 12 0 0 0 6 6l1.5-2 4 1.5v3a2 2 0 0 1-2.2 2A16.5 16.5 0 0 1 4.5 5.7 2 2 0 0 1 6.5 3.5Z"/></svg></span>'
                f'<a class="card-phone" href="{html.escape(contact_phone_href)}">{html.escape(contact_phone_display)}</a></div>'
            )
        else:
            contact_rows.append(
                '<div class="contact-row"><span class="contact-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5h3l1.5 4-2 1.5a12 12 0 0 0 6 6l1.5-2 4 1.5v3a2 2 0 0 1-2.2 2A16.5 16.5 0 0 1 4.5 5.7 2 2 0 0 1 6.5 3.5Z"/></svg></span>'
                '<span class="contact-text">Телефон уточнюйте в магазині</span></div>'
            )
        if contact_rows:
            contacts_html = f'<div class="card-contacts">{"".join(contact_rows)}</div>'
        else:
            contacts_html = (
                '<div class="card-contacts">'
                '<div class="contact-row"><span class="contact-text">Контакти уточнюйте у менеджера</span></div>'
                '</div>'
            )

        spec_pills = []
        if it.get("product_type"):
            spec_pills.append(f'<span class="spec-pill spec-type">{html.escape(it["product_type"])}</span>')
        if it.get("hallmark"):
            spec_pills.append(f'<span class="spec-pill spec-probe">Проба {html.escape(it["hallmark"])}</span>')
        if it.get("size_label"):
            spec_pills.append(f'<span class="spec-pill">{html.escape(it["size_label"])}</span>')
        if it["weight_num"] is not None:
            w_str = format_weight(it["weight_num"])
            spec_pills.append(f'<span class="spec-pill">Вага {w_str} г</span>')

        specs_html = f'<div class="card-specs">{"".join(spec_pills)}</div>' if spec_pills else ""
        price_text = format_price_badge(it["price_num"])
        price_html = f'<div class="card-price">{html.escape(price_text)}</div>' if price_text else ""

        cards_html_parts.append(
            f'<article class="card" data-index="{idx}">'
            f'<div class="photo-wrap" onclick="openLightbox(\'{lightbox_url}\')">'
            f'<img src="{photo_url}" srcset="{photo_srcset}" sizes="(max-width: 640px) 92vw, (max-width: 1100px) 46vw, 340px" alt="Виріб" loading="{img_loading}"{img_fetchprio} decoding="async" onerror="this.style.display=\'none\'; this.nextElementSibling.style.display=\'flex\';">'
            '<div class="photo-fallback" style="display:none;">Фото тимчасово недоступне</div>'
            '<div class="zoom-hint" title="Збільшити фото" aria-hidden="true">'
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            '<circle cx="11" cy="11" r="7"></circle><line x1="16.2" y1="16.2" x2="21" y2="21"></line>'
            '</svg></div>'
            '</div>'
            '<div class="card-body">'
            f'{specs_html}'
            f'<div class="card-bottom">{price_html}{contacts_html}</div>'
            '</div>'
            '</article>'
        )

    cards_html = "\n".join(cards_html_parts) if cards_html_parts else (
        '<div class="empty">'
        '<div class="empty-title">Нічого не знайдено</div>'
        '<div class="empty-sub">Спробуйте змінити фільтр або скинути пошуковий запит.</div>'
        '</div>'
    )

    q_escaped = html.escape(q or "")
    metal_hidden = html.escape(metal_clean)
    cat_hidden = html.escape(cat_clean)

    prob_options = ['<option value="">Усі проби</option>']
    for p_val in available_probs:
        sel = "selected" if prob_clean == p_val else ""
        prob_options.append(f'<option value="{html.escape(p_val)}" {sel}>{html.escape(p_val)}</option>')
    prob_options_html = "".join(prob_options)

    ring_sizes = [s for s in available_sizes if s.startswith("Розмір")]
    length_sizes = [s for s in available_sizes if s.startswith("Довжина")]
    size_options = ['<option value="">Усі розміри</option>']
    if ring_sizes:
        size_options.append('<optgroup label="Кільця, розмір">')
        for s_val in ring_sizes:
            sel = "selected" if size_clean == s_val else ""
            label = s_val.replace("Розмір ", "")
            size_options.append(f'<option value="{html.escape(s_val)}" {sel}>{html.escape(label)}</option>')
        size_options.append('</optgroup>')
    if length_sizes:
        size_options.append('<optgroup label="Ланцюги, довжина">')
        for s_val in length_sizes:
            sel = "selected" if size_clean == s_val else ""
            label = s_val.replace("Довжина ", "")
            size_options.append(f'<option value="{html.escape(s_val)}" {sel}>{html.escape(label)}</option>')
        size_options.append('</optgroup>')
    size_options_html = "".join(size_options)

    sel_new = "selected" if sort_clean == "new" else ""
    sel_asc = "selected" if sort_clean == "price_asc" else ""
    sel_desc = "selected" if sort_clean == "price_desc" else ""
    wmin_val = html.escape(wmin.strip() if weight_min is not None else "")
    wmax_val = html.escape(wmax.strip() if weight_max is not None else "")
    pmin_val = html.escape(pmin.strip() if price_min is not None else "")
    pmax_val = html.escape(pmax.strip() if price_max is not None else "")

    advanced_active = bool(
        prob_clean
        or size_clean
        or weight_min is not None
        or weight_max is not None
        or price_min is not None
        or price_max is not None
    )
    details_open = " open" if advanced_active else ""
    active_count = sum(
        [
            1 if prob_clean else 0,
            1 if size_clean else 0,
            1 if (weight_min is not None or weight_max is not None) else 0,
            1 if (price_min is not None or price_max is not None) else 0,
        ]
    )
    active_badge = (
        f' <span class="filters-count">{active_count}</span>' if active_count else ""
    )

    page_html = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Ювелірна вітрина — Перший Ломбард</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/catalog.css?v=22">
</head>
<body>
  <header>
    <div class="header-inner">
      <div class="brand">
        <div class="brand-logo">{FIRST_PAWNSHOP_LOGO_SVG}</div>
        <h1>Ювелірна вітрина</h1>
      </div>
      <div class="count-badge">Показано: <b>{total_count}</b></div>
    </div>
  </header>
  <nav class="nav-section">
    <div class="metal-tabs">{metal_nav_html}</div>
    {subcat_note_html}
    <div class="subcat-chips">{subcat_nav_html}</div>
  </nav>
  <form class="filters" method="get" action="/">
    <input type="hidden" name="metal" value="{metal_hidden}">
    <input type="hidden" name="cat" value="{cat_hidden}">
    <div class="filters-top">
      <input type="text" name="q" value="{q_escaped}" placeholder="Пошук за описом (проба, вага, розмір, ціна...)">
      <button type="submit" class="search-btn">Знайти</button>
      <select name="sort" aria-label="Сортування" onchange="this.form.submit()">
        <option value="new" {sel_new}>Спочатку нові</option>
        <option value="price_asc" {sel_asc}>Ціна: від дешевших</option>
        <option value="price_desc" {sel_desc}>Ціна: від дорожчих</option>
      </select>
    </div>
    <details class="more-filters"{details_open}>
      <summary>Фільтри{active_badge}</summary>
      <div class="filter-panel">
        <div class="filter-row">
          <label class="field">
            <span class="field-label">Проба</span>
            <select name="prob" aria-label="Проба">
              {prob_options_html}
            </select>
          </label>
          <label class="field">
            <span class="field-label">Розмір / довжина</span>
            <select name="size" aria-label="Розмір або довжина">
              {size_options_html}
            </select>
          </label>
        </div>
        <div class="filter-row">
          <div class="field range-field">
            <span class="field-label">Вага, г</span>
            <div class="range-inputs">
              <input type="number" name="wmin" value="{wmin_val}" min="0" step="0.01" placeholder="від" aria-label="Вага від">
              <span class="range-sep">—</span>
              <input type="number" name="wmax" value="{wmax_val}" min="0" step="0.01" placeholder="до" aria-label="Вага до">
            </div>
          </div>
          <div class="field range-field">
            <span class="field-label">Ціна, грн</span>
            <div class="range-inputs">
              <input type="number" name="pmin" value="{pmin_val}" min="0" step="1" placeholder="від" aria-label="Ціна від">
              <span class="range-sep">—</span>
              <input type="number" name="pmax" value="{pmax_val}" min="0" step="1" placeholder="до" aria-label="Ціна до">
            </div>
          </div>
        </div>
        <div class="filter-actions">
          <button type="submit">Знайти</button>
          <a class="reset" href="/">Скинути</a>
        </div>
      </div>
    </details>
  </form>
  <main class="grid">{cards_html}</main>
  <div id="lightbox" class="lightbox" onclick="closeLightbox()">
    <img id="lightbox-img" src="" alt="Перегляд фото">
  </div>
  <script>
    function openLightbox(src) {{
      document.getElementById("lightbox-img").src = src;
      document.getElementById("lightbox").classList.add("open");
    }}
    function closeLightbox() {{
      document.getElementById("lightbox").classList.remove("open");
    }}
    document.addEventListener("keydown", function(e) {{
      if (e.key === "Escape") {{ closeLightbox(); }}
    }});
  </script>
</body>
</html>
"""
    return HTMLResponse(content=page_html)
