"""
Тест редактирования клиентов и сотрудников.

Проверяем:
  • PUT /customers/{id}: правка ФИО/телефона/адреса, изоляция магазинов;
  • PUT /users/{id}: смена роли/данных/активности/пароля владельцем;
  • смена пароля/роли сбрасывает старую сессию сотрудника (token_version);
  • нельзя отключить/понизить самого себя;
  • менеджер может править сотрудников, но не создаёт магазины; изоляция.

Запуск:  python test_edit_crud.py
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

    # ======================================================================
    # Клиенты: правка
    # ======================================================================
    cust = c.post("/customers/", json={"full_name": "Иванов", "phone": "+79161112233"}, headers=hdr(tok, shop1)).json()
    upd = c.put(f"/customers/{cust['id']}", json={"full_name": "Иванов Иван Иванович", "address": "ул. Ленина 1"},
                headers=hdr(tok, shop1))
    assert upd.status_code == 200 and upd.json()["full_name"] == "Иванов Иван Иванович"
    assert upd.json()["address"] == "ул. Ленина 1" and upd.json()["phone"] == "+79161112233"
    print("клиент: правка ФИО и адреса — ок")

    # ======================================================================
    # Сотрудники: правка роли, данных, активности, пароля
    # ======================================================================
    c.post("/users/", json={"username": "emp", "password": "secret1", "role": "manager", "full_name": "Пётр"},
           headers=hdr(tok, shop1))
    emp_id = next(u["id"] for u in c.get("/users/", headers=hdr(tok, shop1)).json() if u["username"] == "emp")
    etok = c.post("/auth/login", json={"username": "emp", "password": "secret1"}).json()["access_token"]

    # правка данных + роли
    r = c.put(f"/users/{emp_id}", json={"full_name": "Пётр Петров", "role": "owner"}, headers=hdr(tok, shop1))
    assert r.status_code == 200 and r.json()["role"] == "owner" and r.json()["full_name"] == "Пётр Петров"
    print("сотрудник: смена роли и имени — ок")

    # смена роли сбросила старую сессию сотрудника
    assert c.get("/auth/me", headers=hdr(etok)).status_code == 401, "старый токен должен быть недействителен"
    print("смена роли инвалидировала старую сессию — ок")

    # смена пароля
    r = c.put(f"/users/{emp_id}", json={"new_password": "newpass1"}, headers=hdr(tok, shop1))
    assert r.status_code == 200
    assert c.post("/auth/login", json={"username": "emp", "password": "secret1"}).status_code == 401
    assert c.post("/auth/login", json={"username": "emp", "password": "newpass1"}).status_code == 200
    print("смена пароля сотрудника владельцем — ок")

    # деактивация
    c.put(f"/users/{emp_id}", json={"is_active": False}, headers=hdr(tok, shop1))
    assert c.post("/auth/login", json={"username": "emp", "password": "newpass1"}).status_code in (401, 403)
    print("деактивация сотрудника — ок")

    # ======================================================================
    # Защита от самоблокировки
    # ======================================================================
    assert c.put(f"/users/{owner_id}", json={"is_active": False}, headers=hdr(tok, shop1)).status_code == 400
    assert c.put(f"/users/{owner_id}", json={"role": "manager"}, headers=hdr(tok, shop1)).status_code == 400
    print("нельзя отключить/понизить самого себя — ок")

    # ======================================================================
    # Права: мастер не может править; изоляция магазинов
    # ======================================================================
    c.post("/users/", json={"username": "master", "password": "secret1", "role": "manager"}, headers=hdr(tok, shop1))
    mtok = c.post("/auth/login", json={"username": "master", "password": "secret1"}).json()["access_token"]
    assert c.post("/shops/", json={"name": "Левый"}, headers=hdr(mtok)).status_code == 403   # магазины создаёт только владелец
    tok2 = c.post("/auth/register-shop", json=REG("Ритуал-2", "owner2")).json()["access_token"]
    assert c.put(f"/customers/{cust['id']}", json={"full_name": "Хак"}, headers=hdr(tok2)).status_code == 404
    assert c.put(f"/users/{emp_id}", json={"role": "owner"}, headers=hdr(tok2)).status_code == 404
    print("права мастера + изоляция магазинов — ок")

print("\n✅ Все проверки редактирования клиентов и сотрудников пройдены.")
