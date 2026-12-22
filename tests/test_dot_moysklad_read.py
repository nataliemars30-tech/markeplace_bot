"""Offline-only route tests with a mocked upstream; no live credentials or requests."""
import json
import unittest

import httpx
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dot_moysklad_read import register_dot_moysklad_read

KEY = "test-dot-key-" + "x" * 50
UPSTREAM = "synthetic-upstream-credential"
ORDER_ID = "00000000-0000-0000-0000-000000000001"
PRODUCT_ID = "00000000-0000-0000-0000-000000000002"
URL = "/api/dot/v1/documents?kind=customerorder&start=2026-02-01&end=2026-02-14"
AUTH = {"Authorization": "Bearer " + KEY}
PRIVATE = "Fake Customer 89999999999 hidden@example.test payment-card-data"


def mock_document():
    return {"id": ORDER_ID, "moment": "2026-02-10 12:00:00", "sum": 333000,
            "payedSum": 333000, "shippedSum": None, "applicable": True,
            "agent": {"name": PRIVATE}, "description": PRIVATE,
            "state": {"name": "Выдан"}, "salesChannel": {"name": "Flowwow"},
            "positions": {"meta": {"size": 1}, "rows": [{
                "assortment": {"id": PRODUCT_ID, "name": "Tulip", "description": PRIVATE,
                               "meta": {"href": "https://evil.invalid/secret"}},
                "quantity": 3, "price": 111000, "discount": 0, "stock": {"cost": 1234},
            }]}}


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payload = {"rows": [mock_document()], "meta": {"size": 2}}
        self.calls = []
        self.status = 200
        self.clock = 100.0

        def transport(req):
            self.calls.append(req)
            return httpx.Response(self.status, json=self.payload)
        self.factory = lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(transport), **kwargs)
        app = web.Application()
        assert register_dot_moysklad_read(app, UPSTREAM, KEY, self.factory, lambda: self.clock)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_disabled_default_and_equal_secret(self):
        for key in ("", "short", KEY):
            app = web.Application()
            self.assertFalse(register_dot_moysklad_read(app, KEY, key))
            self.assertEqual(list(app.router.routes()), [])

    async def test_auth_and_no_write(self):
        for method, headers, expected in (("GET", {}, 403), ("GET", {"Authorization": "Bearer wrong"}, 403),
                                          ("GET", {"Authorization": "Bearer " + UPSTREAM}, 403),
                                          ("POST", AUTH, 405), ("DELETE", AUTH, 405), ("HEAD", AUTH, 405)):
            async with self.client.request(method, URL, headers=headers) as res:
                self.assertEqual(res.status, expected)
        self.assertEqual(self.calls, [])

    async def test_allowlist_and_validation(self):
        for url in (URL + "&url=https://evil.invalid", URL + "&kind=loss",
                    URL + "&offset=-1", URL + "&limit=51", URL + "&filter=foo",
                    URL.replace("customerorder", "counterparty"),
                    URL.replace("2026-02-14", "2026-05-01"),
                    URL.replace("2026-02-14", "2026-02-31")):
            async with self.client.get(url, headers=AUTH) as res:
                self.assertEqual(res.status, 400, url)
        self.assertEqual(self.calls, [])

    async def test_privacy_pagination_and_fixed_origin(self):
        async with self.client.get(URL + "&limit=1", headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            self.assertEqual(res.headers["Cache-Control"], "no-store")
            text = await res.text()
        self.assertNotIn(PRIVATE, text)
        self.assertNotIn(UPSTREAM, text)
        self.assertNotIn(KEY, text)
        self.assertNotIn(ORDER_ID, text)
        self.assertNotIn("evil.invalid", text)
        data = json.loads(text)
        self.assertEqual(data["next_offset"], 1)
        self.assertEqual(data["rows"][0]["positions"][0]["product_id"], PRODUCT_ID)
        self.assertEqual(data["rows"][0]["payed_sum_minor"], 333000)
        self.assertIsNone(data["rows"][0]["shipped_sum_minor"])
        self.assertEqual(data["rows"][0]["channel"], "flowwow")
        req = self.calls[0]
        self.assertEqual(req.method, "GET")
        self.assertEqual(req.url.host, "api.moysklad.ru")
        self.assertEqual(req.url.path, "/api/remap/1.2/entity/customerorder")
        self.assertEqual(req.url.params["filter"], "moment>=2026-02-01 00:00:00;moment<2026-02-15 00:00:00")
        self.assertEqual(req.headers["Authorization"], "Bearer " + UPSTREAM)
        self.assertNotIn(KEY, str(req.headers))

    async def test_rate_limit(self):
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 429)
        self.assertEqual(len(self.calls), 1)
        self.clock += 2
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
        self.assertEqual(len(self.calls), 2)

    async def test_429_and_errors_sanitized(self):
        self.status = 429
        self.payload = {"error": UPSTREAM + PRIVATE}
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 429)
            self.assertEqual(await res.json(), {"error": "upstream_rate_limited"})
        self.clock += 16
        self.status = 500
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 502)
            self.assertEqual(await res.json(), {"error": "upstream_unavailable"})

    async def test_no_truncated_positions(self):
        self.payload["rows"][0]["positions"]["meta"]["size"] = 2
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 422)
            self.assertEqual(await res.json(), {"error": "positions_incomplete"})

    async def test_stock_allowlist(self):
        self.payload = {"rows": [{"meta": {"href": "https://api.moysklad.ru/api/remap/1.2/entity/product/" + PRODUCT_ID},
                                  "name": "Tulip", "stock": 10, "reserve": 2, "quantity": 8,
                                  "inTransit": 0, "description": PRIVATE}], "meta": {"size": 1}}
        async with self.client.get("/api/dot/v1/stock?limit=1", headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            data = await res.json()
            self.assertEqual(data["rows"][0]["product_id"], PRODUCT_ID)
            self.assertEqual(data["rows"][0]["stock"], 10)
            self.assertIsNone(data["next_offset"])
        self.assertEqual(self.calls[0].url.path, "/api/remap/1.2/report/stock/all")
        self.assertNotIn(PRIVATE, json.dumps(data))

    async def test_unknown_channel_and_customer_like_label_not_leaked(self):
        d = self.payload["rows"][0]
        d["state"] = {"name": PRIVATE}
        d["salesChannel"] = {"name": PRIVATE}
        d["positions"]["rows"][0]["assortment"]["name"] = PRIVATE
        async with self.client.get(URL, headers=AUTH) as res:
            self.assertEqual(res.status, 200)
            text = await res.text()
        self.assertNotIn(PRIVATE, text)
        row = json.loads(text)["rows"][0]
        self.assertIsNone(row["state"] if "state" in row else row["status"])
        self.assertIsNone(row["channel"])
        self.assertIsNone(row["positions"][0]["product_name"])
