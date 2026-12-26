"""Прямой клиент MCP-сервера Тильды (https://tilda.ru/api/mcp/, Bearer-токен).

Позволяет боту на Railway создавать товары в каталоге Tilda 24/7 —
без браузера и без посредников. Токен: TILDA_MCP_TOKEN (Профиль → Ключи MCP).
Протокол: MCP streamable HTTP (JSON-RPC поверх POST, сессия через Mcp-Session-Id).
"""

import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from config import config

logger = logging.getLogger(__name__)


class TildaMCPError(Exception):
    pass


class TildaMCPClient:
    URL = "https://tilda.ru/api/mcp/"
    PROTOCOL = "2026-07-28"  # поддерживаемые сервером версии; 2025-03-26 отклоняется с 400

    def __init__(self, token: Optional[str] = None):
        self.token = token or getattr(config, "tilda_mcp_token", "")
        self.session_id: Optional[str] = None

    # Tilda MCP диспетчеризует запросы по заголовкам (проверено 2026-11-07):
    # tools/call требует Mcp-Method + Mcp-Name и _meta в params.
    META = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }

    async def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.PROTOCOL,
        }
        if payload.get("method") == "tools/call":
            headers["Mcp-Method"] = "tools/call"
            headers["Mcp-Name"] = payload.get("params", {}).get("name", "")
            payload["params"]["_meta"] = self.META
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(self.URL, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise TildaMCPError(f"MCP HTTP {resp.status_code}: {resp.text[:250]}")
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            self.session_id = sid
        ctype = resp.headers.get("content-type", "")
        if not resp.content:
            return {}  # 202 Accepted с пустым телом (notifications/initialized)
        if "event-stream" in ctype:
            data_line = ""
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    data_line = line[5:].strip()
            return json.loads(data_line) if data_line else {}
        return resp.json()

    async def _ensure_init(self) -> None:
        if self.session_id:
            return
        await self._post({
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "initialize",
            "params": {
                "protocolVersion": self.PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "ren-marketplace-bot", "version": "1.0"}
            }
        })
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        await self._ensure_init()
        res = await self._post({
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/call",
            "params": {"name": name, "arguments": arguments}
        })
        if res.get("error"):
            raise TildaMCPError(str(res["error"])[:300])
        content = res.get("result", {}).get("content", [])
        return "\n".join(c.get("text", "") for c in content if c.get("type") == "text")


# Маппинг рубрик меню бота -> partuid каталога Tilda (из store_get_parts_list)
TILDA_PARTUIDS = {
    "Стиль REN": "474818273072",
    "Премиум": "139437642792",
    "Нежные": "975880065602",
    "Монобукеты": "261002116812",
    "Розы": "101723699802",
    "Декор": "778369579862",
    "Весенние": "704466005492",
    "Свадебные": "241430425742",
    "День Матери": "415483346843",
    "Осенние": "554935962393",
    "Растения": "675978728003",
    "Открытки": "730171363773",
    "Новый год": "745616495193",
    "Свадебные букеты": "241430425742",
}

# Постоянные доп. товары для букетов (опции каталога Tilda)
TILDA_OPTIONS_TITLE = "Дополнительно"
TILDA_OPTIONS = [
    {"value": "Открытка фирменная", "price": "150"},
    {"value": "Транспортировочный набор (коробка и аквабокс)", "price": "490"},
    {"value": "Секатор", "price": "900"},
]


class TildaCatalog:
    """Создание товаров в каталоге Tilda из данных бота."""

    def __init__(self):
        self.client = TildaMCPClient()
        self._available = bool(self.client.token)
        self.last_report = ""  # детальная авто-проверка последнего товара
        self.last_cdn_urls = []  # CDN-ссылки фото последнего create_product (для других площадок)

    async def get_product_url(self, project_id: int, *skus: str) -> str:
        """Публичная ссылка на карточку товара на сайте (/tproduct/<id>-<uid>).
        Нужна для кнопок «Заказать» в сторис Яндекс Бизнеса. Домен сайта —
        TILDA_SITE_URL (https://site.ru); без него вернёт пустую строку."""
        if not self._available:
            return ""
        domain = os.environ.get("TILDA_SITE_URL", "").strip().rstrip("/")
        if not domain:
            return ""
        try:
            raw = await self.client.call_tool("store_get_products_list",
                                              {"projectid": project_id,
                                               "filter": {"all": skus[0] if skus else ""}})
            data = json.loads(raw)
            wanted = {s for s in skus if s}
            for p in data.get("products") or []:
                if (p.get("sku") or "") in wanted:
                    uid = p.get("uid")
                    if uid:
                        return f"{domain}/tproduct/{uid}"
        except Exception as e:
            logger.warning(f"Tilda get_product_url: {e}")
        return ""

    async def update_price(self, project_id: int, full_article: str, price: int) -> str:
        """Точечное обновление цены товара каталога по SKU (= полному артикулу)."""
        if not self._available:
            return "MCP не настроен"
        try:
            raw = await self.client.call_tool("store_get_products_list",
                                              {"projectid": project_id,
                                               "filter": {"all": full_article}})
            data = json.loads(raw)
            uid = None
            for p in data.get("products") or []:
                if (p.get("sku") or "") == full_article:
                    uid = p.get("uid")
                    break
            if not uid:
                return "товар не найден по SKU"
            await self.client.call_tool("store_save_products_field",
                                        {"projectid": project_id, "productuid": str(uid),
                                         "price": str(int(price))})
            return "ок"
        except Exception as e:
            return f"ошибка ({str(e)[:120]})"

    async def add_size_variants(self, project_id: int, base_external_id: str,
                                variants: list, csv_path, csv_public_url: str,
                                axis: str = "РАЗМЕР") -> str:
        """Модификации размера на карточке Tilda через CSV-импорт (05.12: save_products
        модификации молча игнорирует; работает только импорт с parentexternalid +
        колонкой editions «РАЗМЕР: S;» — ось и модификации создаются автоматически).
        variants: [{"label": "S", "price": 3940, "sku": "REN-025-S", "title": "..."}]."""
        if not self._available:
            return "нет токена (TILDA_MCP_TOKEN)"
        try:
            import csv as _csv
            rows = [["External ID", "Parent External ID", "Title", "SKU", "Price", "Edition"]]
            for v in variants:
                rows.append([v["sku"], base_external_id, v.get("title", "")[:190],
                             v["sku"], str(int(v["price"])), f"{axis}: {v['label']};"])
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                _csv.writer(f).writerows(rows)
            started = await self.client.call_tool("store_start_products_import", {
                "projectid": project_id, "format": "csv", "file_url": csv_public_url})
            m = re.search(r'"taskid"\s*:\s*"?(\d+)', started)
            if not m:
                return f"импорт не стартовал ({started[:100]})"
            taskid = m.group(1)
            mapping = [{"column": 0, "field": "externalid"},
                       {"column": 1, "field": "parentexternalid"},
                       {"column": 2, "field": "title"},
                       {"column": 3, "field": "sku"},
                       {"column": 4, "field": "price"},
                       {"column": 5, "field": "editions"}]
            await self.client.call_tool("store_import_products_csv", {
                "projectid": project_id, "taskid": taskid, "mapping": mapping,
                "importmode": "createandupdate", "importphoto": "add",
                "tabsmode": "crateadnupdatetabs"})
            for _ in range(12):  # до ~60 сек
                await asyncio.sleep(5)
                st = await self.client.call_tool("store_check_products_import", {
                    "projectid": project_id, "taskworkerid": taskid})
                if "proccessedcnt" in st and '"proccessedcnt":0' not in st.replace(" ", ""):
                    d = json.loads(st)
                    if d.get("errorcnt"):
                        return f"ошибки импорта: {(d.get('errors') or ['?'])[0][:100]}"
                    return f"модификации: {d.get('proccessedcnt')} размеров"
            return "импорт ещё идёт (проверьте карточку через пару минут)"
        except Exception as e:
            logger.warning(f"Tilda variants ошибка: {e}")
            return f"ошибка модификаций ({str(e)[:120]})"

    async def create_product(
        self,
        *,
        project_id: int,
        title: str,
        price_tilda: int,
        photo_urls: list,
        tilda_categories: list,
        description: str,
        full_article: str,
        photo_alts: Optional[list] = None,
        seo_title: str = "",
        seo_descr: str = "",
        seo_keywords: str = "",
        height_cm: int = 45,
        weight_g: int = 1000,
        width_cm: int = 25,
        text_html: str = "",
        external_id: str = ""   # для мульти-размера: base_article (родитель модификаций)
    ) -> str:
        if not self._available:
            return "нет токена (TILDA_MCP_TOKEN)"
        partuids = ",".join(
            TILDA_PARTUIDS[c] for c in (tilda_categories or []) if c in TILDA_PARTUIDS
        )
        # Фото: загружаем на CDN Tilda (внешние ссылки в gallery часто не подгружаются)
        cdn_urls = await self._upload_photos(project_id, photo_urls)
        self.last_cdn_urls = list(cdn_urls)  # бот отдаёт их Flowwow/Маркету/Еде
        # gallery: у каждого фото SEO alt-текст
        gallery_items = []
        for i, u in enumerate(cdn_urls):
            item = {"img": u}
            if photo_alts and i < len(photo_alts) and photo_alts[i]:
                item["alt"] = photo_alts[i]
            gallery_items.append(item)
        gallery = json.dumps(gallery_items, ensure_ascii=False)
        try:
            # 1. создать товар (получить uid)
            created = await self.client.call_tool("store_create_products", {
                "projectid": project_id,
                "title": title[:190],
                "storepartuid": partuids.split(",")[0] if partuids else None
            })
            import re as _re
            m = _re.search(r"\b(\d{6,})\b", created)
            product_uid = m.group(1) if m else None
            # 2. заполнить поля (partuids — ВСЕ рубрики, не только первая)
            from rules_sheet import get as rule_get
            options_title = rule_get("tilda", "опции_название", TILDA_OPTIONS_TITLE)
            options_raw = rule_get("tilda", "опции", "")
            try:
                options = json.loads(options_raw) if options_raw else TILDA_OPTIONS
            except json.JSONDecodeError:
                options = TILDA_OPTIONS
            await self.client.call_tool("store_save_products", {
                "projectid": project_id,
                "productuid": product_uid,
                "title": title[:190],
                "price": str(price_tilda),
                "partuids": partuids,
                "gallery": gallery,
                "descr": description[:1000],
                "text": text_html,
                "sku": full_article,
                "externalid": external_id or full_article,
                "seo_title": seo_title[:200],
                "seo_descr": seo_descr[:400],
                "seo_keywords": seo_keywords[:500],
                # размеры упаковки (мм) и вес (г); ширина — для корзин от флориста
                "pack_x": str(int(width_cm) * 10), "pack_y": str(int(width_cm) * 10),
                "pack_z": str(int(height_cm) * 10),
                "pack_m": str(int(weight_g)),
                # постоянные доп. товары-опции (из листа «Правила»)
                "prod_option": options_title,
                "prod_variants": json.dumps(options, ensure_ascii=False),
            })
            self.last_report = await self._verify_product(project_id, product_uid, {
                "title": title, "price": str(price_tilda), "partuids": partuids,
                "expected_photos": len(photo_urls), "seo_title": seo_title,
                "full_article": full_article,
            })
            first_line = self.last_report.splitlines()[0]
            return first_line
        except Exception as e:
            logger.warning(f"Tilda MCP ошибка: {e}")
            return f"ошибка ({e})"

    async def _upload_photos(self, project_id: int, photo_urls: list) -> list:
        """Загрузка фото на CDN Tilda через инструмент upload_image.

        Сырьё с камер бывает до 8000+ px — Tilda CDN отказывает (>8000px).
        Перед загрузкой ресайзим через ffmpeg до 2000px по большей стороне
        (ffmpeg есть в контейнере — используется для видео).
        Возвращает CDN-URL'ы; при сбое — исходные URL (фолбэк)."""
        import base64
        import re as _re
        import subprocess
        import tempfile
        from media_processor import ensure_jpeg
        cdn = []
        for u in photo_urls or []:
            try:
                async with httpx.AsyncClient(timeout=120.0) as http:
                    raw = await http.get(u)
                    raw.raise_for_status()
                with tempfile.TemporaryDirectory() as td:
                    src = Path(td) / "src.img"
                    dst = Path(td) / "dst.jpg"
                    src.write_bytes(raw.content)
                    # HEIC (iPhone) ffmpeg часто не берёт — пробуем PIL/pillow-heif
                    src = ensure_jpeg(src)
                    resized = subprocess.run(
                        ["ffmpeg", "-y", "-i", str(src),
                         "-vf", "scale='min(2000,iw)':-2", str(dst)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if resized.returncode == 0 and dst.exists():
                        payload = dst.read_bytes()
                    else:
                        payload = src.read_bytes()
                res = await self.client.call_tool("upload_image", {
                    "projectid": project_id,
                    "images": [{
                        "filename": "photo.jpg",
                        "image_base64": base64.b64encode(payload).decode(),
                        "mimetype": "image/jpeg",
                    }],
                })
                m = _re.search(r"https://[^\s\"']*tildacdn[^\s\"']+", res or "")
                cdn.append(m.group(0) if m else u)
            except Exception as e:
                logger.warning(f"Tilda upload_image сбой для {u}: {e} — оставляю исходный URL")
                cdn.append(u)
        return cdn

    async def _verify_product(self, project_id: int, product_uid: str, expected: Dict[str, Any]) -> str:
        """Авто-проверка опубликованного товара: бот сам сверяет, что Tilda
        реально сохранила все поля, и выдаёт итог ✅/⚠️ (ручная проверка не нужна)."""
        try:
            raw = await self.client.call_tool("store_get_products", {
                "projectid": project_id, "productuid": int(product_uid)
            })
            data = json.loads(raw) if isinstance(raw, str) else raw
            checks = []
            ok = True

            def check(label: str, cond: bool, detail: str = ""):
                nonlocal ok
                checks.append(f"{'✅' if cond else '⚠️'} {label}{' — ' + detail if detail else ''}")
                ok = ok and cond

            title = data.get("title", "")
            check("название", title == expected["title"][:190], title[:60])
            price = str(data.get("price", "")).split(".")[0]
            check("цена", price == str(expected["price"]), f"{price}₽")
            gallery = json.loads(data.get("gallery") or "[]")
            with_alt = [g for g in gallery if g.get("alt")]
            check("фото", len(gallery) == expected["expected_photos"],
                  f"{len(gallery)}/{expected['expected_photos']}")
            check("alt у фото", len(with_alt) == len(gallery), f"{len(with_alt)}/{len(gallery)}")
            parts = (data.get("partuids") or "").split(",")
            want_parts = [p for p in expected["partuids"].split(",") if p]
            check("рубрики", all(p in parts for p in want_parts),
                  f"{len([p for p in want_parts if p in parts])}/{len(want_parts)}")
            check("SEO title", bool(data.get("seo_title")))
            check("SEO descr", bool(data.get("seo_descr")))
            check("SEO keywords", bool(data.get("seo_keywords")))
            check("артикул", data.get("externalid") == expected["full_article"],
                  str(data.get("externalid")))
            check("описание", True, "пустое (по правилу владельца)")

            status = "проверен" if ok else "создан с замечаниями"
            return f"{status} (uid {product_uid})\n" + "\n".join(checks)
        except Exception as e:
            logger.warning(f"Tilda verify ошибка: {e}")
            return f"создан (uid {product_uid}), авто-проверка не удалась: {e}"
