"""Opt-in, bounded, read-only analytics routes; never proxy arbitrary input."""
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import date, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from aiohttp import web

BASE = "https://api.moysklad.ru/api/remap/1.2"
KINDS = frozenset(("customerorder", "demand", "retaildemand", "supply", "loss",
                   "salesreturn", "retailsalesreturn", "purchasereturn", "enter"))
COST_KINDS = KINDS - {"loss", "enter"}
MAX_BYTES = 8 * 1024 * 1024
MAX_POSITIONS = 1000
SAFE_CHANNELS = {
    "flowwow": "flowwow", "флаувау": "flowwow", "яндекс цветы": "yandex_flowers",
    "яндекс маркет": "yandex_market", "сайт": "website", "website": "website",
    "с сайта": "website", "telegram": "telegram", "телеграм": "telegram",
    "threads": "threads", "instagram": "instagram", "студия": "studio",
    "студия граф": "studio", "офлайн": "studio", "мессенджер": "messenger",
}
SAFE_STATES = {s.casefold(): s for s in (
    "Новый", "Принят", "Оплачен", "Частично оплачен", "Не оплачен",
    "Собран", "Готов", "Выдан", "Выполнен", "Отгружен", "Доставлен",
    "Отменён", "Отменен", "Закрыт", "В работе", "Невеста", "Бронь")}


class BridgeError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def boolean(value):
    return value if isinstance(value, bool) else None


def uid(value):
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        return None


def meta_id(obj):
    if not isinstance(obj, dict):
        return None
    direct = uid(obj.get("id"))
    if direct:
        return direct
    meta = obj.get("meta")
    if not isinstance(meta, dict) or not isinstance(meta.get("href"), str):
        return None
    # Parse only; never request a supplied response URL.
    try:
        parsed = urlsplit(meta["href"])
        if parsed.scheme != "https" or parsed.netloc not in (
                "api.moysklad.ru", "online.moysklad.ru"):
            return None
        return uid(parsed.path.rsplit("/", 1)[-1])
    except ValueError:
        return None


def anon(secret, kind, value):
    if not value:
        return None
    return hmac.new(secret, (kind + ":" + value).encode(), hashlib.sha256).hexdigest()


def label(obj, allowed):
    if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
        return None
    return allowed.get(obj["name"].strip().casefold())


def product_name(obj):
    """Only catalog name, not document/agent/comment/description."""
    value = obj.get("name")
    if not isinstance(value, str) or len(value) > 160:
        return None
    # Don't pass common accidental contact details from free-text product names.
    if "@" in value or re.search(r"(?:\+?\d[\s().-]*){9,}", value):
        return None
    return value if value.isprintable() else None


def moment(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{1,3})?", value):
        return value
    return None


def position(p):
    if not isinstance(p, dict):
        raise BridgeError(502, "upstream_schema")
    a = p.get("assortment")
    a = a if isinstance(a, dict) else {}
    stock = p.get("stock")
    stock = stock if isinstance(stock, dict) else {}
    return {"product_id": meta_id(a), "product_name": product_name(a),
            "quantity": number(p.get("quantity")), "price_minor": number(p.get("price")),
            "discount_pct": number(p.get("discount")),
            "stock_cost_minor": number(stock.get("cost"))}


def document(secret, kind, d):
    if not isinstance(d, dict) or not uid(d.get("id")):
        raise BridgeError(502, "upstream_schema")
    p = d.get("positions")
    if not isinstance(p, dict) or not isinstance(p.get("rows"), list):
        raise BridgeError(502, "positions_not_expanded")
    rows = p["rows"]
    size = p.get("meta", {}).get("size")
    if type(size) is not int or size != len(rows) or size > MAX_POSITIONS:
        # Never silently report truncated demand.
        raise BridgeError(422, "positions_incomplete")
    state, channel = d.get("state"), d.get("salesChannel")
    return {"doc_id": anon(secret, kind, uid(d["id"])), "moment_msk": moment(d.get("moment")),
            "delivery_planned_msk": moment(d.get("deliveryPlannedMoment")),
            "applicable": boolean(d.get("applicable")), "sum_minor": number(d.get("sum")),
            "payed_sum_minor": number(d.get("payedSum")), "shipped_sum_minor": number(d.get("shippedSum")),
            "status": label(state, SAFE_STATES), "status_id": anon(secret, "state", meta_id(state)),
            "channel": label(channel, SAFE_CHANNELS), "channel_id": anon(secret, "channel", meta_id(channel)),
            "linked_order_id": anon(secret, "customerorder", meta_id(d.get("customerOrder"))),
            "linked_demand_id": anon(secret, "demand", meta_id(d.get("demand"))),
            "positions": [position(row) for row in rows]}


def stock_row(r):
    if not isinstance(r, dict):
        raise BridgeError(502, "upstream_schema")
    return {"product_id": meta_id(r), "product_name": product_name(r),
            "stock": number(r.get("stock")), "reserve": number(r.get("reserve")),
            "in_transit": number(r.get("inTransit")), "quantity": number(r.get("quantity"))}


def integer(query, field, default, low, high):
    v = query.get(field, str(default))
    if not re.fullmatch(r"[0-9]{1,6}", v):
        raise BridgeError(400, "invalid_parameter")
    n = int(v)
    if not low <= n <= high:
        raise BridgeError(400, "invalid_parameter")
    return n


def day(query, field):
    v = query.get(field, "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise BridgeError(400, "invalid_date")
    try:
        d = date.fromisoformat(v)
        if not date(2000, 1, 1) <= d <= date(2099, 12, 31):
            raise ValueError
        return d
    except ValueError:
        raise BridgeError(400, "invalid_date") from None


def parameters(request, stock):
    q = request.query
    allowed = {"limit", "offset"} if stock else {"kind", "start", "end", "limit", "offset"}
    if set(q) - allowed or any(len(q.getall(k)) != 1 for k in q):
        raise BridgeError(400, "invalid_parameter")
    limit = integer(q, "limit", 25, 1, 50)
    offset = integer(q, "offset", 0, 0, 100000)
    if stock:
        return "report/stock/all", {"limit": limit, "offset": offset, "stockMode": "all"}, None
    kind = q.get("kind")
    if kind not in KINDS:
        raise BridgeError(400, "invalid_kind")
    start, end = day(q, "start"), day(q, "end")
    if not 0 <= (end-start).days < 31:
        raise BridgeError(400, "date_range_max_31_days")
    expand = "positions.assortment"
    if kind == "customerorder":
        expand += ",state,salesChannel"
    params = {"limit": limit, "offset": offset,
              "filter": f"moment>={start} 00:00:00;moment<{end+timedelta(days=1)} 00:00:00",
              "order": "moment,asc", "expand": expand}
    if kind in COST_KINDS:
        params["fields"] = "stock"
    return "entity/" + kind, params, kind


class ReadBridge:
    def __init__(self, key, upstream_token, client_factory=httpx.AsyncClient, clock=time.monotonic):
        self.key = key.encode()
        self.token = upstream_token
        self.client_factory = client_factory
        self.clock = clock
        self.lock = asyncio.Lock()
        self.next_request = 0.0

    def authenticate(self, request):
        supplied = request.headers.get("Authorization", "")
        expected = b"Bearer " + self.key
        if not hmac.compare_digest(supplied.encode(), expected):
            raise BridgeError(403, "forbidden")

    async def read_page(self, path, params):
        if self.lock.locked() or self.clock() < self.next_request:
            raise BridgeError(429, "rate_limited")
        async with self.lock:
            self.next_request = self.clock() + 1.0
            try:
                async with self.client_factory(timeout=12, follow_redirects=False, trust_env=False) as client:
                    async with client.stream("GET", BASE + "/" + path,
                                             headers={"Authorization": "Bearer " + self.token,
                                                      "Accept-Encoding": "gzip",
                                                      "Accept": "application/json"}, params=params) as response:
                        if response.status_code == 429:
                            self.next_request = self.clock() + 15
                            raise BridgeError(429, "upstream_rate_limited")
                        if response.status_code in (401, 403):
                            raise BridgeError(502, "upstream_permission")
                        if response.status_code != 200:
                            raise BridgeError(502, "upstream_unavailable")
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data) > MAX_BYTES:
                                raise BridgeError(502, "upstream_response_too_large")
                body = json.loads(data)
            except BridgeError:
                raise
            except Exception:
                # No URL, headers, raw response, customer details or secrets in errors.
                raise BridgeError(502, "upstream_unavailable") from None
        if not isinstance(body, dict) or not isinstance(body.get("rows"), list):
            raise BridgeError(502, "upstream_schema")
        return body

    async def handle(self, request):
        try:
            self.authenticate(request)
            stock = request.path == "/api/dot/v1/stock"
            path, params, kind = parameters(request, stock)
            body = await self.read_page(path, params)
            raw = body["rows"]
            if len(raw) > params["limit"]:
                raise BridgeError(502, "upstream_schema")
            rows = [stock_row(r) if stock else document(self.key, kind, r) for r in raw]
            meta = body.get("meta")
            total = meta.get("size") if isinstance(meta, dict) else None
            if type(total) is not int or total < 0:
                total = None
            current = params["offset"] + len(rows)
            if total is not None and current < total and not rows:
                raise BridgeError(502, "pagination_inconsistent")
            has_more = current < total if total is not None else len(rows) == params["limit"]
            return secure_json({"kind": kind or "stock", "offset": params["offset"],
                                "total": total, "next_offset": current if has_more else None,
                                "money_unit": "MoySklad minor units", "rows": rows})
        except BridgeError as e:
            return secure_json({"error": e.code}, status=e.status)
        except Exception:
            return secure_json({"error": "upstream_schema"}, status=502)


def secure_json(data, status=200):
    return web.json_response(data, status=status, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", **({"Retry-After": "15"} if status == 429 else {})})


def register_dot_moysklad_read(app, upstream_token, key=None, client_factory=httpx.AsyncClient, clock=time.monotonic):
    """Disabled unless an explicitly provisioned separate 256-bit random key exists."""
    key = os.environ.get("DOT_MOYSKLAD_READ_KEY", "") if key is None else key
    if not isinstance(key, str) or len(key) < 43 or not upstream_token or key == upstream_token:
        return False
    bridge = ReadBridge(key, upstream_token, client_factory, clock)
    app.router.add_get("/api/dot/v1/documents", bridge.handle, allow_head=False)
    app.router.add_get("/api/dot/v1/stock", bridge.handle, allow_head=False)
    return True
