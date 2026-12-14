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

app = FastAPI(title="Каталог виробів")

# Код и строка с кодом — скрываем с витрины для покупателей
CODE_LINE_RE = re.compile(
    r"^[ \t]*(?:код|штрихкод)[ \t]*[:\-]?[ \t]*[\d ]+[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
PRICE_EXTRACT_RE = re.compile(
    r"(?:Ціна[ \t]*:?[ \t]*)?"
    r"(\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"[ \t]*(?:грнн|грн\.?|uah|₴)",
    re.IGNORECASE,
)

# Определение металла: Золото / Срібло
GOLD_RE = re.compile(
    r"(?:\bзолот[а-яіїєґ]*\b|\b(?:375|500|583|585|750|900|958)\b)",
    re.IGNORECASE,
)
SILVER_RE = re.compile(
    r"(?:\bсріб[а-яіїєґ]*\b|\bсеребр[а-яіїєґ]*\b|\b(?:800|830|875|925)\b)",
    re.IGNORECASE,
)

# Определение подкатегорий (обручки проверяем раньше каблучок)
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

# Простой кэш картинок из Telegram в памяти (до ~250 фото, TTL 24 часа)
PHOTO_CACHE_MAX = 250
PHOTO_CACHE_TTL = 86400.0
_photo_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_photo_lock = threading.Lock()


def get_db_connection():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.DictCursor)
    conn.autocommit = True
    return conn


def clean_caption_for_catalog(raw_caption: str) -> str:
    if not raw_caption:
        return ""
    text = raw_caption.replace("\r\n", "\n").replace("\r", "\n")
    text = CODE_LINE_RE.sub("", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
    return text


def detect_metal(caption: str) -> str:
    if not caption:
        return ""
    if SILVER_RE.search(caption):
        return "silver"
    if GOLD_RE.search(caption):
        return "gold"
    return ""


def detect_subcategory(caption: str) -> str:
    if not caption:
        return ""
    for slug, pattern in SUBCAT_PATTERNS:
        if pattern.search(caption):
            return slug
    return ""


def parse_price_value(caption: str) -> float | None:
    if not caption:
        return None
    m = PRICE_EXTRACT_RE.search(caption)
    if not m:
        return None
    cleaned = m.group(1).replace("\u00a0", "").replace(" ", "")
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
    for r in rows:
        raw_cap = r["caption"] or ""
        clean_cap = clean_caption_for_catalog(raw_cap)
        price_num = parse_price_value(clean_cap)
        items.append(
            {
                "code": r["code"],
                "photo": r["photo"],
                "caption": clean_cap,
                "metal": detect_metal(clean_cap),
                "subcat": detect_subcategory(clean_cap),
                "price_num": price_num,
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

    # Счётчики для основных категорий
    total_all = len(all_items)
    total_gold = sum(1 for it in all_items if it["metal"] == "gold")
    total_silver = sum(1 for it in all_items if it["metal"] == "silver")

    # Фильтрация по металлу
    by_metal = [
        it for it in all_items
        if not metal_clean or it["metal"] == metal_clean
    ]

    # Счётчики подкатегорий внутри выбранного металла
    subcat_counts = {slug: 0 for slug, _ in SUBCATEGORIES}
    for it in by_metal:
        if it["subcat"] in subcat_counts:
            subcat_counts[it["subcat"]] += 1

    # Фильтрация по подкатегории и поисковому запросу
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

    # Основные кнопки: Всі / Золото / Срібло
    metal_tabs = [
        ("", f"Всі вироби ({total_all})"),
        ("gold", f"Золото ({total_gold})"),
        ("silver", f"Срібло ({total_silver})"),
    ]
    metal_html_parts = []
    for m_slug, m_label in metal_tabs:
        active_cls = "active" if metal_clean == m_slug else ""
        href = html.escape(build_url(metal=m_slug, cat=cat_clean, q=q, sort=sort))
        metal_html_parts.append(f'<a class="tab-btn {active_cls}" href="{href}">{html.escape(m_label)}</a>')
    metal_nav_html = "
".join(metal_html_parts)

    # Кнопки подкатегорий
    subcat_html_parts = []
    all_sub_active = "active" if not cat_clean else ""
    all_sub_href = html.escape(build_url(metal=metal_clean, cat="", q=q, sort=sort))
    subcat_html_parts.append(f'<a class="chip-btn {all_sub_active}" href="{all_sub_href}">Усі категорії ({len(by_metal)})</a>')

    for slug, title in SUBCATEGORIES:
        active_cls = "active" if cat_clean == slug else ""
        href = html.escape(build_url(metal=metal_clean, cat=slug, q=q, sort=sort))
        cnt = subcat_counts.get(slug, 0)
        subcat_html_parts.append(f'<a class="chip-btn {active_cls}" href="{href}">{html.escape(title)} ({cnt})</a>')
    subcat_nav_html = "
".join(subcat_html_parts)

    cards_html_parts = []
    for it in items:
        photo_url = f"/photo/{urllib.parse.quote(it['photo'], safe='')}"
        caption_escaped = html.escape(it["caption"] or "Опис відсутній").replace("\n", "<br>")
        cards_html_parts.append(
            f"""
            <article class="card">
                <div class="photo-wrap" onclick="openLightbox('{photo_url}')">
                    <img src="{photo_url}" alt="Виріб" loading="lazy" onerror="this.style.display='none'; this.nextElementSibling.style.display='flex';">
                    <div class="photo-fallback" style="display:none;">Фото тимчасово недоступне</div>
                </div>
                <div class="card-body">
                    <div class="caption">{caption_escaped}</div>
                </div>
            </article>
            """
        )

    cards_html = "
".join(cards_html_parts) if cards_html_parts else (
        '<div class="empty">У цій категорії за вашим запитом виробів не знайдено.</div>'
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
<title>Каталог виробів</title>
<style>
  :root {{
    --bg: #f6f7f9;
    --card: #ffffff;
    --text: #18191c;
    --muted: #666c78;
    --border: #e5e8ee;
    --accent: #1f6feb;
    --gold: #b58319;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  header {{
    background: var(--card);
    border-bottom: 1px solid var(--border);
    padding: 14px 20px;
    position: sticky;
    top: 0;
    z-index: 10;
  }}
  .header-inner {{
    max-width: 1200px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    justify-content: space-between;
  }}
  h1 {{
    margin: 0;
    font-size: 20px;
    font-weight: 700;
  }}
  .count-badge {{
    font-size: 14px;
    color: var(--muted);
    background: var(--bg);
    padding: 6px 12px;
    border-radius: 999px;
    border: 1px solid var(--border);
  }}
  .nav-section {{
    max-width: 1200px;
    margin: 14px auto 0;
    padding: 0 20px;
    display: flex;
    flex-direction: column;
    gap: 10px;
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
    font-size: 15px;
    font-weight: 600;
    background: var(--card);
    color: var(--text);
    border: 1px solid var(--border);
    transition: 0.15s ease;
  }}
  .tab-btn.active {{
    background: var(--text);
    color: #ffffff;
    border-color: var(--text);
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
    background: var(--card);
    color: var(--muted);
    border: 1px solid var(--border);
    transition: 0.15s ease;
  }}
  .chip-btn:hover {{
    color: var(--text);
    border-color: #cfd5df;
  }}
  .chip-btn.active {{
    background: var(--accent);
    color: #ffffff;
    border-color: var(--accent);
  }}
  .filters {{
    max-width: 1200px;
    margin: 14px auto 0;
    padding: 0 20px;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
  }}
  .filters input, .filters select, .filters button {{
    height: 40px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    font-size: 14px;
    padding: 0 12px;
  }}
  .filters input {{
    flex: 1 1 240px;
    min-width: 180px;
  }}
  .filters button {{
    background: var(--accent);
    color: #fff;
    border: none;
    padding: 0 18px;
    cursor: pointer;
    font-weight: 600;
  }}
  .filters a.reset {{
    display: inline-flex;
    align-items: center;
    height: 40px;
    padding: 0 12px;
    color: var(--muted);
    text-decoration: none;
    font-size: 14px;
  }}
  .grid {{
    max-width: 1200px;
    margin: 18px auto 40px;
    padding: 0 20px;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
    gap: 16px;
  }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }}
  .photo-wrap {{
    width: 100%;
    aspect-ratio: 1 / 1;
    background: #eef0f4;
    cursor: pointer;
    overflow: hidden;
    position: relative;
  }}
  .photo-wrap img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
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
  }}
  .card-body {{
    padding: 14px;
    font-size: 14px;
    line-height: 1.45;
    white-space: normal;
    word-break: break-word;
  }}
  .empty {{
    grid-column: 1 / -1;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 36px;
    text-align: center;
    color: var(--muted);
  }}
  .lightbox {{
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.85);
    z-index: 100;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{
    max-width: 100%;
    max-height: 90vh;
    border-radius: 10px;
  }}
</style>
</head>
<body>
  <header>
    <div class="header-inner">
      <h1>Каталог виробів</h1>
      <div class="count-badge">Показано: <b>{total_count}</b></div>
    </div>
  </header>

  <nav class="nav-section">
    <div class="metal-tabs">
      {metal_nav_html}
    </div>
    <div class="subcat-chips">
      {subcat_nav_html}
    </div>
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

  <main class="grid">
    {cards_html}
  </main>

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
  </script>
</body>
</html>
"""
    return HTMLResponse(content=page_html)
