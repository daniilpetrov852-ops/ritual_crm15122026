"""Тест фичи order_items: вычисляемый total_price, валидация, ролевой гейт цен."""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"

from fastapi.testclient import TestClient
from main import app

def auth(t): return {"Authorization": f"Bearer {t}"}

with TestClient(app) as c:
    tok = c.post("/auth/register-shop", json={"shop_name":"ОП Тест","username":"owner","password":"secret1","full_name":"О","email":"o@e.com","phone":"+7","city":"Уфа"}).json()["access_token"]
    cid = c.post("/customers/", json={"full_name":"К","phone":"+7"}, headers=auth(tok)).json()["id"]

    # 1. Создание заказа с позициями => total_price = сумма
    r = c.post("/orders/", json={
        "order_number":"ОП-1","customer_id":cid,"deceased_name":"Х","advance_payment":40000,
        "items":[
            {"name":"Памятник гранит","quantity":1,"unit_price":65000},
            {"name":"Гравировка","quantity":1,"unit_price":12000},
            {"name":"Установка","quantity":1,"unit_price":8000},
        ],
    }, headers=auth(tok))
    assert r.status_code == 201, r.text
    o = r.json(); oid = o["id"]
    print("total_price:", o["total_price"], "| позиций:", len(o["items"]), "| balance_due:", o["balance_due"])
    assert float(o["total_price"]) == 85000 and float(o["balance_due"]) == 45000 and len(o["items"]) == 3

    # 2. Количество умножается на цену
    r = c.post("/orders/", json={
        "order_number":"ОП-2","customer_id":cid,"deceased_name":"Y",
        "items":[{"name":"Плитка","quantity":4,"unit_price":2500}],
    }, headers=auth(tok))
    print("4×2500 =", r.json()["total_price"], "| line_total:", r.json()["items"][0]["line_total"])
    assert float(r.json()["total_price"]) == 10000 and float(r.json()["items"][0]["line_total"]) == 10000

    # 3. Аванс больше суммы позиций => 422
    r = c.post("/orders/", json={
        "order_number":"ОП-3","customer_id":cid,"deceased_name":"Z","advance_payment":999999,
        "items":[{"name":"Мелочь","quantity":1,"unit_price":100}],
    }, headers=auth(tok))
    print("аванс > суммы ->", r.status_code, "(ожидаем 422)")
    assert r.status_code == 422

    # 4. Update с items => полная замена, total пересчитывается
    r = c.put(f"/orders/{oid}", json={"items":[{"name":"Только памятник","quantity":1,"unit_price":50000}]}, headers=auth(tok))
    print("после замены позиций total_price:", r.json()["total_price"], "| позиций:", len(r.json()["items"]))
    assert float(r.json()["total_price"]) == 50000 and len(r.json()["items"]) == 1

    # 5. Update без items => позиции не трогаются
    r = c.put(f"/orders/{oid}", json={"deceased_name":"Новое имя"}, headers=auth(tok))
    print("update без items -> позиций осталось:", len(r.json()["items"]), "| имя:", r.json()["deceased_name"])
    assert len(r.json()["items"]) == 1 and r.json()["deceased_name"] == "Новое имя"

print("\n✅ Все проверки order_items пройдены.")
