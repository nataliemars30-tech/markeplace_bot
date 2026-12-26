"""Главный модуль Telegram-бота REN. Меню v2 + конвейер публикации."""

import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Dict, Any, List, Optional

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, BaseFilter
from aiogram.fsm.context import FSMContext
from fsm_storage import SQLiteStorage
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiohttp import web

from config import config
from db import init_db, get_next_article, save_product_variation, save_review, mark_review_answered, get_pending_reviews, get_review_draft, get_product_by_article, get_variation_articles, update_product_base_price, set_product_consist, get_product_consist, backfill_consist
from yandex_disk import YandexDiskClient, YandexDiskError
from moysklad_api import MoySkladClient, MoySkladAuthError, MoySkladAPIError
from flowwow_api import FlowwowClient, FlowwowAPIError, merge_consist_duplicates
from platform_rules import (
    get_flowwow_subcategory, get_okpd2_code, calculate_margin, calculate_platform_prices,
    generate_flowwow_description, count_stems, market_color_value_id, market_filter_color_id,
    generate_market_seo_description, display_positions, generate_flowwow_title,
    generate_tilda_seo_and_text, build_marketplace_title, clean_position_name,
    build_plant_title, generate_plant_description, plant_tnved, is_flowering_plant,
    PLANT_OKPD2
)
from seo_generator import generate_description  # LLM-вариант (отложено); основной текст — description_builder
from description_builder import generate_marketplace_description
from sheets_api import GoogleSheetsManager
from media_processor import mute_video_async, compress_video_async, ensure_jpeg, optimize_photo
from market_api import YandexMarketClient, YandexMarketError
from eda_csv import EdaCsvManager, build_eda_row
from tilda_mcp import TildaCatalog
from smm_hook import notify_smm_bot
from states import ProductCreationFSM, HideFSM, SyncFSM, VideoFSM
from keyboards import get_main_reply_keyboard, TILDA_SECTIONS
import handlers_menu

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# ------------------ Фильтр безопасности ------------------
class WhitelistFilter(BaseFilter):
    async def __call__(self, message: types.Message) -> bool:
        if not config.allowed_tg_ids:
            return True
        user_id = message.from_user.id
        if user_id not in config.allowed_tg_ids:
            logger.warning(f"Отклонен запрос от неавторизованного ID: {user_id}")
            return False
        return True


bot = Bot(token=config.telegram_bot_token)
dp = Dispatcher(storage=SQLiteStorage(config.db_path.parent / "fsm_storage.db"))
dp.message.filter(WhitelistFilter())
dp.callback_query.filter(WhitelistFilter())
dp.include_router(handlers_menu.router)

# Кнопки главного меню работают из ЛЮБОГО состояния (28.11: FSM стал персистентным
# и незавершённый сценарий /копия перехватил кнопку «Зимние букеты»). Регистрация
# ДО сценарных хэндлеров — при совпадении текста кнопки побеждает этот обработчик.
MENU_BUTTON_TEXTS = set(handlers_menu.CATEGORY_MAP.keys()) | {
    "🌹 Добавить моно", "🔄 Копия с Flowwow", "🔒 Скрыть букет со всех витрин",
    "◀️ Назад в главное меню", "◀️ Назад"}


@dp.message(F.text.in_(MENU_BUTTON_TEXTS))
async def menu_button_any_state(message: types.Message, state: FSMContext):
    await state.clear()
    text = message.text
    if text in handlers_menu.CATEGORY_MAP:
        await handlers_menu.start_categorized(message, state)
    elif text == "🌹 Добавить моно":
        await handlers_menu.start_mono_bouquet(message, state)
    elif text == "🔒 Скрыть букет со всех витрин":
        await handlers_menu.start_hide(message, state)
    elif text == "🔄 Копия с Flowwow":
        await menu_sync_start(message, state)
    else:  # «Назад»
        await message.answer("Главное меню:", reply_markup=get_main_reply_keyboard())

# Команда цены — из ЛЮБОГО состояния (06.12: мастер загрузки перехватывал
# «цена …» своим обработчиком текста). Состояние НЕ очищаем — мастер живёт дальше.
@dp.message(Command("цена", "price"))
@dp.message(F.text.regexp(r"(?i)^цена\s+\S"))
async def start_price_change(message: types.Message):
    parts = (message.text or "").split()
    if len(parts) == 2:
        await _send_price_widget(message, parts[1].upper())
        return
    if len(parts) != 3 or not parts[2].isdigit() or int(parts[2]) <= 0:
        await message.reply(
            "Формат: <code>цена REN-025-M 6500</code> — сразу применить,\n"
            "или <code>цена REN-025-M</code> — интерактивный виджет с кнопками.\n"
            "Сумма — новая <b>базовая</b> цена; по площадкам разведу по формулам "
            "(Тильда ×1.1, Еда ×1.3, Маркет ×1.5, Flowwow (база+150)×1.5, растения ×1.4).",
            parse_mode="HTML")
        return
    article, base = parts[1].upper(), int(parts[2])
    rec = get_product_by_article(article)
    if not rec:
        variants = get_variation_articles(article)
        if len(variants) == 1:
            article = variants[0]
            rec = get_product_by_article(article)
        elif variants:
            await message.reply(
                f"У <b>{esc(article)}</b> несколько размеров: {esc(', '.join(variants))}.\n"
                "Укажите полный артикул.", parse_mode="HTML")
            return
        else:
            await message.reply(f"⚠️ Артикул {esc(article)} не найден в локальной базе бота.",
                                parse_mode="HTML")
            return
    prices = calculate_platform_prices(base, rec["root_category"])
    old_base = rec.get("price")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Применить", callback_data=f"priceok:{article}:{base}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="pricecancel")]])
    await message.answer(
        f"💰 <b>{esc(rec['name'])}</b> ({article})\n"
        f"Базовая: {f'{old_base:.0f}' if old_base else '—'} → <b>{base}</b> ₽\n\n"
        f"Flowwow: {prices['flowwow']} ₽\n"
        f"Маркет: {prices['yandex_market']} ₽\n"
        f"Tilda: {prices['tilda']} ₽\n"
        f"Еда (CSV): {prices['yandex_eda']} ₽\n\n"
        "Применить на всех площадках?",
        reply_markup=kb, parse_mode="HTML")


yd_client = YandexDiskClient()
ms_client = MoySkladClient()
fw_client = FlowwowClient()
sheets_mgr = GoogleSheetsManager()
market_client = YandexMarketClient()
eda_csv = EdaCsvManager(config.db_path.parent / "eda_catalog.csv")
tilda_catalog = TildaCatalog()

media_group_buffers: Dict[str, List[types.Message]] = {}
media_group_locks: Dict[str, asyncio.Lock] = {}


def esc(text: Any) -> str:
    """Экранирование спецсимволов Markdown для пользовательского ввода."""
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", str(text))


def clean_label(label: str) -> str:
    """Метка размера для offerId: только латиница и цифры (правила Flowwow)."""
    lab = re.sub(r"[^A-Za-z0-9]", "", str(label).upper())
    return lab or "M"


def get_public_base_url() -> str:
    explicit = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if domain:
        return f"https://{domain}"
    return ""


async def start_photo_server() -> None:
    """HTTP-сервер: /photos/<артикул>/<файл> — стабильные ссылки для площадок;
    /feed.xml — YML-фид для Яндекс Карт и Tilda; /eda.csv — CSV для импорта в Еду."""
    from yandex_feed import get_feed_xml_live
    from avito_feed import get_avito_xml_live

    async def yb_feed_handler(request: web.Request) -> web.Response:
        xml = await get_feed_xml_live()
        return web.Response(text=xml, content_type="text/xml", charset="utf-8")

    async def avito_feed_handler(request: web.Request) -> web.Response:
        xml = await get_avito_xml_live()
        return web.Response(text=xml, content_type="text/xml", charset="utf-8")

    # /products.json — свежие товары с точными ссылками Tilda (sku = артикул)
    # и публичными фото. Потребители: Кими Клау (Яндекс Бизнес), SMM-бот.
    products_cache = {"ts": 0.0, "json": ""}

    async def products_json_handler(request: web.Request) -> web.Response:
        import time as _time
        if products_cache["json"] and _time.time() - products_cache["ts"] < 3600:
            return web.Response(text=products_cache["json"],
                                content_type="application/json", charset="utf-8")
        try:
            from db import get_recent_products_full
            from tilda_mcp import TildaMCPClient
            items = get_recent_products_full(50)
            # Карта sku -> uid по каталогу Tilda (точное совпадение по артикулу)
            sku_uid = {}
            try:
                cl = TildaMCPClient()
                for slice_ in range(1, 6):
                    raw = await cl.call_tool("store_get_products_list",
                                             {"projectid": int(config.tilda_project_id),
                                              "slice": slice_, "slicesize": 100})
                    batch = (json.loads(raw).get("products") or [])
                    if not batch:
                        break
                    for t in batch:
                        if t.get("sku") and t.get("uid") and not t.get("off"):
                            sku_uid[t["sku"]] = t["uid"]
                    if len(batch) < 100:
                        break
            except Exception as e:
                logger.warning(f"products.json: карта Tilda недоступна: {e}")
            out = []
            for p in items:
                try:
                    photos = json.loads(p.get("all_photos_json") or "[]")
                except Exception:
                    photos = []
                # точное совпадение по артикулу; для мульти-размера (одна карточка
                # Тильды на все размеры, 05.12) — фолбэк по базовому артикулу
                uid = sku_uid.get(p["full_article"])
                if not uid:
                    base = (p.get("base_article") or "").strip()
                    if base:
                        for sku, u in sku_uid.items():
                            if sku.startswith(base + "-") or sku == base:
                                uid = u
                                break
                # цены и коды — чтобы потребители (Кими Клау/Еда/SMM) не собирали по кругу
                try:
                    from platform_rules import calculate_platform_prices, get_okpd2_code
                    prices = calculate_platform_prices(float(p.get("price") or 0),
                                                       p.get("root_category") or "")
                    okpd2 = get_okpd2_code(p.get("name") or "")
                except Exception:
                    prices, okpd2 = {}, {}
                # ОКПД2 — с точками (формат PickerApp/Еды: «01.19.21.190», 05.12)
                raw_code = str(p.get("okpd2_code") or okpd2.get("code") or "")
                digits = re.sub(r"\D", "", raw_code)
                dotted = (f"{digits[0:2]}.{digits[2:4]}.{digits[4:6]}.{digits[6:9]}"
                          if len(digits) == 9 else raw_code)
                # Словарный состав Еды — чтобы Кими Клау не переводил сорта вручную (06.12)
                eda_comp, eda_unmapped = "", []
                try:
                    from db import get_product_consist
                    from bulk_eda import to_eda_dpos, eda_component
                    consist = get_product_consist(p["full_article"]) or []
                    pairs = [(str(c.get("name", "")),
                              int(c.get("quantity") or c.get("val") or 1)) for c in consist]
                    norm = to_eda_dpos(pairs)
                    eda_comp = ",".join(f"{c}:{q}" for c, q in norm)
                    eda_unmapped = [n for n, _ in pairs if n and not eda_component(n)]
                except Exception:
                    pass
                out.append({
                    "article": p["full_article"],
                    "name": p["name"],
                    "variation": p.get("variation") or "",
                    "root_category": p.get("root_category") or "",
                    "base_price": p.get("price"),
                    "prices": {k: prices.get(k) for k in
                               ("tilda", "flowwow", "yandex_eda", "yandex_market",
                                "yandex_maps")},
                    "okpd2_code": dotted,
                    "okpd2_name": okpd2.get("name", ""),
                    "tnved": okpd2.get("tnved", ""),
                    "eda_composition": eda_comp,
                    "eda_unmapped": eda_unmapped,
                    "tilda_url": f"https://ren-flowers.ru/tproduct/{uid}" if uid else "",
                    "photos": photos,
                    "created_at": str(p.get("created_at") or ""),
                })
            payload = json.dumps({"products": out}, ensure_ascii=False)
            products_cache.update(ts=_time.time(), json=payload)
            return web.Response(text=payload, content_type="application/json", charset="utf-8")
        except Exception as e:
            logger.error(f"products.json: {e}")
            return web.Response(text=json.dumps({"products": []}),
                                content_type="application/json", charset="utf-8")

    async def products_rss_handler(request: web.Request) -> web.Response:
        """RSS 2.0 для автопубликации новых товаров в Pinterest (Импорт контента → RSS)."""
        import xml.etree.ElementTree as ET
        from email.utils import format_datetime
        from datetime import datetime, timezone
        from db import get_product_consist
        from platform_rules import display_positions, care_tips

        resp = await products_json_handler(request)
        items = json.loads(resp.text).get("products") or []
        ET.register_namespace("media", "http://search.yahoo.com/mrss/")
        rss = ET.Element("rss", version="2.0")
        ch = ET.SubElement(rss, "channel")
        ET.SubElement(ch, "title").text = "REN Flowers — новые букеты"
        ET.SubElement(ch, "link").text = "https://ren-flowers.ru"
        ET.SubElement(ch, "description").text = "Авторские букеты и цветы с доставкой по Санкт-Петербургу"
        seen = set()
        for p in items:
            link = p.get("tilda_url") or ""
            photos = p.get("photos") or []
            if not link or not photos or link in seen:
                continue
            seen.add(link)
            name = str(p.get("name") or "").strip()
            price_val = (p.get("prices") or {}).get("tilda")
            price = f"{int(round(float(price_val)))} руб." if price_val else ""
            var = str(p.get("variation") or "").strip()
            is_plant = "растен" in str(p.get("root_category") or "").lower()
            kind = "Комнатное растение" if is_plant else "Авторский букет"
            title = (f"{kind} «{name}»{', ' + var if var and not is_plant else ''}"
                     + (f" — {price}" if price else "") + " | REN Flowers")[:100]
            comp_names = []
            try:
                raw_consist = get_product_consist(p.get("article") or "") or []
                norm = [{"name": c.get("name", ""),
                         "qty": c.get("quantity") or c.get("val") or c.get("qty") or 1}
                        for c in raw_consist]
                comp_names = [d["name"] for d in display_positions(norm) if d.get("name")]
            except Exception:
                comp_names = []
            head = (f"{kind} «{name}» от цветочной студии REN Flowers в Санкт-Петербурге."
                    + (f" Цена: {price}" if price else ""))
            parts = [head]
            if comp_names:
                parts.append("Состав: " + ", ".join(comp_names) + ".")
            if not is_plant:
                parts.append("Свежие цветы премиум-сортов, авторская сборка флористом в день заказа. "
                             "Подойдёт на день рождения, годовщину, свидание или как знак внимания без повода.")
                if comp_names:
                    parts.append("Уход: " + care_tips([{"name": n} for n in comp_names]) + ".")
                parts.append("Заказать букет с доставкой по Санкт-Петербургу на сайте ren-flowers.ru — "
                             "выберите размер и удобное время доставки.")
            else:
                parts.append("Живое комнатное растение в горшке от флористов REN Flowers. "
                             "Заказать с доставкой по Санкт-Петербургу на сайте ren-flowers.ru.")
            desc = " ".join(parts)[:750]
            item = ET.SubElement(ch, "item")
            ET.SubElement(item, "title").text = title
            ET.SubElement(item, "link").text = link
            ET.SubElement(item, "guid", isPermaLink="true").text = link
            ET.SubElement(item, "description").text = desc
            try:
                dt = datetime.fromisoformat(
                    str(p.get("created_at") or "").replace("Z", "")).replace(tzinfo=timezone.utc)
                ET.SubElement(item, "pubDate").text = format_datetime(dt)
            except ValueError:
                pass
            ET.SubElement(item, "enclosure", url=photos[0], type="image/jpeg")
            ET.SubElement(item, "{http://search.yahoo.com/mrss/}content",
                          url=photos[0], medium="image")
        xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")
        return web.Response(text=xml, content_type="application/rss+xml", charset="utf-8")

    async def eda_csv_handler(request: web.Request) -> web.Response:
        csv_path = config.db_path.parent / "eda_catalog.csv"
        if not csv_path.exists():
            return web.Response(text="CSV еще пуст - создайте товар через бота", status=404)
        return web.Response(
            body=csv_path.read_bytes(),
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": "attachment; filename=eda_catalog.csv"}
        )

    async def api_products_handler(request: web.Request) -> web.Response:
        """Список последних товаров для SMM-бота. Авторизация — X-Hook-Token."""
        from db import get_recent_products
        token = os.environ.get("SMM_HOOK_TOKEN", "").strip()
        if not token:
            return web.json_response({"ok": False, "error": "not configured"}, status=503)
        if request.headers.get("X-Hook-Token") != token:
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            limit = min(int(request.query.get("limit", "10")), 50)
        except ValueError:
            limit = 10
        return web.json_response(await asyncio.to_thread(get_recent_products, limit))

    photos_root = config.db_path.parent / "photos"
    photos_root.mkdir(parents=True, exist_ok=True)
    app = web.Application()
    app.router.add_static("/photos/", photos_root, show_index=False)
    app.router.add_get("/feed.xml", yb_feed_handler)
    app.router.add_get("/avito.xml", avito_feed_handler)
    app.router.add_get("/products.json", products_json_handler)
    app.router.add_get("/products.rss", products_rss_handler)
    app.router.add_get("/eda.csv", eda_csv_handler)
    app.router.add_get("/api/products", api_products_handler)
    # Disabled unless explicitly enabled with a separate Dot analytics key.
    from dot_flowwow_read import register_dot_flowwow_read
    register_dot_flowwow_read(app, config.flowwow_token, config.flowwow_shop_id)
    from dot_yandex_photos import register_dot_yandex_photos
    register_dot_yandex_photos(app, config.yandex_disk_token)
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logger.info(f"Фото-сервер, YML-фид и CSV Еды запущены на порту {port}")


# ------------------ Команды ------------------
@dp.message(Command("start"))
@dp.message(F.text == "❓ Помощь")
async def cmd_start(message: types.Message):
    # ReplyKeyboardRemove принудительно сбрасывает закэшированную клиентом старую клавиатуру
    await message.answer("⌨️ Обновляю меню…", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        "🌸 <b>Бот автоматизации витрин REN</b>\n\n"
        "Используйте кнопки внизу экрана. Все промежуточные выборы делаются в меню клавиатуры, "
        "в чат уходит только финальная форма под фото.",
        reply_markup=get_main_reply_keyboard(),
        parse_mode="HTML"
    )


@dp.message(Command("new", "меню", "menu"))
async def cmd_new(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню:", reply_markup=get_main_reply_keyboard())


@dp.message(Command("purge"))
async def cmd_purge(message: types.Message, state: FSMContext):
    """Админ-команда очистки артикула везде: CSV Еды, Flowwow (архив), Маркет (удаление)."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not re.fullmatch(r"REN(-[A-Z])?-\d{3}(-[A-Z0-9]+)?", parts[1].strip().upper()):
        await message.reply("Формат: /purge REN-009 или /purge REN-009-M")
        return
    article = parts[1].strip().upper()
    status = await message.answer(f"⏳ Очищаю {article}…")

    results = []
    # 1. CSV Еды: убрать строки с артикулом (по колонке «Название позиции», содержит артикул нельзя — ищем по совпадению в строке)
    csv_path = config.db_path.parent / "eda_catalog.csv"
    try:
        if csv_path.exists():
            lines = csv_path.read_text(encoding="utf-8-sig").splitlines()
            header, rows = lines[0], lines[1:]
            keep = [r for r in rows if article not in r]
            removed = len(rows) - len(keep)
            csv_path.write_text("\n".join([header] + keep), encoding="utf-8-sig")
            results.append(f"CSV Еды: удалено строк {removed}")
    except Exception as e:
        results.append(f"CSV Еды: ошибка ({e})")

    # 2. Flowwow: архив (архив — необратимый в «актив» только вручную, но товар сохраняется)
    try:
        await fw_client.archive_product(article)
        results.append("Flowwow: в архиве")
    except FlowwowAPIError as e:
        results.append(f"Flowwow: {e}")

    # 3. Маркет: удаление из кампании
    try:
        await market_client.delete_offer(article)
        results.append("Маркет: запрошено удаление")
    except YandexMarketError as e:
        results.append(f"Маркет: {e}")

    await status.edit_text(f"🧹 <b>{article}</b>\n" + "\n".join(f"• {esc(r)}" for r in results),
                           parse_mode="HTML")


# ------------------ Отзывы Flowwow: уведомления и ответы ------------------
REVIEWS_POLL_SECONDS = 1800  # поллинг раз в 30 минут (вебхуков у Flowwow нет)


def _stars(n: int) -> str:
    return "⭐" * max(1, min(5, int(n or 0)))


async def reviews_poller():
    """Фоновая задача: новые отзывы Flowwow -> уведомление с черновиком ответа.

    Черновик генерирует LLM (если задан OPENAI_API_KEY) или шаблон.
    Флорист согласует: /ok <id> отправляет черновик, /otvet <id> <текст> — свой вариант.
    Без подтверждения ничего не публикуется.
    """
    from review_replier import make_draft

    await asyncio.sleep(60)  # дать боту инициализироваться
    while True:
        try:
            items = await fw_client.get_reviews(page=1, per_page=30)
            for rev in items:
                if rev.get("answerShop"):
                    continue  # магазин уже ответил — не пристаём
                if not save_review(rev, draft=await make_draft(rev)):
                    continue  # уже уведомляли
                score = rev.get("shopScore", 0)
                text = (rev.get("text") or "").strip() or "— без текста —"
                author = rev.get("authorName") or "Аноним"
                draft = get_review_draft(rev["id"])
                msg = (
                    f"💬 <b>Новый отзыв на Flowwow!</b>\n\n"
                    f"{_stars(score)} <b>{score}/5</b> · {esc(author)} · {esc(rev.get('date', ''))}\n"
                    f"{esc(text[:600])}\n\n"
                    f"✍️ <b>Черновик ответа:</b>\n{esc(draft)}\n\n"
                    f"Отправить черновик: <code>/ok {rev['id']}</code>\n"
                    f"Своим текстом: <code>/otvet {rev['id']} ваш текст</code>"
                )
                for uid in config.allowed_tg_ids:
                    try:
                        await bot.send_message(uid, msg, parse_mode="HTML")
                    except Exception as e:
                        logger.warning(f"Не удалось отправить уведомление об отзыве {uid}: {e}")
            if items:
                logger.info(f"Отзывы: проверено {len(items)} свежих")
        except Exception as e:
            logger.warning(f"Поллер отзывов: {e}")
        await asyncio.sleep(REVIEWS_POLL_SECONDS)


SYNC_PLATFORMS = ("Маркет", "Еда", "Tilda")


def _sync_keyboard(selected: set) -> InlineKeyboardMarkup:
    rows = []
    for p in SYNC_PLATFORMS:
        mark = "✅" if p in selected else "⬜"
        rows.append([InlineKeyboardButton(text=f"{mark} {p}", callback_data=f"sync:tg:{p}")])
    rows.append([InlineKeyboardButton(text="🚀 Копировать", callback_data="sync:go"),
                 InlineKeyboardButton(text="Отмена", callback_data="sync:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(F.text == "🔄 Копия с Flowwow")
async def menu_sync_start(message: types.Message, state: FSMContext):
    """Кнопка меню: копирование товара с Flowwow на другие площадки."""
    await state.set_state(SyncFSM.waiting_number)
    await message.answer(
        "🔄 <b>Копия товара с Flowwow</b>\n\n"
        "Пришлите номер товара из списка /fwlist (например: <code>77123456</code>)\n"
        "или артикул, если товар создавался через бота (например: <code>REN-012-M</code>)\n\n"
        "Можно сразу с цветом: <code>77123456 Кремовый</code>",
        parse_mode="HTML", reply_markup=get_main_reply_keyboard())


@dp.message(SyncFSM.waiting_number, F.text)
async def sync_number_entered(message: types.Message, state: FSMContext):
    parts = (message.text or "").split(maxsplit=1)
    await _sync_prepare(message, state, parts[0], parts[1] if len(parts) > 1 else "Разноцветный")


@dp.message(F.text.regexp(r"^\d{5,10}$"))
async def sync_number_direct(message: types.Message, state: FSMContext):
    """Номер товара Flowwow, присланный сразу (без кнопки) — копируем."""
    current = await state.get_state()
    if current:  # внутри другого сценария — не мешаем
        return
    await _sync_prepare(message, state, message.text.strip(), "Разноцветный")


@dp.message(Command("копия", "sync"))
async def cmd_sync(message: types.Message, state: FSMContext):
    """Копирование существующего товара Flowwow на ВЫБРАННЫЕ площадки.
    Формат: /копия REN-011-M [цвет]  — для товаров бота (по артикулу)
            /копия 12345678 [цвет]   — для старых товаров Flowwow (число из /fwlist)"""
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.reply("Формат:\n/копия REN-011-M [цвет] — товар создан ботом\n"
                            "/копия 12345678 [цвет] — старый товар Flowwow (число из /fwlist)\n"
                            "/fwlist — список товаров Flowwow с номерами")
        return
    await _sync_prepare(message, state, parts[1].strip(),
                        parts[2].strip() if len(parts) > 2 else "Разноцветный")


async def _sync_prepare(message: types.Message, state: FSMContext, arg: str, color: str) -> None:
    arg = arg.strip()
    status = await message.answer(f"⏳ Ищу товар на Flowwow…")

    product_id = None
    if arg.isdigit():
        product_id = int(arg)
        item = await fw_client.get_product(product_id=product_id)
    elif re.fullmatch(r"REN(-[A-Z])?-\d{3}(-[A-Z0-9]+)?", arg.upper()):
        item = await fw_client.get_product(offer_id=arg.upper())
    else:
        await state.clear()
        await status.edit_text("❌ Не поняла. Нужен номер товара из /fwlist или артикул REN-011-М.")
        return
    if not item:
        await state.clear()
        await status.edit_text(f"❌ Товар не найден на Flowwow. Проверьте номер (/fwlist покажет список).")
        return

    # Базовая цена из цены Flowwow (обратная матрица: fw=(base+150)×1.5)
    try:
        base = int(round((float(item.get("price", 0)) / 1.5 - 150) / 10) * 10)
    except (TypeError, ValueError):
        base = 0
    if base <= 0:
        await state.clear()
        await status.edit_text(f"❌ Не смог вычислить базовую цену из цены Flowwow ({item.get('price')}).")
        return
    photos = [u for u in (item.get("images") or []) if u][:6]
    if not photos:
        await state.clear()
        await status.edit_text("❌ У товара на Flowwow нет фото — нечего копировать.")
        return

    if product_id:
        # Старый товар без артикула: выделяем новый номер из счётчика
        article = f"{get_next_article('Букеты')}-M"
        label = "M"
    else:
        article = arg.upper()
        m_art = re.match(r"(REN(-[A-Z])?-\d{3})(?:-([A-Z0-9]+))?$", article)
        label = (m_art.group(3) or "M")

    # Состав: consist карточки, иначе парсим из описания («Состав: А — 2 шт, Б — 1 шт.»),
    # иначе из названия («...под ленту 5 шт» -> 5 роз)
    dpos = []
    for c in item.get("consist") or []:
        try:
            dpos.append({"name": clean_position_name(str(c.get("name", ""))), "qty": int(c.get("quantity", 1))})
        except (TypeError, ValueError):
            continue
    if not dpos:
        m_comp = re.search(r"Состав:\s*(.+?)(?:\.|$)", item.get("description") or "", re.S)
        if m_comp:
            for chunk in m_comp.group(1).split(","):
                m_q = re.match(r"(.+?)\s*—\s*(\d+)\s*шт", chunk.strip())
                if m_q:
                    dpos.append({"name": clean_position_name(m_q.group(1)), "qty": int(m_q.group(2))})
    if not dpos:
        fw_name = item.get("name") or ""
        m_qty = re.search(r"(\d+)\s*шт", fw_name)
        qty = int(m_qty.group(1)) if m_qty else 1
        from market_api import match_flower_kinds
        kinds = match_flower_kinds([fw_name])
        flower = kinds[0][1] if kinds else fw_name[:60]
        dpos = [{"name": flower.capitalize(), "qty": qty}]

    # Имя букета: из локальной базы, иначе из названия Flowwow («...«Имя»...»)
    record = get_product_by_article(article)
    fw_name = item.get("name") or article
    m_name = re.search(r"«([^»]+)»", fw_name)
    fw_quoted = bool(m_name)
    if record:
        bouquet_name = record["name"]
    elif m_name:
        bouquet_name = m_name.group(1)
    else:
        # старое название без кавычек — чистим от слова-категории (корзина/бокс),
        # чтобы не дублировалось в названии
        bouquet_name = fw_name.strip().strip('"')
        for noun_word in ("монобукет", "букет", "букета", "корзина", "корзины", "бокс", "бокса", "композиция"):
            bouquet_name = re.sub(rf"^\s*{noun_word}\s+", "", bouquet_name, flags=re.I)
            bouquet_name = re.sub(rf"\b{noun_word}\b", "", bouquet_name, flags=re.I)
        bouquet_name = re.sub(r"\s{2,}", " ", bouquet_name).strip(" ,-") or fw_name[:60]
    tilda_cats_raw = (record.get("tilda_category") or "") if record else ""
    tilda_cats = [c.strip() for c in tilda_cats_raw.split(";") if c.strip()] or ["Нежные"]

    await state.update_data(sync={
        "article": article, "color": color, "base": base, "photos": photos,
        "label": label, "dpos": dpos, "bouquet_name": bouquet_name,
        "tilda_cats": tilda_cats,
        "fw_name": fw_name, "fw_price": item.get("price"),
        "fw_desc": item.get("description") or "",
        "fw_subcat": item.get("subCategoryId") or 2,
        "fw_quoted": fw_quoted,
        "selected": list(SYNC_PLATFORMS),
    })
    await state.set_state(SyncFSM.choosing)
    composition_text = ", ".join(f"{p['name']} — {int(p['qty'])} шт" for p in dpos)
    await status.edit_text(
        f"🔄 <b>{article}</b> — что копируем с Flowwow:\n\n"
        f"«{esc(item.get('name', article))}» · {item.get('price')}₽ → база {base}₽\n"
        f"Состав: {esc(composition_text)}\n"
        f"Фото: {len(photos)} шт · цвет: {esc(color)}\n\n"
        f"Снимите галочки с площадок, где товар УЖЕ есть:",
        reply_markup=_sync_keyboard(set(SYNC_PLATFORMS)),
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("sync:"), SyncFSM.choosing)
async def sync_choose(callback: types.CallbackQuery, state: FSMContext):
    _, action, *rest = callback.data.split(":")
    data = (await state.get_data()).get("sync") or {}
    selected = set(data.get("selected") or [])

    if action == "cancel":
        await state.clear()
        await callback.message.edit_text("❌ Копирование отменено.")
        await callback.answer()
        return
    if action == "tg":
        platform = rest[0]
        if platform in selected:
            selected.discard(platform)
        else:
            selected.add(platform)
        data["selected"] = list(selected)
        await state.update_data(sync=data)
        await callback.message.edit_reply_markup(reply_markup=_sync_keyboard(selected))
        await callback.answer()
        return

    if action == "go":
        if not selected:
            await callback.answer("Выберите хотя бы одну площадку", show_alert=True)
            return
        data["selected"] = list(selected)
        await state.update_data(sync=data)
        await state.set_state(SyncFSM.waiting_size)
        await callback.message.edit_text(
            "📏 <b>Размер товара</b>\n\n"
            "Напишите <b>длину, ширину</b> (в см) и размер одним сообщением:\n"
            "<code>50 25 M</code> — длина 50 см, ширина 25 см, размер M\n"
            "<code>60 40 L</code> — корзина: длина 60 см, ширина 40 см, размер L\n\n"
            "(длина = высота = длина стеблей; размер: S / M / L)",
            parse_mode="HTML")
        await callback.answer()
        return


@dp.message(SyncFSM.waiting_size, F.text)
async def sync_size_entered(message: types.Message, state: FSMContext):
    data = (await state.get_data()).get("sync") or {}
    tokens = (message.text or "").split()
    dims: List[int] = []
    label = (data.get("label") or "M").upper()
    for t in tokens:
        if t.isdigit():
            dims.append(int(t))
        elif t.upper() in ("S", "M", "L", "XS", "XL"):
            label = t.upper()
    if len(dims) < 2 or not all(15 <= d <= 150 for d in dims[:2]):
        await message.reply("Нужны <b>длина И ширина</b>. Напишите так: <code>50 25 M</code>",
                            parse_mode="HTML")
        return
    length_cm, width_cm = dims[0], dims[1]
    selected = set(data.get("selected") or [])
    data.update({"height_cm": length_cm, "label": label, "width_cm": width_cm})
    if "Tilda" in selected:
        # вручную выбираем рубрики Tilda (как в мастере создания)
        await state.update_data(sync=data)
        await state.set_state(SyncFSM.waiting_categories)
        cats = list(data.get("tilda_cats") or [])
        await message.answer("🗂 <b>Разделы Tilda</b> — отметьте нужные и нажмите «Подтвердить»:",
                             reply_markup=_sync_cats_keyboard(cats), parse_mode="HTML")
        return
    await state.clear()
    size_note = f"длина {length_cm} см, ширина {width_cm} см, {label}"
    status = await message.answer(f"⏳ Копирую {data['article']} ({size_note}) → {', '.join(sorted(selected))}…")
    asyncio.create_task(_run_sync(status, data, selected))


def _sync_cats_keyboard(selected: List[str]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for label, key in TILDA_SECTIONS:
        mark = "✅" if key in selected else "⬜️"
        row.append(InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"synccat:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="➡️ Подтвердить выбор", callback_data="synccat:confirm")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data.startswith("synccat:"), SyncFSM.waiting_categories)
async def sync_cat_toggle(callback: types.CallbackQuery, state: FSMContext):
    _, key = callback.data.split(":", 1)
    data = (await state.get_data()).get("sync") or {}
    cats = list(data.get("tilda_cats") or [])
    if key == "confirm":
        if not cats:
            await callback.answer("Выберите хотя бы один раздел", show_alert=True)
            return
        selected = set(data.get("selected") or [])
        await state.clear()
        h, lbl = data["height_cm"], data["label"]
        size_note = f"длина {h} см, ширина {data.get('width_cm')} см, {lbl}"
        status = await callback.message.edit_text(
            f"⏳ Копирую {data['article']} ({size_note}) → {', '.join(sorted(selected))}…")
        asyncio.create_task(_run_sync(status, data, selected))
        await callback.answer()
        return
    if key in cats:
        cats.remove(key)
    else:
        cats.append(key)
    data["tilda_cats"] = cats
    await state.update_data(sync=data)
    await callback.message.edit_reply_markup(reply_markup=_sync_cats_keyboard(cats))
    await callback.answer()


async def _run_sync(status_msg: types.Message, data: dict, selected: set) -> None:
    article = data["article"]
    color = data["color"]
    base = data["base"]
    prices = calculate_platform_prices(base)
    photos = data["photos"]
    label = data["label"]
    dpos = data["dpos"]
    bouquet_name = data["bouquet_name"]
    tilda_cats = data["tilda_cats"]
    height_cm = data["height_cm"]
    label = data["label"]
    weight_g = 1000  # вес для Маркета всегда 1 кг (правило владельца)
    is_mono = len({p["name"].split()[0].lower() for p in dpos}) == 1
    # Существительное и тип товара — по подкатегории Flowwow
    subcat = int(data.get("fw_subcat") or 2)
    NOUN_BY_SUBCAT = {1: "Букет", 2: "Букет", 3: "Коробка", 4: "Корзина", 5: "Композиция",
                      7: "Декор", 14: "Растение"}
    TYPE_BY_SUBCAT = {1: "mono", 2: "author", 3: "box", 4: "basket", 5: "vase"}
    noun = NOUN_BY_SUBCAT.get(subcat, "Букет")
    market_type = TYPE_BY_SUBCAT.get(subcat, "author")
    if subcat == 1 and not is_mono:
        market_type = "author"

    # Оформление: корзина/коробка — по подкатегории; иначе по тексту (плёнка/лента)
    fw_text = ((data.get("fw_name") or "") + " " + (data.get("fw_desc") or "")).lower()
    if subcat == 4:
        packaging_label = "Корзина"
    elif subcat == 3:
        packaging_label = "Коробка"
    else:
        pack_words = ("упаковк", "пленк", "плёнк", "тишью", "фоамиран", "корейк")
        packaging_label = "Пленка" if any(w in fw_text for w in pack_words) else "Под ленту"

    width_cm = int(data.get("width_cm") or 25)
    composition_text = ", ".join(f"{p['name']} — {int(p['qty'])} шт" for p in dpos)
    # Названия: Flowwow — формула ТЗ; Маркет — официальная схема (тип+производитель+«товар»+состав)
    fw_title = build_marketplace_title(bouquet_name, color, dpos, noun=noun,
                                       quoted=bool(data.get("fw_quoted")),
                                       limit=100, seo_suffix="— купить с доставкой в СПб")
    market_title = build_marketplace_title(bouquet_name, color, dpos, noun=noun,
                                           quoted=bool(data.get("fw_quoted")),
                                           limit=256, market_style=True,
                                           size_label="" if market_type == "mono" else label)
    # Описания: Flowwow/Еда — с эмодзи и гео; Маркет — по официальным правилам (<br>, без эмодзи/региона)
    fw_desc = generate_marketplace_description(
        bouquet_name, "mono" if market_type == "mono" else "author", color,
        dpos, packaging_label)
    market_desc = generate_marketplace_description(
        bouquet_name, "mono" if market_type == "mono" else "author", color,
        dpos, packaging_label, platform="market")
    eda_desc = fw_desc  # полное описание, обрезка по предложению в build_eda_row (≤3000 симв.)

    results = [f"Источник: Flowwow «{esc(data['fw_name'])}», {data['fw_price']}₽ → база {base}₽"]

    if "Маркет" in selected:
        try:
            await market_client.create_card(
                offer_id=article,
                name=fw_title,
                price=prices["yandex_market"],
                pictures=photos,
                description=market_desc,
                composition=composition_text,
                total_flowers=count_stems(dpos),
                height_cm=height_cm,
                size_label=label,
                weight_kg=1.0,
                diameter_cm=width_cm,
                height_pack_cm=max(height_cm + 10, 40),
                okpd2="01.19.21.190", tnved="0201100008",
                packaging=packaging_label,
                color_value_id=market_color_value_id(color),
                bouquet_type=market_type,
                flower_names=[p["name"] for p in dpos],
                filter_color_id=market_filter_color_id(color),
                width_cm=width_cm,
                product_noun=noun,
            )
            results.append(f"✅ Маркет: карточка отправлена ({prices['yandex_market']}₽)")
        except YandexMarketError as e:
            results.append(f"⚠️ Маркет: {esc(str(e))[:120]}")

    if "Еда" in selected:
        try:
            eda_row = build_eda_row(name=bouquet_name, variation_label=label,
                                    is_mono=(is_mono and noun == "Букет"), price_eda=prices["yandex_eda"],
                                    positions=dpos, picture_urls=photos, description=eda_desc,
                                    height_cm=height_cm, width_cm=width_cm)
            if eda_csv.append_product(eda_row):
                results.append(f"✅ Еда: в CSV ({prices['yandex_eda']}₽)")
            else:
                results.append("⚠️ Еда: ошибка записи CSV")
        except Exception as e:
            results.append(f"⚠️ Еда: {esc(str(e))[:120]}")

    if "Tilda" in selected:
        try:
            tilda_seo = generate_tilda_seo_and_text(bouquet_name, dpos, noun=noun)
            tilda_status = await tilda_catalog.create_product(
                project_id=config.tilda_project_id,
                title=f"{noun} «{bouquet_name}»"[:190] if data.get("fw_quoted") else f"{noun} {bouquet_name}"[:190],
                price_tilda=prices["tilda"],
                photo_urls=photos,
                tilda_categories=tilda_cats,
                description="",  # короткое описание не заполняем — правило владельца
                full_article=article,
                photo_alts=[tilda_seo.get(f"alt_{i}", "") for i in range(1, 7)],
                seo_title=tilda_seo.get("title", ""),
                seo_descr=tilda_seo.get("description", ""),
                seo_keywords=tilda_seo.get("keywords", ""),
                height_cm=height_cm,
                weight_g=1000,
                width_cm=width_cm,
                text_html=tilda_seo.get("text", "").replace("\n", "<br>"),
            )
            mark = "✅" if "проверен" in tilda_status else "⚠️"
            results.append(f"{mark} Tilda: {esc(tilda_status.splitlines()[0])}")
            if tilda_catalog.last_report:
                results.append("\n".join(tilda_catalog.last_report.splitlines()[1:]))
        except Exception as e:
            results.append(f"⚠️ Tilda: {esc(str(e))[:120]}")

    try:
        await status_msg.edit_text(f"🔄 <b>{article}</b> → {', '.join(sorted(selected))}\n" +
                                   "\n".join(results), parse_mode="HTML")
    except Exception:
        await status_msg.answer(f"🔄 <b>{article}</b>\n" + "\n".join(results), parse_mode="HTML")


@dp.message(Command("fwlist"))
async def cmd_fwlist(message: types.Message):
    """Список товаров Flowwow: номер (productId), название, цена — для команды /sync."""
    parts = (message.text or "").split()
    page = int(parts[1]) - 1 if len(parts) > 1 and parts[1].isdigit() else 0
    status = await message.answer("⏳ Загружаю список товаров Flowwow…")
    data = await fw_client.list_products(page=page, limit=30)
    items = data.get("items", [])
    total = data.get("total", 0)
    if not items:
        await status.edit_text("Товаров не найдено.")
        return
    lines = [f"<b>Товары Flowwow</b> (стр. {page + 1}, всего {total}):\n"]
    for it in items:
        name = esc(str(it.get("name", ""))[:55])
        lines.append(f"<code>{it.get('productId')}</code> · {name} · {it.get('price')}₽")
    lines.append(f"\nКопировать: <code>/sync [номер] [цвет]</code> · страница: /fwlist {page + 2}")
    await status.edit_text("\n".join(lines), parse_mode="HTML")


@dp.message(Command("видео", "video"))
async def cmd_video(message: types.Message, state: FSMContext):
    """Прикрепить видео к уже опубликованному товару.
    Формат: /видео REN-011-M — бот попросит прислать видео (до 20 МБ, Telegram дальше не пускает)."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not re.fullmatch(r"REN(-[A-Z])?-\d{3}(-[A-Z0-9]+)?", parts[1].strip().upper()):
        await message.reply("Формат: /видео REN-011-M\n"
                            "После этого пришлите видео одним сообщением (до 20 МБ).")
        return
    await state.update_data(video_article=parts[1].strip().upper())
    await state.set_state(VideoFSM.waiting_video)
    await message.answer(
        f"🎬 <b>{parts[1].strip().upper()}</b> — пришлите видео одним сообщением.\n\n"
        f"Лимит Telegram — 20 МБ. Если больше — сожмите в телефоне (экспорт 720p) и отправьте снова.",
        parse_mode="HTML")


@dp.message(VideoFSM.waiting_video, F.video | F.document)
async def video_upload(message: types.Message, state: FSMContext):
    data = await state.get_data()
    article = data.get("video_article")
    if not article:
        await state.clear()
        return
    doc = message.video or message.document
    mime = (doc.mime_type or "").lower()
    fname = (getattr(doc, "file_name", None) or "video.mp4").lower()
    if "video" not in mime and not fname.endswith((".mp4", ".mov", ".m4v")):
        await message.reply("Это не похоже на видео. Пришлите видеофайл (mp4/mov) или /отмена.")
        return
    if (doc.file_size or 0) > 20 * 1024 * 1024:
        await message.reply(f"⚠️ Видео {doc.file_size / 1048576:.0f} МБ — Telegram не даёт боту скачать "
                            f"больше 20 МБ. Сожмите видео (экспорт в 720p) и пришлите снова.")
        return
    await state.clear()
    status = await message.answer("⏳ Скачиваю и сжимаю видео…")
    work_dir = config.temp_dir / f"video_{article}"
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_path = work_dir / "raw.mp4"
    ready_path = work_dir / "ready.mp4"
    try:
        file_obj = await bot.get_file(doc.file_id)
        await bot.download_file(file_obj.file_path, destination=raw_path)
        await status.edit_text("⏳ Сжимаю видео (H.264, 1080p, без звука)…")
        compressed = await compress_video_async(raw_path, ready_path)
        target = ready_path if compressed else raw_path
        await status.edit_text("⏳ Загружаю на Яндекс Диск…")
        video_url = await yd_client.upload_file(target, f"/REN_Каталог/Букеты/{article}/video.mp4", stable=True)
        await status.edit_text("⏳ Прикрепляю видео к карточке Маркета…")
        await market_client.add_video(article, video_url)
        await status.edit_text(
            f"✅ Видео прикреплено к {article}:\n"
            f"• Яндекс Диск: /REN_Каталог/Букеты/{article}/video.mp4\n"
            f"• Маркет: видео отправлено на модерацию (появится в карточке через несколько часов)")
    except YandexMarketError as e:
        await status.edit_text(f"⚠️ Видео загружено на Диск, но Маркет не принял: {esc(str(e))[:200]}")
    except Exception as e:
        logger.warning(f"Ошибка загрузки видео: {e}")
        await status.edit_text(f"❌ Не получилось: {esc(str(e))[:200]}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@dp.message(VideoFSM.waiting_video, Command("отмена"))
async def video_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.reply("❌ Отменено.")


@dp.message(Command("выкл"))
async def cmd_vykl(message: types.Message, state: FSMContext):
    """Массовое скрытие товаров Flowwow с заданным цветком в составе/названии.
    Формат: /выкл роза  — бот покажет список, вы подтвердите кнопкой."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.reply("Формат: /выкл роза\nПокажу все товары Flowwow с этим цветком и скрою по подтверждению.")
        return
    flower = parts[1].strip()
    status = await message.answer(f"⏳ Ищу товары с «{esc(flower)}» на Flowwow…")
    matches = []
    for page in range(10):
        data = await fw_client.list_products(page=page, limit=50)
        items = data.get("items", [])
        if not items:
            break
        for it in items:
            if flower.lower() in (it.get("name") or "").lower() and not it.get("isArchived"):
                matches.append({"offerId": it.get("offerId"), "name": it.get("name"), "price": it.get("price")})
        if len(items) < 50:
            break
    if not matches:
        await status.edit_text(f"❌ Активных товаров с «{esc(flower)}» не найдено.")
        return
    await state.update_data(vykl={"flower": flower, "matches": matches})
    lines = [f"🔎 Найдено <b>{len(matches)}</b> товаров с «{esc(flower)}»:\n"]
    for m in matches[:25]:
        lines.append(f"• <code>{m['offerId']}</code> · {esc(str(m['name'])[:55])} · {m['price']}₽")
    if len(matches) > 25:
        lines.append(f"… и ещё {len(matches) - 25}")
    lines.append("\nСкрыть со всех витрин?")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🙈 Скрыть все", callback_data="vykl:go"),
        InlineKeyboardButton(text="Отмена", callback_data="vykl:cancel"),
    ]])
    await status.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("vykl:"))
async def vykl_confirm(callback: types.CallbackQuery, state: FSMContext):
    data = (await state.get_data()).get("vykl") or {}
    if callback.data == "vykl:cancel":
        await state.clear()
        await callback.message.edit_text("❌ Отменено.")
        await callback.answer()
        return
    matches = data.get("matches") or []
    await state.clear()
    await callback.answer("⏳ Скрываю…")
    ok, fail = 0, 0
    for i in range(0, len(matches), 1000):
        batch = [m["offerId"] for m in matches[i:i + 1000]]
        try:
            await fw_client.hide_products(batch)
            ok += len(batch)
        except Exception as e:
            logger.warning(f"hide batch ошибка: {e}")
            fail += len(batch)
    await callback.message.edit_text(
        f"🙈 Скрыто товаров: {ok}" + (f" | ошибок: {fail}" if fail else "") +
        f"\n\nВернуть обратно: /вкл {esc(data.get('flower', ''))}")


@dp.message(Command("вкл"))
async def cmd_vkl(message: types.Message):
    """Возврат товаров Flowwow с заданным цветком на витрину. Формат: /вкл роза"""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.reply("Формат: /вкл роза")
        return
    flower = parts[1].strip()
    status = await message.answer(f"⏳ Ищу скрытые товары с «{esc(flower)}»…")
    matches = []
    for page in range(10):
        data = await fw_client.list_products(page=page, limit=50)
        items = data.get("items", [])
        if not items:
            break
        for it in items:
            if flower.lower() in (it.get("name") or "").lower() and not it.get("isActive"):
                matches.append(it.get("offerId"))
        if len(items) < 50:
            break
    if not matches:
        await status.edit_text(f"❌ Скрытых товаров с «{esc(flower)}» не найдено.")
        return
    ok, fail = 0, 0
    for i in range(0, len(matches), 1000):
        try:
            await fw_client.unhide_products(matches[i:i + 1000])
            ok += len(matches[i:i + 1000])
        except Exception:
            fail += len(matches[i:i + 1000])
    await status.edit_text(f"👁 Возвращено на витрину: {ok}" + (f" | ошибок: {fail}" if fail else ""))


# ------------------ Мониторинг топ-18 витрины Flowwow ------------------
TOP18_POLL_SECONDS = 1800  # проверка раз в 30 минут
_last_top18_alarm = ""     # хэш последнего аларма — не спамим одним и тем же


def _prodtime_bad(pt) -> str:
    """'' если срок ок; описание проблемы, если плохо.
    0 = «в наличии» (ок), 1 = 1 минута (ок), 2-9 = ДНИ (плохо!), >10 = минуты (>10 мин — плохо)."""
    if pt is None:
        return ""
    try:
        v = int(pt)
    except (TypeError, ValueError):
        return ""
    if v in (0, 1):
        return ""
    if 2 <= v <= 9:
        return f"{v} дн."
    if v > 10:
        return f"{v} мин" if v < 600 else f"{v // 60 // 24} дн."
    return ""


async def top18_watchdog():
    """Следит за топ-18 витрины. ТОЛЬКО уведомляет — правит флорист вручную.
    Алармы: <18 товаров; долгий срок изготовления; <5 фото; нет описания."""
    global _last_top18_alarm
    await asyncio.sleep(300)  # дать боту запуститься
    while True:
        try:
            starred = []
            for page in range(10):
                data = await fw_client.list_products(page=page, limit=50)
                items = data.get("items", [])
                if not items:
                    break
                for it in items:
                    if it.get("isStarred"):
                        starred.append(it)
                if len(items) < 50:
                    break
            problems = []
            if len(starred) < 18:
                problems.append(f"⚠️ <b>В топ-18 всего {len(starred)} товаров</b> (нужно 18) — "
                                f"выдача витрины проседает! Флористу: добавить товары в топ в кабинете.")
            slow, few_photo, no_desc = [], [], []
            for it in starred:
                nm = esc(str(it.get("name"))[:45])
                bad = _prodtime_bad(it.get("productionTime"))
                if bad:
                    slow.append(f"• {nm} — {bad}")
                if len(it.get("images") or []) < 5:
                    few_photo.append(f"• {nm} — {len(it.get('images') or [])} фото")
                if not (it.get("description") or "").strip():
                    no_desc.append(f"• {nm}")
            if slow:
                problems.append("⚠️ <b>В топ-18 долгое изготовление:</b>\n" + "\n".join(slow)
                                + "\nФлористу: поставить «1 минута» или убрать из топа.")
            if few_photo:
                problems.append("📷 <b>В топ-18 мало фото (&lt;5):</b>\n" + "\n".join(few_photo))
            if no_desc:
                problems.append("📝 <b>В топ-18 без описания:</b>\n" + "\n".join(no_desc))
            if problems:
                msg = "🚨 <b>Топ-18 Flowwow — проверь!</b>\n\n" + "\n\n".join(problems)
                signature = str(hash(msg))
                if signature != _last_top18_alarm:  # не дублируем один и тот же аларм каждые 30 мин
                    _last_top18_alarm = signature
                    for uid in config.allowed_tg_ids:
                        try:
                            await bot.send_message(uid, msg, parse_mode="HTML")
                        except Exception as e:
                            logger.warning(f"alarм топ-18 {uid}: {e}")
            else:
                _last_top18_alarm = ""
        except Exception as e:
            logger.warning(f"top18 watchdog: {e}")
        await asyncio.sleep(TOP18_POLL_SECONDS)


@dp.message(Command("топ18"))
async def cmd_top18(message: types.Message, state: FSMContext):
    """Топ-18 витрины Flowwow.
    /топ18 — показать текущие топовые товары
    /топ18 REN-019-M REN-011-M ... — заменить список топ-18 (до 18 артикулов)"""
    parts = (message.text or "").split()
    status = await message.answer("⏳ Читаю витрину Flowwow…")
    starred = []
    for page in range(10):
        data = await fw_client.list_products(page=page, limit=50)
        items = data.get("items", [])
        if not items:
            break
        for it in items:
            if it.get("isStarred"):
                starred.append({"offerId": it.get("offerId"), "productId": it.get("productId"),
                                "name": it.get("name"), "price": it.get("price")})
        if len(items) < 50:
            break
    if len(parts) == 1:
        lines = [f"⭐ <b>Топ-18 витрины Flowwow</b> ({len(starred)} товаров):\n"]
        for s in starred:
            oid = s["offerId"] or "—"
            lines.append(f"• <code>{oid}</code> · {esc(str(s['name'])[:52])} · {s['price']}₽")
        lines.append("\nЗаменить список: /топ18 REN-019-M REN-011-M …")
        await status.edit_text("\n".join(lines), parse_mode="HTML")
        return
    # установка нового списка
    arts = [p.upper() for p in parts[1:] if re.fullmatch(r"REN(-[A-Z])?-\d{3}(-[A-Z0-9]+)?", p.upper())]
    if not arts:
        await status.edit_text("❌ Нужны артикулы вида REN-011-M")
        return
    if len(arts) > 18:
        arts = arts[:18]
    await state.update_data(top18=arts)
    await status.edit_text(
        f"⭐ Новый топ-18 ({len(arts)} товаров):\n" + "\n".join(f"• <code>{a}</code>" for a in arts) +
        f"\n\n⚠️ <b>Внимание:</b> текущие топовые товары БЕЗ артикула (старые, созданные до бота) "
        f"автоматически выпадут из топа — API принимает в топ-18 только товары с offerId. "
        f"Вернуть их сможете только вручную в кабинете Flowwow.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⭐ Применить", callback_data="top18:go"),
            InlineKeyboardButton(text="Отмена", callback_data="top18:cancel"),
        ]]))


@dp.callback_query(F.data.startswith("top18:"))
async def top18_confirm(callback: types.CallbackQuery, state: FSMContext):
    arts = (await state.get_data()).get("top18") or []
    if callback.data == "top18:cancel":
        await state.clear()
        await callback.message.edit_text("❌ Отменено.")
        await callback.answer()
        return
    await state.clear()
    await callback.answer("⏳ Обновляю топ-18…")
    try:
        res = await fw_client.set_top18(arts)
        await callback.message.edit_text(
            f"⭐ Топ-18 обновлён ({len(arts)} товаров)\n{esc(json.dumps(res.get('data', ''), ensure_ascii=False)[:200])}")
    except FlowwowAPIError as e:
        await callback.message.edit_text(f"❌ Flowwow не принял: {esc(str(e))[:200]}")


@dp.message(Command("reload"))
async def cmd_reload_rules(message: types.Message):
    """Перечитать правила из листа «Правила» без перезапуска бота."""
    from rules_sheet import reload_rules
    rules = reload_rules()
    total = sum(len(v) for v in rules.values())
    await message.reply(f"✅ Правила перечитаны из таблицы: {total} значений в {len(rules)} разделах.")


@dp.message(Command("ok"))
async def cmd_ok(message: types.Message):
    """Согласовать и отправить черновик ответа: /ok <id>."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.reply("Формат: /ok 11349849 — отправить подготовленный черновик")
        return
    review_id = int(parts[1].strip())
    draft = get_review_draft(review_id)
    if not draft:
        await message.reply(f"Черновик для отзыва {review_id} не найден. "
                            f"Ответьте вручную: /otvet {review_id} ваш текст")
        return
    status = await message.answer(f"⏳ Публикую ответ на отзыв {review_id}…")
    try:
        await fw_client.answer_review(review_id, draft)
        mark_review_answered(review_id, draft)
        await status.edit_text(f"✅ Ответ на отзыв {review_id} опубликован:\n{esc(draft)}")
    except FlowwowAPIError as e:
        await status.edit_text(f"❌ Flowwow не принял ответ: {esc(str(e))}")


@dp.message(Command("otvet"))
async def cmd_otvet(message: types.Message):
    """Ответ магазина на отзыв Flowwow: /otvet <id> <текст>.

    Без аргументов показывает список отзывов, ожидающих ответа.
    """
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        pending = get_pending_reviews()
        if not pending:
            await message.reply("✅ Отзывов без ответа нет.")
            return
        lines = ["💬 <b>Отзывы без ответа:</b>\n"]
        for r in pending:
            snippet = (r["text"] or "— без текста —")[:120]
            lines.append(
                f"{_stars(r['shop_score'])} <code>{r['review_id']}</code> · {esc(r['author'] or 'Аноним')}: {esc(snippet)}"
            )
        lines.append("\nОтветить: /otvet &lt;id&gt; &lt;текст&gt;")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return
    if not parts[1].isdigit() or len(parts) < 3 or not parts[2].strip():
        await message.reply("Формат: /otvet 11349849 Спасибо за отзыв! Будем рады видеть вас снова 🌸")
        return
    review_id = int(parts[1])
    answer = parts[2].strip()
    status = await message.answer(f"⏳ Публикую ответ на отзыв {review_id}…")
    try:
        await fw_client.answer_review(review_id, answer)
        mark_review_answered(review_id, answer)
        await status.edit_text(f"✅ Ответ на отзыв {review_id} опубликован на Flowwow.")
    except FlowwowAPIError as e:
        await status.edit_text(f"❌ Flowwow не принял ответ: {esc(str(e))}")


# ------------------ Скрытие букета со всех витрин ------------------
@dp.message(HideFSM.waiting_article, F.text)
async def hide_by_article(message: types.Message, state: FSMContext):
    from flowwow_api import FlowwowClient as _FW
    article = message.text.strip().upper()
    if not re.fullmatch(r"REN(-[A-Z])?-\d{3}(-[A-Z0-9]+)?", article):
        await message.reply("Не похоже на артикул. Формат: REN-042 или REN-042-M")
        return
    await state.clear()
    status = await message.answer(f"⏳ Скрываю {article} на Flowwow...")
    try:
        await fw_client.hide_product(article)
        fw_result = "скрыт"
    except FlowwowAPIError as e:
        fw_result = f"ошибка ({e})"
    await status.edit_text(
        f"🔒 <b>{article}</b>\n"
        f"• Flowwow: {esc(fw_result)}\n"
        f"• Еда / Маркет: нет API скрытия — помечено для Claw/ручного снятия в ЛК",
        parse_mode="Markdown"
    )


# ------------------ Приём файлов и подписи ------------------
async def _return_muted_video(message: types.Message, file_id: str) -> None:
    """Возвращает в чат версию видео БЕЗ ЗВУКА (H.264 1080p) — для ручной
    загрузки на Flowwow: Seller API видео не принимает (схема категорий
    без поля video, проверено MCP get_category_fields 26.12), поэтому
    владелица загружает его в кабинете вручную."""
    status = None
    raw = ready = None
    try:
        status = await message.answer("⏳ Готовлю видео без звука для ручной загрузки на Flowwow…")
        tmp = config.temp_dir / "video_return"
        tmp.mkdir(parents=True, exist_ok=True)
        stem = file_id.replace(":", "_")[:60]
        raw = tmp / f"{stem}_raw.mp4"
        ready = tmp / f"{stem}_muted.mp4"
        obj = await bot.get_file(file_id)
        await bot.download_file(obj.file_path, destination=raw)
        compressed = await compress_video_async(raw, ready)
        target = ready if compressed else raw
        if target.stat().st_size > 49 * 1024 * 1024:
            await status.edit_text(
                "⚠️ Видео без звука больше 50 МБ — вернуть в чат не могу. "
                "После публикации заберите его с Яндекс Диска (…/video_muted.mp4).")
            return
        await status.delete()
        await message.answer_video(
            types.FSInputFile(target),
            caption="🎬 Видео без звука. Сохраните его — на Flowwow загружаете "
                    "вручную в кабинете (API площадки видео не принимает).")
    except Exception as e:
        logger.warning(f"Возврат видео без звука не удался: {e}")
        if status:
            await status.edit_text(f"⚠️ Не смог подготовить видео без звука: {e}")
    finally:
        for p in (raw, ready):
            try:
                if p and p.exists():
                    p.unlink()
            except OSError:
                pass


@dp.message(ProductCreationFSM.waiting_for_upload, F.video)
async def wizard_video(message: types.Message, state: FSMContext):
    """Видео присылается ОТДЕЛЬНЫМ сообщением сразу после фото (Telegram сжимает его сам).
    Сохраняем в то же состояние — дальше стандартный конвейер подхватит."""
    if (message.video.file_size or 0) > 20 * 1024 * 1024:
        await message.reply(f"⚠️ Видео {message.video.file_size / 1048576:.0f} МБ — бот не может скачать "
                            f"больше 20 МБ. Отправьте как обычное видео (не файлом) — Telegram сожмёт.")
        return
    await state.update_data(video_file_id=message.video.file_id, video_name="video.mp4")
    await _return_muted_video(message, message.video.file_id)
    data = await state.get_data()
    if data.get("photo_file_ids") and data.get("name"):
        # Фото+подпись уже приняты — сразу показываем актуальный промпт с видео
        await show_publish_prompt(message, state, extra_note="\n\n🎬 Видео добавлено.")
        return
    await message.answer(
        "🎬 Видео принято!\n\nТеперь пришлите <b>6 фото одним сообщением с подписью</b> по шаблону.\n"
        "Если фото уже отправляли — пришлите подпись отдельным сообщением.",
        parse_mode="HTML", reply_markup=get_main_reply_keyboard())


@dp.message(ProductCreationFSM.waiting_for_video, F.video)
async def wizard_video_step(message: types.Message, state: FSMContext):
    """Отдельный шаг видео: сжатое видеосообщение (Telegram пережал — обычно < 20 МБ)."""
    if (message.video.file_size or 0) > 20 * 1024 * 1024:
        await message.reply(
            f"⚠️ Видео {message.video.file_size / 1048576:.0f} МБ — Telegram не даёт боту скачать "
            f"больше 20 МБ. Отправьте видео короче (Telegram сожмёт сам) или нажмите «Пропустить видео».")
        return
    await state.update_data(video_file_id=message.video.file_id, video_name="video.mp4", video_note="")
    await _return_muted_video(message, message.video.file_id)
    await message.answer("🎬 Видео принято!")
    await show_publish_prompt(message, state, extra_note="\n\n🎬 Видео добавлено.")


@dp.message(ProductCreationFSM.waiting_for_video, F.document)
async def wizard_video_step_file(message: types.Message, state: FSMContext):
    await message.reply("⚠️ Видео пришло файлом и слишком тяжёлое для бота. "
                        "Отправьте его как обычное видео (не файлом) — Telegram сожмёт. "
                        "Или нажмите «Пропустить видео».")


@dp.callback_query(F.data == "wizard:skip_video")
async def wizard_skip_video(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_publish_prompt(callback.message, state)


@dp.message(ProductCreationFSM.waiting_for_upload, F.text)
async def wizard_caption_text(message: types.Message, state: FSMContext):
    """Подпись отдельным текстовым сообщением (после фото/видео) — обновляем параметры товара."""
    fsm_data = await state.get_data()
    if not fsm_data.get("photo_file_ids"):
        await message.answer(
            "Сначала пришлите <b>6 фото одним сообщением с подписью</b> по шаблону, "
            "видео — следующим сообщением (опционально).",
            parse_mode="HTML", reply_markup=get_main_reply_keyboard())
        return
    product_name, variations, height_cm, err = parse_caption(message.text, fsm_data)
    if err:
        await message.reply(err, parse_mode="HTML")
        return
    if fsm_data.get("product_type") != "mono" and any(v.get("order_no") for v in variations):
        status_msg = await message.reply("⏳ Запрашиваю данные из МойСклада...")
        err = await resolve_moysklad_orders(variations, status_msg)
        if err:
            await status_msg.edit_text(err, parse_mode="HTML")
            return
    await state.update_data(name=product_name, variations=variations, height_cm=height_cm)
    await show_publish_prompt(message, state, extra_note="\n\n✏️ Параметры обновлены из подписи.")


@dp.message(ProductCreationFSM.waiting_for_upload, F.document)
@dp.message(F.document)
async def handle_document_upload(message: types.Message, state: FSMContext):
    mg_id = message.media_group_id
    if not mg_id:
        await process_incoming_files([message], state)
        return
    if mg_id not in media_group_buffers:
        media_group_buffers[mg_id] = []
        media_group_locks[mg_id] = asyncio.Lock()
    async with media_group_locks[mg_id]:
        media_group_buffers[mg_id].append(message)
    await asyncio.sleep(1.2)
    async with media_group_locks[mg_id]:
        batch = media_group_buffers.pop(mg_id, None)
    if batch:
        await process_incoming_files(batch, state)


def extract_caption(messages: List[types.Message]) -> str:
    """Подпись/текст из пачки сообщений (caption может быть на любом элементе)."""
    for m in messages:
        if m.caption and m.caption.strip():
            return m.caption.strip()
        if m.text and m.text.strip():
            return m.text.strip()
    return ""


def parse_plant_caption(caption: str):
    """Растение: 'Название / Цена / Высота*ДиаметрГоршка [/ Штук]'.
    Возвращает (name, variations, height_cm) или None."""
    parts = [p.strip() for p in caption.split("/")]
    if len(parts) < 3:
        return None
    name = parts[0]
    if not name:
        return None
    try:
        price = float(re.sub(r"[^\d.,]", "", parts[1]).replace(",", "."))
    except (ValueError, IndexError):
        return None
    if price <= 0:
        return None
    dims_raw = parts[2] if len(parts) > 2 else ""
    m = re.match(r"(\d{1,3})\s*[*x×]\s*(\d{1,3})", dims_raw)
    height_cm = int(m.group(1)) if m else 0
    pot_cm = int(m.group(2)) if m else 0
    stock = 1
    if len(parts) > 3:
        ms = re.search(r"\d{1,4}", parts[3])
        if ms:
            stock = max(1, int(ms.group(0)))
    variations = [{
        "label": "STD", "order_no": "", "entered_price": price,
        "base_price": price, "cost_price": 0.0, "margin_percent": 0.0,
        "dims": dims_raw, "pot_cm": pot_cm, "stock": stock,
    }]
    return name, variations, height_cm


def parse_caption(caption: str, fsm_data: Dict[str, Any]):
    """Парсинг подписи по типу товара. Возвращает (product_name, variations, height_cm, error_text)."""
    p_type = fsm_data.get("product_type")
    if p_type == "piece":
        parsed = parse_piece_caption(caption)
        if not parsed:
            return None, None, 0, (
                "⚠️ Не разобрала подпись. Формат:\n"
                "<code>Название / Цена за штуку / Штук в наличии / Высота</code>\n"
                "Пример: <code>Гербера мини / 350 / 25 / 50</code>")
        product_name, variations, height_cm = parsed
        return product_name, variations, height_cm, ""
    if p_type == "plant":
        parsed = parse_plant_caption(caption)
        if not parsed:
            return None, None, 0, (
                "⚠️ Не разобрала подпись. Формат:\n"
                "<code>Название / Цена / Высота*ДиаметрГоршка</code>\n"
                "Пример: <code>Монстера Делициоза / 3500 / 100*19</code>")
        product_name, variations, height_cm = parsed
        return product_name, variations, height_cm, ""
    if p_type == "mono":
        parsed = parse_mono_caption(caption, fsm_data.get("flower_type", "Цветы"))
        if not parsed:
            return None, None, 0, (
                "⚠️ Не разобрала подпись. Формат:\n"
                "<code>Сорт / Цена за стебель / Штуки / Высота</code>\n"
                "Пример: <code>Охара / 350 / 9, 15, 25, 51 / 50</code>")
        product_name, variations, height_cm = parsed
        return product_name, variations, height_cm, ""
    parsed = parse_author_caption(caption, fsm_data.get("sizes_mode", "single"))
    if not parsed:
        return None, None, 0, (
            "⚠️ Не разобрала подпись. Форматы:\n"
            "<code>Название / M / 567 / 45*35</code>\n"
            "или <code>Название / S заказ 150, M заказ 151</code>\n"
            "(можно «отгрузка 151» — бот поймёт)")
    product_name, variations = parsed
    return product_name, variations, 0, ""


async def _resolve_ms_document(order_no: str, order_kind: str) -> Dict[str, Any]:
    """Читает документ МойСклад для подсчёта: сначала тип, который указал флорист
    (заказ или отгрузка), при «не найден» — второй тип. Если оба не найдены,
    пробрасывает последнюю ошибку."""
    entities = ["demand", "customerorder"] if order_kind == "demand" \
        else ["customerorder", "demand"]
    last_err: Optional[MoySkladAPIError] = None
    for entity in entities:
        try:
            return await ms_client.get_document_details(order_no, entity)
        except MoySkladAPIError as e:
            last_err = e
    raise last_err


async def resolve_moysklad_orders(variations: List[Dict[str, Any]], notify) -> Optional[str]:
    """Разрешение заказов МойСклад для авторских вариаций. Возвращает текст ошибки или None."""
    if not variations:
        return None
    try:
        for var in variations:
            order_no = var.get("order_no", "")
            if not order_no:
                continue
            order_data = await _resolve_ms_document(order_no, var.get("order_kind", "order"))
            sell = order_data["selling_sum"]
            cost = order_data["cost_price"]
            var["positions"] = order_data["positions"]
            var["base_price"] = var.get("entered_price") or sell
            var["cost_price"] = cost
            var["margin_percent"] = calculate_margin(var["base_price"], cost) if cost else 0.0
    except MoySkladAuthError as e:
        return f"❌ <b>Ошибка авторизации МойСклад:</b>\n{e}"
    except MoySkladAPIError as e:
        return f"❌ <b>Ошибка МойСклад:</b>\n{e}"
    return None


async def show_publish_prompt(target, state: FSMContext, extra_note: str = ""):
    """Промпт публикации по данным FSM (после фото/видео/подписи)."""
    data = await state.get_data()
    variations = data.get("variations") or []
    sizes_preview = ", ".join(v["label"] for v in variations)
    has_video = bool(data.get("video_file_id"))
    n_photos = len(data.get("photo_file_ids") or [])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚀 Опубликовать", callback_data="wizard:publish"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="wizard:cancel")
    ]])
    await target.answer(
        f"📸 Фото: {n_photos} (+ {'видео' if has_video else 'без видео'})\n"
        f"Товар: <b>{esc(data.get('name', ''))}</b> · размеры: {esc(sizes_preview)}\n\n"
        f"Опубликовать на Flowwow, Маркете, в CSV Еды, на Диске и в таблице?"
        + (f"\n\n{data.get('video_note')}" if data.get("video_note") else "")
        + extra_note,
        reply_markup=kb, parse_mode="HTML")


async def process_incoming_files(messages: List[types.Message], state: FSMContext):
    current_state = await state.get_state()
    fsm_data = await state.get_data()

    photo_docs: List[types.Document] = []
    video_doc: Optional[types.Document] = None
    for m in messages:
        doc = m.document
        mime = (doc.mime_type or "").lower()
        if "video" in mime or doc.file_name.lower().endswith((".mp4", ".mov")):
            video_doc = doc
        elif "image" in mime or doc.file_name.lower().endswith((".jpg", ".jpeg", ".png", ".heic")):
            photo_docs.append(doc)

    # Штучные цветы — достаточно 1 фото; букетам по-прежнему нужно 6 кадров
    required_photos = 1 if fsm_data.get("product_type") == "piece" else 6
    if len(photo_docs) < required_photos:
        await messages[0].reply(
            f"⚠️ <b>Недостаточно фотографий!</b> Получено: {len(photo_docs)} из {required_photos}.\n"
            "Отправьте файлы без сжатия.",
            parse_mode="HTML"
        )
        return

    if current_state != ProductCreationFSM.waiting_for_upload.state:
        await messages[0].reply(
            "🌸 Начните с кнопок внизу экрана, затем отправьте фото с подписью по шаблону.",
            reply_markup=get_main_reply_keyboard()
        )
        return

    caption = extract_caption(messages)
    product_name, variations, height_cm, err = parse_caption(caption, fsm_data)
    if err:
        await messages[0].reply(err, parse_mode="HTML")
        return

    # --- Разрешение заказов МойСклад (авторские) ---
    if fsm_data.get("product_type") != "mono":
        status_msg = await messages[0].reply("⏳ Запрашиваю данные из МойСклада...")
        err = await resolve_moysklad_orders(variations, status_msg)
        if err:
            await status_msg.edit_text(err, parse_mode="HTML")
            return

    # Видео из пачки файлов; если его нет — сохраняем уже принятое через wizard_video,
    # чтобы очередная пачка фото не затирала видео.
    video_file_id = video_doc.file_id if video_doc else fsm_data.get("video_file_id")
    video_name = video_doc.file_name if video_doc else fsm_data.get("video_name")

    await state.update_data(
        name=product_name,
        variations=variations,
        photo_file_ids=[d.file_id for d in photo_docs],
        photo_names=[d.file_name for d in photo_docs],
        video_file_id=video_file_id,
        video_name=video_name,
        height_cm=height_cm,
    )

    # Лимит Telegram Bot API: скачивание файлов > 20 МБ недоступно
    video_note = ""
    if video_doc and (video_doc.file_size or 0) > 20 * 1024 * 1024:
        video_note = (f"⚠️ Видео ({video_doc.file_size / 1048576:.0f} МБ) пропущено: лимит Telegram 20 МБ. "
                      "Сожмите видео или загрузите на Диск вручную.")
    await state.update_data(video_note=video_note)

    if video_file_id and not video_note:
        # Видео уже принято (в пачке файлов или отдельным сообщением) — сразу к публикации
        await show_publish_prompt(messages[0], state)
        return
    # Отдельный шаг видео (25.12): флорист присылает СЖАТОЕ видеосообщение —
    # Telegram пережимает сам, файл обычно < 20 МБ и бот его скачает.
    await state.set_state(ProductCreationFSM.waiting_for_video)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="▶️ Пропустить видео", callback_data="wizard:skip_video")]])
    await messages[0].answer(
        "📸 Фото и описание приняты.\n\n"
        "🎬 <b>Теперь видео</b> (опционально): пришлите его одним <b>видеосообщением</b> — "
        "не файлом: Telegram сам сожмёт, и бот его скачает. Для надёжности — до ~30 секунд.\n"
        "Или нажмите «Пропустить видео».",
        parse_mode="HTML", reply_markup=kb)


def parse_piece_caption(caption: str):
    """Цветы поштучно: 'Название / Цена за штуку / Штук в наличии / Высота'.
    Возвращает (name, variations, height_cm) или None."""
    parts = [p.strip() for p in caption.split("/")]
    if len(parts) < 3:
        return None
    name = parts[0]
    if not name:
        return None
    try:
        price = float(re.sub(r"[^\d.,]", "", parts[1]).replace(",", "."))
    except (ValueError, IndexError):
        return None
    if price <= 0:
        return None
    m = re.search(r"\d{1,4}", parts[2])
    stock = max(1, int(m.group(0))) if m else 1
    height_cm = 0
    if len(parts) > 3:
        mh = re.search(r"\d{2,3}", parts[3])
        if mh:
            height_cm = int(mh.group(0))
    variations = [{
        "label": "STD", "order_no": "", "entered_price": price,
        "base_price": price, "cost_price": 0.0, "margin_percent": 0.0,
        "dims": str(height_cm) if height_cm else "",
        "pot_cm": 0, "stock": stock,
        "positions": [{"name": name, "qty": 1}],
    }]
    return name, variations, height_cm


def parse_mono_caption(caption: str, flower_raw: str):
    """'Охара / 350 / 9, 15, 25, 51 / 50' -> (имя, вариации, высота)."""
    parts = [p.strip() for p in caption.split("/")]
    if len(parts) < 3:
        return None
    sort_name, stem_str, counts_str = parts[0], parts[1], parts[2]
    if not sort_name or not re.fullmatch(r"\d+(\.\d+)?", stem_str):
        return None
    counts = re.findall(r"\d+", counts_str)
    if not counts:
        return None
    flower = re.sub(r"[^\w\s()-]", "", flower_raw).strip()
    flower = re.sub(r"^(🌹|🌸|🌿|⚪️|🌺|🌷|🪻|✨)\s*", "", flower).strip() or "Цветы"
    # «✨ Другой цветок»: название цветка флорист пишет первым словом подписи —
    # иначе карточки создавались «Другой цветок Охара» во всех полях (инцидент 24.12)
    is_other = "другой" in flower.lower()
    height = int(re.search(r"\d+", parts[3]).group()) if len(parts) > 3 and re.search(r"\d+", parts[3]) else 0
    stem_price = float(stem_str)
    product_name = sort_name if is_other else f"{flower} {sort_name}".strip()
    variations = []
    for c in counts:
        qty = int(c)
        base = stem_price * qty
        variations.append({
            "label": str(qty),
            "base_price": base,
            "cost_price": base,
            "margin_percent": 0.0,
            "order_no": "",
            "positions": [{"name": product_name, "qty": qty, "buy_price": stem_price}]
        })
    return product_name, variations, height


def parse_bouquet_dims(dims: str):
    """Разбор размеров флориста 'В*Ш' (45*35, 45×35, 45x35, 45 на 35, 45/35 см).
    Возвращает (высота_см, ширина_см); отсутствующая сторона — None."""
    if not dims:
        return None, None
    s = str(dims).lower().replace("см", "").strip()
    m = re.search(r"(\d{1,3})\s*(?:[*x×]|на|[,/])\s*(\d{1,3})", s)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d{2,3})", s)
    return (int(m.group(1)), None) if m else (None, None)


def parse_author_caption(caption: str, sizes_mode: str):
    """single: 'Название / M / 567 / 45*35' | multi: 'Название / S заказ 150, M заказ 151'."""
    parts = [p.strip() for p in caption.split("/")]
    if len(parts) < 2:
        return None
    name = parts[0]
    if not name:
        return None
    variations = []
    rest = "/".join(parts[1:])
    if "заказ" in rest.lower() or "отгрузк" in rest.lower():
        found = re.findall(
            r"([A-Za-z0-9А-Яа-я]+)\s+(заказ|зак\.?|отгрузка|отгр\.?)\s*([A-Za-z0-9-_]+)"
            r"(?:\s+(\d{1,3}\s*(?:[*x×]|на|[,/])\s*\d{1,3}(?:\s*см)?))?", rest, re.I)
        for label, kind_raw, order_no, dims in found:
            lab = clean_label(label)
            if lab in ("M",) and label.upper() not in ("M",):
                pass
            kind = "demand" if kind_raw.lower().startswith("отгр") else "order"
            variations.append({"label": lab, "order_no": order_no, "order_kind": kind,
                               "entered_price": None, "dims": dims or ""})
    else:
        try:
            size = clean_label(parts[1])
            order_no = parts[2]
            dims = parts[3] if len(parts) > 3 else ""
        except IndexError:
            return None
        order_kind = "order"
        om = re.match(r"(отгрузк[аи]|отгр\.?)\s+(.+)$", order_no.strip(), re.I)
        if om:
            order_kind, order_no = "demand", om.group(2).strip()
        variations.append({"label": size, "order_no": order_no, "order_kind": order_kind,
                           "entered_price": None, "dims": dims})
    if not variations:
        return None
    return name, variations


# ------------------ Виджет цены (Bot API 10.4, 06.12) ------------------
_price_widget_state: Dict[tuple, Dict[str, Any]] = {}


@dp.message(Command("env"))
async def cmd_env(message: types.Message):
    """Показать значение переменной окружения бота (владелице; для восстановления
    секретов после сбоя — Railway UI обрезает длинные значения при копировании).
    Чувствительные имена исключены."""
    if message.from_user.id not in config.allowed_tg_ids:
        return
    name = (message.text or "").split(maxsplit=1)[-1].strip().upper()
    if not re.fullmatch(r"[A-Z0-9_]{2,40}", name) or \
            name in ("TELEGRAM_BOT_TOKEN", "SMM_HOOK_TOKEN"):
        await message.reply("Формат: <code>/env ИМЯ_ПЕРЕМЕННОЙ</code> (например FLOWWOW_TOKEN)",
                            parse_mode="HTML")
        return
    val = os.environ.get(name, "")
    await message.reply(f"<code>{name}={val}</code>" if val else f"{name}: не задана",
                        parse_mode="HTML")


async def _tg_api(method: str, **params) -> Dict[str, Any]:
    """Сырой вызов Bot API (для методов 10.4, которых нет в aiogram)."""
    import httpx
    async with httpx.AsyncClient(timeout=30) as cl:
        r = await cl.post(f"https://api.telegram.org/bot{config.telegram_bot_token}/{method}",
                          json=params)
        try:
            return r.json()
        except Exception:
            return {"ok": False, "description": r.text[:200]}


async def _send_price_widget(message: types.Message, article: str) -> None:
    """«цена АРТИКУЛ» без суммы — интерактивный виджет с кнопками шага."""
    rec = get_product_by_article(article)
    if not rec:
        variants = get_variation_articles(article)
        if len(variants) == 1:
            article = variants[0]
            rec = get_product_by_article(article)
        elif variants:
            await message.reply(f"У <b>{esc(article)}</b> несколько размеров: "
                                f"{esc(', '.join(variants))}.\nУкажите полный артикул.",
                                parse_mode="HTML")
            return
        else:
            await message.reply(f"⚠️ Артикул {esc(article)} не найден в локальной базе.",
                                parse_mode="HTML")
            return
    base = int(rec.get("price") or 0)
    if base <= 0:
        await message.reply(f"⚠️ Не знаю текущую базу. Укажите сумму: <code>цена {article} 6500</code>",
                            parse_mode="HTML")
        return
    mult = 1.4 if rec["root_category"] in ("Растения", "Зимние букеты") else 1.5
    from price_widget import PRICE_WIDGET_HTML, widget_state
    st = widget_state(base, mult, f"{rec['name']} ({article})")
    d = await _tg_api("sendWidget", chat_id=message.chat.id, html=PRICE_WIDGET_HTML,
                      caption=f"💰 Цена: {rec['name']} ({article})",
                      chat_data=json.dumps(st, ensure_ascii=False), allow_queries=True)
    if d.get("ok"):
        mid = d["result"]["message_id"]
        _price_widget_state[(message.chat.id, mid)] = {
            "article": article, "base": base, "mult": mult, "name": rec["name"]}
    else:
        await message.reply(f"⚠️ Виджет не отправился: {esc(str(d.get('description'))[:120])}\n"
                            f"По-старому: <code>цена {article} {base}</code>", parse_mode="HTML")


@dp.update()
async def widget_query_handler(update: types.Update):
    """Апдейты widget_query (Bot API 10.4): aiogram их не знает — берём из extra."""
    q = (update.model_extra or {}).get("widget_query")
    if not q:
        return None  # обычный апдейт — дальше штатным обработчикам
    user_id = (q.get("from") or {}).get("id")
    if config.allowed_tg_ids and user_id not in config.allowed_tg_ids:
        return True
    chat_id, mid, data = (q.get("chat") or {}).get("id"), q.get("message_id"), (q.get("data") or "")
    key = (chat_id, mid)
    st = _price_widget_state.get(key)
    from price_widget import widget_state

    async def answer(payload=None):
        params = {"widget_query_id": q["id"]}
        if payload is not None:
            params["data"] = json.dumps(payload, ensure_ascii=False)
        await _tg_api("answerWidgetQuery", **params)

    async def push(state_dict):
        await _tg_api("editMessageWidgetData", chat_id=chat_id, message_id=mid,
                      chat_data=json.dumps(state_dict, ensure_ascii=False))

    if not st:
        await push({"cancelled": True})
        await answer({"cancelled": True})
        return True

    title = f"{st['name']} ({st['article']})"
    if data.startswith("d:"):
        try:
            delta = int(data[2:])
        except ValueError:
            delta = 0
        st["base"] = max(100, st["base"] + delta)
        ns = widget_state(st["base"], st["mult"], title)
        await push(ns)
        await answer(ns)
    elif data == "cancel":
        await push({"cancelled": True})
        await answer({"cancelled": True})
        _price_widget_state.pop(key, None)
    elif data == "apply":
        rec = get_product_by_article(st["article"])
        if not rec:
            await push({"cancelled": True})
            await answer({"cancelled": True})
            return True
        work = widget_state(st["base"], st["mult"], title, done="⏳ Применяю на площадках…")
        await answer(work)   # ответ в пределах 15 с, работа — после
        await push(work)
        try:
            results = await apply_price_everywhere(st["article"], st["base"], rec)
            short = " · ".join(f"{name} {'✅' if '✅' in text else '⚠️'}"
                               for name, text in results)
            final = widget_state(st["base"], st["mult"], title,
                                 done=f"Готово, база {st['base']} ₽: {short}")
        except Exception as e:
            final = widget_state(st["base"], st["mult"], title,
                                 done=f"⚠️ Ошибка: {str(e)[:100]}")
        await push(final)
        _price_widget_state.pop(key, None)
    else:
        await answer(None)
    return True


# ------------------ Изменение цены на всех площадках ------------------
def eda_title_candidates(rec: Dict[str, Any]) -> List[str]:
    """Ожидаемые начала названий строки в CSV Еды для этого товара."""
    name, var = rec.get("name") or "", str(rec.get("variation") or "")
    if rec.get("root_category") == "Растения":
        return [f"Комнатное растение {name} в горшке"]
    if var.isdigit():
        return [f"Букет из {var} {name}"]
    return [f"Авторский букет «{name}» {var}".rstrip(), f"«{name}»"]


def build_fw_update_item(cur: Dict[str, Any], rec: Dict[str, Any], new_price: int) -> Dict[str, Any]:
    """Полная карточка Flowwow для update (API принимает только полную замену).
    cur — карточка из листинга; состав — из локальной базы. productionTime
    восстанавливаем из скаляра листинга: 0 = «в наличии» (stock), 1 = 1 минута,
    2-9 = дни (measure 9), >10 = минуты (measure 7)."""
    is_plant = rec.get("root_category") == "Растения"
    item: Dict[str, Any] = {
        "offerId": cur["offerId"],
        "productType": cur.get("type") or 1,
        "subCategoryId": cur.get("subCategoryId") or (14 if is_plant else 2),
        "name": cur["name"],
        "price": str(int(new_price)),
        "discount": str(cur.get("discount") or "0"),
        "description": cur.get("description") or "",
        "images": cur.get("images") or [],
        "minOrderCount": cur.get("minOrder") or 1,
        "width": {"val": 35, "measure": 3},
        "height": {"val": 45, "measure": 3},
        "manufacturerName": "REN, Россия",
        "manufacturerCountry": 1,
        "complianceDocumentType": 4,  # обязательно для любого товара (19.12)
    }
    pt = cur.get("productionTime")
    try:
        pt = int(pt)
    except (TypeError, ValueError):
        pt = 1
    if is_plant or pt == 0:
        item["stock"] = max(1, int(cur.get("stock") or 1))
    elif 2 <= pt <= 9:
        item["productionTime"] = {"val": pt, "measure": 9}   # дни
    elif pt > 10:
        item["productionTime"] = {"val": pt, "measure": 7}   # минуты
    else:
        item["productionTime"] = {"val": 1, "measure": 7}    # «1 минута»
    if is_plant:
        item["thematicSelections"] = [1, 32, 33, 34, 40, 48, 53, 159]
        item["wateringFrequency"] = {"val": 1, "measure": 11}
        item["careLevel"] = 1
        item["lightingApartment"] = 2
        item["isFlowering"] = is_flowering_plant(rec.get("name") or "")
        item["recommendation"] = ("Яркий рассеянный свет; полив после подсыхания "
                                  "верхнего слоя грунта; беречь от сквозняков.")
    else:
        if item["subCategoryId"] not in (454, 452):  # новогодние — свой справочник подборок
            item["thematicSelections"] = [1, 150, 48, 53, 40, 32, 39, 33, 34, 102, 159]
        consist = get_product_consist(rec["full_article"])
        if not consist:
            raise FlowwowAPIError("состав неизвестен локальной базе — Flowwow пропущен, "
                                  "чтобы не затереть состав (правило инцидента 25.11)")
        item["consist"] = merge_consist_duplicates(
            {"name": c["name"], "val": int(c.get("quantity") or c.get("val") or 1),
             "quantity": int(c.get("quantity") or c.get("val") or 1), "measure": 1}
            for c in consist if c.get("name")
            and int(c.get("quantity") or c.get("val") or 0) >= 1  # qty 0 отклоняет Flowwow
        )
    return item


@dp.callback_query(F.data == "pricecancel")
async def price_cancel(callback: types.CallbackQuery):
    await callback.message.edit_text("❌ Изменение цены отменено.")


async def apply_price_everywhere(article: str, base: int, rec: Dict[str, Any]) -> List[tuple]:
    """Применение базовой цены на всех площадках. Возвращает [(площадка, статус-строка)].
    Используется текстовой командой и виджетом цены (06.12). НЕ хэндлер."""
    prices = calculate_platform_prices(base, rec["root_category"])
    out = []

    # --- Flowwow (update = полная замена карточки: пересобираем из листинга + состава) ---
    try:
        cur = await fw_client.get_product(offer_id=article)
        if not cur:
            raise FlowwowAPIError("карточка не найдена в листинге")
        item = build_fw_update_item(cur, rec, prices["flowwow"])
        await fw_client.update_product(item)
        await asyncio.sleep(1)
        cur2 = await fw_client.get_product(offer_id=article)
        got = int(float(cur2["price"])) if cur2 and cur2.get("price") else None
        mark = "✅" if got == prices["flowwow"] else f"⚠️ чтение вернуло {got}"
        out.append(("Flowwow", f"{prices['flowwow']} ₽ {mark}"))
    except Exception as e:
        out.append(("Flowwow", f"❌ {esc(str(e)[:120])}"))

    # --- Яндекс Маркет ---
    try:
        await market_client.update_price(article, prices["yandex_market"])
        await asyncio.sleep(2)
        got = await market_client.get_price(article)
        mark = "✅" if got == prices["yandex_market"] else f"⚠️ чтение вернуло {got}"
        out.append(("Маркет", f"{prices['yandex_market']} ₽ {mark}"))
    except Exception as e:
        out.append(("Маркет", f"❌ {esc(str(e)[:100])}"))

    # --- Tilda ---
    tstatus = await tilda_catalog.update_price(config.tilda_project_id, article, prices["tilda"])
    out.append(("Tilda", f"{prices['tilda']} ₽ {'✅' if tstatus == 'ок' else esc(tstatus)}"))

    # --- Яндекс Еда (CSV) ---
    n = eda_csv.update_price(eda_title_candidates(rec), prices["yandex_eda"])
    out.append(("Еда", f"{prices['yandex_eda']} ₽ — строк: {n}" if n
               else "⚠️ строка не найдена"))

    # --- Локальная база и Google-таблица ---
    update_product_base_price(article, base)
    sheet_ok = sheets_mgr.update_prices(rec["root_category"], article, prices)
    out.append(("Таблица", "✅" if sheet_ok else "⚠️ строка не найдена"))
    return out


@dp.callback_query(F.data.startswith("priceok:"))
async def apply_price_change(callback: types.CallbackQuery):
    _, article, base_s = callback.data.split(":")
    base = int(base_s)
    rec = get_product_by_article(article)
    if not rec:
        await callback.message.edit_text(f"⚠️ {article} не найден в базе.")
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    status_msg = await callback.message.answer(f"⏳ Меняю цену <b>{article}</b>...", parse_mode="HTML")
    results = await apply_price_everywhere(article, base, rec)
    lines = [f"{name}: {text}" for name, text in results]
    await status_msg.edit_text(
        f"💰 <b>{esc(rec['name'])}</b> ({article}) — базовая {base} ₽\n\n" + "\n".join(lines),
        parse_mode="HTML")


# ------------------ Публикация ------------------
@dp.callback_query(F.data == "wizard:publish")
async def execute_publication(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await callback.message.edit_reply_markup(reply_markup=None)

    root_cat = data.get("root_category", "Букеты")
    if not data.get("photo_file_ids"):
        await callback.message.answer(
            "⚠️ Данные загрузки потеряны (бот перезапускался между фото и публикацией).\n"
            "Начните заново: кнопка категории → фото с подписью.",
            reply_markup=get_main_reply_keyboard())
        return
    name = data.get("name", "Букет REN")
    p_type = data.get("product_type", "author")
    is_mono = p_type == "mono"
    is_plant = root_cat == "Растения"
    is_piece = p_type == "piece"
    color = data.get("color", "")
    tilda_cats = data.get("tilda_categories", [])
    variations = data.get("variations", [])
    photo_file_ids = data["photo_file_ids"]
    photo_names = data["photo_names"]
    video_file_id = data.get("video_file_id")
    video_name = data.get("video_name")
    height_cm = int(data.get("height_cm") or 0)

    base_article = get_next_article(root_cat)
    status_msg = await callback.message.answer(f"⏳ Регистрация артикула <b>{base_article}</b>...")

    temp_work_dir = config.temp_dir / base_article
    temp_work_dir.mkdir(parents=True, exist_ok=True)

    disk_base_folder = f"/REN_Каталог/{root_cat}/{base_article}"
    try:
        await yd_client.ensure_folder(disk_base_folder)
    except YandexDiskError as e:
        await status_msg.edit_text(f"❌ <b>Яндекс Диск:</b> {e}", parse_mode="HTML")
        return

    uploaded_photo_urls: List[str] = []
    photos_dir = config.db_path.parent / "photos" / base_article
    photos_dir.mkdir(parents=True, exist_ok=True)
    public_base = get_public_base_url()
    if not public_base:
        logger.warning("PUBLIC_BASE_URL/RAILWAY_PUBLIC_DOMAIN не заданы — Flowwow получит ссылки Диска")
    try:
        for idx, (f_id, f_name) in enumerate(zip(photo_file_ids, photo_names), start=1):
            ext = Path(f_name).suffix or ".jpg"
            if ext.lower() == ".heic":
                ext = ".jpg"
            local_filename = f"{idx:02d}_cover{ext}" if idx == 1 else f"{idx:02d}{ext}"
            local_path = temp_work_dir / local_filename

            file_obj = await bot.get_file(f_id)
            await bot.download_file(file_obj.file_path, destination=local_path)
            # iPhone-фото в формате HEIC переименовываются в .jpg, но байты HEIC —
            # площадки их не принимают, конвертируем в настоящий JPEG
            local_path = await asyncio.to_thread(ensure_jpeg, local_path)
            # Полное качество — сначала на Диск (архив каталога)
            yd_path = f"{disk_base_folder}/{local_filename}"
            disk_url = await yd_client.upload_file(local_path, yd_path)
            # Копия для площадок: 2560px/q90 (~1–3 МБ; лимит Flowwow 10 МБ).
            # Инцидент 24.12: тяжёлые оригиналы 10+ МБ отдавали >10 с,
            # фетчер Flowwow таймаутил, карточка вставала без фото.
            local_path = await asyncio.to_thread(optimize_photo, local_path, 2560, 90)

            shutil.copy2(local_path, photos_dir / local_filename)
            stable_url = f"{public_base}/photos/{base_article}/{local_filename}" if public_base else None
            uploaded_photo_urls.append(stable_url or disk_url)
    except YandexDiskError as e:
        await status_msg.edit_text(f"❌ <b>Ошибка загрузки фото на Яндекс Диск:</b> {e}", parse_mode="HTML")
        return

    cover_url = uploaded_photo_urls[0]

    video_public_url = None
    video_note = data.get("video_note", "")
    if video_file_id and video_name:
        try:
            raw_v_path = temp_work_dir / "raw_video.mp4"
            ready_v_path = temp_work_dir / "video_ready.mp4"
            v_file_obj = await bot.get_file(video_file_id)
            if (v_file_obj.file_size or 0) > 20 * 1024 * 1024:
                raise ValueError(
                    f"видео {v_file_obj.file_size / 1048576:.0f} МБ — Telegram не даёт боту скачать "
                    f"файлы больше 20 МБ. Сожмите видео (например, через «Экспорт» в мессенджере "
                    f"или любой компрессор до 720p) и отправьте заново."
                )
            await bot.download_file(v_file_obj.file_path, destination=raw_v_path)
            # Сжатие: H.264 до 1080p/CRF28 без звука — обычно в 3-10 раз легче оригинала
            compressed = await compress_video_async(raw_v_path, ready_v_path)
            target_v = ready_v_path if compressed else raw_v_path
            video_public_url = await yd_client.upload_file(target_v, f"{disk_base_folder}/video_muted.mp4", stable=True)
        except Exception as e:
            logger.warning(f"Видео пропущено (не критично): {e}")
            video_note = (video_note + " " if video_note else "") + f"⚠️ Видео не загружено: {e}"

    flowwow_subcat = get_flowwow_subcategory(root_cat, is_mono)
    okpd2_info = PLANT_OKPD2 | {"tnved": plant_tnved(name)} if is_plant else get_okpd2_code(name)
    style_word = "нежных" if any(w in color for w in ("Неж", "Розов", "Крем", "Бел")) else "насыщенных"

    fw_results = []
    hook_variations: List[Dict[str, Any]] = []
    hook_composition = ""
    for var in variations:
        full_art = f"{base_article}-{clean_label(var['label'])}"
        # Чистый состав для покупателя: без упаковки/лент, с человекочитаемыми названиями
        dpos = display_positions(var.get("positions", []))
        # Название по ТЗ 07.11: авторские — формула «Букет [настроение] «Имя» с цветами» (≤100);
        # моно — прежний формат «N название»; растения — «Комнатное растение … в горшке»
        pot_cm = int(var.get("pot_cm") or 0)
        if is_plant:
            _h = height_cm or 50
            # Flowwow — БЕЗ «— REN» в названии (владелица 26.11); Маркет — с брендом
            fw_name = build_plant_title(name, _h, pot_cm, with_brand=False)
            market_name = build_plant_title(name, _h, pot_cm, limit=256)
        elif is_piece:
            # Поштучные цветы: название как в подписи флориста, без «Букет»
            fw_name = name[:100]
            market_name = f"{name} — REN"[:256]
        elif is_mono:
            fw_name = generate_flowwow_title(name, is_mono, dpos, var["label"])
            market_name = build_marketplace_title(name, color, dpos, limit=256,
                                                  market_style=True)
        elif root_cat in ("Композиции", "Новогодние композиции"):
            # Композиции — своё название (19.12): «Новогодняя/Авторская композиция», не «букет»
            fw_name = build_marketplace_title(
                name, color, dpos, noun="Композиция",
                prefix_adj="Новогодняя" if root_cat == "Новогодние композиции" else "Авторская")
            market_name = build_marketplace_title(name, color, dpos, limit=256,
                                                  market_style=True, size_label=var["label"],
                                                  noun="Композиция")
        else:
            fw_name = build_marketplace_title(name, color, dpos)
            # Маркет — официальная схема: тип + производитель + «товар» + состав + размер
            market_name = build_marketplace_title(name, color, dpos, limit=256,
                                                  market_style=True, size_label=var["label"])
        platform_prices = calculate_platform_prices(var["base_price"], root_cat)
        hook_variations.append({"label": var["label"],
                                "tilda_price": platform_prices["tilda"]})

        consist = merge_consist_duplicates(
            {"name": p["name"], "quantity": int(p["qty"]), "measure": 1}
            for p in dpos
            if int(p.get("qty") or 0) >= 1  # позиции с qty 0 ломают create у Flowwow (consist_quantity_invalid, инцидент 08.12)
        ) or [{"name": name, "quantity": 1, "measure": 1}]
        composition_text = ", ".join(f"{p['name']} — {int(p['qty'])} шт" for p in dpos) or name
        if not hook_composition:
            hook_composition = composition_text

        parsed_h, parsed_w = parse_bouquet_dims(var.get("dims") or "")
        if parsed_h:
            var_height = parsed_h  # высота = стебли (первое число)
        elif is_mono:
            var_height = height_cm or 50
        else:
            var_height = {"S": 35, "M": 45, "L": 55}.get(clean_label(var["label"]), 45)
        # ширина (диаметр) — второе число из подписи флориста (инцидент 19.12:
        # раньше терялась вторая цифра и всем товарам ставилось 25 см)
        if parsed_w:
            width_cm = parsed_w
        elif is_mono:
            # Диаметр монобукета — по числу стеблей (инцидент 24.12: всем моно
            # автоматически ставилось 25 см): 9→25, 15→30, 25→35, 35→40, 51+→45
            stems = count_stems(var.get("positions", []))
            width_cm = 25 if stems <= 9 else 30 if stems <= 15 else \
                35 if stems <= 25 else 40 if stems <= 35 else 45
        else:
            width_cm = 25

        # Упаковка из состава (нужна и Flowwow, и Маркету)
        pack_words = ("упаковк", "пленк", "плёнк", "тишью", "фоамиран", "корейк")
        has_packaging = any(
            any(w in str(p.get("name", "")).lower() for w in pack_words)
            for p in var.get("positions", [])
        )
        packaging_label = "Пленка" if has_packaging else "Под ленту"
        # Описания: Flowwow/Еда — с эмодзи и гео (ТЗ); Маркет — официальные правила
        # (<br> для абзацев, БЕЗ эмодзи, региона, доставки — иначе модерация режет)
        if is_plant:
            fw_desc = generate_plant_description(name, height_cm or 50, pot_cm)
            market_desc = generate_plant_description(name, height_cm or 50, pot_cm,
                                                     platform="market")
        elif is_piece:
            fw_desc = generate_marketplace_description(
                name, "piece", color, var.get("positions", []), packaging_label,
                root_cat=root_cat)
            market_desc = generate_marketplace_description(
                name, "piece", color, var.get("positions", []), packaging_label,
                platform="market", root_cat=root_cat)
        else:
            fw_desc = generate_marketplace_description(
                name, "mono" if is_mono else "author", color,
                var.get("positions", []), packaging_label, root_cat=root_cat)
            market_desc = generate_marketplace_description(
                name, "mono" if is_mono else "author", color,
                var.get("positions", []), packaging_label, platform="market", root_cat=root_cat)
        fw_status = "создан"
        fw_id = "—"

        # --- Tilda: прямое создание через MCP — ПЕРВОЙ шаг публикации ---
        # Tilda перехостит фото на static.tildacdn.com; Flowwow/Маркет/Еда ниже
        # получают CDN-ссылки (фетчер Flowwow не достукивается до Railway,
        # инцидент 25–26.12). Мульти-размер (авторские S/M/L): ОДНА карточка
        # (по первой вариации), остальные размеры — модификациями после цикла (05.12)
        weight_g = 1000  # вес для Маркета всегда 1 кг (правило владельца)
        multi_size = len(variations) > 1 and not is_mono and not is_plant
        if not multi_size or var is variations[0]:
            is_comp_cat = root_cat in ("Композиции", "Новогодние композиции")
            if is_piece:
                tilda_noun = "Цветы поштучно"
            elif is_comp_cat:
                tilda_noun = "Композиция"
            else:
                tilda_noun = "Букет"
            tilda_seo = generate_tilda_seo_and_text(
                name, dpos, noun=tilda_noun,
                is_nc=(root_cat == "Новогодние композиции"))
            if is_plant or is_piece:
                tilda_title = name[:190]
            elif root_cat in ("Композиции", "Новогодние композиции"):
                tilda_title = f"Композиция «{name}»"[:190]
            else:
                tilda_title = f"Букет «{name}»"[:190]
            tilda_status = await tilda_catalog.create_product(
                project_id=config.tilda_project_id,
                title=tilda_title,  # размер в названии Tilda не указываем (18.11)
                price_tilda=platform_prices["tilda"],
                photo_urls=uploaded_photo_urls,
                tilda_categories=tilda_cats,
                description="",  # короткое описание не заполняем — правило владельца
                full_article=full_art,
                external_id=base_article if multi_size else "",
                photo_alts=[tilda_seo.get(f"alt_{i}", "") for i in range(1, 7)],
                seo_title=tilda_seo.get("title", ""),
                seo_descr=tilda_seo.get("description", ""),
                seo_keywords=tilda_seo.get("keywords", ""),
                height_cm=var_height,
                weight_g=weight_g
            )
        else:
            tilda_status = "размер — модификацией на общей карточке"
        # Фото для Flowwow/Маркета/Еды — CDN-ссылки Tilda, но только если
        # доехали ВСЕ (иначе остаёмся на /photos/ Railway — фолбэк как раньше)
        cdn_urls = getattr(tilda_catalog, "last_cdn_urls", []) or []
        if (cdn_urls and len(cdn_urls) == len(uploaded_photo_urls)
                and all("tildacdn" in u for u in cdn_urls)):
            uploaded_photo_urls = list(cdn_urls)
        async def _do_fw_create(offer_name: str):
            if flowwow_subcat == 0:
                raise FlowwowAPIError("подкатегория «Зимние букеты» на Флаувау уточняется — карточка будет добавлена отдельно")
            if is_plant:
                # Растения (sub 14): stock вместо productionTime, БЕЗ consist,
                # + растительные поля из схемы subCategoryProperties (26.11)
                res = await fw_client.create_product(
                    name=fw_name,
                    price=platform_prices["flowwow"],
                    offer_id=full_art,
                    sub_category_id=flowwow_subcat,
                    photo_urls=uploaded_photo_urls,
                    description=fw_desc,
                    width_cm=pot_cm or 20,
                    height_cm=height_cm or 50,
                    stock=int(var.get("stock") or 1),
                    extra={
                        "wateringFrequency": {"val": 1, "measure": 11},  # раз в неделю
                        "careLevel": 1,          # минимальный
                        "lightingApartment": 2,  # рассеянный свет
                        "isFlowering": is_flowering_plant(name),
                        "recommendation": "Яркий рассеянный свет; полив после подсыхания "
                                          "верхнего слоя грунта; беречь от сквозняков.",
                    },
                )
            elif is_piece:
                # sub 118 «Цветы поштучно»: consist/width в схеме НЕТ (create_product
                # их не шлёт), наличие — обязательный stock из подписи флориста
                res = await fw_client.create_product(
                    name=fw_name,
                    price=platform_prices["flowwow"],
                    offer_id=full_art,
                    sub_category_id=flowwow_subcat,
                    photo_urls=uploaded_photo_urls,
                    description=fw_desc,
                    height_cm=var_height,
                    stock=int(var.get("stock") or 1),
                    color=color,
                )
            else:
                res = await fw_client.create_product(
                    name=fw_name,
                    price=platform_prices["flowwow"],
                    offer_id=full_art,
                    sub_category_id=flowwow_subcat,
                    photo_urls=uploaded_photo_urls,
                    consist=consist,
                    composition=composition_text,
                    description=fw_desc,
                    production_time=5,
                    width_cm=width_cm,
                    height_cm=var_height,
                    color=color
                )
            return res

        try:
            res = await _do_fw_create(fw_name)
            fw_id = res.get("id", "ok")
        except FlowwowAPIError as e:
            # Дубль названия в каталоге Flowwow (14.12, REN-NC-008-M): добавляем
            # размер/артикул и пробуем ещё раз — иначе букет встаёт без карточки
            if "Товар с таким названием уже есть" in str(e) and not is_plant and not is_piece:
                lbl = clean_label(var["label"])
                suffixes = []
                if lbl and f"размер {lbl}" not in fw_name:
                    suffixes.append(f" размер {lbl}")
                suffixes.append(f" — {base_article}")
                for sfx in suffixes:
                    cand = fw_name[:250 - len(sfx)] + sfx
                    try:
                        res = await _do_fw_create(cand)
                        fw_name = cand
                        fw_id = res.get("id", "ok")
                        fw_results.append(f"  ↳ название занято — поставил: {fw_name}")
                        break
                    except FlowwowAPIError as e2:
                        e = e2
                else:
                    fw_status = f"ошибка ({e})"
            else:
                fw_status = f"ошибка ({e})"

        fw_results.append(
            f"{var['label']}: база {var['base_price']:.0f}₽ → Flowwow {platform_prices['flowwow']}₽ ({fw_status}, id {fw_id})"
        )

        # --- Яндекс Маркет: полная карточка через business API ---
        stem_count = count_stems(var.get("positions", []))
        color_vid = market_color_value_id(color)
        filter_color_vid = market_filter_color_id(color)
        flower_names = [p.get("name", "") for p in dpos]
        await asyncio.sleep(1)  # дать файлам гарантированно осесть на диск перед скачиванием Маркетом
        try:
            if is_plant:
                await market_client.create_plant_card(
                    offer_id=full_art,
                    name=market_name,
                    price=platform_prices["yandex_market"],
                    pictures=uploaded_photo_urls,
                    description=market_desc,
                    plant_name=name,
                    height_cm=height_cm or 50,
                    pot_cm=pot_cm or 17,
                    flowering=is_flowering_plant(name),
                    tnved=plant_tnved(name),
                    video_url=video_public_url,
                )
            else:
                await market_client.create_card(
                    offer_id=full_art,
                    name=market_name,
                    price=platform_prices["yandex_market"],
                    pictures=uploaded_photo_urls,
                    description=market_desc,
                    composition=composition_text,
                    total_flowers=stem_count,
                    height_cm=var_height,
                    size_label="" if (is_mono or is_piece) else var["label"],
                    weight_kg=round(weight_g / 1000, 2),
                    diameter_cm=width_cm,
                    height_pack_cm=max(var_height + 10, 40),
                    okpd2=okpd2_info.get("code", "01.19.21.190"),
                    tnved="0201100008",
                    packaging=packaging_label,
                    color_value_id=color_vid,
                    bouquet_type="mono" if (is_mono or is_piece) else "author",
                    flower_names=flower_names,
                    filter_color_id=filter_color_vid,
                    video_url=video_public_url,
                    width_cm=width_cm
                )
            market_status = "карточка отправлена (обработка)"
        except YandexMarketError as e:
            market_status = f"ошибка ({e})"

        eda_desc = fw_desc  # полное описание, обрезка по предложению в build_eda_row (≤3000 симв.)
        eda_row = build_eda_row(
            name=name, variation_label=var["label"], is_mono=is_mono,
            price_eda=platform_prices["yandex_eda"],
            positions=dpos,
            picture_urls=uploaded_photo_urls, description=eda_desc,
            is_plant=is_plant, pot_cm=pot_cm, height_cm=height_cm or 0,
            is_piece=is_piece, width_cm=10 if is_piece else 0
        )
        eda_ok = eda_csv.append_product(eda_row)
        eda_status = "в CSV" if eda_ok else "ошибка записи CSV"

        fw_results.append(
            f"  ↳ Маркет: {market_status} | Еда: {eda_status} | Tilda: {tilda_status}"
        )
        if tilda_catalog.last_report:
            fw_results.append("\n".join(tilda_catalog.last_report.splitlines()[1:]))

        # --- Ссылка на карточку Flowwow для таблицы ---
        fw_url = ""
        if fw_id and fw_id != "—":
            try:
                fw_url = await fw_client.get_product_url(full_art) or ""
            except Exception:
                fw_url = ""

        sheet_payload = {
            "full_article": full_art,
            "name": name,
            "variation": var["label"],
            "flowwow_id": fw_id,
            "flowwow_url": fw_url,
            "price": var["base_price"],
            "flowwow_price": platform_prices["flowwow"],
            "eda_price": platform_prices["yandex_eda"],
            "market_price": platform_prices["yandex_market"],
            "tilda_price": platform_prices["tilda"],
            "cost_price": var.get("cost_price", 0),
            "margin_percent": var.get("margin_percent", 0),
            "moysklad_order_no": var.get("order_no", ""),
            "tilda_category": "; ".join(tilda_cats),
            "okpd2_code": okpd2_info["code"],
            "okpd2_name": okpd2_info["name"],
            "tnved": okpd2_info.get("tnved", ""),
            "consist": composition_text,
            "width": width_cm,
            "height": var_height,
            "pot_cm": pot_cm,
            "stock": var.get("stock", ""),
            "status_flowwow": fw_status,
            "status_market": market_status,
            "status_eda": eda_status,
            "status_tilda": tilda_status,
            "yandex_status": "в очереди",
            "cover_url": cover_url,
            "all_photos": json.dumps(uploaded_photo_urls, ensure_ascii=False),
            "disk_folder_url": disk_base_folder,
            "created_by_tg_id": callback.from_user.id
        }
        sheets_ok = sheets_mgr.append_row(root_cat, sheet_payload)

        save_product_variation(
            base_article=base_article,
            full_article=full_art,
            root_category=root_cat,
            name=name,
            variation=var["label"],
            price=var["base_price"],
            cost_price=var.get("cost_price", 0),
            margin_percent=var.get("margin_percent", 0),
            moysklad_order_no=var.get("order_no", ""),
            flowwow_id=fw_id,
            tilda_category="; ".join(tilda_cats),
            okpd2_code=okpd2_info["code"],
            cover_url=cover_url,
            all_photos_json=json.dumps(uploaded_photo_urls),
            video_url=video_public_url,
            created_by_tg_id=callback.from_user.id
        )
        # Состав — в базу: нужен для полной пересборки карточки при смене цены (28.11)
        if not is_plant:
            set_product_consist(full_art, consist)

    # Модификации размеров на единой карточке Tilda (мульти-размер, 05.12)
    if variations and len(variations) > 1 and not is_mono and not is_plant:
        variants_payload = []
        for var in variations:
            pp = calculate_platform_prices(var["base_price"], root_cat)
            variants_payload.append({
                "label": var["label"],
                "price": pp["tilda"],
                "sku": f"{base_article}-{clean_label(var['label'])}",
                "title": f"Букет «{name}»"[:190],
            })
        if public_base:
            csv_rel = f"_import/{base_article}.csv"
            v_status = await tilda_catalog.add_size_variants(
                config.tilda_project_id, base_article, variants_payload,
                config.db_path.parent / "photos" / csv_rel,
                f"{public_base}/photos/{csv_rel}")
        else:
            v_status = "пропущено: нет PUBLIC_BASE_URL"
        fw_results.append(f"🧩 Tilda размеры: {esc(v_status)}")

    shutil.rmtree(temp_work_dir, ignore_errors=True)

    # Ссылка на карточку товара на сайте — для кнопки «Заказать» в сторис Яндекс Бизнеса.
    tilda_product_url = ""
    if variations:
        _first_art = f"{base_article}-{clean_label(variations[0]['label'])}"
        try:
            tilda_product_url = await tilda_catalog.get_product_url(
                config.tilda_project_id, _first_art, base_article)
        except Exception:
            tilda_product_url = ""

    # Уведомление SMM-бота: черновик поста с кнопками площадок владелице.
    # Не блокирует отчёт: фоновая задача, ошибки только в лог (smm_hook.py).
    if uploaded_photo_urls and hook_variations:
        asyncio.create_task(notify_smm_bot({
            "article": base_article,
            "name": name,
            "category": root_cat,
            "color": color,
            "composition": hook_composition,
            "photo_urls": uploaded_photo_urls,
            "variations": hook_variations,
            "tilda_url": tilda_product_url,
        }))

    fw_summary = "\n".join([f"• {esc(r)}" for r in fw_results])
    sheets_note = "" if sheets_ok else "\n⚠️ Запись в Google-таблицу не удалась (см. логи)"
    report_text = (
        f"✅ <b>Товар зарегистрирован! Артикул: {base_article}</b>\n\n"
        f"📁 Яндекс Диск: <code>{disk_base_folder}</code>\n"
        f"📑 Таблица: лист «{esc(root_cat)}» обновлен{sheets_note}\n\n"
        f"🛍 <b>Площадки:</b>\n{fw_summary}\n"
        f"• Цвет: {esc(color)} · Разделы Tilda: {esc('; '.join(tilda_cats))}\n"
        + (f"\n{video_note}" if video_note else "")
    )
    await status_msg.edit_text(report_text, parse_mode="HTML")


@dp.callback_query(F.data == "wizard:cancel")
async def cancel_wizard(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Создание товара отменено.")


# ------------------ Глобальная защита: ни одна ошибка не проходит молча ------------------
@dp.error()
async def global_error_handler(event: types.ErrorEvent):
    logger.exception("Глобальная ошибка бота: %s", event.exception)
    target = None
    if event.update.message:
        target = event.update.message
    elif event.update.callback_query and event.update.callback_query.message:
        target = event.update.callback_query.message
    if target:
        exc = event.exception
        cause = f"{type(exc).__name__}: {exc}"[:200] if exc else "неизвестная ошибка"
        try:
            await target.answer(
                "❌ <b>Сбой — процесс прерван</b>, карточка может быть неполной.\n"
                f"Причина: <code>{esc(cause)}</code>\n"
                "Подождите пару минут и повторите. Если ошибка повторяется — пришлите скрин, разберём.",
                reply_markup=get_main_reply_keyboard(),
                parse_mode="HTML"
            )
        except Exception:
            pass
    return True


# ------------------ Точка входа ------------------
# ------------------ Еженедельный отчёт по каналам ------------------
def _delta(cur, prev, unit=""):
    if prev == 0:
        return f"{cur}{unit} (было 0)"
    pct = (cur - prev) / prev * 100
    arrow = "▲" if pct > 0 else ("▼" if pct < 0 else "=")
    return f"{cur}{unit} ({arrow}{abs(pct):.0f}% к прошлой неделе)"


async def build_weekly_report() -> str:
    """Сводка за 7 дней против предыдущих 7: Flowwow + Маркет. Правила-выводы."""
    import datetime as _dt
    lines = ["📊 <b>Еженедельный отчёт REN</b>", ""]
    now = _dt.datetime.now()
    week_ago = now - _dt.timedelta(days=7)
    two_weeks_ago = now - _dt.timedelta(days=14)
    findings = []

    # --- Flowwow ---
    try:
        import httpx as _hx
        async with _hx.AsyncClient(timeout=30) as cl:
            r = await cl.get(f"https://apis.flowwow.com/apiseller/orders/list?shopId={config.flowwow_shop_id}&limit=100",
                             headers={"Authorization": f"Bearer {config.flowwow_token}"})
            orders = r.json().get("items") or []
        cur = [o for o in orders if o.get("createdDate") and
               _dt.datetime.fromtimestamp(int(o["createdDate"])) >= week_ago]
        prev = [o for o in orders if o.get("createdDate") and
                two_weeks_ago <= _dt.datetime.fromtimestamp(int(o["createdDate"])) < week_ago]
        cur_sum = sum(float(o.get("price") or 0) for o in cur)
        prev_sum = sum(float(o.get("price") or 0) for o in prev)
        lines.append(f"<b>Flowwow</b>: заказов {_delta(len(cur), len(prev))}, "
                     f"выручка {_delta(int(cur_sum), int(prev_sum), ' ₽')}")
        if len(cur) < len(prev) and len(prev) >= 3:
            findings.append("Заказов на Flowwow стало меньше — проверьте топ-18 (алёрты выше) "
                            "и долю товаров с изготовлением >1 мин.")
        # активные товары
        act, starred = 0, 0
        for page in range(10):
            d = await fw_client.list_products(page=page, limit=50)
            its = d.get("items", [])
            if not its:
                break
            act += sum(1 for x in its if x.get("isActive"))
            starred += sum(1 for x in its if x.get("isStarred"))
            if len(its) < 50:
                break
        lines.append(f"· активных товаров: {act}, в топ-18: {starred}")
        if starred < 18:
            findings.append(f"Топ-18 неполный ({starred}/18) — витрина проседает, флористу дополнить.")
    except Exception as e:
        lines.append(f"<b>Flowwow</b>: ошибка сбора ({esc(str(e))[:60]})")

    # --- Яндекс Маркет ---
    try:
        import httpx as _hx
        H = {"Api-Key": config.yandex_market_api_key, "Content-Type": "application/json"}
        async with _hx.AsyncClient(timeout=30) as cl:
            cnt = {}
            for label, dfrom in (("cur", week_ago), ("prev", two_weeks_ago)):
                dto = now if label == "cur" else week_ago
                r = await cl.get(
                    f"https://api.partner.market.yandex.ru/v2/campaigns/149020930/orders",
                    headers=H, params={"fromDate": dfrom.strftime("%d-%m-%Y"),
                                       "toDate": dto.strftime("%d-%m-%Y"), "page_size": 1})
                cnt[label] = (r.json().get("pager") or {}).get("total") or 0
            r = await cl.post("https://api.partner.market.yandex.ru/v2/businesses/216468683/offer-cards",
                              headers=H, json={"limit": 100})
            cards = (r.json().get("result") or {}).get("offerCards") or []
        with_err = sum(1 for c in cards if c.get("errors"))
        lines.append(f"<b>Яндекс Маркет</b>: заказов {_delta(cnt['cur'], cnt['prev'])}, "
                     f"карточек с ошибками: {with_err}")
        if cnt["cur"] == 0:
            findings.append("На Маркете 0 заказов — проверьте Буст продаж (ставка 7%) и остатки.")
        if with_err:
            findings.append(f"Маркет: {with_err} карточек с ошибками (обычно ТН ВЭД) — товары скрыты.")
    except Exception as e:
        lines.append(f"<b>Яндекс Маркет</b>: ошибка сбора ({esc(str(e))[:60]})")

    # --- Яндекс Еда (API отчётов, JWT от поддержки; добавлено 06.12) ---
    try:
        if not config.yandex_eda_token:
            lines.append("<b>Яндекс Еда</b>: не задан YANDEX_EDA_TOKEN в Variables Railway")
        else:
            async def _eda_stats(dfrom, dto):
                import httpx as _hx
                import csv as _csv
                import io as _io
                url = ("https://pickerapp.eda.yandex.ru/partner/v1/orders/export"
                       f"?startDate={dfrom:%Y-%m-%d}&endDate={dto:%Y-%m-%d}")
                async with _hx.AsyncClient(timeout=40) as cl:
                    r = await cl.get(url, headers={
                        "Authorization": f"Bearer {config.yandex_eda_token}"})
                rows = list(_csv.DictReader(_io.StringIO(r.text.lstrip("\ufeff"))))
                done = [x for x in rows if (x.get("Статус заказа") or "").lower() == "done"]
                canc = [x for x in rows if (x.get("Статус заказа") or "").lower() == "canceled"]
                rev = 0.0
                for x in done:
                    raw = (x.get("Сумма заказа после сборки")
                           or x.get("Сумма заказа в момент его создания") or "0")
                    try:
                        rev += float(str(raw).replace(",", "."))
                    except ValueError:
                        pass
                return len(rows), len(done), len(canc), rev

            cur_t, cur_d, cur_c, cur_rev = await _eda_stats(week_ago, now)
            prev_t, prev_d, prev_c, prev_rev = await _eda_stats(two_weeks_ago, week_ago)
            cancel_pct = f"{cur_c / cur_t * 100:.0f}%" if cur_t else "—"
            lines.append(f"<b>Яндекс Еда</b>: заказов {_delta(cur_t, prev_t)}, "
                         f"выручка {_delta(int(cur_rev), int(prev_rev), ' ₽')}, "
                         f"отмен: {cur_c} ({cancel_pct})")
            if cur_t >= 3 and cur_c / cur_t >= 0.3:
                findings.append(f"Яндекс Еда: отменено {cur_c} из {cur_t} заказов — "
                                "проверьте причины в кабинете (отмены режут видимость магазина).")
    except Exception as e:
        lines.append(f"<b>Яндекс Еда</b>: ошибка сбора ({esc(str(e))[:60]})")

    lines.append("")
    lines.append("<b>Выводы недели:</b>")
    if findings:
        lines += [f"• {f}" for f in findings]
    else:
        lines.append("• Критичных отклонений нет, держим курс.")
    lines.append("\n<i>Яндекс Бизнес — без API: пришлите скрины статистики, добавлю в разбор.</i>")
    return "\n".join(lines)


async def weekly_report_task():
    """Каждый понедельник 10:00 по СПб (07:00 UTC) — отчёт в Telegram."""
    import datetime as _dt
    await asyncio.sleep(120)
    while True:
        now = _dt.datetime.utcnow()
        days_ahead = (0 - now.weekday()) % 7  # понедельник
        target = (now + _dt.timedelta(days=days_ahead)).replace(hour=7, minute=0, second=0, microsecond=0)
        if target <= now:
            target += _dt.timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())
        try:
            report = await build_weekly_report()
            for uid in config.allowed_tg_ids:
                try:
                    await bot.send_message(uid, report, parse_mode="HTML")
                except Exception as e:
                    logger.warning(f"weekly report {uid}: {e}")
        except Exception as e:
            logger.warning(f"weekly_report_task: {e}")


@dp.message(Command("отчет", "отчёт", "report"))
async def cmd_weekly_report(message: types.Message):
    """Собрать еженедельный отчёт прямо сейчас."""
    status = await message.answer("⏳ Собираю отчёт по каналам...")
    try:
        report = await build_weekly_report()
        await status.edit_text(report, parse_mode="HTML")
    except Exception as e:
        await status.edit_text(f"❌ Не смог собрать отчёт: {esc(str(e))[:200]}", parse_mode="HTML")


async def avito_disk_sync():
    """Раз в час обновляет /REN_Каталог/Авито/avito.xml на Яндекс Диске —
    Авито Автозагрузка забирает фид оттуда (подключение «Яндекс Диск» в ЛК)."""
    from avito_feed import get_avito_xml_live
    await asyncio.sleep(120)  # дать боту подняться
    while True:
        try:
            xml = await get_avito_xml_live()
            if "<Ad>" in xml:
                tmp = config.temp_dir / "avito.xml"
                tmp.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(xml, encoding="utf-8")
                await yd_client.ensure_folder("/REN_Каталог/Авито")
                await yd_client.upload_file(tmp, "/REN_Каталог/Авито/avito.xml", stable=True)
                logger.info(f"Фид Авито обновлён на Диске ({xml.count('<Ad>')} объявлений)")
        except Exception as e:
            logger.warning(f"avito_disk_sync: {e}")
        await asyncio.sleep(3600)


async def widget_probe():
    """Раз в неделю проверяет, переоткрыл ли Telegram HTML-виджеты для ботов
    (Bot API 10.4, 09.11.2026; заблокированы 13.11 после инцидента QuickJS).
    При открытии — одно уведомление владелице и остановка зонда."""
    import httpx
    await asyncio.sleep(300)
    while True:
        try:
            uid = next(iter(config.allowed_tg_ids), None)
            if uid:
                async with httpx.AsyncClient(timeout=20) as cl:
                    r = await cl.post(
                        f"https://api.telegram.org/bot{config.telegram_bot_token}/sendWidget",
                        json={"chat_id": uid, "html": "<b>probe</b>"})
                    d = r.json()
                low = json.dumps(d, ensure_ascii=False).lower().replace("_", " ")
                blocked = any(w in low for w in ("not allowed", "unknown", "not found",
                                                 "forbidden", "unavailable", "not supported"))
                if d.get("ok") or not blocked:
                    for admin in config.allowed_tg_ids:
                        try:
                            await bot.send_message(
                                admin,
                                "🧩 Telegram переоткрыл HTML-виджеты для ботов! "
                                "Можно делать прототипы (виджет цены, превью SMM). "
                                "Скажи Кими — он соберёт.")
                        except Exception:
                            pass
                    logger.info("widget_probe: виджеты доступны, зонд остановлен")
                    return
        except Exception as e:
            logger.warning(f"widget_probe: {e}")
        await asyncio.sleep(7 * 24 * 3600)


async def main():
    logger.info("Инициализация локальной базы SQLite...")
    init_db()
    # Разовое заполнение составов из снимка fw_details.json (для смены цен полной карточкой)
    try:
        details_path = config.base_dir / "fw_details.json"
        if details_path.exists():
            n = backfill_consist(json.loads(details_path.read_text(encoding="utf-8")))
            if n:
                logger.info(f"Составы: заполнено из fw_details.json — {n} товаров")
    except Exception as e:
        logger.warning(f"backfill составов: {e}")
    logger.info("Загрузка правил из Google-таблицы (лист «Правила»)...")
    from rules_sheet import load_rules
    load_rules()
    logger.info("Запуск веб-сервера...")
    await start_photo_server()
    logger.info("Удаление старого вебхука...")
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Запуск поллера отзывов Flowwow...")
    if config.reviews_enabled.lower() in ("on", "1", "yes", "true", "вкл"):
        asyncio.create_task(reviews_poller())
        logger.info("Поллер отзывов ВКЛЮЧЁН")
    else:
        logger.info("Поллер отзывов ОТКЛЮЧЁН (REVIEWS_ENABLED=off)")
    logger.info("Запуск сторожа топ-18...")
    asyncio.create_task(top18_watchdog())
    logger.info("Запуск синхронизации фида Авито на Диск...")
    asyncio.create_task(avito_disk_sync())
    logger.info("Запуск зонда виджетов Telegram...")
    asyncio.create_task(widget_probe())
    if os.environ.get("WEEKLY_REPORT", "off").lower() in ("on", "1", "yes"):
        logger.info("Запуск еженедельного отчёта (пн 10:00 СПб)...")
        asyncio.create_task(weekly_report_task())
    else:
        logger.info("Еженедельный отчёт ВЫКЛЮЧЕН (включить: WEEKLY_REPORT=on); доступна команда /отчет")
    logger.info("Запуск бота...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
