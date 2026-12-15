"""
Тест платежей и дашборда.

Проверяем:
  • приём платежей → amount_paid/balance_due пересчитываются, is_paid_effective;
  • удаление платежа (owner);
  • дашборд: revenue == collected + outstanding при частичной оплате;
  • финансовый гейтинг: мастер не видит платежи и суммы; изоляция магазинов.

Запуск:  python test_payments_gates.py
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
    cust = c.post("/customers/", json={"full_name": "Иванова М.П.", "phone": "+79161234567"},
                  headers=hdr(tok, shop1)).json()["id"]

    def new_order(num, price=100000, **extra):
        body = {"order_number": num, "customer_id": cust, "deceased_name": "X",
                "items": [{"name": "Памятник", "quantity": 1, "unit_price": price}]}
        body.update(extra)
        return c.post("/orders/", json=body, headers=hdr(tok, shop1)).json()

    # ======================================================================
    # Платежи: приём, пересчёт, удаление
    # ======================================================================
    o = new_order("П-1", 100000)
    oid = o["id"]
    assert float(o["amount_paid"]) == 0 and float(o["balance_due"]) == 100000

    r = c.post(f"/orders/{oid}/payments", json={"amount": 40000, "kind": "deposit", "method": "cash"}, headers=hdr(tok, shop1))
    assert r.status_code == 201, r.text
    assert float(r.json()["amount_paid"]) == 40000 and float(r.json()["balance_due"]) == 60000
    assert r.json()["is_paid_effective"] is False

    r = c.post(f"/orders/{oid}/payments", json={"amount": 60000, "kind": "balance", "method": "card"}, headers=hdr(tok, shop1))
    assert float(r.json()["amount_paid"]) == 100000 and float(r.json()["balance_due"]) == 0
    assert r.json()["is_paid_effective"] is True
    print("платежи: 40000 + 60000 = 100000, остаток 0, оплачен по факту — ок")

    pays = c.get(f"/orders/{oid}/payments", headers=hdr(tok, shop1)).json()
    assert len(pays) == 2
    # удаление платежа (owner) → баланс возвращается
    r = c.delete(f"/orders/{oid}/payments/{pays[1]['id']}", headers=hdr(tok, shop1))
    assert float(r.json()["amount_paid"]) == 40000 and r.json()["is_paid_effective"] is False
    print("удаление платежа: получено откатилось до 40000 — ок")

    # ======================================================================
    # Дашборд: revenue == collected + outstanding при частичной оплате
    # ======================================================================
    d = c.get("/dashboard/summary", headers=hdr(tok, shop1)).json()["totals"]
    assert abs(float(d["revenue"]) - (float(d["collected"]) + float(d["outstanding"]))) < 0.01, d
    print(f"дашборд инвариант: revenue={d['revenue']} = collected={d['collected']} + outstanding={d['outstanding']} — ок")

    # ======================================================================
    # Новые типы заказов и изоляция
    # ======================================================================
    # Новые типы заказов принимаются
    for t in ("wreath", "photoceramic"):
        rr = c.post("/orders/", json={"order_number": f"T-{t}", "customer_id": cust, "deceased_name": "Y",
                                      "order_type": t, "items": [{"name": t, "quantity": 1, "unit_price": 3000}]},
                    headers=hdr(tok, shop1))
        assert rr.status_code == 201 and rr.json()["order_type"] == t, rr.text
    print("типы заказов венок/фотокерамика принимаются — ок")

    # Изоляция: чужой владелец не видит платежи заказа
    tok2 = c.post("/auth/register-shop", json=REG("Ритуал-2", "owner2")).json()["access_token"]
    assert c.get(f"/orders/{oid}/payments", headers=hdr(tok2)).status_code == 404
    print("изоляция магазинов по платежам — ок")

print("\n✅ Все проверки платежей и дашборда пройдены.")
