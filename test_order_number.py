"""Тест: статусы (принят/выполнен), автономер заказа, поля «прочее»."""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ.setdefault("SMS_BACKEND", "console")

from fastapi.testclient import TestClient
from main import app, _next_order_number


def hdr(tok):
    return {"Authorization": f"Bearer {tok}"}


assert _next_order_number(None, set()) == "1"
assert _next_order_number("ДГ-2024-009", {"ДГ-2024-009"}) == "ДГ-2024-010"
assert _next_order_number("П-2", {"П-2", "П-3"}) == "П-4"
assert _next_order_number("без цифр", {"без цифр"}) == "2"

with TestClient(app) as c:
    tok = c.post("/auth/register-shop", json={"shop_name": "Т", "username": "o", "password": "secret1",
                 "full_name": "О", "email": "o@e.com", "phone": "+7", "city": "Уфа"}).json()["access_token"]
    cust = c.post("/customers/", json={"full_name": "Иванов", "phone": "+79160000000"}, headers=hdr(tok)).json()["id"]
    assert c.get("/orders/next-number", headers=hdr(tok)).json()["order_number"] == "1"

    r = c.post("/orders/", json={"order_number": "ДГ-007", "customer_id": cust, "order_type": "other",
                                 "order_type_note": "Скамейка", "source": "other", "source_note": "Соседи"}, headers=hdr(tok))
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["order_type_note"] == "Скамейка" and o["source_note"] == "Соседи" and o["deceased_name"] in ("", None)
    assert c.get("/orders/next-number", headers=hdr(tok)).json()["order_number"] == "ДГ-008"

    # только два статуса
    assert c.put(f"/orders/{o['id']}/status", json={"status": "production"}, headers=hdr(tok)).status_code == 422
    assert c.put(f"/orders/{o['id']}/status", json={"status": "completed"}, headers=hdr(tok)).status_code == 200

print("\u2705 Статусы, автономер и поля «прочее» — ок.")
