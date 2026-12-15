"""Тест мультимагазинной логики: организация, переключение, изоляция, реквизиты."""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"

from fastapi.testclient import TestClient
from main import app

def hdr(tok, shop=None):
    h = {"Authorization": f"Bearer {tok}"}
    if shop is not None: h["X-Shop-Id"] = str(shop)
    return h

with TestClient(app) as c:
    # 1. Регистрация: создаётся организация + первый магазин + владелец
    r = c.post("/auth/register-shop", json={
        "shop_name":"Офис Центральный","username":"owner","password":"secret1",
        "full_name":"Округин Даниил Алексеевич","email":"o@e.com","phone":"+7","city":"Уфа",
    })
    assert r.status_code == 201, r.text
    tok = r.json()["access_token"]; org_id = r.json()["org_id"]; shop1 = r.json()["shop_id"]
    print("организация:", org_id, "| первый магазин:", shop1)

    # 2. Владелец добавляет ещё 2 магазина
    shop2 = c.post("/shops/", json={"name":"Офис на Ленина","city":"Уфа"}, headers=hdr(tok)).json()["id"]
    shop3 = c.post("/shops/", json={"name":"Офис Северный","city":"Стерлитамак"}, headers=hdr(tok)).json()["id"]
    shops = c.get("/shops/", headers=hdr(tok)).json()
    print("магазинов у владельца:", len(shops), "->", [s["name"] for s in shops])
    assert len(shops) == 3

    # 3. Изоляция: заказ в магазине 2 не виден в магазине 3
    cust2 = c.post("/customers/", json={"full_name":"Клиент2","phone":"+7"}, headers=hdr(tok, shop2)).json()["id"]
    c.post("/orders/", json={"order_number":"Ц-1","customer_id":cust2,"deceased_name":"X",
                             "items":[{"name":"Памятник","quantity":1,"unit_price":50000}]}, headers=hdr(tok, shop2))
    o2 = c.get("/orders/", headers=hdr(tok, shop2)).json()
    o3 = c.get("/orders/", headers=hdr(tok, shop3)).json()
    print("заказов в магазине2:", len(o2), "| в магазине3:", len(o3))
    assert len(o2) == 1 and len(o3) == 0, "ИЗОЛЯЦИЯ МЕЖДУ МАГАЗИНАМИ НАРУШЕНА"

    # 4. Реквизиты магазина (для БО-13) редактируются и сохраняются
    c.put(f"/shops/{shop2}", json={"legal_name":"ИП Округин Даниил Алексеевич","inn":"664605227288","ogrnip":"324028000087134"}, headers=hdr(tok))
    s2 = [s for s in c.get("/shops/", headers=hdr(tok)).json() if s["id"]==shop2][0]
    print("реквизиты магазина2:", s2["legal_name"], "| ИНН:", s2["inn"])
    assert s2["inn"] == "664605227288"

    # 5. Владелец заводит менеджера в магазин 2 (через X-Shop-Id)
    c.post("/users/", json={"username":"mgr2","password":"secret1","role":"manager"}, headers=hdr(tok, shop2))
    mtok = c.post("/auth/login", json={"username":"mgr2","password":"secret1"}).json()["access_token"]

    # 6. Менеджер заперт в своём магазине: даже с X-Shop-Id чужого магазина видит только свой
    mo_own = c.get("/orders/", headers=hdr(mtok)).json()
    mo_try3 = c.get("/orders/", headers=hdr(mtok, shop3)).json()  # пытается влезть в магазин3
    print("менеджер видит заказов (свой):", len(mo_own), "| при попытке чужого магазина:", len(mo_try3))
    assert len(mo_own) == 1 and len(mo_try3) == 1, "СОТРУДНИК СМОГ ПЕРЕКЛЮЧИТЬ МАГАЗИН"
    # менеджер видит в /shops/ только свой магазин
    assert len(c.get("/shops/", headers=hdr(mtok)).json()) == 1

    # 7. Владелец не может лезть в чужую организацию
    r2 = c.post("/auth/register-shop", json={"shop_name":"Другой","username":"owner2","password":"secret1",
                                             "full_name":"Другой Владелец","email":"d@e.com","phone":"+7","city":"Казань"})
    other_shop = r2.json()["shop_id"]
    forbidden = c.get("/orders/", headers=hdr(tok, other_shop))
    print("владелец1 -> чужой магазин:", forbidden.status_code, "(ожидаем 403)")
    assert forbidden.status_code == 403, "ВЛАДЕЛЕЦ ВЛЕЗ В ЧУЖУЮ ОРГАНИЗАЦИЮ"

print("\n✅ Все проверки мультимагазинной логики пройдены.")
