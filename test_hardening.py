import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ["LOGIN_MAX_FAILURES"] = "3"      # ускоряем тест
os.environ["LOGIN_WINDOW_SECONDS"] = "900"

from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
import main
from main import app
from database import SessionLocal
from models import Customer, Order

def auth(t): return {"Authorization": f"Bearer {t}"}

with TestClient(app) as c:
    tok = c.post("/auth/register-shop", json={"shop_name":"РЛ Тест","username":"owner","password":"secret1","full_name":"О","email":"o@e.com","phone":"+7","city":"Уфа"}).json()["access_token"]

    # --- 1. Тайминг-хэш: вход несуществующим логином => 401, НЕ 500 ---
    r = c.post("/auth/login", json={"username":"nosuchuser","password":"whatever"})
    print("несуществующий логин ->", r.status_code, "(ожидаем 401, не 500)")
    assert r.status_code == 401

    # --- 2. Rate-limiting: 3 провала на (IP, login), 4-й => 429 ---
    for i in range(3):
        rr = c.post("/auth/login", json={"username":"owner","password":"wrong"})
        assert rr.status_code == 401, f"попытка {i}: {rr.status_code}"
    rr = c.post("/auth/login", json={"username":"owner","password":"wrong"})
    print("4-я неудачная попытка ->", rr.status_code, "| Retry-After:", rr.headers.get("Retry-After"))
    assert rr.status_code == 429
    assert rr.headers.get("Retry-After") is not None

    # даже ПРАВИЛЬНЫЙ пароль сейчас заблокирован (ключ в локауте)
    rr = c.post("/auth/login", json={"username":"owner","password":"secret1"})
    print("верный пароль во время локаута ->", rr.status_code, "(ожидаем 429)")
    assert rr.status_code == 429

    # другой пользователь с того же IP не затронут (ключ = IP+username)
    rr = c.post("/auth/login", json={"username":"another","password":"x"})
    print("другой логин с того же IP ->", rr.status_code, "(ожидаем 401, не 429)")
    assert rr.status_code == 401

    # сброс счётчика => успешный вход снова проходит
    main.login_rate_limiter.reset(("testclient","owner"))
    rr = c.post("/auth/login", json={"username":"owner","password":"secret1"})
    print("после reset верный пароль ->", rr.status_code, "(ожидаем 200)")
    assert rr.status_code == 200

    # --- 3. Каскад: удаление клиента с заказами БЛОКИРУЕТСЯ (RESTRICT) ---
    cid = c.post("/customers/", json={"full_name":"Тест К","phone":"+700"}, headers=auth(tok)).json()["id"]
    c.post("/orders/", json={"order_number":"ORD-1","customer_id":cid,"deceased_name":"Х"}, headers=auth(tok))

    blocked = False
    db = SessionLocal()
    try:
        cust = db.get(Customer, cid)
        db.delete(cust)
        db.commit()
    except IntegrityError:
        blocked = True
        db.rollback()
    finally:
        db.close()
    print("удаление клиента с заказами заблокировано:", blocked, "(ожидаем True)")
    assert blocked, "RESTRICT не сработал — клиент с заказами удалился (утечка каскада)"

print("\n✅ Все проверки харденинга пройдены.")
