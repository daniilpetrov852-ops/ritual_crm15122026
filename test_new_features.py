"""
Тест трёх новых фич:
  1) Типы заказов (order_type): не-памятниковые заказы без памятниковых полей.
  2) Ограда «под заказ» за погонный метр (дробное количество) + калитка позицией.
  3) SMS-оповещения: «принят» при создании, «готова» при переходе в ready;
     дедупликация, skip без телефона, ролевой доступ к журналу, изоляция магазинов.

Запуск:  python test_new_features.py
SMS работает в dev-режиме (SMS_BACKEND=console) — печатает в консоль, сеть не нужна.
"""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ.setdefault("SMS_BACKEND", "console")  # dev-заглушка

from fastapi.testclient import TestClient
from main import app


def hdr(tok, shop=None):
    h = {"Authorization": f"Bearer {tok}"}
    if shop is not None:
        h["X-Shop-Id"] = str(shop)
    return h


REG = lambda name, user: {"shop_name": name, "username": user, "password": "secret1",
                          "full_name": "Округин Д.А.", "email": "o@e.com", "phone": "+7", "city": "Уфа"}

with TestClient(app) as c:
    r = c.post("/auth/register-shop", json=REG("Ритуал-1", "owner"))
    assert r.status_code == 201, r.text
    tok = r.json()["access_token"]
    shop1 = r.json()["shop_id"]

    cust = c.post("/customers/", json={"full_name": "Иванова М.П.", "phone": "+7 916 123-45-67"},
                  headers=hdr(tok, shop1)).json()["id"]

    # ======================================================================
    # Задача 1. Типы заказов
    # ======================================================================
    # Заказ-ограда без единого памятникового поля — должен создаваться нормально.
    r = c.post("/orders/", json={
        "order_number": "ОГР-1", "customer_id": cust, "deceased_name": "Иванов П.С.",
        "order_type": "fence",
        "items": [{"name": "Ограда стандарт 2×2", "quantity": 1, "unit_price": 18000}],
    }, headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["order_type"] == "fence", o["order_type"]
    assert o["monument_material"] is None and o["stela_height"] is None
    fence_order_id = o["id"]
    print("тип заказа fence создан без памятниковых полей — ок")

    # По умолчанию тип — monument (обратная совместимость).
    r = c.post("/orders/", json={
        "order_number": "ПАМ-1", "customer_id": cust, "deceased_name": "Петров И.И.",
        "monument_material": "Габбро-Диабаз", "stela_height": "120",
        "items": [{"name": "Памятник", "quantity": 1, "unit_price": 65000}],
    }, headers=hdr(tok, shop1))
    assert r.json()["order_type"] == "monument", r.json()["order_type"]
    print("тип по умолчанию monument — ок")

    # ======================================================================
    # Задача 2. Ограда за погонный метр (дробное кол-во) + калитка
    # ======================================================================
    r = c.post("/orders/", json={
        "order_number": "ОГР-2", "customer_id": cust, "deceased_name": "Сидоров А.А.",
        "order_type": "fence",
        "items": [
            {"name": "Ограда (под заказ), пог.м", "quantity": 8.5, "unit_price": 3500},
            {"name": "Калитка", "quantity": 1, "unit_price": 6000},
        ],
    }, headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    o = r.json()
    line0 = next(i for i in o["items"] if "под заказ" in i["name"])
    assert float(line0["quantity"]) == 8.5, line0["quantity"]
    assert float(line0["line_total"]) == 29750.0, line0["line_total"]  # 8.5 × 3500
    assert float(o["total_price"]) == 35750.0, o["total_price"]        # 29750 + 6000 (калитка)
    per_meter_order_id = o["id"]
    print("ограда 8.5 пог.м × 3500 = 29 750, +калитка 6 000 = 35 750 — ок")

    # ======================================================================
    # Задача 3. SMS-оповещения
    # ======================================================================
    # При создании заказа ушла SMS «принят».
    sms = c.get("/sms/", params={"order_id": fence_order_id}, headers=hdr(tok, shop1)).json()
    accepted = [s for s in sms if s["event"] == "order_accepted"]
    assert len(accepted) == 1 and accepted[0]["status"] == "sent", sms
    assert "принят" in accepted[0]["text"]
    print("SMS «принят» при создании — залогирована как sent — ок")

    # Перевод в ready → SMS «готова».
    r = c.put(f"/orders/{fence_order_id}/status", json={"status": "completed"}, headers=hdr(tok, shop1))
    assert r.status_code == 200, r.text
    ready = [s for s in c.get("/sms/", params={"order_id": fence_order_id}, headers=hdr(tok, shop1)).json()
             if s["event"] == "order_ready"]
    assert len(ready) == 1 and ready[0]["status"] == "sent", ready
    print("SMS «готова» при переходе в ready — ок")

    # Дедупликация: повторный заход в ready (через PUT карточки) не дублирует SMS.
    c.put(f"/orders/{fence_order_id}/status", json={"status": "new"}, headers=hdr(tok, shop1))
    c.put(f"/orders/{fence_order_id}", json={"status": "completed"}, headers=hdr(tok, shop1))
    ready2 = [s for s in c.get("/sms/", params={"order_id": fence_order_id}, headers=hdr(tok, shop1)).json()
              if s["event"] == "order_ready" and s["status"] == "sent"]
    assert len(ready2) == 1, f"SMS готова задвоилась: {len(ready2)}"
    print("дедупликация «готова» — не задвоилось — ок")

    # Клиент без телефона → статус skipped, основная операция не падает.
    cust_np = c.post("/customers/", json={"full_name": "Без Телефона", "phone": ""},
                     headers=hdr(tok, shop1)).json()["id"]
    r = c.post("/orders/", json={
        "order_number": "БТ-1", "customer_id": cust_np, "deceased_name": "Н.Н.",
        "items": [{"name": "Плитка", "quantity": 2, "unit_price": 2500}],
    }, headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    np_id = r.json()["id"]
    skipped = c.get("/sms/", params={"order_id": np_id}, headers=hdr(tok, shop1)).json()
    assert skipped and skipped[0]["status"] == "skipped", skipped
    print("клиент без телефона → SMS skipped, заказ создан — ок")

    # ======================================================================
    # Изоляция магазинов и роли для журнала SMS.
    # ======================================================================
    # Второй владелец другой организации не видит журнал первого.
    tok2 = c.post("/auth/register-shop", json=REG("Ритуал-2", "owner2")).json()["access_token"]
    other = c.get("/sms/", headers=hdr(tok2)).json()
    assert all(s["order_id"] != fence_order_id for s in other), "журнал утёк в чужую организацию!"
    # Менеджер (не владелец) не имеет доступа к журналу.
    c.post("/users/", json={"username": "mgr", "password": "secret1", "role": "manager"}, headers=hdr(tok, shop1))
    mtok = c.post("/auth/login", json={"username": "mgr", "password": "secret1"}).json()["access_token"]
    assert c.get("/sms/", headers=hdr(mtok)).status_code == 403
    print("журнал SMS: изоляция магазинов + owner-only — ок")

print("\n✅ Все проверки новых фич (типы заказов, ограда за метр, SMS) пройдены.")
