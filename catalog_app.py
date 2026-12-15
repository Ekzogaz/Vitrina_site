import html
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
    r"(?:ваг[аиу][ \t]*[:\-]?[ \t]*)?"
    r"(\d+(?:[.,]\d+)?)[ \t]*(?:г\.?|гр\.?|грам[а-яіїєґ]*|g)\b",
    re.IGNORECASE,
)

# Извлечение размера: например "Розмір 17.5", "Размер 18", "Розмір 50 см"
SIZE_EXTRACT_RE = re.compile(
    r"\b(?:розмір|размер|р-р|розм\.?)[ \t]*[:\-]?[ \t]*(\d+(?:[.,]\d+)?(?:\s*(?:см|мм))?)",
    re.IGNORECASE,
)

# Определение металла по тексту/пробе: Золото / Срібло
GOLD_WORD_RE = re.compile(r"\bзолот[а-яіїєґ]*\b", re.IGNORECASE)
SILVER_WORD_RE = re.compile(r"\b(?:сріб[а-яіїєґ]*|серебр[а-яіїєґ]*)\b", re.IGNORECASE)

GOLD_HALLMARK_RE = re.compile(
    r"(?:\bпроб[аиу]?[ \t]*[:\-]?[ \t]*)?\b(?:375|500|583|585|750|900|958)(?![\d])",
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
]

SUBCAT_PATTERNS = [
    ("obruchky", re.compile(r"\bобруч[а-яіїєґ]*\b", re.IGNORECASE)),
    ("kabluchky", re.compile(r"\b(?:каблуч[а-яіїєґ]*|кільц[а-яіїєґ]*|колец[а-яіїєґ]*|кольц[а-яіїєґ]*|перст[а-яіїєґ]*|печатк[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("lantsyuhy", re.compile(r"\b(?:ланцю[а-яіїєґ]*|цеп[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("braslety", re.compile(r"\bбраслет[а-яіїєґ]*\b", re.IGNORECASE)),
    ("serezhky", re.compile(r"\b(?:сереж[а-яіїєґ]*|серьг[а-яіїєґ]*|пусет[а-яіїєґ]*)\b", re.IGNORECASE)),
    ("pidvisky", re.compile(r"\b(?:підвіс[а-яіїєґ]*|подвес[а-яіїєґ]*|кулон[а-яіїєґ]*|хрест[а-яіїєґ]*|крест[а-яіїєґ]*|ладанк[а-яіїєґ]*)\b", re.IGNORECASE)),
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
}

# Логотип «ПЕРШИЙ ЛОМБАРД» в шапке
FIRST_PAWNSHOP_LOGO_SVG = """<svg viewBox="0 0 180 56" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Перший Ломбард">
  <text x="2" y="21" fill="#4b5257" font-family="Arial Black, Impact, Inter, sans-serif" font-size="20" font-weight="900" letter-spacing="-0.4">ПЕРШИЙ</text>
  <circle cx="101" cy="4.5" r="2.6" fill="#d92b2b"/>
  <text x="2" y="42" fill="#4b5257" font-family="Arial Black, Impact, Inter, sans-serif" font-size="18.5" font-weight="900" letter-spacing="-0.3">ЛОМБАРД</text>
  <rect x="2" y="47" width="35" height="5" fill="#c81e1e"/>
  <rect x="37" y="47" width="35" height="5" fill="#1d86c8"/>
  <rect x="72" y="47" width="35" height="5" fill="#f7e84b"/>
  <rect x="107" y="47" width="35" height="5" fill="#177a3b"/>
  <rect x="142" y="47" width="36" height="5" fill="#8b6fb0"/>
</svg>"""

# Кэш фотографий из Telegram в памяти (до 250 фото, TTL 24 часа)
PHOTO_CACHE_MAX = 250
PHOTO_CACHE_TTL = 86400.0
_photo_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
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
    return _parse_num(m.group(1))


def parse_size_value(caption: str) -> str:
    if not caption:
        return ""
    m = SIZE_EXTRACT_RE.search(caption)
    if not m:
        return ""
    raw = re.sub(r"\s+", " ", m.group(1).strip()).replace(".", ",")
    return f"Розмір {raw}"


def _strip_price_mentions(text: str) -> str:
    cleaned = PRICE_LABELED_RE.sub(" ", text)
    cleaned = PRICE_CURRENCY_RE.sub(" ", cleaned)
    return cleaned


def detect_metal(caption: str, price_num: float | None = None) -> str:
    if not caption:
        return ""

    m_gold_hallmark = GOLD_HALLMARK_RE.search(caption)
    m_silver_hallmark = SILVER_HALLMARK_RE.search(caption)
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

    no_price_text = _strip_price_mentions(caption)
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
) -> str:
    parts = [display_cap, base_cap]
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
        display_cap = clean_caption_for_catalog(raw_cap, strip_prices=True)
        search_blob = _build_search_blob(display_cap, base_cap, price_num, weight_num, size_label)

        items.append(
            {
                "code": r["code"],
                "photo": r["photo"],
                "caption": display_cap,
                "search_blob": search_blob,
                "metal": metal,
                "subcat": subcat,
                "price_num": price_num,
                "weight_num": weight_num,
                "size_label": size_label,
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
def get_photo(file_id: str):
    if not file_id or len(file_id) > 256:
        raise HTTPException(status_code=400, detail="Некорректный file_id")

    now = time.time()
    with _photo_lock:
        cached = _photo_cache.get(file_id)
        if cached is not None:
            ts, content, ctype = cached
            if now - ts < PHOTO_CACHE_TTL:
                _photo_cache.move_to_end(file_id)
                return Response(
                    content=content,
                    media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"},
                )
            else:
                _photo_cache.pop(file_id, None)

    try:
        content, ctype = _download_telegram_photo(file_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Фото недоступно")

    with _photo_lock:
        _photo_cache[file_id] = (now, content, ctype)
        _photo_cache.move_to_end(file_id)
        while len(_photo_cache) > PHOTO_CACHE_MAX:
            _photo_cache.popitem(last=False)

    return Response(
        content=content,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=86400"},
    )


def build_url(metal: str = "", cat: str = "", q: str = "", sort: str = "new") -> str:
    params = {}
    if metal:
        params["metal"] = metal
    if cat:
        params["cat"] = cat
    if q:
        params["q"] = q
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
<link rel="stylesheet" href="/static/catalog.css?v=5">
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

    total_all = len(all_items)
    total_gold = sum(1 for it in all_items if it["metal"] == "gold")
    total_silver = sum(1 for it in all_items if it["metal"] == "silver")

    by_metal = [
        it for it in all_items
        if not metal_clean or it["metal"] == metal_clean
    ]

    subcat_counts = {slug: 0 for slug, _ in SUBCATEGORIES}
    for it in by_metal:
        if it["subcat"] in subcat_counts:
            subcat_counts[it["subcat"]] += 1

    items = [
        it for it in by_metal
        if (not cat_clean or it["subcat"] == cat_clean)
        and (
            not query_tokens
            or all(tok in it["search_blob"] for tok in query_tokens)
        )
    ]

    if sort_clean == "price_asc":
        items.sort(key=lambda x: (x["price_num"] is None, x["price_num"] or 0.0, -x["updated_at"]))
    elif sort_clean == "price_desc":
        items.sort(key=lambda x: (x["price_num"] is None, -(x["price_num"] or 0.0), -x["updated_at"]))
    else:
        items.sort(key=lambda x: -x["updated_at"])

    total_count = len(items)

    metal_tabs = [
        ("", "Всі вироби", total_all, ""),
        ("gold", "Золото", total_gold, "tab-gold"),
        ("silver", "Срібло", total_silver, "tab-silver"),
    ]
    metal_html_parts = []
    for m_slug, m_label, m_cnt, extra_cls in metal_tabs:
        active_cls = "active" if metal_clean == m_slug else ""
        cls_attr = f"tab-btn {extra_cls} {active_cls}".strip()
        href = html.escape(build_url(metal=m_slug, cat=cat_clean, q=q, sort=sort_clean))
        metal_html_parts.append(
            f'<a class="{cls_attr}" href="{href}">'
            f'<span>{html.escape(m_label)}</span>'
            f'<span class="pill-count">{m_cnt}</span>'
            f'</a>'
        )
    metal_nav_html = "\n".join(metal_html_parts)

    subcat_html_parts = []
    all_sub_active = "active" if not cat_clean else ""
    all_sub_href = html.escape(build_url(metal=metal_clean, cat="", q=q, sort=sort_clean))
    all_icon = SUBCAT_ICONS["all"]
    subcat_html_parts.append(
        f'<a class="chip-btn {all_sub_active}" href="{all_sub_href}">'
        f'<span class="cat-icon">{all_icon}</span>'
        f'<span>Усі категорії <span>({len(by_metal)})</span></span>'
        f'</a>'
    )

    for slug, title in SUBCATEGORIES:
        active_cls = "active" if cat_clean == slug else ""
        href = html.escape(build_url(metal=metal_clean, cat=slug, q=q, sort=sort_clean))
        cnt = subcat_counts.get(slug, 0)
        icon_svg = SUBCAT_ICONS.get(slug, "")
        subcat_html_parts.append(
            f'<a class="chip-btn {active_cls}" href="{href}">'
            f'<span class="cat-icon">{icon_svg}</span>'
            f'<span>{html.escape(title)} <span>({cnt})</span></span>'
            f'</a>'
        )
    subcat_nav_html = "\n".join(subcat_html_parts)

    cards_html_parts = []
    for it in items:
        photo_url = f"/photo/{urllib.parse.quote(it['photo'], safe='')}"
        caption_escaped = html.escape(it["caption"] or "Опис відсутній").replace("\n", "<br>")

        spec_pills = []
        if it.get("size_label"):
            spec_pills.append(f'<span class="spec-pill">{html.escape(it["size_label"])}</span>')
        if it["weight_num"] is not None:
            w_str = f"{it['weight_num']:g}".replace(".", ",")
            spec_pills.append(f'<span class="spec-pill">Вага {w_str} г</span>')

        specs_html = f'<div class="card-specs">{"".join(spec_pills)}</div>' if spec_pills else ""
        price_text = format_price_badge(it["price_num"])
        price_html = f'<div class="card-price">{html.escape(price_text)}</div>' if price_text else ""

        cards_html_parts.append(
            '<article class="card">'
            f'<div class="photo-wrap" onclick="openLightbox(\'{photo_url}\')">'
            f'<img src="{photo_url}" alt="Виріб" loading="lazy" onerror="this.style.display=\'none\'; this.nextElementSibling.style.display=\'flex\';">'
            '<div class="photo-fallback" style="display:none;">Фото тимчасово недоступне</div>'
            '<div class="zoom-hint" title="Збільшити фото">&#128269;</div>'
            '</div>'
            '<div class="card-body">'
            f'{specs_html}'
            f'{price_html}'
            f'<div class="caption">{caption_escaped}</div>'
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
    sel_new = "selected" if sort_clean == "new" else ""
    sel_asc = "selected" if sort_clean == "price_asc" else ""
    sel_desc = "selected" if sort_clean == "price_desc" else ""

    page_html = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Ювелірна вітрина — Перший Ломбард</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/catalog.css?v=5">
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
    <div class="subcat-chips">{subcat_nav_html}</div>
  </nav>
  <form class="filters" method="get" action="/">
    <input type="hidden" name="metal" value="{metal_hidden}">
    <input type="hidden" name="cat" value="{cat_hidden}">
    <input type="text" name="q" value="{q_escaped}" placeholder="Пошук за описом (проба, вага, розмір, ціна...)">
    <select name="sort" onchange="this.form.submit()">
      <option value="new" {sel_new}>Спочатку нові</option>
      <option value="price_asc" {sel_asc}>Ціна: від дешевших</option>
      <option value="price_desc" {sel_desc}>Ціна: від дорожчих</option>
    </select>
    <button type="submit">Знайти</button>
    <a class="reset" href="/">Скинути</a>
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
      if (e.key === "Escape") closeLightbox();
    }});
  </script>
</body>
</html>
"""
    return HTMLResponse(content=page_html)
