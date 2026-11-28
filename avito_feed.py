"""XML-фид Авито Автозагрузки (маршрут /avito.xml в боте).

Источник — живой каталог Flowwow (тот же, что у YML-фида Яндекс Карт), кэш 1 час.
Формат — Avito Autoload XML (Ads formatVersion="3"): Id, Category, Title,
Description (CDATA), Price, Address, ContactPhone, ContactMethod, Images.
Цены = как на сайте Tilda (base × 1.1, до десятков): комиссии с продажи на Авито
нет (модель «оплата за просмотры», тариф владелицы 28.11).
Категория Авито — «Растения» (id 106) — как у действующего объявления магазина.
Доп. товары (вазы, productType 3) пока не выгружаем — им нужна другая категория.
"""

import logging
import time
from typing import Any, Dict, List
from xml.sax.saxutils import escape

from yandex_feed import (_category, _clean, _maps_price, _seo_description,
                         fetch_flowwow_products)

logger = logging.getLogger(__name__)

CACHE_TTL = 3600  # сек
_cache = {"ts": 0.0, "xml": ""}

AVITO_CATEGORY = "Растения"
ADDRESS = "Санкт-Петербург, Измайловский бульвар, 9"
CONTACT_PHONE = "+7 969 210-18-88"
TITLE_LIMIT = 50          # лимит названия объявления Авито
DESC_LIMIT = 3000
IMAGES_LIMIT = 10


def _cdata(text: str) -> str:
    return "<![CDATA[" + (text or "").replace("]]>", "]] >") + "]]>"


def build_avito_xml(products: List[Dict[str, Any]]) -> str:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<Ads formatVersion="3" target="Avito.ru">']
    n = 0
    for p in products:
        if not p.get("isActive") or p.get("isArchived"):
            continue
        if p.get("type") == 3:  # доп. товары (вазы) — другая категория Авито, позже
            continue
        price = _maps_price(float(p.get("price") or 0))
        if price <= 0:
            continue
        images = [u for u in (p.get("images") or []) if u.startswith("http")][:IMAGES_LIMIT]
        if not images:
            continue
        title = _clean(p.get("name") or "")
        if len(title) > TITLE_LIMIT:
            title = title[:TITLE_LIMIT].rsplit(" ", 1)[0]
        title = title.strip(" ,-–—«")
        if not title:
            continue
        cat = _category(p)
        desc = _seo_description(p, cat)[:DESC_LIMIT]
        ad_id = (p.get("offerId") or "").strip() or f"FW-{p.get('productId')}"
        parts.append("<Ad>")
        parts.append(f"<Id>{escape(ad_id)}</Id>")
        parts.append(f"<Category>{escape(AVITO_CATEGORY)}</Category>")
        parts.append(f"<Title>{escape(title)}</Title>")
        parts.append(f"<Description>{_cdata(desc)}</Description>")
        parts.append(f"<Price>{price}</Price>")
        parts.append(f"<Address>{escape(ADDRESS)}</Address>")
        parts.append(f"<ContactPhone>{escape(CONTACT_PHONE)}</ContactPhone>")
        parts.append("<ContactMethod>По телефону и в сообщениях</ContactMethod>")
        parts.append("<Images>" + "".join(f'<Image url="{escape(u)}"/>' for u in images) + "</Images>")
        parts.append("</Ad>")
        n += 1
    parts.append("</Ads>")
    logger.info(f"Фид Авито собран: {n} объявлений")
    return "".join(parts)


async def get_avito_xml_live() -> str:
    """Фид «на лету» с кэшем 1 час. При сбое отдаём прошлую версию."""
    if _cache["xml"] and time.time() - _cache["ts"] < CACHE_TTL:
        return _cache["xml"]
    try:
        products = await fetch_flowwow_products()
        xml = build_avito_xml(products)
        if "<Ad>" in xml:
            _cache.update(ts=time.time(), xml=xml)
        return xml or _cache["xml"]
    except Exception as e:
        logger.error(f"Ошибка сборки фида Авито: {e}")
        return _cache["xml"] or ('<?xml version="1.0" encoding="UTF-8"?>'
                                 '<Ads formatVersion="3" target="Avito.ru"></Ads>')
