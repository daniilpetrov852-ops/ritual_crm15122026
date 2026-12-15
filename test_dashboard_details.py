"""Тест: кто менял заказ, должники/просроченные/продавцы в сводке владельца."""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ.setdefault("SMS_BACKEND", "console")

from fastapi.testclient import TestClient
from main import app


def hdr(t):
    return {"Authorization": f"Bearer {t}"}


with TestClient(app) as c:
    tok = c.post("/auth/register-shop", json={"shop_name": "Т", "username": "owner", "password": "secret1",
                 "full_name": "Владелец", "email": "o@e.com", "phone": "+7", "city": "Уфа"}).json()["access_token"]
    c.post("/users/", json={"username": "seller", "password": "secret1", "role": "manager", "full_name": "Продавец"}, headers=hdr(tok))
    stok = c.post("/auth/login", json={"username": "seller", "password": "secret1"}).json()["access_token"]
    cust = c.post("/customers/", json={"full_name": "Иванов", "phone": "+79160000000"}, headers=hdr(tok)).json()["id"]

    o = c.post("/orders/", json={"order_number": "1", "customer_id": cust, "production_deadline": "2020-01-01",
                                 "items": [{"name": "Ограда", "quantity": 1, "unit_price": 10000}]}, headers=hdr(tok)).json()
    assert o["created_by_name"] == "Владелец" and o["updated_by_name"] is None

    # продавец правит чужой заказ → видно, кто менял
    u = c.put(f"/orders/{o['id']}", json={"notes": "правка"}, headers=hdr(stok)).json()
    assert u["created_by_name"] == "Владелец" and u["updated_by_name"] == "Продавец", u

    d = c.get("/dashboard/details", headers=hdr(tok)).json()
    assert float(d["debtors_total"]) == 10000 and d["debtors"][0]["customer_name"] == "Иванов"
    assert d["overdue"] and d["overdue"][0]["days_late"] > 0
    assert d["sellers"][0]["name"] == "Владелец" and d["sellers"][0]["orders_count"] == 1
    assert c.get("/dashboard/details", headers=hdr(stok)).status_code == 403

print("\u2705 Автор/правки и сводка владельца — ок.")
