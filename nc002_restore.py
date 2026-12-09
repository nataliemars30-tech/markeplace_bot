"""Создание REN-NC-002-S на Flowwow через MCP (после отказа из-за дублей в consist)."""
import json, re, time
import fw_mcp as M

def init_retry():
    for a in range(12):
        try:
            M.init(); return True
        except Exception as e:
            print(f"init {a+1}: {str(e)[:60]}", flush=True); time.sleep(60)
    return False

LAST = {"n": 100}
def call_raw(method, params=None):
    while True:
        try:
            LAST["n"] += 1
            return M.rpc(method, params, rid=LAST["n"])
        except Exception as e:
            print("rpc err:", str(e)[:60], flush=True); time.sleep(60)

def extract(d):
    res = d.get("result") or {}
    for item in res.get("content") or []:
        if item.get("type") == "text":
            try: return json.loads(item["text"])
            except Exception: return {"text": item["text"]}
    return res

def call_tool(name, args):
    while True:
        d = call_raw("tools/call", {"name": name, "arguments": args})
        if d.get("error"):
            msg = json.dumps(d["error"], ensure_ascii=False)
            m = re.search(r'"retry_after":\s*"?(\d+)', msg)
            if d["error"].get("code") == 429 or m:
                w = int(m.group(1)) + 30 if m else 300
                print(f"лимит, жду {w}с", flush=True); time.sleep(w); continue
            return {"error": msg}
        return {"parsed": extract(d)}

if not init_retry():
    raise SystemExit("no init")
print("init OK", flush=True)

DESC = ("Авторский нежный букет «Дофаминовая новогодняя» с гвоздикой желтой, краспедией от цветочной студии "
"с азиатским характером REN в Санкт-Петербурге.\n\n"
"🌿 Цветы от сердца: мы создаём композиции на стыке современного минимализма и азиатской эстетики — "
"с воздухом, природной пластикой стеблей и тонким балансом оттенков. Как и любое живое искусство, "
"каждый наш букет неповторим: живые цветы обладают своим характером и изгибом, поэтому флорист собирает "
"каждую композицию вручную как единственную в своём роде, сохраняя настроение и палитру задумки.\n\n"
"🎄 Идеальный подарок на Новый год и Рождество: тёплый зимний акцент для дома, праздничного стола и "
"новогодней фотосессии. Подойдёт для поздравления близких, друзей и коллег в зимние праздники, а также "
"как комплимент к новогоднему вечеру.\n\n"
"💐 Состав: Гвоздика желтая, Краспедия, Сосна, Гвоздика кустовая, Нобилис, Игрушка Новогодняя.\n\n"
"✨ Оформление: под атласную ленту.\n\n"
"💧 Как ухаживать: Гвоздики неприхотливы и долго сохраняют свежесть: налейте в вазу воду комнатной "
"температуры (около 10–15 см) и обновляйте срез каждые 2–3 дня.\n\n"
"🚚 Бережная доставка цветов по Санкт-Петербургу (СПб): привезём букет в защитной транспортировочной "
"упаковке, а при необходимости дополнительно оформим в коробку с водой, чтобы цветы доехали безупречно свежими.")
PHOTOS = [f"https://markeplacebot-production.up.railway.app/photos/REN-NC-002/{n}" for n in
          ["01_cover.JPG", "02.JPG", "03.JPG", "04.JPG", "05.JPG", "06.JPG"]]
CONSIST = [{"name": "Гвоздика желтая", "quantity": 3, "measure": 1},
           {"name": "Краспедия", "quantity": 3, "measure": 1},
           {"name": "Сосна", "quantity": 1, "measure": 1},
           {"name": "Гвоздика кустовая", "quantity": 1, "measure": 1},
           {"name": "Нобилис", "quantity": 1, "measure": 1},
           {"name": "Игрушка Новогодняя", "quantity": 14, "measure": 1}]  # 11+3 склеено
NAME = "Букет авторский «Дофаминовая новогодняя» с гвоздикой желтой, краспедией, сосной, гвоздикой кустовой"

offer = {"offerId": "REN-NC-002-S", "productType": 1, "subCategoryId": 452,
         "name": NAME, "price": "4840.00", "images": PHOTOS, "description": DESC,
         "properties": {"consist": CONSIST,
                        "productionTime": {"val": 1, "measure": 7},
                        "minOrderCount": 1,
                        "width": {"val": 25, "measure": 3},
                        "height": {"val": 25, "measure": 3},
                        "manufacturerName": "REN, Россия",
                        "manufacturerCountry": 1,
                        "color": 11}}
r = call_tool("prepare_product_change", {"change": {"operation": "create", "shop_id": M.SHOP_ID, "offers": [offer]}})
txt = json.dumps(r, ensure_ascii=False)
print("prepare:", txt[:400], flush=True)
m = re.search(r'"change[_]?[Ii]d"\s*:\s*"([^"]+)"', txt)
if not m:
    raise SystemExit("change_id не получен")
r = call_tool("apply_product_change", {"change_id": m.group(1), "confirmed": True})
print("apply:", json.dumps(r, ensure_ascii=False)[:300], flush=True)
time.sleep(20)

r = call_tool("get_product_details", {"shop_id": M.SHOP_ID, "offer_id": "REN-NC-002-S"})
open("nc002_verify.json", "w", encoding="utf-8").write(json.dumps(r, ensure_ascii=False, indent=1))
p = r.get("parsed") or {}
prod = (p.get("product") or p) if isinstance(p, dict) else {}
print("name:", prod.get("name"), flush=True)
print("price:", prod.get("price"), flush=True)
for c in (prod.get("properties") or {}).get("consist") or []:
    print("consist:", c.get("name"), "qty:", c.get("quantity") or c.get("val"), flush=True)
print("photos:", len(prod.get("images") or []), flush=True)
print("DONE", flush=True)
