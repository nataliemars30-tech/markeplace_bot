"""Восстановление REN-N-005-M на Flowwow через MCP (create + verify)."""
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
            code = d["error"].get("code")
            msg = json.dumps(d["error"], ensure_ascii=False)
            m = re.search(r'"retry_after":\s*"?(\d+)', msg)
            if code == 429 or m or "limit" in msg.lower():
                w = int(m.group(1)) + 30 if m else 300
                print(f"лимит, жду {w}с", flush=True); time.sleep(w); continue
            return {"error": msg}
        return {"parsed": extract(d)}

if not init_retry():
    raise SystemExit("no init")
print("init OK", flush=True)

desc = open("n005_desc.txt", encoding="utf-8").read()
PHOTOS = [f"https://markeplacebot-production.up.railway.app/photos/REN-N-005/{n}" for n in
          ["01_cover.JPG", "02.JPG", "03.JPG", "04.JPG", "05.JPG", "06.JPG"]]
# Проверено пробой (08.12): MCP-create принимает consist ТОЛЬКО плоским
# {name, quantity, measure} — лишний ключ "val" ломает валидацию ("Нужны name,
# quantity и measure"), а quantity MCP сам мапит в val на записи. Сверять
# количества чтением обратно всё равно обязательно (правило 25.11).
CONSIST = [{"name": "Нобилис", "quantity": 1, "measure": 1},
           {"name": "Кипарис", "quantity": 1, "measure": 1},
           {"name": "Туя", "quantity": 1, "measure": 1},
           {"name": "Игрушка Новогодняя Мал", "quantity": 8, "measure": 1},
           {"name": "Игрушка Новогодняя Средняя", "quantity": 2, "measure": 1}]
NAME = "Зимний букет «Рождество» с нобилисом, кипарисом и туей"

offer = {"offerId": "REN-N-005-M", "productType": 1, "subCategoryId": 454,
         "name": NAME, "price": "3760.00", "images": PHOTOS, "description": desc,
         "properties": {"consist": CONSIST,
                        "productionTime": {"val": 1, "measure": 7},
                        "minOrderCount": 1,
                        "width": {"val": 25, "measure": 3},
                        "height": {"val": 30, "measure": 3}}}

change = {"operation": "create", "shop_id": M.SHOP_ID, "offers": [offer]}
r = call_tool("prepare_product_change", {"change": change})
print("prepare:", json.dumps(r, ensure_ascii=False)[:600], flush=True)
p = r.get("parsed") or {}
change_id = p.get("change_id") or p.get("changeId")
if not change_id:
    # иногда id глубже / текстом
    m = re.search(r'"change[_]?[Ii]d"\s*:\s*"([^"]+)"', json.dumps(p, ensure_ascii=False))
    change_id = m.group(1) if m else None
if not change_id:
    raise SystemExit("change_id не получен — смотри prepare выше")

r = call_tool("apply_product_change", {"change_id": change_id, "confirmed": True})
print("apply:", json.dumps(r, ensure_ascii=False)[:600], flush=True)
time.sleep(20)

r = call_tool("get_product_details", {"offer_id": "REN-N-005-M"})
open("n005_verify.json", "w", encoding="utf-8").write(json.dumps(r, ensure_ascii=False, indent=1))
p = r.get("parsed") or {}
prod = p.get("product") or p
print("name:", prod.get("name"), flush=True)
print("price:", prod.get("price"), flush=True)
cons = prod.get("consist") or []
for c in cons:
    print("consist:", c.get("name"), "qty:", c.get("val") or c.get("quantity"), flush=True)
print("photos:", len(prod.get("images") or []), flush=True)
print("DONE", flush=True)
