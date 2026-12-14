"""REN-NC-008-M «Бургунди»: создание на Flowwow с уникальным названием (без color)."""
import json, re, time
import fw_mcp as M
for _i in range(15):
    try:
        M.init(); break
    except Exception as e:
        print("init retry:", str(e)[:50], flush=True); time.sleep(20)
else:
    raise SystemExit("no init")

LAST = {"n": 11000}
def call_tool(name, args):
    while True:
        try:
            LAST["n"] += 1
            d = M.rpc("tools/call", {"name": name, "arguments": args}, rid=LAST["n"])
        except Exception as e:
            print("rpc err:", str(e)[:50], flush=True); time.sleep(30); continue
        if d.get("error"):
            msg = json.dumps(d["error"], ensure_ascii=False)
            m = re.search(r'"retry_after":\s*"?(\d+)', msg)
            if d["error"].get("code") == 429 or m:
                time.sleep(int(m.group(1)) + 30 if m else 300); continue
            return {"error": msg}
        res = d.get("result") or {}
        for item in res.get("content") or []:
            if item.get("type") == "text":
                try: return {"parsed": json.loads(item["text"])}
                except Exception: return {"text": item["text"][:300]}
        return res

DESC = ("Авторский нежный букет «Бургунди» с можжевельником, кипарисом от цветочной студии "
"с азиатским характером REN в Санкт-Петербурге.\n\n"
"🌿 Цветы от сердца: мы создаём композиции на стыке современного минимализма и азиатской эстетики — "
"с воздухом, природной пластикой стеблей и тонким балансом оттенков. Как и любое живое искусство, "
"каждый наш букет неповторим: живые цветы обладают своим характером и изгибом, поэтому флорист собирает "
"каждую композицию вручную как единственную в своём роде, сохраняя настроение и палитру задумки.\n\n"
"🎄 Идеальный подарок на Новый год и Рождество: тёплый зимний акцент для дома, праздничного стола и "
"новогодней фотосессии. Подойдёт для поздравления близких, друзей и коллег в зимние праздники, а также "
"как комплимент к новогоднему вечеру.\n\n"
"💐 Состав: Можжевельник, Кипарис, Нобилис, Туя, Игрушка Новогодняя, Амарант красный.\n\n"
"✨ Оформление: под атласную ленту.\n\n"
"💧 Как ухаживать: Перед постановкой в вазу обновите срез стеблей на 1–2 см под углом и используйте "
"чистую прохладную воду. Держите букет вдали от прямого солнца, сквозняков и батарей.\n\n"
"🚚 Бережная доставка цветов по Санкт-Петербургу (СПб): привезём букет в защитной транспортировочной "
"упаковке, а при необходимости дополнительно оформим в коробку с водой, чтобы цветы доехали безупречно свежими.")
PHOTOS = [f"https://markeplacebot-production.up.railway.app/photos/REN-NC-008/{n}" for n in
          ["01_cover.JPG", "02.JPG", "03.JPG", "04.JPG", "05.JPG", "06.JPG"]]
CONSIST = [{"name": "Можжевельник", "quantity": 1, "measure": 1},
           {"name": "Кипарис", "quantity": 1, "measure": 1},
           {"name": "Нобилис", "quantity": 1, "measure": 1},
           {"name": "Туя", "quantity": 2, "measure": 1},
           {"name": "Игрушка Новогодняя", "quantity": 14, "measure": 1},
           {"name": "Амарант красный", "quantity": 2, "measure": 1}]
NAME = "Букет страстный алый «Бургунди» размер M с можжевельником, кипарисом и нобилисом"

offer = {"offerId": "REN-NC-008-M", "productType": 1, "subCategoryId": 452,
         "name": NAME, "price": "8220.00", "images": PHOTOS, "description": DESC,
         "properties": {"consist": CONSIST, "productionTime": {"val": 1, "measure": 7},
                        "minOrderCount": 1, "width": {"val": 25, "measure": 3},
                        "height": {"val": 35, "measure": 3}}}
r = call_tool("prepare_product_change", {"change": {"operation": "create", "shop_id": M.SHOP_ID, "offers": [offer]}})
txt = json.dumps(r, ensure_ascii=False)
print("prepare:", txt[:250], flush=True)
m = re.search(r'"change[_]?[Ii]d"\s*:\s*"([^"]+)"', txt)
if not m:
    raise SystemExit("change_id не получен")
r = call_tool("apply_product_change", {"change_id": m.group(1), "confirmed": True})
print("apply:", json.dumps(r, ensure_ascii=False)[:200], flush=True)
time.sleep(60)
for _ in range(3):
    r = call_tool("get_product_details", {"shop_id": M.SHOP_ID, "offer_id": "REN-NC-008-M"})
    p = (r.get("parsed") or {}).get("product") or {}
    if p.get("productId"):
        break
    time.sleep(30)
print("name:", p.get("name"), flush=True)
print("price:", p.get("price"), "| isActive:", p.get("isActive"), "| images:", len(p.get("images") or []), flush=True)
for c in (p.get("properties") or {}).get("consist") or []:
    print("consist:", c.get("name"), "qty:", c.get("quantity") or c.get("val"), flush=True)
open("nc008_verify.json", "w", encoding="utf-8").write(json.dumps(r, ensure_ascii=False, indent=1))
print("DONE", flush=True)
