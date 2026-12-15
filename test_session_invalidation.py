"""
Тест инвалидации сессий (token_version).

Проверяем:
  • сброс пароля обрывает старые сессии: JWT, выданный до сброса, перестаёт
    работать (401), а вход новым паролем даёт рабочий токен;
  • «выйти на всех устройствах» (/auth/logout-all) инвалидирует текущий токен;
  • обычный свежий токен работает.

Токен сброса достаём из перехваченного письма (в ответ API он не приходит).

Запуск:  python test_session_invalidation.py
"""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"

from fastapi.testclient import TestClient
import main
from main import app

SENT = {"reset": None}
main.send_verification_email = lambda to, token: None
main.send_password_reset_email = lambda to, token: SENT.__setitem__("reset", token)


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}


with TestClient(app) as c:
    r = c.post("/auth/register-shop", json={
        "shop_name": "Офис", "username": "owner", "password": "oldpass1",
        "full_name": "Т", "email": "o@e.com", "phone": "+7", "city": "Уфа",
    })
    assert r.status_code == 201, r.text

    # Токен, выданный ДО сброса пароля.
    tok_old = c.post("/auth/login", json={"username": "owner", "password": "oldpass1"}).json()["access_token"]
    assert c.get("/auth/me", headers=auth(tok_old)).status_code == 200
    print("старый токен до сброса: /auth/me = 200 (ок)")

    # Сброс пароля.
    c.post("/auth/request-password-reset", json={"login": "owner"})
    c.post("/auth/reset-password", json={"token": SENT["reset"], "new_password": "newpass1"})

    # Старый токен теперь недействителен.
    after = c.get("/auth/me", headers=auth(tok_old))
    print("старый токен после сброса: /auth/me =", after.status_code, "(ожидаем 401)")
    assert after.status_code == 401, "СТАРАЯ СЕССИЯ НЕ ИНВАЛИДИРОВАНА ПОСЛЕ СБРОСА"

    # Вход новым паролем даёт рабочий токен.
    tok_new = c.post("/auth/login", json={"username": "owner", "password": "newpass1"}).json()["access_token"]
    assert c.get("/auth/me", headers=auth(tok_new)).status_code == 200
    print("новый вход после сброса: /auth/me = 200 (ок)")

    # === logout-all ===
    tok_a = c.post("/auth/login", json={"username": "owner", "password": "newpass1"}).json()["access_token"]
    assert c.get("/auth/me", headers=auth(tok_a)).status_code == 200
    out = c.post("/auth/logout-all", headers=auth(tok_a))
    assert out.status_code == 200, out.text
    reuse = c.get("/auth/me", headers=auth(tok_a))
    print("токен после logout-all: /auth/me =", reuse.status_code, "(ожидаем 401)")
    assert reuse.status_code == 401, "logout-all НЕ ИНВАЛИДИРОВАЛ СЕССИЮ"
    # После повторного входа снова всё работает.
    tok_b = c.post("/auth/login", json={"username": "owner", "password": "newpass1"}).json()["access_token"]
    assert c.get("/auth/me", headers=auth(tok_b)).status_code == 200
    print("повторный вход после logout-all: /auth/me = 200 (ок)")

print("\n✅ Все проверки инвалидации сессий пройдены.")
