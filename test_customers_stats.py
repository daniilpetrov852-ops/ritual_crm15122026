"""Тест: список клиентов со сводкой (заказов, сумма, долг)."""
import os, tempfile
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
    a = c.post("/customers/", json={"full_name": "Иванов", "phone": "+7900"}, headers=hdr(tok)).json()["id"]
    b = c.post("/customers/", json={"full_name": "Петров", "phone": "+7911"}, headers=hdr(tok)).json()["id"]
    c.post("/orders/", json={"order_number": "1", "customer_id": a, "advance_payment": 4000,
                             "items": [{"name": "Ограда", "quantity": 1, "unit_price": 10000}]}, headers=hdr(tok))
    c.post("/orders/", json={"order_number": "2", "customer_id": a,
                             "items": [{"name": "Плита", "quantity": 1, "unit_price": 5000}]}, headers=hdr(tok))
    rows = {x["full_name"]: x for x in c.get("/customers/", headers=hdr(tok)).json()}
    assert rows["Иванов"]["orders_count"] == 2 and float(rows["Иванов"]["total"]) == 15000
    assert float(rows["Иванов"]["debt"]) == 11000      # (10000-4000) + 5000
    assert rows["Петров"]["orders_count"] == 0 and float(rows["Петров"]["debt"]) == 0

print("\u2705 Сводка по клиентам — ок.")
