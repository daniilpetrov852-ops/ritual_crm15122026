"""Тест: прайс, быстрая продажа (отдельная нумерация, способ оплаты), состав заказа и ТЗ на ограду."""
import os, tempfile, json
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ.setdefault("SMS_BACKEND", "console")

from fastapi.testclient import TestClient
from main import app


def hdr(t):
    return {"Authorization": f"Bearer {t}"}


with TestClient(app) as c:
    tok = c.post("/auth/register-shop", json={"shop_name": "Т", "username": "o", "password": "secret1",
                 "full_name": "О", "email": "o@e.com", "phone": "+7", "city": "Уфа"}).json()["access_token"]
    c.post("/users/", json={"username": "m", "password": "secret1", "role": "manager"}, headers=hdr(tok))
    mtok = c.post("/auth/login", json={"username": "m", "password": "secret1"}).json()["access_token"]

    # прайс: владелец правит, менеджер читает
    p = c.post("/prices/", json={"name": "Венок", "price": 1500, "is_popular": True}, headers=hdr(tok))
    assert p.status_code == 201, p.text
    assert c.post("/prices/", json={"name": "X", "price": 1}, headers=hdr(mtok)).status_code == 403
    assert [x["name"] for x in c.get("/prices/", headers=hdr(mtok)).json()] == ["Венок"]

    # быстрая продажа: розничный покупатель, оплата картой, отдельная нумерация
    assert c.get("/orders/next-number?retail=true", headers=hdr(tok)).json()["order_number"] == "Р-1"
    cust = c.post("/customers/retail", headers=hdr(tok)).json()
    assert c.post("/customers/retail", headers=hdr(tok)).json()["id"] == cust["id"]
    r = c.post("/orders/", json={"order_number": "Р-1", "customer_id": cust["id"], "order_type": "retail",
                                 "status": "completed", "advance_payment": 3000, "payment_method": "card",
                                 "items": [{"name": "Венок", "quantity": 2, "unit_price": 1500}]}, headers=hdr(tok))
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["order_type"] == "retail" and o["payments"][0]["method"] == "card" and float(o["balance_due"]) == 0
    assert c.get("/orders/next-number?retail=true", headers=hdr(tok)).json()["order_number"] == "Р-2"
    assert c.get("/orders/next-number", headers=hdr(tok)).json()["order_number"] == "1"   # обычная нумерация не сбита

    # обычный заказ: состав + ТЗ на ограду
    spec = json.dumps({"l": "300", "w": "200", "h": "100", "post": "120", "gate": "есть"})
    r = c.post("/orders/", json={"order_number": "1", "customer_id": cust["id"], "order_type": "fence",
                                 "order_kinds": "monument,fence", "fence_spec": spec}, headers=hdr(tok))
    assert r.status_code == 201 and r.json()["order_kinds"] == "monument,fence" and json.loads(r.json()["fence_spec"])["post"] == "120"
    bad = c.post("/orders/", json={"order_number": "2", "customer_id": cust["id"], "fence_spec": "не json"}, headers=hdr(tok))
    assert bad.status_code == 422

print("\u2705 Прайс, быстрая продажа и ТЗ на ограду — ок.")
