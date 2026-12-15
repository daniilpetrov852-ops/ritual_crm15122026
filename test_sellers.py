"""
Тест: заказ без ФИО усопшего (ограда/венок) + статистика продаж по продавцам.

Проверяем:
  • можно создать заказ без deceased_name (ограда, венок);
  • заказ привязывается к продавцу (created_by_user_id);
  • отчёт /reports/sellers: по продавцам количество/выручка/получено;
  • изоляция магазинов, доступ владельца.

Запуск:  python test_sellers.py
"""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ.setdefault("SMS_BACKEND", "console")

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
    tok = r.json()["access_token"]; shop1 = r.json()["shop_id"]
    owner_id = c.get("/auth/me", headers=hdr(tok, shop1)).json()["id"]
    cust = c.post("/customers/", json={"full_name": "К", "phone": "+79161234567"}, headers=hdr(tok, shop1)).json()["id"]
    # менеджер-продавец
    c.post("/users/", json={"username": "seller", "password": "secret1", "role": "manager"}, headers=hdr(tok, shop1))
    stok = c.post("/auth/login", json={"username": "seller", "password": "secret1"}).json()["access_token"]
    seller_id = next(u["id"] for u in c.get("/users/", headers=hdr(tok, shop1)).json() if u["username"] == "seller")

    # ======================================================================
    # Заказ БЕЗ ФИО усопшего (ограда) — должен создаваться
    # ======================================================================
    r = c.post("/orders/", json={"order_number": "ОГР-1", "customer_id": cust, "order_type": "fence",
                                 "items": [{"name": "Ограда", "quantity": 1, "unit_price": 18000}]},
               headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    assert r.json()["deceased_name"] in ("", None), r.json()["deceased_name"]
    assert r.json()["created_by_user_id"] == owner_id
    print("ограда без ФИО усопшего создаётся — ок")

    # венок без ФИО
    r = c.post("/orders/", json={"order_number": "ВЕН-1", "customer_id": cust, "order_type": "wreath",
                                 "items": [{"name": "Венок", "quantity": 1, "unit_price": 3000}]},
               headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    print("венок без ФИО создаётся — ок")

    # ======================================================================
    # Продавец оформляет заказ → привязка к нему
    # ======================================================================
    o = c.post("/orders/", json={"order_number": "П-1", "customer_id": cust, "deceased_name": "Иванов",
                                 "items": [{"name": "Памятник", "quantity": 1, "unit_price": 100000}]},
               headers=hdr(stok, shop1)).json()
    assert o["created_by_user_id"] == seller_id
    c.post(f"/orders/{o['id']}/payments", json={"amount": 40000, "kind": "deposit"}, headers=hdr(tok, shop1))
    print("заказ продавца привязан к нему — ок")

    # ======================================================================
    # Отчёт по продавцам
    # ======================================================================
    rep = c.get("/reports/sellers", headers=hdr(tok, shop1)).json()
    assert rep["total_orders"] == 3, rep
    # владелец: 2 заказа (18000 + 3000 = 21000), продавец: 1 заказ 100000 (получено 40000)
    owner_line = next(l for l in rep["by_seller"] if l["seller_user_id"] == owner_id)
    seller_line = next(l for l in rep["by_seller"] if l["seller_user_id"] == seller_id)
    assert owner_line["orders_count"] == 2 and float(owner_line["revenue"]) == 21000.0, owner_line
    assert seller_line["orders_count"] == 1 and float(seller_line["revenue"]) == 100000.0
    assert float(seller_line["collected"]) == 40000.0, seller_line
    print(f"отчёт продавцов: {seller_line['username']} — 1 заказ, 100000 ₽, получено 40000 — ок")

    # ======================================================================
    # Доступ и изоляция
    # ======================================================================
    assert c.get("/reports/sellers", headers=hdr(stok, shop1)).status_code == 403  # менеджер не владелец
    tok2 = c.post("/auth/register-shop", json=REG("Ритуал-2", "owner2")).json()["access_token"]
    assert c.get("/reports/sellers", headers=hdr(tok2)).json()["total_orders"] == 0
    print("доступ (только владелец) + изоляция магазинов — ок")

print("\n✅ Все проверки (ограда без ФИО, статистика продавцов) пройдены.")
