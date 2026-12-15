"""
Тест восстановления пароля и подтверждения email.

Токен отправляется ТОЛЬКО письмом, поэтому в тесте мы перехватываем функции
отправки писем и достаём токен оттуда (как реальный пользователь достал бы его
из почты) — из ответа API токен не приходит принципиально.

Проверяем:
  • подтверждение email (флаг email_verified, одноразовость токена);
  • сброс пароля по username и по email (старый пароль не работает, новый — да);
  • одноразовость и аннулирование прошлых токенов сброса;
  • БЕЗОПАСНОСТЬ: ответ API не содержит токена; для несуществующего логина
    письмо вообще не отправляется, а ответ нейтральный (без утечки факта аккаунта);
  • истёкший токен отклоняется.

Запуск:  python test_auth_recovery.py
"""
import os, tempfile
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
os.environ["JWT_SECRET_KEY"] = "test-secret"

from datetime import datetime, timedelta
from fastapi.testclient import TestClient

import main
from main import app
from database import SessionLocal
from models import AuthToken
from auth import hash_token

# --- Перехват отправки писем: складываем токены сюда (эмулируем почту) ---
SENT = {"verify": None, "reset": None}
main.send_verification_email = lambda to, token: SENT.__setitem__("verify", token)
main.send_password_reset_email = lambda to, token: SENT.__setitem__("reset", token)


def reg(c, shop, user, pwd, email):
    return c.post("/auth/register-shop", json={
        "shop_name": shop, "username": user, "password": pwd,
        "full_name": "Тест Тестович", "email": email, "phone": "+7", "city": "Уфа",
    })


with TestClient(app) as c:
    r = reg(c, "Офис", "owner", "oldpass1", "owner@example.com")
    assert r.status_code == 201, r.text
    tok = r.json()["access_token"]
    assert SENT["verify"], "при регистрации должно уйти письмо подтверждения"

    # === 1. Подтверждение email ===========================================
    me = c.get("/auth/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert me["email_verified"] is False
    print("email_verified после регистрации:", me["email_verified"])

    vtoken = SENT["verify"]
    ok = c.post("/auth/verify-email", json={"token": vtoken})
    assert ok.status_code == 200, ok.text
    me = c.get("/auth/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert me["email_verified"] is True
    print("email_verified после подтверждения:", me["email_verified"])

    again = c.post("/auth/verify-email", json={"token": vtoken})
    print("повторное использование verify-токена:", again.status_code, "(ожидаем 400)")
    assert again.status_code == 400

    # === 2. БЕЗОПАСНОСТЬ: ответ API не содержит токена =====================
    resp = c.post("/auth/request-password-reset", json={"login": "owner"})
    body = resp.json()
    assert "dev_token" not in body and "token" not in body, f"токен утёк в ответ: {body}"
    assert SENT["reset"], "письмо со сбросом должно быть отправлено"
    print("ответ request-password-reset:", body, "(без токена — ок)")
    rtoken = SENT["reset"]

    # === 3. Сброс пароля по username ======================================
    done = c.post("/auth/reset-password", json={"token": rtoken, "new_password": "newpass1"})
    assert done.status_code == 200, done.text
    assert c.post("/auth/login", json={"username": "owner", "password": "oldpass1"}).status_code == 401
    assert c.post("/auth/login", json={"username": "owner", "password": "newpass1"}).status_code == 200
    print("старый пароль отклонён, новый работает — ок")

    reuse = c.post("/auth/reset-password", json={"token": rtoken, "new_password": "hacker1"})
    print("повторное использование reset-токена:", reuse.status_code, "(ожидаем 400)")
    assert reuse.status_code == 400

    # === 4. Сброс по email + аннулирование прошлых токенов ================
    c.post("/auth/request-password-reset", json={"login": "owner@example.com"})
    first = SENT["reset"]
    c.post("/auth/request-password-reset", json={"login": "owner@example.com"})
    second = SENT["reset"]
    assert first != second
    assert c.post("/auth/reset-password", json={"token": first, "new_password": "zzz11111"}).status_code == 400, \
        "прошлый токен должен аннулироваться новым запросом"
    assert c.post("/auth/reset-password", json={"token": second, "new_password": "finalpass1"}).status_code == 200
    assert c.post("/auth/login", json={"username": "owner", "password": "finalpass1"}).status_code == 200
    print("аннулирование прошлого токена и сброс актуальным — ок")

    # === 5. Несуществующий логин: письмо НЕ уходит, ответ нейтральный ======
    SENT["reset"] = None
    ghost = c.post("/auth/request-password-reset", json={"login": "nobody@nowhere.tld"})
    assert ghost.status_code == 200
    assert "существует" in ghost.json()["detail"]      # тот же нейтральный текст
    assert SENT["reset"] is None, "для несуществующего аккаунта письмо слаться не должно"
    print("несуществующий логин: письмо не отправлено, ответ нейтральный — ок")

    # === 6. Истёкший токен отклоняется ====================================
    c.post("/auth/request-password-reset", json={"login": "owner"})
    exp = SENT["reset"]
    with SessionLocal() as s:
        row = s.query(AuthToken).filter(AuthToken.token_hash == hash_token(exp)).one()
        row.expires_at = datetime.utcnow() - timedelta(hours=1)
        s.commit()
    expired = c.post("/auth/reset-password", json={"token": exp, "new_password": "whatever1"})
    print("истёкший reset-токен:", expired.status_code, "(ожидаем 400)")
    assert expired.status_code == 400

print("\n✅ Все проверки восстановления пароля и подтверждения email пройдены.")
