"""Offline-only local route tests. Synthetic data, no production creds/network."""
import json
import unittest
from datetime import datetime, timezone

import httpx
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dot_flowwow_read import register_dot_flowwow_read

KEY = "synthetic-bridge-key-" + "x" * 50
SELLER = "synthetic-upstream-credential"
SHOP = 123456
AUTH = {"Authorization": "Bearer " + KEY}
BASE = "/api/dot/flowwow/v1"
CAT = BASE + "/catalog"
ORD = BASE + "/orders?start=2026-02-01&end=2026-02-14"
PRIVATE = "Fake Customer 89999999999 hidden@example.test payment-card-data"
D = int(datetime(2026, 2, 10, 12, 0, tzinfo=timezone.utc).timestamp())


def product():
    return {"productId": 7654, "offerId": "SYN-001", "name": "Tulips",
            "isActive": True, "isArchived": False, "categoryId": 1,
            "subCategoryId": 2, "type": 1, "available": 3, "stock": 10,
            "price": "1200.00", "currencyCode": "RUB", "isStarred": True,
            "stats": {"productSales": 3600, "conversionAll": 12.5, "catalogViews": 200,
                      "itemViews": 24, "addToCart": 8, "purchase": 3, "private": PRIVATE},
            "properties": {"consist": [{"name": "tulip", "quantity": 3, "measure": 1,
                                          "private": PRIVATE}], "private": PRIVATE,
                           "thematicSelections": [1, 2], "width": {"val": 30, "measure": 3}},
            "description": PRIVATE, "images": ["https://evil.invalid/private"]}


def order():
    return {"id": 98765432, "shopId": SHOP, "status": 3, "createdDate": D,
            "deliveryDateFrom": D, "deliveryDateTo": D,
            "user": {"name": PRIVATE, "phone": PRIVATE}, "recipient": PRIVATE,
            "comment": PRIVATE, "message": PRIVATE, "address": PRIVATE,
            "products": [{**product(), "count": 2, "sum": "2400.00", "selectedProperties": PRIVATE}]}


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payload = {"items": [product()], "total": 2}
        self.calls = []
        self.status = 200
        self.clock = 100.0

        def response(req):
            self.calls.append(req)
            return httpx.Response(self.status, json=self.payload)
        self.factory = lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(response), **kwargs)
        app = web.Application()
        assert register_dot_flowwow_read(app, SELLER, SHOP, KEY, True, self.factory, lambda: self.clock)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_disabled_gate(self):
        for key, enabled in ((KEY, False), ("", True), ("short", True), (SELLER, True)):
            app = web.Application()
            self.assertFalse(register_dot_flowwow_read(app, SELLER, SHOP, key, enabled))
            self.assertEqual(list(app.router.routes()), [])

    async def test_auth_and_no_write(self):
        for method, headers, expected in (("GET", {}, 403), ("GET", {"Authorization": "Bearer wrong"}, 403),
                                          ("GET", {"Authorization": "Bearer " + SELLER}, 403),
                                          ("POST", AUTH, 405), ("DELETE", AUTH, 405), ("HEAD", AUTH, 405)):
            async with self.client.request(method, CAT, headers=headers) as res:
                self.assertEqual(res.status, expected)
        self.assertEqual(self.calls, [])

    async def test_no_arbitrary_query_and_bounds(self):
        for uri in (CAT + "?url=https://evil.invalid", CAT+"?shopId=111", CAT+"?limit=101",
                    CAT+"?page=-1", CAT+"?page=1001", CAT+"?page=1&page=2",
                    ORD+"&status=1", ORD+"&id=9", ORD.replace("2026-02-14", "2026-05-01"),
                    ORD.replace("2026-02-14", "2026-02-31")):
            async with self.client.get(uri, headers=AUTH) as res:
                self.assertEqual(res.status, 400, uri)
        self.assertEqual(self.calls, [])

    async def test_catalog_fields_and_pagination(self):
        async with self.client.get(CAT+"?limit=1", headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            self.assertEqual(res.headers["Cache-Control"], "no-store")
            text = await res.text()
        self.assertNotIn(PRIVATE, text)
        self.assertNotIn("evil.invalid", text)
        self.assertNotIn(SELLER, text)
        self.assertNotIn(KEY, text)
        data = json.loads(text)
        self.assertEqual(data["next_page"], 1)
        self.assertEqual(data["rows"][0]["product_id"], 7654)
        self.assertEqual(data["rows"][0]["stats_30d"]["conversion_pct"], 12.5)
        self.assertEqual(data["rows"][0]["stats_30d"]["period_days"], 30)
        self.assertEqual(data["rows"][0]["composition"][0]["quantity"], 3)
        self.assertEqual(data["rows"][0]["dimensions"]["width"], {"value": 30, "measure": 3})
        self.assertEqual(len(data["rows"][0]["photo_ids"][0]), 64)
        self.assertIsNone(data["rows"][0]["created_date"])
        req = self.calls[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(req.url.path, "/apiseller/products")
        self.assertEqual(req.url.params["shopId"], str(SHOP))
        self.assertEqual(json.loads(req.content),
            {"page": 0, "limit": 1, "withArchive": False, "withStats": True, "extended": True})

    async def test_missing_stats_are_not_zero(self):
        self.payload["items"][0]["stats"] = None
        self.payload["items"][0]["properties"] = None
        async with self.client.get(CAT, headers=AUTH) as res:
            row = (await res.json())["rows"][0]
            self.assertIsNone(row["stats_30d"])
            self.assertIsNone(row["composition"])

    async def test_order_projection_and_filters(self):
        self.payload = {"items": [order()], "total": 1}
        async with self.client.get(ORD, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            text = await res.text()
        for value in (PRIVATE, SELLER, KEY, "98765432", "selectedProperties", "address", "recipient"):
            self.assertNotIn(value, text)
        row = json.loads(text)["rows"][0]
        self.assertEqual(row["positions"][0], {"product_id": 7654, "offer_id": "SYN-001",
                            "quantity": 2, "gross_line_sum": "2400.00", "currency": "RUB"})
        self.assertEqual(row["scheduled_delivery_date"], "2026-02-10")
        self.assertEqual(row["status"], "completed")
        req = self.calls[0]
        self.assertEqual(req.method, "GET")
        self.assertEqual(req.url.path, "/apiseller/orders/list")
        self.assertEqual(dict(req.url.params), {"shopId": str(SHOP), "limit": "25", "status": "3",
                               "deliveryDateFrom": "2026-02-01", "deliveryDateTo": "2026-02-15"})

    async def test_unknown_status_or_wrong_shop_fail_closed(self):
        for k, val in (("status", 2), ("status", 6), ("shopId", 1), ("isCancelled", True)):
            self.clock += 2
            row = order()
            row[k] = val
            self.payload = {"items": [row], "total": 1}
            async with self.client.get(ORD, headers=AUTH) as res:
                self.assertEqual(res.status, 502)
                self.assertNotIn(PRIVATE, await res.text())

    async def test_no_future_or_outside_range(self):
        self.payload = {"items": [{**order(), "deliveryDateFrom": D+10*86400}], "total": 1}
        async with self.client.get(ORD, headers=AUTH) as res:
            self.assertEqual((await res.json())["rows"], [])
        async with self.client.get(ORD.replace("2026", "2099"), headers=AUTH) as res:
            self.assertEqual(res.status, 400)

    async def test_rate_limit_and_error_redaction(self):
        async with self.client.get(CAT, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
        async with self.client.get(CAT, headers=AUTH) as res:
            self.assertEqual(res.status, 429)
        self.clock += 2
        self.status = 500
        self.payload = {"error": PRIVATE + SELLER}
        async with self.client.get(CAT, headers=AUTH) as res:
            self.assertEqual(res.status, 502)
            self.assertEqual(await res.json(), {"error": "upstream_unavailable"})

    async def test_origin_no_redirect(self):
        self.status = 302
        async with self.client.get(CAT, headers=AUTH) as res:
            self.assertEqual(res.status, 502)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].url.host, "apis.flowwow.com")

    async def test_catalog_scope_all_and_current(self):
        async with self.client.get(CAT+"?scope=all&limit=100", headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            self.assertEqual((await res.json())["scope"], "all")
        self.assertTrue(json.loads(self.calls[0].content)["withArchive"])
        self.clock += 2
        async with self.client.get(CAT+"?scope=current", headers=AUTH) as res:
            self.assertEqual(res.status, 200)
        self.assertFalse(json.loads(self.calls[1].content)["withArchive"])
        async with self.client.get(CAT+"?scope=unknown", headers=AUTH) as res:
            self.assertEqual(res.status, 400)

    async def test_documented_single_created_date(self):
        self.payload = {"items": [order()], "total": 1}
        uri = BASE + "/orders?start=2026-02-10&end=2026-02-10&basis=created"
        async with self.client.get(uri, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            self.assertEqual((await res.json())["range_basis"], "created_date_msk")
        req = self.calls[0]
        self.assertEqual(req.url.params["createdDate"], "2026-02-10")
        self.assertNotIn("deliveryDateFrom", req.url.params)
        async with self.client.get(ORD+"&basis=created", headers=AUTH) as res:
            self.assertEqual(res.status, 400)
