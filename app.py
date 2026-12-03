from __future__ import annotations

import json
import hashlib
import hmac
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import keyring
from keyring.errors import KeyringError
import requests
from flask import Flask, jsonify, render_template, request
from waitress import serve

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
BACKUP_DIR = APP_DIR / "backups"
DATA_DIR.mkdir(exist_ok=True)
BACKUP_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "wb_assistant.db"
RECOVERY_FILE = APP_DIR / "recovery_remaining_26.json"
SERVICE = "WBAssistantFinal"
VERSION = "1.0.3"
UPDATE_MANIFEST_URL = "https://raw.githubusercontent.com/tacticatrus-spec/wb-assistant/main/update.json"
HOSTS = {
    "content": "https://content-api.wildberries.ru",
    "prices": "https://discounts-prices-api.wildberries.ru",
    "analytics": "https://seller-analytics-api.wildberries.ru",
    "statistics": "https://statistics-api.wildberries.ru",
    "marketplace": "https://marketplace-api.wildberries.ru",
    "feedbacks": "https://feedbacks-api.wildberries.ru",
}
app = Flask(__name__)
PREVIEW_SECRET = os.urandom(32)
SYNC_LOCK = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def backup_database(label="manual"):
    safe_label = "".join(ch for ch in str(label) if ch.isalnum() or ch in "-_")[:40] or "backup"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = BACKUP_DIR / f"wb_backup_{stamp}_{safe_label}.db"
    source = sqlite3.connect(DB_PATH)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target


def backup_cards_json(rows, operation, planned_changes):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = BACKUP_DIR / f"cards_{stamp}_{operation}.json"
    document = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "operation": operation,
        "count": len(rows),
        "cards_before_change": [json.loads(r["card_json"] or "{}") for r in rows],
        "planned_changes": planned_changes,
    }
    target.write_text(json.dumps(document,ensure_ascii=False,indent=2),encoding="utf-8")
    return target


def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS products(
          nm_id INTEGER PRIMARY KEY, vendor_code TEXT, name TEXT, image TEXT DEFAULT '',
          price REAL DEFAULT 0, old_price REAL DEFAULT 0, competitor_nm_id INTEGER,
          competitor_price REAL, stock INTEGER DEFAULT 0, cost REAL DEFAULT 0,
          commission_pct REAL DEFAULT 0, logistics REAL DEFAULT 0, discount REAL DEFAULT 0,
          brand TEXT DEFAULT '', description TEXT DEFAULT '', card_json TEXT DEFAULT '', updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS proposals(
          id INTEGER PRIMARY KEY AUTOINCREMENT, nm_id INTEGER NOT NULL,
          current_price REAL NOT NULL, proposed_price REAL NOT NULL, reason TEXT,
          status TEXT DEFAULT 'pending', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders(
          order_id TEXT PRIMARY KEY, scheme TEXT, status TEXT, created_at TEXT,
          amount REAL DEFAULT 0, nm_id INTEGER, payload TEXT
        );
        CREATE TABLE IF NOT EXISTS messages(
          id TEXT PRIMARY KEY, kind TEXT, nm_id INTEGER, text TEXT, status TEXT,
          created_at TEXT, payload TEXT
        );
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT, message TEXT, created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS card_backups(
          id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, nm_id INTEGER NOT NULL,
          vendor_code TEXT, operation TEXT NOT NULL, old_card_json TEXT NOT NULL,
          new_card_json TEXT, status TEXT DEFAULT 'pending', created_at TEXT NOT NULL,
          restored_at TEXT
        );
        CREATE TABLE IF NOT EXISTS price_uploads(
          upload_id INTEGER PRIMARY KEY, planned_json TEXT NOT NULL, status INTEGER,
          total_count INTEGER DEFAULT 0, success_count INTEGER DEFAULT 0,
          result_json TEXT DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        """)
        cols = {x[1] for x in c.execute("PRAGMA table_info(products)")}
        for name, sql_type in (("competitor_nm_id","INTEGER"),("competitor_price","REAL"),
                              ("old_price","REAL DEFAULT 0"),("commission_pct","REAL DEFAULT 0"),
                              ("logistics","REAL DEFAULT 0"),("discount","REAL DEFAULT 0"),("image","TEXT DEFAULT ''"),
                              ("brand","TEXT DEFAULT ''"),("description","TEXT DEFAULT ''"),("card_json","TEXT DEFAULT ''")):
            if name not in cols:
                c.execute(f"ALTER TABLE products ADD COLUMN {name} {sql_type}")
        # Перенос токена из ранней версии в защищённое хранилище Windows.
        old = c.execute("SELECT value FROM settings WHERE key='token'").fetchone()
        if old and old[0]:
            try:
                if not keyring.get_password(SERVICE, "api_token"):
                    keyring.set_password(SERVICE, "api_token", old[0])
                c.execute("DELETE FROM settings WHERE key='token'")
            except KeyringError:
                pass


def setting(key, default=""):
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def save_setting(key, value):
    with db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def log(message, level="info"):
    with db() as c:
        c.execute("INSERT INTO events(level,message,created_at) VALUES(?,?,?)", (level, message, datetime.now().isoformat(timespec="seconds")))


def secret(name):
    try:
        return keyring.get_password(SERVICE, name) or ""
    except KeyringError:
        return os.environ.get(f"WB_ASSISTANT_{name.upper()}", "")


class WBError(RuntimeError): pass


class WB:
    def __init__(self): self.token = secret("api_token")

    def call(self, host, path, method="GET", body=None, params=None, timeout=40):
        if not self.token: raise WBError("Сначала сохраните API-токен Wildberries")
        for attempt in range(1, 7):
            try:
                r = requests.request(method, HOSTS[host] + path, params=params, json=body,
                                     headers={"Authorization": self.token, "Content-Type": "application/json"}, timeout=timeout)
            except requests.RequestException as e:
                if attempt == 6: raise WBError(f"Ошибка соединения с Wildberries: {e}") from e
                time.sleep(min(30, 5 * attempt))
                continue
            if r.status_code == 429:
                if attempt == 6: raise WBError("WB временно ограничил запросы. Подождите 10 минут и повторите")
                raw_wait = r.headers.get("X-RateLimit-Retry") or r.headers.get("Retry-After") or "65"
                try: wait = max(5, min(180, int(float(raw_wait)) + 2))
                except ValueError: wait = 65
                time.sleep(wait)
                continue
            if r.status_code == 204: return []
            if not r.ok:
                try: detail = r.json()
                except ValueError: detail = r.text[:500]
                raise WBError(f"WB API {r.status_code}: {detail}")
            if not r.content: return {}
            try: return r.json()
            except ValueError as e: raise WBError("Wildberries вернул ответ неизвестного формата") from e
        raise WBError("Wildberries не ответил после повторных попыток")

    def cards(self):
        result, cursor, seen = [], {"limit":100}, set()
        while True:
            data = self.call("content", "/content/v2/get/cards/list", "POST", {"settings":{"cursor":cursor,"filter":{"withPhoto":-1}}})
            cards = data.get("cards", [])
            for card in cards:
                nm = int(card.get("nmID") or 0)
                if nm and nm not in seen: result.append(card); seen.add(nm)
            cur = data.get("cursor") or {}
            if len(cards) < 100 or not cur.get("updatedAt") or not cur.get("nmID"): break
            cursor = {"limit":100,"updatedAt":cur["updatedAt"],"nmID":cur["nmID"]}
        return result

    def prices(self):
        result, offset = [], 0
        while True:
            data = self.call("prices", "/api/v2/list/goods/filter", params={"limit":1000,"offset":offset})
            items = (data.get("data") or {}).get("listGoods", [])
            result.extend(items)
            if len(items) < 1000: break
            offset += 1000
        return result

    def stocks(self):
        totals, offset = {}, 0
        while True:
            data = self.call("analytics", "/api/analytics/v1/stocks-report/wb-warehouses", "POST",
                             {"nmIDs":[],"skipDeletedNm":True,"offset":offset})
            root = data.get("data", data) if isinstance(data, dict) else data
            items = root if isinstance(root, list) else []
            if isinstance(root, dict):
                for key in ("items","stocks","rows","result"):
                    if isinstance(root.get(key), list): items = root[key]; break
            for row in items:
                nm = int(row.get("nmID") or row.get("nmId") or row.get("nm_id") or 0)
                qty = row.get("quantity", row.get("stockCount", row.get("amount", row.get("qty",0))))
                if nm: totals[nm] = totals.get(nm,0) + int(qty or 0)
            if len(items) < 1000: break
            offset += len(items)
        return totals

    def orders(self, date_from):
        return self.call("statistics", "/api/v1/supplier/orders", params={"dateFrom":date_from,"flag":0})

    def new_fbs_orders(self):
        data = self.call("marketplace", "/api/v3/orders/new")
        return data.get("orders", []) if isinstance(data, dict) else []

    def feedbacks(self):
        data = self.call("feedbacks", "/api/v1/feedbacks", params={"isAnswered":"false","take":100,"skip":0,"order":"dateDesc"})
        return ((data.get("data") or {}).get("feedbacks") or []) if isinstance(data, dict) else []

    def questions(self):
        data = self.call("feedbacks", "/api/v1/questions", params={"isAnswered":"false","take":100,"skip":0,"order":"dateDesc"})
        return ((data.get("data") or {}).get("questions") or []) if isinstance(data, dict) else []

    def answer_feedback(self, mid, text):
        return self.call("feedbacks", "/api/v1/feedbacks/answer", "PATCH", {"id":mid,"text":text})

    def answer_question(self, mid, text):
        return self.call("feedbacks", "/api/v1/questions/answer", "PATCH", {"id":mid,"text":text})

    def set_price(self, nm_id, selling_price, discount=0):
        discount = max(0, min(99, int(round(discount or 0))))
        base_price = selling_price / max(0.01, 1 - discount / 100)
        return self.call("prices", "/api/v2/upload/task", "POST",
                         {"data":[{"nmID":int(nm_id),"price":int(round(base_price)),"discount":discount}]})

    def update_cards(self, cards):
        for i in range(0, len(cards), 100):
            self.call("content", "/content/v2/cards/update", "POST", cards[i:i+100])

    def update_prices(self, items):
        uploads=[]
        for i in range(0, len(items), 1000):
            response=self.call("prices", "/api/v2/upload/task", "POST", {"data":items[i:i+1000]})
            if response.get("error"):
                raise WBError(response.get("errorText") or "WB отклонил загрузку цен")
            data=response.get("data") or {}
            upload_id=data.get("id") or data.get("uploadID") or response.get("uploadID")
            if not upload_id:
                raise WBError("WB принял запрос без номера загрузки. Проверьте цены в кабинете и не отправляйте его повторно вслепую")
            uploads.append({"upload_id":int(upload_id),"items":items[i:i+1000],"already_exists":bool(data.get("alreadyExists"))})
        return uploads

    def price_upload(self, upload_id):
        state=self.call("prices","/api/v2/history/tasks",params={"uploadID":int(upload_id)})
        summary=state.get("data") or {}
        if state.get("error"):
            raise WBError(state.get("errorText") or "WB не вернул статус загрузки цен")
        status=summary.get("status")
        terminal=status in (3,4,5,6)
        history=[]
        if terminal:
            offset=0
            while True:
                response=self.call("prices","/api/v2/history/goods/task",params={"uploadID":int(upload_id),"limit":1000,"offset":offset})
                data=response.get("data") or {}
                if response.get("error"):
                    raise WBError(response.get("errorText") or "Не удалось получить результаты по товарам")
                page=data.get("historyGoods") or []
                history.extend(page)
                if len(page)<1000: break
                offset+=len(page)
        return {"summary":summary,"history":history,"terminal":terminal}


def notify(text):
    token, chat_id = secret("telegram_token"), setting("telegram_chat_id")
    if token and chat_id:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id":chat_id,"text":text}, timeout=15).raise_for_status()
        except Exception as e:
            log(f"Telegram: {e}","warning")


def demo_data():
    now = datetime.now().isoformat(timespec="seconds")
    rows = [(301001001,"DEMO-001","Демонстрационный товар WB","",1490,1790,None,1450,24,620,18,95,0,now),
            (301001002,"DEMO-002","Второй товар WB","",2490,2890,None,2590,7,1100,17,130,0,now)]
    with db() as c:
        c.executemany("""INSERT OR REPLACE INTO products
          (nm_id,vendor_code,name,image,price,old_price,competitor_nm_id,competitor_price,stock,cost,commission_pct,logistics,discount,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    log("Загружены демонстрационные товары")


def price_from(item):
    values = []
    for size in item.get("sizes") or []:
        for key in ("discountedPrice","clubDiscountedPrice","price"):
            if size.get(key): values.append(float(size[key]))
    for key in ("discountedPrice","price"):
        if item.get(key): values.append(float(item[key]))
    return min([x for x in values if x>0], default=0)


def sync_products():
    api = WB(); cards = api.cards()
    try: prices = {int(x.get("nmID") or x.get("nmId") or 0):x for x in api.prices()}
    except Exception as e: prices={}; log(f"Цены: {e}","warning")
    try: stocks = api.stocks()
    except Exception as e: stocks={}; log(f"Остатки: {e}","warning")
    now = datetime.now().isoformat(timespec="seconds")
    with db() as c:
        c.execute("DELETE FROM products WHERE vendor_code LIKE 'DEMO-%'")
        for card in cards:
            nm = int(card.get("nmID") or 0)
            if not nm: continue
            item = prices.get(nm, {}); price = price_from(item); old = float(item.get("price") or price or 0)
            photos = card.get("photos") or []
            image = (photos[0].get("square") or photos[0].get("big") or "") if photos else ""
            discount = float(item.get("discount") or 0)
            c.execute("""INSERT INTO products(nm_id,vendor_code,name,image,price,old_price,stock,discount,brand,description,card_json,updated_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(nm_id) DO UPDATE SET
              vendor_code=excluded.vendor_code,name=excluded.name,image=excluded.image,
              price=CASE WHEN excluded.price>0 THEN excluded.price ELSE products.price END,
              old_price=CASE WHEN excluded.old_price>0 THEN excluded.old_price ELSE products.old_price END,
              stock=excluded.stock,discount=excluded.discount,brand=excluded.brand,
              description=excluded.description,card_json=excluded.card_json,updated_at=excluded.updated_at""",
              (nm,card.get("vendorCode",""),card.get("title") or card.get("subjectName") or f"Товар {nm}",
               image,price,old,stocks.get(nm,0),discount,card.get("brand","") or "",
               card.get("description","") or "",json.dumps(card,ensure_ascii=False),now))
    log(f"Синхронизировано товаров: {len(cards)}"); notify(f"WB Assistant: синхронизировано товаров — {len(cards)}")
    return len(cards)


def sync_orders():
    api=WB(); start=(datetime.now(timezone.utc)-timedelta(days=30)).isoformat().replace("+00:00","Z"); count=0
    try: rows=api.orders(start)
    except Exception as e: rows=[]; log(f"История заказов: {e}","warning")
    try: fbs_rows=api.new_fbs_orders()
    except Exception as e: fbs_rows=[]; log(f"Новые FBS-заказы: {e}","warning")
    with db() as c:
        for x in rows if isinstance(rows,list) else []:
            oid=str(x.get("srid") or x.get("gNumber") or x.get("odid") or "")
            if not oid: continue
            amount=float(x.get("finishedPrice") or x.get("priceWithDisc") or x.get("totalPrice") or 0)
            c.execute("INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?,?,?)",
                      (oid,x.get("warehouseType") or "FBO/FBS","Отменён" if x.get("isCancel") else "Заказ",
                       x.get("date") or x.get("lastChangeDate") or "",amount,int(x.get("nmId") or 0),json.dumps(x,ensure_ascii=False))); count+=1
        for x in fbs_rows if isinstance(fbs_rows,list) else []:
            oid=str(x.get("id") or "")
            if not oid: continue
            c.execute("INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?,?,?)",
                      (oid,"FBS","Новый",x.get("createdAt",""),float(x.get("convertedPrice") or x.get("price") or 0)/100,
                       int(x.get("nmId") or 0),json.dumps(x,ensure_ascii=False))); count+=1
    log(f"Синхронизировано заказов за 30 дней: {count}"); return count


def sync_messages():
    api,count=WB(),0
    collected=[]
    for kind,method in (("feedback",api.feedbacks),("question",api.questions)):
        try: collected.append((kind,method()))
        except Exception as e: log(f"Отзывы/вопросы: {e}","warning")
    with db() as c:
        for kind,items in collected:
            for x in items if isinstance(items,list) else []:
                mid=str(x.get("id") or "")
                if not mid: continue
                details=x.get("productDetails") or {}; text=x.get("text") or x.get("question") or x.get("pros") or ""
                c.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?,?)",
                          (mid,kind,int(details.get("nmId") or x.get("nmId") or 0),text,"UNPROCESSED",
                           x.get("createdDate") or x.get("createdAt") or "",json.dumps(x,ensure_ascii=False))); count+=1
    if count: notify(f"WB Assistant: новых отзывов и вопросов — {count}")
    return count


def public_competitor_price(nm_id):
    params={"appType":1,"curr":"rub","dest":-1257786,"spp":30,"nm":int(nm_id)}
    r=requests.get("https://card.wb.ru/cards/v2/detail?"+urlencode(params),timeout=20,headers={"User-Agent":"Mozilla/5.0 WB-Assistant"}); r.raise_for_status()
    products=((r.json().get("data") or {}).get("products") or [])
    if not products: raise WBError("Карточка конкурента не найдена")
    values=[]
    for size in products[0].get("sizes") or []:
        p=size.get("price") or {}; val=p.get("product") or p.get("wallet") or p.get("basic")
        if val: values.append(float(val)/100)
    if not values: raise WBError("WB не вернул цену конкурента")
    return min(values)


def changed_text(current, value, mode, limit):
    current, value = str(current or ""), str(value or "").strip()
    if not value: raise WBError("Введите текст изменения")
    if mode == "prepend": result = value + " " + current
    elif mode == "append": result = current + " " + value
    elif mode == "replace": result = value
    else: raise WBError("Неизвестный режим изменения")
    result = " ".join(result.split()) if limit <= 100 else result.strip()
    if len(result) > limit: raise WBError(f"Получившийся текст длиннее {limit} символов")
    return result


def replace_fragment(current, expression, field_name="тексте"):
    text = str(expression or "").strip()
    separator = next((x for x in ("→", "=>", "->") if x in text), None)
    if not separator: raise WBError(f"Укажите замену в формате старый фрагмент → новый фрагмент")
    old, new = (part.strip() for part in text.split(separator, 1))
    if not old: raise WBError("Старый фрагмент не может быть пустым")
    current = str(current or "")
    if old not in current: raise WBError(f"Фрагмент «{old}» не найден в {field_name}")
    return current.replace(old, new)


def card_update_payload(raw, row, field, value, mode):
    if not raw: raise WBError(f"Для WB {row['nm_id']} нет данных карточки — сначала синхронизируйте")
    card = json.loads(raw)
    payload = {k: card[k] for k in ("nmID","vendorCode","dimensions","characteristics","sizes") if k in card}
    payload["brand"] = card.get("brand") or row["brand"] or ""
    payload["title"] = card.get("title") or row["name"] or ""
    payload["description"] = card.get("description") or row["description"] or ""
    if "kizMarked" in card: payload["kizMarked"] = bool(card["kizMarked"])
    if field == "title_fragment": payload["title"] = replace_fragment(payload["title"], value, "названии")
    elif field == "title_prepend": payload["title"] = changed_text(payload["title"], value, "prepend", 60)
    elif field == "title_append": payload["title"] = changed_text(payload["title"], value, "append", 60)
    elif field == "description_fragment":
        payload["description"] = replace_fragment(payload["description"], value, "описании")
        if len(payload["description"]) > 5000: raise WBError("Получившееся описание длиннее 5000 символов")
    elif field == "description_prepend": payload["description"] = changed_text(payload["description"], value, "prepend", 5000)
    elif field == "description_append": payload["description"] = changed_text(payload["description"], value, "append", 5000)
    elif field == "brand": payload["brand"] = changed_text(payload["brand"], value, "replace", 50)
    elif field == "vendor_code": payload["vendorCode"] = str(value)
    else: raise WBError("Неизвестное поле карточки")
    return payload


def vendor_code_prefix_change(current, expression):
    text = str(expression or "").strip()
    separator = next((x for x in ("→", "=>", "->") if x in text), None)
    if not separator: raise WBError("Укажите замену артикула в формате TT-L- → TT-P-")
    old, new = (part.strip() for part in text.split(separator, 1))
    if not old or not new: raise WBError("Старый и новый префиксы не могут быть пустыми")
    current = str(current or "")
    if not current.startswith(old):
        raise WBError(f"Артикул {current or 'без артикула'} не начинается с {old}")
    result = new + current[len(old):]
    if len(result) > 75: raise WBError(f"Артикул {result} длиннее 75 символов")
    return result


def bulk_signature(ids, operation, mode, value):
    raw = json.dumps({"ids":sorted(set(map(int,ids))),"operation":operation,"mode":mode,"value":str(value)},
                     ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
    return hmac.new(PREVIEW_SECRET,raw,hashlib.sha256).hexdigest()


def price_preview_signature(ids, operation, mode, value, plan):
    base=bulk_signature(ids,operation,mode,value)
    if operation!="price": return base
    raw=json.dumps([base,sorted(plan["items"],key=lambda x:x["nmID"]),
                    sorted(plan["changes"],key=lambda x:x["nm_id"])],sort_keys=True).encode()
    return hmac.new(PREVIEW_SECRET,raw,hashlib.sha256).hexdigest()


def bulk_rows(ids):
    if not ids: raise WBError("Выберите хотя бы одну карточку")
    if len(ids)>1000: raise WBError("За один раз можно изменить не более 1000 карточек")
    marks=",".join("?" for _ in ids)
    with db() as c: rows=c.execute(f"SELECT * FROM products WHERE nm_id IN ({marks})",ids).fetchall()
    if len(rows)!=len(set(ids)): raise WBError("Часть выбранных карточек не найдена")
    return rows,marks


def bulk_plan(rows, ids, marks, operation, mode, value):
    if operation in ("description","title"):
        raise WBError("Полная замена названия и описания запрещена. Используйте точную замену фрагмента")
    text_ops=("title_fragment","title_prepend","title_append","description_fragment",
              "description_prepend","description_append","brand","vendor_code")
    if operation in text_ops:
        if operation=="vendor_code":
            new_codes=[vendor_code_prefix_change(r["vendor_code"],value) for r in rows]
            if len(set(new_codes))!=len(new_codes): raise WBError("После замены получаются одинаковые артикулы")
            marks_new=",".join("?" for _ in new_codes)
            with db() as c:
                duplicates=c.execute(f"SELECT vendor_code FROM products WHERE vendor_code IN ({marks_new}) AND nm_id NOT IN ({marks})",[*new_codes,*ids]).fetchall()
            if duplicates: raise WBError(f"Артикул {duplicates[0]['vendor_code']} уже существует")
            payloads=[card_update_payload(r["card_json"],r,operation,code,mode) for r,code in zip(rows,new_codes)]
        else:
            payloads=[card_update_payload(r["card_json"],r,operation,value,mode) for r in rows]
        changes=[]
        for r,p in zip(rows,payloads):
            if operation.startswith("title_"): before,after=r["name"],p["title"]
            elif operation.startswith("description_"): before,after=r["description"],p["description"]
            elif operation=="brand": before,after=r["brand"],p["brand"]
            else: before,after=r["vendor_code"],p["vendorCode"]
            changes.append({"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"before":before or "","after":after or ""})
        return {"kind":"cards","payloads":payloads,"changes":changes}
    if operation in ("price","discount"):
        numeric=float(value); items=[];updates=[];changes=[]
        for r in rows:
            selling=float(r["price"] or 0); discount=float(r["discount"] or 0); before=selling if operation=="price" else discount
            if operation=="price":
                selling=selling*(1+numeric/100) if mode=="percent" else numeric
                if selling<=0: raise WBError("Цена должна быть больше нуля")
                after=selling
            else:
                discount=numeric
                if not 0<=discount<=99: raise WBError("Скидка должна быть от 0 до 99%")
                after=discount
            base=selling/max(0.01,1-discount/100)
            items.append({"nmID":int(r["nm_id"]),"price":int(round(base)),"discount":int(round(discount))})
            updates.append((round(selling,2),discount,r["nm_id"]))
            changes.append({"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"before":before,"after":round(after,2)})
        return {"kind":"prices","items":items,"updates":updates,"changes":changes}
    if operation in ("cost","commission_pct","logistics"):
        numeric=float(value)
        if numeric<0: raise WBError("Значение не может быть отрицательным")
        if operation=="commission_pct" and numeric>100: raise WBError("Комиссия не может быть больше 100%")
        return {"kind":"local","numeric":numeric,"changes":[{"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"before":r[operation],"after":numeric} for r in rows]}
    raise WBError("Выберите вид изменения")


@app.post("/api/cards/bulk/preview")
def cards_bulk_preview():
    x=request.json or {};ids=[int(v) for v in x.get("ids",[])]
    operation,mode,value=x.get("operation",""),x.get("mode","replace"),x.get("value","")
    try:
        rows,marks=bulk_rows(ids);plan=bulk_plan(rows,ids,marks,operation,mode,value)
        compact=[]
        preview_changes=plan["changes"] if operation=="price" else plan["changes"][:10]
        for item in preview_changes:
            compact.append({**item,"before":str(item["before"])[:600],"after":str(item["after"])[:600]})
        phrase=f"ПРИМЕНИТЬ {len(rows)}"
        return jsonify(ok=True,count=len(rows),changes=compact,more=max(0,len(rows)-len(compact)),
                       confirmation_phrase=phrase,preview_token=price_preview_signature(ids,operation,mode,value,plan))
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.post("/api/cards/bulk")
def cards_bulk():
    x = request.json or {}; ids = [int(v) for v in x.get("ids", [])]
    operation, mode, value = x.get("operation", ""), x.get("mode", "replace"), x.get("value", "")
    try:
        rows,marks=bulk_rows(ids)
        plan=bulk_plan(rows,ids,marks,operation,mode,value)
        expected=price_preview_signature(ids,operation,mode,value,plan)
        if not hmac.compare_digest(str(x.get("preview_token") or ""),expected): raise WBError("Сначала выполните предпросмотр изменения")
        phrase=f"ПРИМЕНИТЬ {len(rows)}"
        if x.get("confirmation_phrase")!=phrase: raise WBError(f"Для подтверждения введите: {phrase}")
        backup_file=backup_database(operation)
        snapshot_file=backup_cards_json(rows,operation,plan["changes"])
        if plan["kind"]=="cards":
            api=WB()
            payloads=plan["payloads"]
            batch_id = uuid.uuid4().hex
            created_at = datetime.now().isoformat(timespec="seconds")
            with db() as c:
                c.executemany("""INSERT INTO card_backups(batch_id,nm_id,vendor_code,operation,old_card_json,new_card_json,status,created_at)
                               VALUES(?,?,?,?,?,?,?,?)""",
                              [(batch_id,r["nm_id"],r["vendor_code"],operation,r["card_json"],json.dumps(p,ensure_ascii=False),"pending",created_at)
                               for r,p in zip(rows,payloads)])
            api.update_cards(payloads)
            with db() as c:
                for r,p in zip(rows,payloads):
                    c.execute("UPDATE products SET vendor_code=?,name=?,brand=?,description=?,card_json=?,updated_at=? WHERE nm_id=?",
                              (p["vendorCode"],p["title"],p["brand"],p["description"],json.dumps({**json.loads(r["card_json"]),**p},ensure_ascii=False),
                               datetime.now().isoformat(timespec="seconds"),r["nm_id"]))
                c.execute("UPDATE card_backups SET status='applied' WHERE batch_id=?",(batch_id,))
        elif plan["kind"]=="prices":
            api=WB()
            uploads=api.update_prices(plan["items"])
            now=datetime.now().isoformat(timespec="seconds")
            with db() as c:
                for upload in uploads:
                    planned={"updates":plan["updates"],"items":upload["items"]}
                    c.execute("""INSERT INTO price_uploads(upload_id,planned_json,status,total_count,success_count,result_json,created_at,updated_at)
                                 VALUES(?,?,NULL,0,0,'{}',?,?)
                                 ON CONFLICT(upload_id) DO UPDATE SET planned_json=excluded.planned_json,updated_at=excluded.updated_at""",
                              (upload["upload_id"],json.dumps(planned,ensure_ascii=False),now,now))
        else:
            with db() as c:c.execute(f"UPDATE products SET {operation}=? WHERE nm_id IN ({marks})",[plan["numeric"],*ids])
        if plan["kind"]=="prices":
            upload_ids=[str(u["upload_id"]) for u in uploads]
            message=f"WB принял задачу №{', '.join(upload_ids)} для {len(rows)} карточек. Это ещё не подтверждение изменения: нажмите «Проверить результат WB» через минуту."
            log(f"WB принял изменение цен: задача №{', '.join(upload_ids)}; карточек — {len(rows)}")
        else:
            message=f"Изменено карточек: {len(rows)}. База и JSON-архив сохранены"
            log(f"Массовое изменение «{operation}»: {len(rows)} карточек")
        notify(f"WB Assistant: массово изменено карточек — {len(rows)}")
        return jsonify(ok=True,count=len(rows),backup=backup_file.name,snapshot=snapshot_file.name,
                       message=message,upload_ids=upload_ids if plan["kind"]=="prices" else [])
    except Exception as e:
        log(f"Массовое изменение: {e}","error")
        return jsonify(ok=False,message=str(e)),400


@app.post("/api/prices/uploads/latest/check")
def price_upload_check_latest():
    try:
        with db() as c: row=c.execute("SELECT * FROM price_uploads ORDER BY created_at DESC LIMIT 1").fetchone()
        if not row: return jsonify(ok=False,message="В программе ещё нет отправок цен для проверки"),404
        result=WB().price_upload(row["upload_id"])
        summary=result["summary"]; history=result["history"]
        status=summary.get("status")
        planned=json.loads(row["planned_json"] or "{}")
        expected={int(x[2]):(float(x[0]),float(x[1])) for x in planned.get("updates",[])}
        entries={}
        for item in history:
            nm=int(item.get("nmID") or item.get("nmId") or 0)
            if nm: entries.setdefault(nm,[]).append(item)
        applied=[]; failed=[]; missing=[]
        if result["terminal"]:
            with db() as c:
                for nm,(price,discount) in expected.items():
                    details=entries.get(nm,[])
                    if details and all(int(x.get("status") or 0)==2 for x in details):
                        c.execute("UPDATE products SET price=?,discount=?,updated_at=? WHERE nm_id=?",
                                  (price,discount,datetime.now().isoformat(timespec="seconds"),nm)); applied.append(nm)
                    elif details:
                        reasons=[str(x.get("errorText") or "Ошибка WB") for x in details if int(x.get("status") or 0)!=2]
                        failed.append({"nm_id":nm,"reason":"; ".join(dict.fromkeys(reasons)) or "Результат не подтверждён"})
                    else: missing.append(nm)
                payload={"summary":summary,"applied":applied,"failed":failed,"missing":missing}
                now=datetime.now().isoformat(timespec="seconds")
                c.execute("UPDATE price_uploads SET status=?,total_count=?,success_count=?,result_json=?,updated_at=? WHERE upload_id=?",
                          (status,int(summary.get("overAllGoodsNumber") or 0),int(summary.get("successGoodsNumber") or 0),json.dumps(payload,ensure_ascii=False),now,row["upload_id"]))
        else:
            payload={"summary":summary,"terminal":False}
            with db() as c:c.execute("UPDATE price_uploads SET status=?,result_json=?,updated_at=? WHERE upload_id=?",
                                      (status,json.dumps(payload,ensure_ascii=False),datetime.now().isoformat(timespec="seconds"),row["upload_id"]))
        if not result["terminal"]:
            return jsonify(ok=True,terminal=False,upload_id=row["upload_id"],status=status,message=f"WB ещё обрабатывает задачу №{row['upload_id']}. Повторите проверку позже; новую отправку пока не делайте.")
        message=f"Задача №{row['upload_id']}: подтверждено {len(applied)} карточек, с ошибкой {len(failed)}, без результата {len(missing)}."
        return jsonify(ok=True,terminal=True,upload_id=row["upload_id"],status=status,applied=applied,failed=failed,missing=missing,message=message)
    except Exception as e:
        log(f"Проверка загрузки цен: {e}","error")
        return jsonify(ok=False,message=str(e)),400


def recovery_descriptions_plan():
    if not RECOVERY_FILE.exists(): raise WBError("В программе отсутствует встроенный список восстановления")
    document=json.loads(RECOVERY_FILE.read_text(encoding="utf-8"))
    items=document.get("items") or []
    prepared=[]
    with db() as c:
        for item in items:
            vendor_code=str(item.get("vendor_code") or "")
            description=str(item.get("description") or "")
            if not vendor_code.startswith("ZV-P-PVC-"): raise WBError(f"Недопустимый артикул в списке: {vendor_code}")
            if "Земля Воинов" in description or "бренда «ЗВ»" not in description:
                raise WBError(f"Не пройдена проверка бренда для {vendor_code}")
            row=c.execute("SELECT * FROM products WHERE vendor_code=?",(vendor_code,)).fetchone()
            if not row: continue
            current=str(row["description"] or "").strip()
            if current not in ("", "Земля Воинов"): continue
            card=json.loads(row["card_json"] or "{}")
            payload={k:card[k] for k in ("nmID","vendorCode","dimensions","characteristics","sizes") if k in card}
            if int(payload.get("nmID") or 0)!=int(row["nm_id"]) or payload.get("vendorCode")!=vendor_code:
                raise WBError(f"Данные карточки {vendor_code} не совпадают — выполните синхронизацию")
            payload["brand"]=card.get("brand") or row["brand"] or ""
            payload["title"]=card.get("title") or row["name"] or ""
            payload["description"]=description
            if "kizMarked" in card: payload["kizMarked"]=bool(card["kizMarked"])
            prepared.append((row,payload))
    return prepared


def recovery_signature(prepared):
    raw=json.dumps([{"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"description":p["description"]}
                    for r,p in prepared],ensure_ascii=False,sort_keys=True,separators=(",",":" )).encode()
    return hmac.new(PREVIEW_SECRET,raw,hashlib.sha256).hexdigest()


@app.post("/api/recovery/descriptions/preview")
def recovery_descriptions_preview():
    try:
        prepared=recovery_descriptions_plan()
        changes=[{"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"name":r["name"],
                  "before":r["description"] or "","after":p["description"]}
                 for r,p in prepared]
        phrase=f"ВОССТАНОВИТЬ {len(prepared)}"
        return jsonify(ok=True,count=len(prepared),changes=changes[:10],more=max(0,len(changes)-10),
                       confirmation_phrase=phrase,preview_token=recovery_signature(prepared))
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.post("/api/recovery/descriptions/apply")
def recovery_descriptions_apply():
    x=request.json or {}
    try:
        prepared=recovery_descriptions_plan()
        if not prepared: return jsonify(ok=True,count=0,message="Карточек для восстановления не осталось")
        expected=recovery_signature(prepared)
        if not hmac.compare_digest(str(x.get("preview_token") or ""),expected):
            raise WBError("Сначала выполните предпросмотр восстановления")
        phrase=f"ВОССТАНОВИТЬ {len(prepared)}"
        if x.get("confirmation_phrase")!=phrase: raise WBError(f"Для подтверждения введите: {phrase}")
        rows=[r for r,_ in prepared]; payloads=[p for _,p in prepared]
        changes=[{"nm_id":r["nm_id"],"vendor_code":r["vendor_code"],"before":r["description"] or "","after":p["description"]}
                 for r,p in prepared]
        backup_file=backup_database("before_description_recovery")
        snapshot_file=backup_cards_json(rows,"description_recovery",changes)
        batch_id=uuid.uuid4().hex; created_at=datetime.now().isoformat(timespec="seconds")
        with db() as c:
            c.executemany("""INSERT INTO card_backups(batch_id,nm_id,vendor_code,operation,old_card_json,new_card_json,status,created_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                          [(batch_id,r["nm_id"],r["vendor_code"],"description_recovery",r["card_json"],
                            json.dumps(p,ensure_ascii=False),"pending",created_at) for r,p in prepared])
        WB().update_cards(payloads)
        with db() as c:
            for r,p in prepared:
                old=json.loads(r["card_json"] or "{}")
                c.execute("UPDATE products SET description=?,card_json=?,updated_at=? WHERE nm_id=?",
                          (p["description"],json.dumps({**old,**p},ensure_ascii=False),created_at,r["nm_id"]))
            c.execute("UPDATE card_backups SET status='applied' WHERE batch_id=?",(batch_id,))
        log(f"Восстановлены индивидуальные описания: {len(prepared)} карточек")
        return jsonify(ok=True,count=len(prepared),backup=backup_file.name,snapshot=snapshot_file.name,
                       message=f"Восстановлено описаний: {len(prepared)}. Резервная копия сохранена")
    except Exception as e:
        log(f"Ошибка восстановления описаний: {e}","error")
        return jsonify(ok=False,message=str(e)),400


@app.get("/api/cards/backups/latest")
def latest_card_backup():
    with db() as c:
        row = c.execute("""SELECT batch_id,operation,COUNT(*) count,MAX(created_at) created_at
                           FROM card_backups WHERE status='applied' AND restored_at IS NULL
                           GROUP BY batch_id,operation ORDER BY MAX(id) DESC LIMIT 1""").fetchone()
    return jsonify(ok=True,backup=dict(row) if row else None)


@app.post("/api/cards/backups/restore-latest")
def restore_latest_card_backup():
    x = request.json or {}
    if not x.get("confirm"): return jsonify(ok=False,message="Откат не подтверждён"),400
    with db() as c:
        latest = c.execute("""SELECT batch_id FROM card_backups WHERE status='applied' AND restored_at IS NULL
                              ORDER BY id DESC LIMIT 1""").fetchone()
        if not latest: return jsonify(ok=False,message="Нет сохранённого изменения для отката"),404
        rows = c.execute("SELECT * FROM card_backups WHERE batch_id=? ORDER BY id",(latest["batch_id"],)).fetchall()
    payloads=[]
    for r in rows:
        old=json.loads(r["old_card_json"])
        payload={k:old[k] for k in ("nmID","vendorCode","dimensions","characteristics","sizes") if k in old}
        payload["brand"]=old.get("brand","") or ""
        payload["title"]=old.get("title","") or ""
        payload["description"]=old.get("description","") or ""
        if "kizMarked" in old: payload["kizMarked"]=bool(old["kizMarked"])
        payloads.append(payload)
    try:
        backup_database("before_restore")
        WB().update_cards(payloads)
        restored_at=datetime.now().isoformat(timespec="seconds")
        with db() as c:
            for r,p in zip(rows,payloads):
                c.execute("""UPDATE products SET vendor_code=?,name=?,brand=?,description=?,card_json=?,updated_at=? WHERE nm_id=?""",
                          (p["vendorCode"],p["title"],p["brand"],p["description"],r["old_card_json"],restored_at,r["nm_id"]))
            c.execute("UPDATE card_backups SET restored_at=?,status='restored' WHERE batch_id=?",(restored_at,latest["batch_id"]))
        log(f"Откат массового изменения: {len(rows)} карточек")
        return jsonify(ok=True,count=len(rows),message=f"Восстановлено карточек: {len(rows)}")
    except Exception as e:
        log(f"Ошибка отката карточек: {e}","error")
        return jsonify(ok=False,message=str(e)),400


@app.get("/")
def home(): return render_template("index.html")


@app.get("/api/dashboard")
def dashboard():
    with db() as c:
        products=[dict(x) for x in c.execute("SELECT * FROM products ORDER BY name")]
        orders=[dict(x) for x in c.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT 100")]
        messages=[dict(x) for x in c.execute("SELECT * FROM messages ORDER BY created_at DESC LIMIT 100")]
        events=[dict(x) for x in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30")]
        proposals=[dict(x) for x in c.execute("SELECT * FROM proposals WHERE status='pending' ORDER BY id DESC")]
        order_count=c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    for p in products:
        p["profit"]=round(p["price"]-p["cost"]-p["price"]*p["commission_pct"]/100-p["logistics"],2)
        p.pop("card_json", None)
    return jsonify(products=products,orders=orders,order_count=order_count,messages=messages,events=events,proposals=proposals,
                   version=VERSION,configured=bool(secret("api_token")),telegram=bool(secret("telegram_token") and setting("telegram_chat_id")))


def version_tuple(value):
    try: return tuple(int(x) for x in str(value).split("."))
    except ValueError: return (0,)


@app.get("/api/update/check")
def update_check():
    try:
        response=requests.get(UPDATE_MANIFEST_URL,timeout=12,headers={"Cache-Control":"no-cache"})
        response.raise_for_status(); manifest=response.json()
        latest=str(manifest.get("version") or "")
        if not latest: raise ValueError("В манифесте не указана версия")
        return jsonify(ok=True,current=VERSION,latest=latest,available=version_tuple(latest)>version_tuple(VERSION),
                       notes=str(manifest.get("notes") or ""))
    except Exception as e:
        return jsonify(ok=False,message=f"Не удалось проверить обновления: {e}"),502


@app.post("/api/update/install")
def update_install():
    try:
        manifest=requests.get(UPDATE_MANIFEST_URL,timeout=12,headers={"Cache-Control":"no-cache"})
        manifest.raise_for_status(); latest=str(manifest.json().get("version") or "")
        if not latest or version_tuple(latest)<=version_tuple(VERSION):
            return jsonify(ok=False,message="Нет доступного обновления"),409
        updater=APP_DIR/"updater.py"
        kwargs={"cwd":str(APP_DIR),"env":{**os.environ,"WB_UPDATE_PARENT_PID":str(os.getpid()),"WB_UPDATE_TARGET":latest}}
        if os.name=="nt": kwargs["creationflags"]=subprocess.CREATE_NO_WINDOW
        subprocess.Popen([sys.executable,str(updater)],**kwargs)
        return jsonify(ok=True,message=f"Обновление {latest} подготовлено. Программа перезапустится автоматически.")
    except Exception as e:
        return jsonify(ok=False,message=f"Не удалось запустить обновление: {e}"),500


@app.post("/api/settings")
def settings_save():
    x=request.json or {}
    for name in ("api_token","telegram_token"):
        if x.get(name):
            try: keyring.set_password(SERVICE,name,str(x[name]).strip())
            except KeyringError as e: return jsonify(ok=False,message=f"Хранилище паролей недоступно: {e}"),500
    if "telegram_chat_id" in x: save_setting("telegram_chat_id",str(x["telegram_chat_id"]).strip())
    return jsonify(ok=True)


@app.post("/api/test")
def test_connection():
    try:
        WB().call("content","/content/v2/get/cards/list","POST",{"settings":{"cursor":{"limit":1},"filter":{"withPhoto":-1}}})
        return jsonify(ok=True,message="Подключение к Wildberries работает")
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.get("/api/telegram/chat")
def telegram_chat():
    token=secret("telegram_token")
    if not token: return jsonify(ok=False,message="Сначала сохраните токен Telegram"),400
    try:
        data=requests.get(f"https://api.telegram.org/bot{token}/getUpdates",timeout=15).json(); updates=data.get("result",[]); chat=updates[-1].get("message",{}).get("chat",{}) if updates else {}
        if not chat.get("id"): raise RuntimeError("Сначала отправьте боту любое сообщение")
        save_setting("telegram_chat_id",chat["id"]); notify("WB Assistant подключён ✅"); return jsonify(ok=True,chat_id=chat["id"])
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.post("/api/sync")
def sync():
    if not SYNC_LOCK.acquire(blocking=False):
        return jsonify(ok=False,message="Синхронизация уже выполняется — дождитесь завершения"),409
    try:
        p,o,m=sync_products(),sync_orders(),sync_messages(); return jsonify(ok=True,message=f"Готово: {p} товаров, {o} заказов, {m} сообщений")
    except Exception as e: log(str(e),"error"); return jsonify(ok=False,message=str(e)),400
    finally: SYNC_LOCK.release()


@app.post("/api/demo")
def demo(): demo_data(); return jsonify(ok=True)


@app.post("/api/product/<int:nm_id>/cost")
def product_cost(nm_id):
    x=request.json or {}
    with db() as c: c.execute("UPDATE products SET cost=?,commission_pct=?,logistics=? WHERE nm_id=?",(float(x.get("cost",0)),float(x.get("commission_pct",0)),float(x.get("logistics",0)),nm_id))
    return jsonify(ok=True)


@app.post("/api/product/<int:nm_id>/competitor")
def product_competitor(nm_id):
    x=request.json or {}; competitor_nm_id=int(x.get("competitor_nm_id") or 0)
    if not competitor_nm_id:
        with db() as c: row=c.execute("SELECT competitor_nm_id FROM products WHERE nm_id=?",(nm_id,)).fetchone()
        competitor_nm_id=int(row[0] or 0) if row else 0
    if not competitor_nm_id: return jsonify(ok=False,message="Укажите артикул WB конкурента"),400
    try:
        price=public_competitor_price(competitor_nm_id)
        with db() as c: c.execute("UPDATE products SET competitor_nm_id=?,competitor_price=? WHERE nm_id=?",(competitor_nm_id,price,nm_id))
        return jsonify(ok=True,price=price,competitor_nm_id=competitor_nm_id)
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.post("/api/product/<int:nm_id>/propose")
def propose(nm_id):
    x=request.json or {}
    with db() as c:
        p=c.execute("SELECT * FROM products WHERE nm_id=?",(nm_id,)).fetchone()
        if not p: return jsonify(ok=False,message="Товар не найден"),404
        margin=float(x.get("margin_pct",15)); floor=p["cost"]+p["logistics"]; min_price=floor/max(0.01,1-(p["commission_pct"]+margin)/100)
        target=(p["competitor_price"]-1) if p["competitor_price"] else p["price"]; proposed=round(max(min_price,target),2)
        reason=f"Конкурент: {p['competitor_price'] or 'нет данных'}; минимум при марже {margin}%: {min_price:.2f}"
        c.execute("INSERT INTO proposals(nm_id,current_price,proposed_price,reason,created_at) VALUES(?,?,?,?,?)",(nm_id,p["price"],proposed,reason,datetime.now().isoformat(timespec="seconds")))
    return jsonify(ok=True,price=proposed,reason=reason)


@app.post("/api/proposal/<int:proposal_id>/<action>")
def proposal_action(proposal_id,action):
    with db() as c:
        q=c.execute("SELECT q.*,p.discount FROM proposals q JOIN products p ON p.nm_id=q.nm_id WHERE q.id=?",(proposal_id,)).fetchone()
        if not q: return jsonify(ok=False,message="Предложение не найдено"),404
        if action=="reject": c.execute("UPDATE proposals SET status='rejected' WHERE id=?",(proposal_id,)); return jsonify(ok=True)
    if action!="approve": return jsonify(ok=False,message="Неизвестное действие"),400
    try:
        WB().set_price(q["nm_id"],q["proposed_price"],q["discount"])
        with db() as c:
            c.execute("UPDATE proposals SET status='approved' WHERE id=?",(proposal_id,)); c.execute("UPDATE products SET price=? WHERE nm_id=?",(q["proposed_price"],q["nm_id"]))
        notify(f"WB: цена артикула {q['nm_id']} изменена: {q['current_price']} → {q['proposed_price']} ₽"); return jsonify(ok=True)
    except Exception as e: return jsonify(ok=False,message=str(e)),400


@app.post("/api/message/<mid>/answer")
def answer(mid):
    text=(request.json or {}).get("text","").strip()
    if not text: return jsonify(ok=False,message="Введите ответ"),400
    with db() as c: m=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
    if not m: return jsonify(ok=False,message="Сообщение не найдено"),404
    try:
        api=WB(); api.answer_feedback(mid,text) if m["kind"]=="feedback" else api.answer_question(mid,text)
        with db() as c: c.execute("UPDATE messages SET status='PROCESSED' WHERE id=?",(mid,))
        return jsonify(ok=True)
    except Exception as e: return jsonify(ok=False,message=str(e)),400


if __name__=="__main__":
    init_db(); serve(app,host="127.0.0.1",port=8767,threads=8)
