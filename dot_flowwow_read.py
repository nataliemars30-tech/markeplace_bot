"""Opt-in fixed read-only bridge to Flowwow Seller API. No arbitrary proxy."""
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from aiohttp import web

BASE = "https://apis.flowwow.com/apiseller"
COMPLETED = 3  # official OpenAPI orders status enum: Завершен
MSK = timezone(timedelta(hours=3))
MAX_BYTES = 8 * 1024 * 1024


class BridgeError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def integer(x, low=0):
    return x if type(x) is int and low <= x <= 2**53-1 else None


def number(x):
    return x if type(x) in (float, int) and math.isfinite(x) and x >= 0 else None


def amount(x):
    if isinstance(x, str) and re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,2})?", x):
        return x
    if number(x) is not None:
        return str(x)
    return None


def label(x, max_len=500):
    if not isinstance(x, str) or not x.isprintable() or len(x) > max_len:
        return None
    if "@" in x or re.search(r"(?:\+?\d[\s().-]*){9,}", x):
        return None
    return x


def sku(x):
    # Seller product identifier only. Avoid free text and contact-like strings.
    return x if isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,50}", x) and not re.fullmatch(r"\d{10,15}", x) else None


def boolean(x):
    return x if type(x) is bool else None


def currency(x):
    return x if isinstance(x, str) and re.fullmatch("[A-Z]{3}", x) else None


def day_from_unix(x):
    if type(x) is not int or not 946684800 <= x <= 4102444800:
        return None
    return datetime.fromtimestamp(x, MSK).date().isoformat()


def opaque_id(key, x):
    return hmac.new(key, ("order:" + str(x)).encode(), hashlib.sha256).hexdigest()


def stats(row):
    d = row.get("stats")
    if not isinstance(d, dict):
        return None
    return {"period_days": 30, "gross_sales": number(d.get("productSales")),
            "conversion_pct": number(d.get("conversionAll")),
            "catalog_views": integer(d.get("catalogViews")),
            "item_views": integer(d.get("itemViews")),
            "add_to_cart": integer(d.get("addToCart")),
            "purchases": integer(d.get("purchase"))}


def composition(row):
    props = row.get("properties")
    raw = props.get("consist") if isinstance(props, dict) else None
    if raw is None:
        raw = row.get("consist")
    if not isinstance(raw, list) or len(raw) > 500:
        return None
    result = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = label(item.get("name"), 160)
        qty = number(item.get("quantity"))
        if qty is None:
            qty = number(item.get("val"))
        # No guessing quantities from absent fields.
        result.append({"name": name, "quantity": qty, "measure": integer(item.get("measure"))})
    return result


def thematic_ids(row):
    p = row.get("properties")
    v = p.get("thematicSelections") if isinstance(p, dict) else None
    if not isinstance(v, list) or len(v) > 200:
        return None
    return [i for i in v if integer(i, 1) is not None]


def safe_dimensions(row):
    props = row.get("properties")
    props = props if isinstance(props, dict) else {}
    out = {}
    for key in ("width", "height", "depth"):
        value = props.get(key, row.get(key))
        if isinstance(value, dict):
            out[key] = {"value": number(value.get("val")), "measure": integer(value.get("measure"))}
        else:
            out[key] = {"value": number(value), "measure": None} if number(value) is not None else None
    return out


def photo_ids(row):
    images = row.get("images")
    if not isinstance(images, list) or len(images) > 100:
        return None
    out = []
    for value in images:
        if not isinstance(value, str) or len(value) > 4000:
            continue
        try:
            u = urlsplit(value)
            if u.scheme == "https" and u.hostname and not u.username and not u.password:
                # Digest only: strip query and fragment, never fetch or return raw URLs.
                out.append(hashlib.sha256((u.hostname.lower()+u.path).encode()).hexdigest())
        except ValueError:
            continue
    return out


def catalog_row(row):
    if not isinstance(row, dict):
        raise BridgeError(502, "upstream_schema")
    pid, offer = integer(row.get("productId"), 1), sku(row.get("offerId"))
    if pid is None and offer is None:
        raise BridgeError(502, "product_identity_missing")
    return {"product_id": pid, "offer_id": offer, "name": label(row.get("name")),
            "active": boolean(row.get("isActive")), "archived": boolean(row.get("isArchived")),
            "type_id": integer(row.get("type"), 1), "category_id": integer(row.get("categoryId"), 1),
            "subcategory_id": integer(row.get("subCategoryId"), 1),
            "stock": integer(row.get("stock")), "available": integer(row.get("available")),
            "starred": boolean(row.get("isStarred")), "price": amount(row.get("price")),
            "discount_pct": amount(row.get("discount")), "currency": currency(row.get("currencyCode")),
            "created_date": None,  # not in documented ProductShortDto
            "composition": composition(row), "dimensions": safe_dimensions(row), "photo_ids": photo_ids(row),
            "thematic_selection_ids": thematic_ids(row), "stats_30d": stats(row)}


def order_row(key, row, shop_id, start, end, basis):
    if not isinstance(row, dict):
        raise BridgeError(502, "upstream_schema")
    # Refuse to export any non-completed/cancelled or wrong-shop row.
    if type(row.get("status")) is not int or row["status"] != COMPLETED:
        raise BridgeError(502, "unexpected_order_status")
    if row.get("shopId") != shop_id:
        raise BridgeError(502, "unexpected_shop_id")
    if any(row.get(k) is True for k in ("cancelled", "canceled", "isCancelled", "isCanceled")):
        raise BridgeError(502, "unexpected_cancelled_order")
    order_id = integer(row.get("id"), 1)
    if order_id is None:
        raise BridgeError(502, "order_identity_missing")
    delivery = day_from_unix(row.get("deliveryDateFrom"))
    created = day_from_unix(row.get("createdDate"))
    pivot = created if basis == "created" else delivery
    if pivot is None:
        raise BridgeError(502, "order_date_missing")
    if not start <= pivot <= end:
        return None
    raw = row.get("products")
    if not isinstance(raw, list) or not raw or len(raw) > 500:
        raise BridgeError(502, "order_items_missing")
    lines = []
    for p in raw:
        if not isinstance(p, dict):
            raise BridgeError(502, "upstream_schema")
        # No order product free text, selected options, recipient, contact or address.
        lines.append({"product_id": integer(p.get("productId"), 1), "offer_id": sku(p.get("offerId")),
                      "quantity": integer(p.get("count")), "gross_line_sum": amount(p.get("sum")),
                      "currency": currency(p.get("currencyCode"))})
    return {"order_id": opaque_id(key, order_id), "status": "completed",
            "created_date": created,
            "scheduled_delivery_date": delivery, "positions": lines}


def digits(q, field, default, low, high):
    raw = q.get(field, str(default))
    if not re.fullmatch(r"[0-9]{1,5}", raw):
        raise BridgeError(400, "invalid_parameter")
    n = int(raw)
    if not low <= n <= high:
        raise BridgeError(400, "invalid_parameter")
    return n


def day(q, field):
    raw = q.get(field, "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise BridgeError(400, "invalid_date")
    try:
        d = date.fromisoformat(raw)
        if not date(2000,1,1) <= d <= date(2099,12,30):
            raise ValueError
        return d
    except ValueError:
        raise BridgeError(400, "invalid_date") from None


def parameters(request, orders):
    q = request.query
    allowed = {"page", "limit", "start", "end", "basis"} if orders else {"page", "limit", "scope"}
    if set(q) - allowed or any(len(q.getall(k)) != 1 for k in q):
        raise BridgeError(400, "invalid_parameter")
    page = digits(q, "page", 0, 0, 1000)
    limit = digits(q, "limit", 25, 1, 50 if orders else 100)
    if not orders:
        scope = q.get("scope", "current")
        if scope not in ("current", "all"):
            raise BridgeError(400, "invalid_scope")
        return page, limit, None, None, scope
    start, end = day(q, "start"), day(q, "end")
    if not 0 <= (end-start).days < 31:
        raise BridgeError(400, "date_range_max_31_days")
    if end > datetime.now(MSK).date():
        raise BridgeError(400, "future_date")
    basis = q.get("basis", "delivery")
    if basis not in ("delivery", "created") or (basis == "created" and start != end):
        raise BridgeError(400, "invalid_basis")
    return page, limit, start, end, basis


class FlowwowReadBridge:
    def __init__(self, key, seller_token, shop_id, client_factory=httpx.AsyncClient, clock=time.monotonic):
        self.key = key.encode()
        self.seller_token = seller_token
        self.shop_id = shop_id
        self.client_factory = client_factory
        self.clock = clock
        self.lock = asyncio.Lock()
        self.next_request = 0.0

    def authenticate(self, request):
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), b"Bearer " + self.key):
            raise BridgeError(403, "forbidden")

    async def read_page(self, orders, page, limit, start, end, filter_mode):
        # Both endpoints are explicitly documented READ operations. Catalog uses POST by design.
        if orders:
            method, endpoint = "GET", "/orders/list"
            params = {"shopId": self.shop_id, "limit": limit, "status": COMPLETED}
            if filter_mode == "created":
                params["createdDate"] = start.isoformat()
            else:
                params.update({"deliveryDateFrom": start.isoformat(), "deliveryDateTo": (end+timedelta(days=1)).isoformat()})
            # Order API docs do not specify base index. First call uses provider default;
            # deduplicate opaque IDs on later page calls and reconcile total.
            if page:
                params["page"] = page
            body = None
        else:
            method, endpoint = "POST", "/products"
            params = {"shopId": self.shop_id}
            body = {"page": page, "limit": limit, "withArchive": filter_mode == "all", "withStats": True, "extended": True}
        if self.lock.locked() or self.clock() < self.next_request:
            raise BridgeError(429, "rate_limited")
        async with self.lock:
            self.next_request = self.clock() + 1
            try:
                async with self.client_factory(timeout=15, follow_redirects=False, trust_env=False) as client:
                    async with client.stream(method, BASE + endpoint, params=params, json=body,
                                             headers={"Authorization": "Bearer " + self.seller_token,
                                                      "Accept": "application/json"}) as response:
                        if response.status_code == 429:
                            retry = response.headers.get("Retry-After", "")
                            seconds = int(retry) if retry.isdigit() and len(retry) <= 6 else 15
                            self.next_request = self.clock() + max(15, seconds)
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
                response_json = json.loads(data)
            except BridgeError:
                raise
            except Exception:
                raise BridgeError(502, "upstream_unavailable") from None
        if not isinstance(response_json, dict) or not isinstance(response_json.get("items"), list):
            raise BridgeError(502, "upstream_schema")
        return response_json

    async def handle(self, request):
        try:
            self.authenticate(request)
            orders = request.path == "/api/dot/flowwow/v1/orders"
            page, limit, start, end, filter_mode = parameters(request, orders)
            body = await self.read_page(orders, page, limit, start, end, filter_mode)
            raw = body["items"]
            total = integer(body.get("total"))
            if len(raw) > limit or total is None:
                raise BridgeError(502, "pagination_schema")
            if orders:
                rows = [order_row(self.key, row, self.shop_id, start.isoformat(), end.isoformat(), filter_mode) for row in raw]
                rows = [row for row in rows if row is not None]
                # Always continue full pages; order API does not specify start index.
                next_page = page + 1 if len(raw) == limit else None
            else:
                rows = [catalog_row(row) for row in raw]
                next_page = page + 1 if (page+1)*limit < total else None
                if next_page is not None and not raw:
                    raise BridgeError(502, "pagination_inconsistent")
            return secure_json({"kind": "completed_orders" if orders else "catalog",
                                "page": page, "limit": limit, "upstream_total": total,
                                "upstream_page_count": len(raw), "next_page": next_page,
                                "rows": rows, "scope": None if orders else filter_mode,
                                "range_basis": ("created_date_msk" if filter_mode == "created" else "scheduled_delivery_date_msk") if orders else None,
                                "order_page_base_documented": False if orders else True})
        except BridgeError as e:
            return secure_json({"error": e.code}, e.status)
        except Exception:
            return secure_json({"error": "upstream_schema"}, 502)


def secure_json(data, status=200):
    return web.json_response(data, status=status, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", **({"Retry-After": "15"} if status == 429 else {})})


def register_dot_flowwow_read(app, seller_token, shop_id, key=None, enabled=None,
                             client_factory=httpx.AsyncClient, clock=time.monotonic):
    key = os.environ.get("DOT_FLOWWOW_READ_KEY", "") if key is None else key
    enabled = os.environ.get("DOT_FLOWWOW_READ_ENABLED", "") == "1" if enabled is None else enabled
    if (enabled is not True or not isinstance(key, str) or len(key) < 43 or not seller_token
            or key == seller_token or type(shop_id) is not int or shop_id <= 0):
        return False
    bridge = FlowwowReadBridge(key, seller_token, shop_id, client_factory, clock)
    app.router.add_get("/api/dot/flowwow/v1/catalog", bridge.handle, allow_head=False)
    app.router.add_get("/api/dot/flowwow/v1/orders", bridge.handle, allow_head=False)
    return True
