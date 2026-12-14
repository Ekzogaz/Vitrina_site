import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import HTMLResponse

TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")

if not TOKEN:
    raise SystemExit("Не задана переменная окружения BOT_TOKEN")
if not DATABASE_URL:
    raise SystemExit("Не задана переменная окружения DATABASE_URL")

app = FastAPI(title="Каталог ювелірних виробів")

# Скрываем внутренний код/штрихкод с витрины для покупателей
CODE_LINE_RE = re.compile(
    r"^[ \t]*(?:код|штрихкод)[ \t]*[:\-]?[ \t]*[\d ]+[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# Строка с ценой (убираем из текста описания, так как цена выводится в шапке карточки)
PRICE_LINE_RE = re.compile(
    r".*\bц[іi]н[аиу]\b.*",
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

# Определение металла по тексту/пробе: Золото / Срібло (включая пробы со звёздочкой 585*, 925*)
GOLD_WORD_RE = re.compile(r"\bзолот[а-яіїєґ]*\b", re.IGNORECASE)
SILVER_WORD_RE = re.compile(r"\b(?:сріб[а-яіїєґ]*|серебр[а-яіїєґ]*)\b", re.IGNORECASE)

GOLD_HALLMARK_RE = re.compile(
    r"(?:\bпроб[аиу]?[ \t]*[:\-]?[ \t]*)?\b(?:375|500|583|585|750|900|958)(?![\d])",
    re.IGNORECASE,
)
# Для 925 требуем либо явное указание пробы / контекста серебра, либо отсутствие ценового префикса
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

# Кэш фотографий из Telegram в памяти (до 250 фото, TTL 24 часа)
PHOTO_CACHE_MAX = 250
PHOTO_CACHE_TTL = 86400.0
_photo_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_photo_lock = threading.Lock()


def get_db_connection():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.DictCursor)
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


def _strip_price_mentions(text: str) -> str:
    # Убираем строки/фрагменты с ценой, чтобы числа вроде "7 925 грн" не принимались за пробу серебра
    cleaned = PRICE_LABELED_RE.sub(" ", text)
    cleaned = PRICE_CURRENCY_RE.sub(" ", cleaned)
    return cleaned


def detect_metal(caption: str, price_num: float | None = None) -> str:
    if not caption:
        return ""

    # 1. Сначала проверяем явное указание пробы (например "Проба 585*" или "Проба 925*")
    m_gold_hallmark = GOLD_HALLMARK_RE.search(caption)
    m_silver_hallmark = SILVER_HALLMARK_RE.search(caption)
    if m_gold_hallmark and not m_silver_hallmark:
        return "gold"
    if m_silver_hallmark and not m_gold_hallmark:
        return "silver"
    if m_gold_hallmark and m_silver_hallmark:
        return "gold" if m_gold_hallmark.start() <= m_silver_hallmark.start() else "silver"

    # 2. Проверяем явные слова "золото / срібло"
    has_gold_word = bool(GOLD_WORD_RE.search(caption))
    has_silver_word = bool(SILVER_WORD_RE.search(caption))
    if has_gold_word and not has_silver_word:
        return "gold"
    if has_silver_word and not has_gold_word:
        return "silver"

    # 3. Проверяем отдельное число 925 уже без ценовых фрагментов ("7 925 грн")
    no_price_text = _strip_price_mentions(caption)
    if SILVER_925_STANDALONE_RE.search(no_price_text):
        return "silver"

    # 4. Запасное правило по цене за грамм: < 1000 грн/г -> срібло, >= 1000 грн/г -> золото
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


def fetch_all_items() -> list[dict]:
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, photo, caption, updated_at
                FROM posts
                ORDER BY updated_at DESC
                """
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    items = []
    seen_codes: set[str] = set()

    for r in rows:
        norm_code = _normalize_barcode(r["code"])
        if norm_code and norm_code in seen_codes:
            continue
        if norm_code:
            seen_codes.add(norm_code)

        raw_cap = r["caption"] or ""
        # Сначала берём цену и металл из исходного текста (до удаления строк Ціна)
        base_cap = clean_caption_for_catalog(raw_cap, strip_prices=False)
        price_num = parse_price_value(base_cap)
        metal = detect_metal(base_cap, price_num)
        subcat = detect_subcategory(base_cap)
        weight_num = parse_weight_value(base_cap)

        # Затем убираем все строки с "Ціна ..." из текста карточки
        display_cap = clean_caption_for_catalog(raw_cap, strip_prices=True)

        items.append(
            {
                "code": r["code"],
                "photo": r["photo"],
                "caption": display_cap,
                "metal": metal,
                "subcat": subcat,
                "price_num": price_num,
                "weight_num": weight_num,
                "updated_at": float(r["updated_at"] or 0.0),
            }
        )
    return items


def json_loads_bytes(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8", errors="replace"))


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
        content_type = file_resp.headers.get("Content-Type") or "image/jpeg"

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
    if sort and sort != "new":
        params["sort"] = sort
    if not params:
        return "/"
    return "/?" + urllib.parse.urlencode(params)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def catalog_page(
    metal: str = Query(default="", max_length=20),
    cat: str = Query(default="", max_length=30),
    q: str = Query(default="", max_length=120),
    sort: str = Query(default="new"),
):
    all_items = fetch_all_items()
    metal_clean = metal if metal in ("gold", "silver") else ""
    valid_cats = {slug for slug, _ in SUBCATEGORIES}
    cat_clean = cat if cat in valid_cats else ""
    query_clean = (q or "").strip().lower()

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
        and (not query_clean or query_clean in (it["caption"] or "").lower())
    ]

    if sort == "price_asc":
        items.sort(key=lambda x: (x["price_num"] is None, x["price_num"] or 0.0, -x["updated_at"]))
    elif sort == "price_desc":
        items.sort(key=lambda x: (x["price_num"] is None, -(x["price_num"] or 0.0), -x["updated_at"]))
    else:
        items.sort(key=lambda x: -x["updated_at"])

    total_count = len(items)

    metal_tabs = [
        ("", "Всі вироби", total_all),
        ("gold", "Золото", total_gold),
        ("silver", "Срібло", total_silver),
    ]
    metal_html_parts = []
    for m_slug, m_label, m_cnt in metal_tabs:
        active_cls = "active" if metal_clean == m_slug else ""
        href = html.escape(build_url(metal=m_slug, cat=cat_clean, q=q, sort=sort))
        metal_html_parts.append(
            f'<a class="tab-btn {active_cls}" href="{href}">'
            f'<span>{html.escape(m_label)}</span>'
            f'<span class="pill-count">{m_cnt}</span>'
            f'</a>'
        )
    metal_nav_html = "\n".join(metal_html_parts)

    subcat_html_parts = []
    all_sub_active = "active" if not cat_clean else ""
    all_sub_href = html.escape(build_url(metal=metal_clean, cat="", q=q, sort=sort))
    subcat_html_parts.append(
        f'<a class="chip-btn {all_sub_active}" href="{all_sub_href}">Усі категорії <span>({len(by_metal)})</span></a>'
    )

    for slug, title in SUBCATEGORIES:
        active_cls = "active" if cat_clean == slug else ""
        href = html.escape(build_url(metal=metal_clean, cat=slug, q=q, sort=sort))
        cnt = subcat_counts.get(slug, 0)
        subcat_html_parts.append(
            f'<a class="chip-btn {active_cls}" href="{href}">{html.escape(title)} <span>({cnt})</span></a>'
        )
    subcat_nav_html = "\n".join(subcat_html_parts)

    cards_html_parts = []
    for it in items:
        photo_url = f"/photo/{urllib.parse.quote(it['photo'], safe='')}"
        caption_escaped = html.escape(it["caption"] or "Опис відсутній").replace("\n", "<br>")

        badges = []
        if it["metal"] == "gold":
            badges.append('<span class="badge badge-gold">Золото</span>')
        elif it["metal"] == "silver":
            badges.append('<span class="badge badge-silver">Срібло</span>')

        if it["weight_num"] is not None:
            w_str = f"{it['weight_num']:g}".replace(".", ",")
            badges.append(f'<span class="badge badge-meta">{w_str} г</span>')

        badges_html = f'<div class="card-badges">{"".join(badges)}</div>' if badges else ""
        price_text = format_price_badge(it["price_num"])
        price_html = f'<div class="card-price">{html.escape(price_text)}</div>' if price_text else ""

        cards_html_parts.append(
            '<article class="card">'
            f'<div class="photo-wrap" onclick="openLightbox(\'{photo_url}\')">'
            f'{badges_html}'
            f'<img src="{photo_url}" alt="Виріб" loading="lazy" onerror="this.style.display=\'none\'; this.nextElementSibling.style.display=\'flex\';">'
            '<div class="photo-fallback" style="display:none;">Фото тимчасово недоступне</div>'
            '<div class="zoom-hint" title="Збільшити фото">&#128269;</div>'
            '</div>'
            '<div class="card-body">'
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
    sel_new = "selected" if sort == "new" else ""
    sel_asc = "selected" if sort == "price_asc" else ""
    sel_desc = "selected" if sort == "price_desc" else ""

    page_html = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Ювелірна вітрина — Каталог виробів</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg: #faf8f5;
    --surface: #ffffff;
    --surface-soft: #f4efe8;
    --text: #1c1917;
    --muted: #6b645c;
    --border: #e8e1d7;
    --gold: #b4833e;
    --gold-light: #f9f3e8;
    --gold-border: #e6d2b1;
    --silver: #5b6777;
    --silver-light: #eef2f6;
    --silver-border: #cfd8e3;
    --shadow-sm: 0 2px 10px rgba(28, 25, 23, 0.04);
    --shadow-md: 0 10px 28px rgba(28, 25, 23, 0.09);
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    -webkit-font-smoothing: antialiased;
  }}

  /* Шапка */
  header {{
    background: rgba(255, 255, 255, 0.92);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
    padding: 14px 20px;
    position: sticky;
    top: 0;
    z-index: 20;
  }}
  .header-inner {{
    max-width: 1240px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    justify-content: space-between;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .brand-mark {{
    width: 34px;
    height: 34px;
    border-radius: 10px;
    background: linear-gradient(135deg, #cfa15a 0%, #9b6c29 100%);
    color: #fff;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 16px;
    box-shadow: 0 3px 10px rgba(180, 131, 62, 0.28);
  }}
  h1 {{
    margin: 0;
    font-family: "Cormorant Garamond", Georgia, serif;
    font-size: 26px;
    font-weight: 700;
    letter-spacing: 0.2px;
    color: var(--text);
    line-height: 1.1;
  }}
  .count-badge {{
    font-size: 13px;
    font-weight: 500;
    color: var(--muted);
    background: var(--surface-soft);
    padding: 6px 14px;
    border-radius: 999px;
    border: 1px solid var(--border);
  }}
  .count-badge b {{
    color: var(--text);
    font-weight: 700;
  }}

  /* Навигация */
  .nav-section {{
    max-width: 1240px;
    margin: 18px auto 0;
    padding: 0 20px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .metal-tabs {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }}
   .tab-btn {{
    text-decoration: none;
    padding: 10px 18px;
    border-radius: 12px;
    font-size: 14px;
    font-weight: 600;
    background: var(--surface);
    color: var(--text);
    border: 1px solid var(--border);
    display: inline-flex;
    align-items: center;
    gap: 8px;
    transition: all 0.18s ease;
    box-shadow: var(--shadow-sm);
  }}
  .tab-btn:hover {{
    border-color: var(--gold);
    transform: translateY(-1px);
  }}
  .tab-btn .pill-count {{
    font-size: 12px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    background: var(--surface-soft);
    color: var(--muted);
  }}
  .tab-btn.active {{
    background: var(--text);
    color: #ffffff;
    border-color: var(--text);
  }}
  .tab-btn.active .pill-count {{
    background: rgba(255, 255, 255, 0.18);
    color: #ffffff;
  }}

  .subcat-chips {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .chip-btn {{
    text-decoration: none;
    padding: 7px 14px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 500;
    background: var(--surface);
    color: var(--muted);
    border: 1px solid var(--border);
    transition: all 0.16s ease;
  }}
  .chip-btn span {{
    opacity: 0.75;
    font-size: 12px;
  }}
  .chip-btn:hover {{
    border-color: var(--gold);
    color: var(--text);
  }}
  .chip-btn.active {{
    background: var(--gold);
    color: #ffffff;
    border-color: var(--gold);
    font-weight: 600;
    box-shadow: 0 3px 10px rgba(180, 131, 62, 0.25);
  }}
  .chip-btn.active span {{
    opacity: 0.95;
  }}

  /* Фильтры и поиск */
  .filters {{
    max-width: 1240px;
    margin: 14px auto 0;
    padding: 0 20px;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
  }}
  .filters input, .filters select, .filters button {{
    height: 42px;
    border-radius: 11px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    font-family: inherit;
    font-size: 14px;
    padding: 0 14px;
    transition: border-color 0.16s ease, box-shadow 0.16s ease;
  }}
  .filters input {{
    flex: 1 1 250px;
    min-width: 180px;
  }}
  .filters input:focus, .filters select:focus {{
    outline: none;
    border-color: var(--gold);
    box-shadow: 0 0 0 3px rgba(180, 131, 62, 0.14);
  }}
  .filters button {{
    background: var(--gold);
    color: #fff;
    border: none;
    padding: 0 20px;
    cursor: pointer;
    font-weight: 600;
    box-shadow: 0 3px 10px rgba(180, 131, 62, 0.24);
  }}
  .filters button:hover {{
    background: #9f7132;
  }}
  .filters a.reset {{
    display: inline-flex;
    align-items: center;
    height: 42px;
    padding: 0 12px;
    color: var(--muted);
    text-decoration: none;
    font-size: 13px;
    font-weight: 500;
  }}
  .filters a.reset:hover {{
    color: var(--text);
  }}

  /* Сетка карточек */
  .grid {{
    max-width: 1240px;
    margin: 20px auto 48px;
    padding: 0 20px;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(265px, 1fr));
    gap: 18px;
  }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    box-shadow: var(--shadow-sm);
    transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
  }}
  .card:hover {{
    transform: translateY(-3px);
    box-shadow: var(--shadow-md);
    border-color: var(--gold-border);
  }}
  .photo-wrap {{
    width: 100%;
    aspect-ratio: 1 / 1;
    background: #ffffff;
    border-bottom: 1px solid var(--border);
    cursor: zoom-in;
    overflow: hidden;
    position: relative;
    padding: 8px;
  }}
  .photo-wrap img {{
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
    border-radius: 10px;
    transition: transform 0.25s ease;
  }}
  .card:hover .photo-wrap img {{
    transform: scale(1.02);
  }}
  .card-badges {{
    position: absolute;
    top: 10px;
    left: 10px;
    z-index: 2;
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    pointer-events: none;
  }}
  .badge {{
    font-size: 11px;
    font-weight: 600;
    padding: 4px 9px;
    border-radius: 999px;
    letter-spacing: 0.2px;
    backdrop-filter: blur(6px);
  }}
  .badge-gold {{
    background: var(--gold-light);
    color: #8a5d1f;
    border: 1px solid var(--gold-border);
  }}
  .badge-silver {{
    background: var(--silver-light);
    color: #3f4d5e;
    border: 1px solid var(--silver-border);
  }}
  .badge-meta {{
    background: rgba(255, 255, 255, 0.92);
    color: var(--text);
    border: 1px solid var(--border);
  }}
  .zoom-hint {{
    position: absolute;
    right: 10px;
    bottom: 10px;
    width: 30px;
    height: 30px;
    border-radius: 50%;
    background: rgba(255, 255, 255, 0.9);
    border: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 13px;
    opacity: 0.75;
    pointer-events: none;
  }}
  .photo-fallback {{
    width: 100%;
    height: 100%;
    align-items: center;
    justify-content: center;
    color: var(--muted);
    font-size: 13px;
    padding: 12px;
    text-align: center;
    background: var(--surface-soft);
    border-radius: 10px;
  }}
  .card-body {{
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    flex: 1;
  }}
  .card-price {{
    font-size: 18px;
    font-weight: 700;
    color: var(--gold);
    letter-spacing: -0.2px;
  }}
  .caption {{
    font-size: 13.5px;
    line-height: 1.5;
    color: #2c2723;
    white-space: normal;
    word-break: break-word;
  }}

  /* Пустое состояние */
  .empty {{
    grid-column: 1 / -1;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 48px 24px;
    text-align: center;
  }}
  .empty-title {{
    font-family: "Cormorant Garamond", Georgia, serif;
    font-size: 24px;
    font-weight: 700;
    margin-bottom: 6px;
  }}
  .empty-sub {{
    font-size: 14px;
    color: var(--muted);
  }}

  /* Лайтбокс */
  .lightbox {{
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(18, 16, 14, 0.88);
    backdrop-filter: blur(6px);
    z-index: 100;
    align-items: center;
    justify-content: center;
    padding: 20px;
    cursor: zoom-out;
  }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{
    max-width: 100%;
    max-height: 90vh;
    border-radius: 14px;
    background: #fff;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
  }}

  @media (max-width: 600px) {{
    h1 {{ font-size: 22px; }}
    .grid {{
      grid-template-columns: repeat(auto-fill, minmax(165px, 1fr));
      gap: 12px;
      padding: 0 12px;
    }}
    .nav-section, .filters {{ padding: 0 12px; }}
    .card-body {{ padding: 12px; gap: 8px; }}
    .card-price {{ font-size: 16px; }}
    .caption {{ font-size: 12.5px; }}
  }}
</style>
</head>
<body>
  <header>
    <div class="header-inner">
      <div class="brand">
        <div class="brand-mark">&#9830;</div>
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
