"""
Тест дашборда владельца (GET /dashboard/summary):
  • корректность агрегатов (выручка / получено / долг / статусы);
  • инвариант revenue == collected + outstanding (итог и по каждому магазину);
  • ролевой доступ (только владелец, сотруднику — 403);
  • изоляция между организациями (чужие заказы не попадают в сводку);
  • фильтр по периоду (created_at), обе границы включительны, невалидный период → 422.

Запуск:  python test_dashboard.py
"""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"

from datetime import date, timedelta
from fastapi.testclient import TestClient
from main import app


def hdr(tok, shop=None):
    h = {"Authorization": f"Bearer {tok}"}
    if shop is not None:
        h["X-Shop-Id"] = str(shop)
    return h


def money(v):
    """Decimal в JSON может прийти строкой или числом — приводим к float."""
    return float(v)


with TestClient(app) as c:
    # --- Организация 1: владелец + 3 магазина ------------------------------
    r = c.post("/auth/register-shop", json={
        "shop_name": "Офис Центральный", "username": "owner", "password": "secret1",
        "full_name": "Округин Даниил Алексеевич", "email": "o@e.com", "phone": "+7", "city": "Уфа",
    })
    assert r.status_code == 201, r.text
    tok = r.json()["access_token"]
    shop1 = r.json()["shop_id"]
    shop2 = c.post("/shops/", json={"name": "Офис на Ленина", "city": "Уфа"}, headers=hdr(tok)).json()["id"]
    shop3 = c.post("/shops/", json={"name": "Офис Северный", "city": "Стерлитамак"}, headers=hdr(tok)).json()["id"]

    # --- Заказы ------------------------------------------------------------
    # shop1 / O1: стоимость 100 000, аванс 40 000, НЕ оплачен, статус new
    cust1 = c.post("/customers/", json={"full_name": "Клиент1", "phone": "+7"}, headers=hdr(tok, shop1)).json()["id"]
    c.post("/orders/", json={
        "order_number": "Ц-1", "customer_id": cust1, "deceased_name": "A",
        "advance_payment": 40000, "is_paid": False, "status": "new",
        "items": [{"name": "Памятник", "quantity": 1, "unit_price": 100000}],
    }, headers=hdr(tok, shop1))

    # shop1 / O2: стоимость 50 000, аванс 20 000, ОПЛАЧЕН (is_paid) → получено = вся сумма
    c.post("/orders/", json={
        "order_number": "Ц-2", "customer_id": cust1, "deceased_name": "B",
        "advance_payment": 20000, "is_paid": True, "status": "completed",
        "items": [{"name": "Гравировка", "quantity": 1, "unit_price": 50000}],
    }, headers=hdr(tok, shop1))

    # shop2 / O3: стоимость 30 000, аванс 0, НЕ оплачен, статус ready
    cust2 = c.post("/customers/", json={"full_name": "Клиент2", "phone": "+7"}, headers=hdr(tok, shop2)).json()["id"]
    c.post("/orders/", json={
        "order_number": "Л-1", "customer_id": cust2, "deceased_name": "C",
        "status": "new",
        "items": [{"name": "Ограда", "quantity": 1, "unit_price": 30000}],
    }, headers=hdr(tok, shop2))

    # shop3 — без заказов (должен попасть в сводку с нулями).


    # === 1. Сводка без фильтра =============================================
    d = c.get("/dashboard/summary", headers=hdr(tok)).json()
    T = d["totals"]
    print("итог: магазинов", T["shops_count"], "| заказов", T["orders_count"],
          "| выручка", money(T["revenue"]), "| получено", money(T["collected"]), "| долг", money(T["outstanding"]))

    assert T["shops_count"] == 3
    assert T["orders_count"] == 3
    assert money(T["revenue"]) == 180000        # 100k + 50k + 30k
    assert money(T["collected"]) == 90000       # 40k + 50k(оплачен целиком) + 0
    assert money(T["outstanding"]) == 90000     # 60k + 0 + 30k
    # Инвариант: выручка = получено + долг
    assert money(T["revenue"]) == money(T["collected"]) + money(T["outstanding"])
    assert T["by_status"]["new"] == 2 and T["by_status"]["completed"] == 1

    # Разрез по магазинам
    by_id = {s["shop_id"]: s for s in d["shops"]}
    assert money(by_id[shop1]["revenue"]) == 150000 and by_id[shop1]["orders_count"] == 2
    assert money(by_id[shop1]["outstanding"]) == 60000
    assert money(by_id[shop2]["revenue"]) == 30000 and money(by_id[shop2]["outstanding"]) == 30000
    assert by_id[shop3]["orders_count"] == 0 and money(by_id[shop3]["revenue"]) == 0
    # Инвариант по каждому магазину
    for s in d["shops"]:
        assert money(s["revenue"]) == money(s["collected"]) + money(s["outstanding"]), s
    print("агрегаты и инвариант — ок")

    # === 2. Ролевой доступ: сотрудник получает 403 ========================
    c.post("/users/", json={"username": "mgr1", "password": "secret1", "role": "manager"}, headers=hdr(tok, shop1))
    mtok = c.post("/auth/login", json={"username": "mgr1", "password": "secret1"}).json()["access_token"]
    forbidden = c.get("/dashboard/summary", headers=hdr(mtok))
    print("менеджер -> /dashboard/summary:", forbidden.status_code, "(ожидаем 403)")
    assert forbidden.status_code == 403, "СОТРУДНИК ПОЛУЧИЛ ДОСТУП К ФИНАНСОВОМУ ДАШБОРДУ"

    # === 3. Изоляция организаций ==========================================
    r2 = c.post("/auth/register-shop", json={
        "shop_name": "Чужой", "username": "owner2", "password": "secret1",
        "full_name": "Другой Владелец", "email": "d@e.com", "phone": "+7", "city": "Казань",
    })
    tok2 = r2.json()["access_token"]
    cshop = r2.json()["shop_id"]
    cust_x = c.post("/customers/", json={"full_name": "Чужой клиент", "phone": "+7"}, headers=hdr(tok2)).json()["id"]
    c.post("/orders/", json={"order_number": "X-1", "customer_id": cust_x, "deceased_name": "Z",
                             "items": [{"name": "Памятник", "quantity": 1, "unit_price": 999999}]}, headers=hdr(tok2))
    d_again = c.get("/dashboard/summary", headers=hdr(tok)).json()
    print("после появления чужой орг. выручка владельца1:", money(d_again["totals"]["revenue"]))
    assert d_again["totals"]["shops_count"] == 3
    assert money(d_again["totals"]["revenue"]) == 180000, "ЧУЖИЕ ЗАКАЗЫ ПОПАЛИ В СВОДКУ"

    # === 4. Фильтр по периоду =============================================
    today = date.today()
    wide = c.get("/dashboard/summary",
                 params={"date_from": str(today - timedelta(days=30)), "date_to": str(today + timedelta(days=1))},
                 headers=hdr(tok)).json()
    assert wide["totals"]["orders_count"] == 3, "широкое окно потеряло заказы"

    past = c.get("/dashboard/summary",
                 params={"date_from": str(today - timedelta(days=30)), "date_to": str(today - timedelta(days=5))},
                 headers=hdr(tok)).json()
    assert past["totals"]["orders_count"] == 0, "период в прошлом не должен содержать сегодняшних заказов"

    future = c.get("/dashboard/summary",
                   params={"date_from": str(today + timedelta(days=5))},
                   headers=hdr(tok)).json()
    assert future["totals"]["orders_count"] == 0, "будущий период не должен содержать заказов"

    bad = c.get("/dashboard/summary",
                params={"date_from": str(today), "date_to": str(today - timedelta(days=3))},
                headers=hdr(tok))
    print("невалидный период (from>to):", bad.status_code, "(ожидаем 422)")
    assert bad.status_code == 422
    print("период — ок")

print("\n✅ Все проверки дашборда пройдены.")
