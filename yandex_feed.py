"""YML-фид для Яндекс Бизнеса / Яндекс Карт.

Источник — ЖИВОЙ каталог Flowwow (все активные товары), кэш 1 час.
Новый товар, созданный ботом на Flowwow, сам попадает в фид → Яндекс Бизнес
подтягивает его по ссылке автоматически (источник «YML-фид» в кабинете).

Цены = как на сайте Tilda (base × 1.1, округление до десятков) — правило владельца.
SEO: названия/описания с ключами («купить букет», «доставка цветов», «Санкт-Петербург») —
поиск Карт идёт по товарам и влияет на позицию компании (справка Яндекс Бизнеса).
Правила Яндекс Бизнеса: в текстах НЕЛЬЗЯ ссылки и телефоны — вычищаем.

ЖЕЛЕЗНЫЕ ПРАВИЛА ВЛАДЕЛИЦЫ (10.12):
- Ссылка на товар — ВСЕГДА только Tilda (ren-flowers.ru). Ссылка на Flowwow
  ЗАПРЕЩЕНА: там другая цена и большая комиссия. Нет совпадения в Tilda —
  товар идёт без ссылки.
- Тексты строго под тип товара: комнатным растениям — категория «Комнатные
  растения» и тексты про растение (НИКОГДА «авторский букет от флориста»);
  вазам/кашпо — про интерьер без ухода за срезкой; зимним (sub 454) и
  новогодним (sub 452) — зимние поводы и уход; букетам — как раньше.
"""

import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import httpx

from config import config

logger = logging.getLogger(__name__)

CACHE_TTL = 3600  # сек
_cache = {"ts": 0.0, "xml": ""}

EMOJI_RX = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️←-⇿⌀-⏿\U0001F1E6-\U0001F1FF‍]")
URL_RX = re.compile(r"https?://\S+|www\.\S+", re.I)
PHONE_RX = re.compile(r"[+8][\s(]?\d{3}[\s)\d-]{7,}")

CATS = {"1": "Авторские букеты", "2": "Монобукеты", "3": "Цветы поштучно",
        "4": "Вазы и кашпо", "5": "Композиции и декор", "6": "Комнатные растения",
        "7": "Зимние букеты", "8": "Новогодние композиции"}

DECOR_WORDS = ("ваза", "кашпо", "кружка", "подсвечник")

# SEO-хвосты по типу товара (влияют на поиск по товарам в Картах).
# ВАЖНО (правило владелицы 10–12.12): тексты строго под тип товара — растению
# нельзя «авторский букет», вазе нельзя уход за срезкой и т.п.
SEO_TAIL = {
    "mono": "монобукет, купить в Санкт-Петербурге с доставкой",
    "author": "авторский букет от флориста, доставка цветов по СПб",
    "piece": "свежие цветы поштучно, Санкт-Петербург",
    "decor": "для букетов и интерьера, цветочная студия REN СПб",
    "plant": "комнатное растение в горшке, доставка по Санкт-Петербургу",
    "winter": "зимний новогодний букет, доставка по Санкт-Петербургу",
    "nc": "новогодняя композиция, доставка по Санкт-Петербургу",
}

# SEO-ключи для добивки описания до ~3000 знаков (правило владелицы 12.12:
# лимит описания в ЯБ 3000 — используем по максимуму для ранжирования в Картах)
SEO_KEYS = {
    "1": "авторский букет с доставкой спб, букет от флориста санкт-петербург, "
         "купить букет в спб, необычный букет на заказ, доставка цветов сегодня",
    "2": "монобукет спб, монобукет с доставкой, купить монобукет в санкт-петербурге, "
         "букет из одного вида цветов, доставка цветов спб",
    "3": "цветы поштучно спб, купить цветы поштучно с доставкой, свежие срезанные "
         "цветы санкт-петербург, доставка цветов сегодня",
    "4": "вазы для цветов купить спб, кашпо для растений санкт-петербург, "
         "керамическая ваза для букета, декор для интерьера спб",
    "5": "цветочная композиция спб, композиция из цветов с доставкой, купить "
         "композицию в корзине спб, оригинальный подарок с доставкой",
    "6": "комнатные растения спб, купить комнатное растение в горшке, растения "
         "с доставкой санкт-петербург, зелёные растения для дома и офиса",
    "7": "зимний букет спб, новогодний букет с доставкой, рождественский букет, "
         "букет с нобилисом и елью, зимние цветы санкт-петербург, букет на новый "
         "год, новогодний подарок спб, доставка зимних букетов по спб",
    "8": "новогодняя композиция спб, композиция на новый год с доставкой, "
         "новогодний подарок коллегам, рождественская композиция, декор на "
         "новый год санкт-петербург",
}

# Блок ухода в полном описании — под тип товара
CARE_BLOCK = {
    "flowers": ("Как ухаживать: перед постановкой в вазу обновите срез стеблей на 1–2 см под углом, "
                "используйте чистую прохладную воду и меняйте её каждые 1–2 дня. Держите букет вдали "
                "от прямого солнца, сквозняков и батарей — так цветы простоят дольше."),
    "decor": ("Уход: мойте мягкой губкой с тёплой водой, не используйте абразивы; керамику и стекло "
              "берегите от резких перепадов температуры."),
}

# УТП-хвост короткого описания — под тип товара
SHORT_UTP = {
    "flowers": "Свежие цветы утренней поставки, фирменная упаковка, доставка по СПб.",
    "decor": "Фирменная упаковка, доставка по Санкт-Петербургу.",
    "plant": "Доставим по Санкт-Петербургу в день заказа — растение приезжает в фирменной упаковке.",
}


def _clean(text: str) -> str:
    t = EMOJI_RX.sub("", text or "")
    t = URL_RX.sub("", t)
    t = PHONE_RX.sub("", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip(" ,-–—\n")


def _category(p: Dict[str, Any]) -> str:
    """Категория фида. Растения — строго «Комнатные растения» (правило владелицы
    10.12: конкретная категория, не эвристика по имени); вазы/кашпо — декор."""
    name = (p.get("name") or "").lower()
    try:
        sub = int(p.get("subCategoryId") or 0)
    except (TypeError, ValueError):
        sub = 0
    if sub == 14 or "растени" in name:
        return "6"
    if sub == 454:
        return "7"   # Зимние букеты (категория владелицы 12.12)
    if sub == 452:
        return "8"   # Новогодние композиции
    if sub == 118:
        return "3"   # Цветы поштучно (subCategoryId Flowwow)
    if any(w in name for w in DECOR_WORDS):
        return "4"
    if "моно" in name or re.search(r"\bиз \d+ ", name):
        return "2"
    if re.search(r"\b\d{1,2}\s*(шт|штук)\b", name) and "букет" not in name:
        return "3"
    return "1"


def _is_winter(p: Dict[str, Any]) -> bool:
    """Зимние букеты (sub 454) и новогодние композиции (sub 452) — зимний контент."""
    try:
        return int(p.get("subCategoryId") or 0) in (454, 452)
    except (TypeError, ValueError):
        return False


def _maps_price(fw_price: float, sub_category_id: int = 0) -> int:
    """Цена Карт = цена Tilda: base = fw/mult - 150; tilda = base × 1.1 (до десятков).
    Множитель Flowwow категорийный (×1.4 у Зимних букетов/НК/Растений, ×1.5 у
    остальных) — иначе цена Карт занижена (инцидент 12.12, «Лес»: 3160 вместо 3400)."""
    try:
        sub = int(sub_category_id or 0)
    except (TypeError, ValueError):
        sub = 0
    mult = 1.4 if sub in (14, 454, 452) else 1.5
    base = fw_price / mult - 150
    if base <= 0:
        return 0
    return int(round(base * 1.1 / 10) * 10)


def _sostav_text(p: Dict[str, Any]) -> str:
    """Состав из описания («Состав: А — 2 шт») или хвоста названия."""
    d = p.get("description") or ""
    m = re.search(r"Состав:\s*(.+?)(?:\.\s|\.$|$)", d, re.S)
    if m:
        return _clean(m.group(1).replace("\n", " "))[:400]
    n = p.get("name") or ""
    parts = re.split(r"\s[-–—]\s|\s+с\s+", n, maxsplit=1)
    if len(parts) > 1:
        return _clean(parts[1])[:400]
    return ""


def _enrich_name(p: Dict[str, Any], cat: str) -> str:
    """Название с использованием лимита 250: исходное + состав/SEO-хвост."""
    name = _clean(p.get("name") or "")
    if len(name) >= 200:
        return name[:250]
    tail = SEO_TAIL.get({"1": "author", "5": "author", "2": "mono", "3": "piece",
                         "4": "decor", "6": "plant", "7": "winter", "8": "nc"}.get(cat, "author"),
                        "доставка цветов по Санкт-Петербургу")
    cand = f"{name} — {tail}"
    return cand[:250] if len(cand) <= 250 else name


def _short_description(p: Dict[str, Any], cat: str) -> str:
    """Короткое описание ~250 знаков: лид + состав + УТП (лимит Карточки)."""
    base = _clean((p.get("description") or "").split("\n")[0])
    for marker in ("REN - азиатская", "Почему клиенты"):
        i = base.find(marker)
        if i > 0:
            base = base[:i]
    utp_key = "plant" if cat == "6" else ("decor" if cat == "4" else "flowers")
    parts = [base] if base else []
    if cat not in ("4", "6"):  # состав — только для цветочных товаров
        sostav = _sostav_text(p)
        if sostav:
            parts.append(f"Состав: {sostav}")
    parts.append(SHORT_UTP[utp_key])
    out = ". ".join(x.strip(" .") for x in parts if x.strip(" .")) + "."
    if len(out) > 250:
        out = out[:247].rsplit(" ", 1)[0].rstrip(" ,.;") + "..."
    return out


def _seo_description(p: Dict[str, Any], cat: str) -> str:
    """Полное описание ~2500-3000 знаков: уникальный текст + состав + уход + SEO-блок.
    Контент под тип товара (правило владелицы 10.12): растение — про растение,
    ваза — про интерьер, зимние/новогодние — про зимние праздники, букеты — как раньше."""
    base = _clean(p.get("description") or "")
    for marker in ("REN - азиатская эстетика", "Почему клиенты выбирают нашу студию"):
        i = base.find(marker)
        if i > 0:
            base = base[:i]
    winter = _is_winter(p)
    if cat == "6":
        key = "Купить комнатное растение в горшке в Санкт-Петербурге с доставкой."
        care = ""  # уход за растением уже внутри описания карточки Flowwow
        occasion = ("Подойдёт для дома и офиса: подарок коллеге, друзьям, близким или себе — "
                    "зелёный акцент, который остаётся надолго. ")
    elif cat == "4":
        key = "Декор для букетов и интерьера от цветочной студии REN в Санкт-Петербурге."
        care = CARE_BLOCK["decor"]
        occasion = ("Дополнит букет и интерьер: дом, офис, студия, приёмная. ")
    else:
        if winter:
            key = ("Купить зимний букет в Санкт-Петербурге с доставкой."
                   if cat == "7" else
                   "Купить новогоднюю композицию в Санкт-Петербурге с доставкой.")
            occasion = ("Идеален в зимние праздники: Новый год, Рождество, корпоративные "
                        "поздравления, зимние дни рождения и тёплые вечера у ёлки. "
                        "Зимний букет с нобилисом, туей или криптомерией долго сохраняет "
                        "свежесть и аромат хвои — праздничное настроение в доме на весь "
                        "январь. ")
        else:
            key = {"1": "Купить авторский букет в Санкт-Петербурге с доставкой.",
                   "2": "Купить монобукет в Санкт-Петербурге с доставкой за 90 минут.",
                   "3": "Свежие цветы поштучно в Санкт-Петербурге с доставкой.",
                   "5": "Авторские композиции от студии REN, Санкт-Петербург."}[cat]
            occasion = ("Идеален на день рождения, День матери, юбилей, свидание, свадьбу, 8 Марта, "
                        "выписку из роддома или как тёплый комплимент без повода. ")
        care = CARE_BLOCK["flowers"]
    blocks = [base] if base else []
    if cat not in ("4", "6"):
        sostav = _sostav_text(p)
        if sostav:
            blocks.append(f"Состав букета: {sostav}.")
    if care:
        blocks.append(care)
    noun = "композицию" if cat in ("5", "8") else ("растение" if cat == "6" else ("декор" if cat == "4" else "букет"))
    blocks.append(
        f"{key} {occasion}Доставка по Санкт-Петербургу за 90 минут: привезём {noun} в защитной "
        f"фирменной упаковке, перед отправкой пришлём фото. Цветочная студия REN — азиатская "
        f"эстетика в современной флористике: свежие премиум-сорта утренней поставки, бережная "
        f"сборка каждого заказа вручную. Закажите с доставкой на дом или в офис — флорист "
        f"подготовит заказ в день доставки, сохранив настроение и палитру задумки.")
    # Добивка до лимита 3000 знаков SEO-ключами (правило владелицы 12.12 —
    # лимит описания ЯБ 3000, используем по максимуму для ранжирования в Картах)
    keys = SEO_KEYS.get(cat)
    if keys:
        cur = sum(len(b) for b in blocks) + 2 * len(blocks)
        filler = (f"Ищете, где {key[0].lower() + key[1:-1].rstrip('.')}? У студии REN "
                  f"можно заказать этот товар онлайн с доставкой по Санкт-Петербургу и "
                  f"ближайшему пригороду. По запросам: {keys}. Работаем ежедневно, "
                  f"фото готового заказа перед отправкой, оплата онлайн или при получении.")
        if cur + len(filler) <= 3000:
            blocks.append(filler)
        elif cur < 2600:
            blocks.append(filler[:3000 - cur].rsplit(" ", 1)[0].rstrip(" ,.;") + ".")
    full = "\n\n".join(b.strip() for b in blocks if b.strip())
    if len(full) > 3000:
        full = full[:2997].rsplit(" ", 1)[0].rstrip(" ,.;") + "..."
    return full


async def fetch_tilda_map() -> Dict[str, Dict[str, Any]]:
    """Каталог Tilda для ссылок в фиде: uid/цены/название. При сбое — пусто."""
    try:
        from tilda_mcp import TildaMCPClient
        cl = TildaMCPClient()
        import json as _json
        out, slice_ = [], 1
        while slice_ <= 5:
            raw = await cl.call_tool("store_get_products_list",
                                     {"projectid": int(getattr(config, "tilda_project_id", 13756635)),
                                      "slice": slice_, "slicesize": 100})
            d = _json.loads(raw)
            batch = d.get("products") or []
            if not batch:
                break
            out += batch
            if len(batch) < 100:
                break
            slice_ += 1
        return {p["uid"]: p for p in out if p.get("uid")}
    except Exception as e:
        logger.warning(f"Tilda map для фида недоступна: {e}")
        return {}


def _core(name: str) -> str:
    n = EMOJI_RX.sub("", (name or "").lower())
    n = re.sub(r"[«\"'](.*?)[»\"']", r" \1 ", n)
    n = re.sub(r"[^a-zа-я0-9 ]", " ", n)
    for w in ("букет", "монобукет", "авторский", "нежный", "светлый", "осенний", "размер", "шт"):
        n = n.replace(w, " ")
    return re.sub(r"\s{2,}", " ", n).strip()


def _quoted(name: str):
    m = re.search(r"[«\"]([^»\"]{3,40})[»\"]", name or "")
    return m.group(1).strip().lower() if m else None


def find_tilda_url(fw_name: str, maps_price: int, tmap: Dict[str, Dict[str, Any]]) -> str:
    """Ссылка на товар Tilda: по имени в «кавычках», иначе цена в диапазоне + ядро имени."""
    items = [t for t in tmap.values() if not (t.get("off") or "")]
    q = _quoted(fw_name)
    if q:
        for t in items:
            if _quoted(t.get("title") or "") == q:
                return f"https://ren-flowers.ru/tproduct/{t['uid']}"
    fc = _core(fw_name)
    best, best_len = "", 0
    for t in items:
        try:
            pmin = float(t.get("price_min") or t.get("price") or 0)
            pmax = float(t.get("price_max") or t.get("price") or pmin)
        except (TypeError, ValueError):
            continue
        if not (pmin <= maps_price <= pmax):
            continue
        tc = _core(t.get("title") or "")
        if tc and (tc in fc or fc in tc) and len(tc) > best_len:
            best, best_len = f"https://ren-flowers.ru/tproduct/{t['uid']}", len(tc)
    return best


def build_yml_xml(products: List[Dict[str, Any]], tmap: Dict[str, Dict[str, Any]] = None) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    parts = [f'<?xml version="1.0" encoding="UTF-8"?>',
             f'<yml_catalog date="{now_str}"><shop>',
             "<name>Цветочная студия REN</name><company>REN Flowers</company>",
             "<url>https://ren-flowers.ru</url>",
             '<currencies><currency id="RUB" rate="1"/></currencies>',
             "<categories>"]
    for cid, cname in CATS.items():
        parts.append(f'<category id="{cid}">{escape(cname)}</category>')
    parts.append("</categories><offers>")
    n = 0
    for p in products:
        if not p.get("isActive") or p.get("isArchived"):
            continue
        price = _maps_price(float(p.get("price") or 0), p.get("subCategoryId") or 0)
        if price <= 0:
            continue
        cat = _category(p)
        name = _enrich_name(p, cat)
        if not name:
            continue
        images = [u for u in (p.get("images") or []) if u.startswith("http")]
        desc = _seo_description(p, cat)
        short = _short_description(p, cat)
        # ССЫЛКА — ТОЛЬКО на Tilda (ren-flowers.ru). Фолбэка на карточку Flowwow НЕТ
        # никогда: там другая цена и большая комиссия (железное правило владелицы 10.12).
        # Если карточку Tilda не нашли — товар уходит без ссылки.
        url = find_tilda_url(p.get("name") or "", price, tmap or {})
        parts.append(f'<offer id="FW-{p.get("productId")}" available="true">')
        parts.append(f"<name>{escape(name)}</name><vendor>REN</vendor>")
        parts.append(f"<price>{price}</price><currencyId>RUB</currencyId>")
        parts.append(f"<categoryId>{cat}</categoryId>")
        if images:
            parts.append(f"<picture>{escape(images[0])}</picture>")
        parts.append(f"<description>{escape(desc)}</description>")
        parts.append(f"<shortDescription>{escape(short)}</shortDescription>")
        if url.startswith("http"):
            parts.append(f"<url>{escape(url)}</url>")
        parts.append("</offer>")
        n += 1
    parts.append("</offers></shop></yml_catalog>")
    logger.info(f"YML-фид Яндекс Бизнеса собран: {n} позиций")
    return "".join(parts)


async def fetch_flowwow_products() -> List[Dict[str, Any]]:
    items, seen, page = [], set(), 1
    async with httpx.AsyncClient(timeout=40) as cl:
        while page <= 12:
            r = await cl.post(
                f"https://apis.flowwow.com/apiseller/products?shopId={config.flowwow_shop_id}",
                headers={"Authorization": f"Bearer {config.flowwow_token}",
                         "Content-Type": "application/json"},
                json={"page": page, "limit": 50})
            batch = r.json().get("items") or []
            if not batch:
                break
            new = 0
            for p in batch:
                if p.get("productId") not in seen:
                    seen.add(p.get("productId"))
                    items.append(p)
                    new += 1
            if len(batch) < 50 or new == 0:
                break
            page += 1
    return items


async def get_feed_xml_live() -> str:
    """Фид «на лету» из Flowwow с кэшем 1 час. При сбое отдаём прошлую версию."""
    if _cache["xml"] and time.time() - _cache["ts"] < CACHE_TTL:
        return _cache["xml"]
    try:
        products = await fetch_flowwow_products()
        tmap = await fetch_tilda_map()
        xml = build_yml_xml(products, tmap)
        if "<offer " in xml:
            _cache.update(ts=time.time(), xml=xml)
        return xml or _cache["xml"]
    except Exception as e:
        logger.error(f"Ошибка сборки YML-фида: {e}")
        return _cache["xml"] or '<?xml version="1.0" encoding="utf-8"?><yml_catalog date=""></yml_catalog>'
