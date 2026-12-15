"""
auth.py — авторизация: хэширование паролей, выпуск и проверка JWT-токенов,
FastAPI-зависимости для получения текущего пользователя и проверки ролей.

Переменные окружения:
    JWT_SECRET_KEY     — секрет для подписи токенов (обязательно сменить в production!)
    JWT_EXPIRE_MINUTES — время жизни токена в минутах (по умолчанию 8 часов)
"""

import hashlib
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import User, UserRole

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

# ВАЖНО: в production задайте через переменную окружения свой случайный секрет,
# например: openssl rand -hex 32
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-only-insecure-secret-change-me")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "480"))  # 8 часов

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Предвычисленный ВАЛИДНЫЙ bcrypt-хэш случайной строки. Используется в
# authenticate_user, чтобы при несуществующем логине всё равно выполнить
# реальную проверку хэша и не выдать время ответа (защита от тайминг-атак).
# Раньше здесь был placeholder "$2b$12$" + "x"*53 — невалидный хэш, на котором
# passlib падал с исключением, т.е. защита фактически не работала.
_DUMMY_PASSWORD_HASH = pwd_context.hash("timing-attack-mitigation-dummy-value")

# Указываем FastAPI, откуда брать токен (заголовок Authorization: Bearer <token>).
# tokenUrl используется только для автогенерации формы логина в Swagger.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


# ---------------------------------------------------------------------------
# Пароли
# ---------------------------------------------------------------------------

def hash_password(plain_password: str) -> str:
    """Хэширует пароль перед сохранением в БД. Никогда не храните пароль в открытом виде."""
    return pwd_context.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Сравнивает введённый пароль с хэшем из БД."""
    return pwd_context.verify(plain_password, password_hash)


# ---------------------------------------------------------------------------
# Одноразовые токены (подтверждение email / сброс пароля)
# ---------------------------------------------------------------------------

# Сроки жизни ссылок. Совпадают с текстом писем в email_utils (48 ч / 2 ч).
VERIFY_TOKEN_TTL_HOURS = int(os.getenv("VERIFY_TOKEN_TTL_HOURS", "48"))
RESET_TOKEN_TTL_HOURS = int(os.getenv("RESET_TOKEN_TTL_HOURS", "2"))


def generate_token() -> str:
    """Криптостойкий URL-безопасный токен для ссылки в письме."""
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    """
    SHA-256-хэш токена для хранения в БД. Токен одноразовый и короткоживущий,
    поэтому быстрый хэш здесь достаточен (в отличие от паролей — там bcrypt).
    Главное — не хранить в БД сам токен в открытом виде.
    """
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# JWT-токены
# ---------------------------------------------------------------------------

def create_access_token(user: User) -> str:
    """
    Создаёт подписанный JWT-токен для пользователя.

    В payload зашиты user_id, shop_id и role — это то, что сервер будет
    доверять на каждом следующем запросе вместо приёма shop_id от клиента.
    """
    expire = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    payload = {
        "sub": str(user.id),
        "shop_id": user.shop_id,
        "org_id": user.org_id,
        "role": user.role.value,
        "tv": user.token_version,
        "exp": expire,
    }
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Расшифровывает и проверяет подпись токена. Бросает JWTError при невалидном токене."""
    return jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    """
    Проверяет логин и пароль, не привязываясь к конкретному магазину —
    username уникален в пределах магазина (см. UniqueConstraint в models.py),
    но может повторяться в разных магазинах, поэтому ищем среди всех активных.

    Возвращает User при успехе или None при неверных учётных данных
    (намеренно не различаем «нет такого юзера» и «неверный пароль» — это
    защищает от перебора существующих логинов).
    """
    user = db.execute(
        select(User).where(User.username == username, User.is_active == True)  # noqa: E712
    ).scalars().first()
    if user is None:
        # Выполняем фиктивную проверку по ВАЛИДНОМУ хэшу, чтобы время ответа
        # не отличалось в зависимости от существования пользователя.
        verify_password("dummy-password-for-timing", _DUMMY_PASSWORD_HASH)
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


# ---------------------------------------------------------------------------
# FastAPI-зависимости
# ---------------------------------------------------------------------------

class CurrentUser:
    """Лёгкий контейнер с данными авторизованного пользователя из токена."""
    def __init__(self, user_id: int, shop_id: int, role: UserRole, org_id: Optional[int] = None):
        self.user_id = user_id
        self.shop_id = shop_id
        self.role = role
        self.org_id = org_id


def get_current_user(
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> CurrentUser:
    """
    Основная зависимость авторизации.

    Использование в роуте:
        def my_route(current_user: CurrentUser = Depends(get_current_user)):
            # current_user.shop_id — берётся из токена, а не из query-параметра.

    Это закрывает главную дыру мультитенантности: раньше shop_id передавался
    клиентом и ему нужно было доверять; теперь он криптографически подписан
    на сервере в момент логина и не может быть подделан.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Не удалось подтвердить учётные данные.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if token is None:
        raise credentials_exception

    try:
        payload = decode_access_token(token)
        user_id = int(payload.get("sub"))
    except (JWTError, ValueError, TypeError):
        raise credentials_exception

    # Проверяем, что пользователь всё ещё существует и активен —
    # это позволяет мгновенно отозвать доступ, отключив учётку.
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None or not user.is_active:
        raise credentials_exception

    # Версия токена: если пароль сбрасывали или пользователь «вышел на всех
    # устройствах», token_version в БД увеличивается, и все ранее выданные JWT
    # (с прежним tv) перестают действовать. Отсутствие claim (старые токены до
    # ввода механизма) трактуем как 0 — чтобы не разлогинивать всех при деплое.
    if payload.get("tv", 0) != user.token_version:
        raise credentials_exception

    # shop_id и role берём из актуальной записи БД, а НЕ из payload токена:
    # если владелец сменил роль сотрудника или перевёл его в другой магазин,
    # это применится немедленно, не дожидаясь истечения старого токена.
    return CurrentUser(user_id=user.id, shop_id=user.shop_id, role=user.role, org_id=user.org_id)


def require_roles(*allowed_roles: UserRole):
    """
    Фабрика зависимостей для ограничения доступа по ролям.

    Использование:
        @app.delete(...)
        def delete_something(current_user: CurrentUser = Depends(require_roles(UserRole.owner))):
            ...

    Менеджер не сможет удалить заказ, если разрешено только владельцу,
    мастер не увидит финансовый отчёт и т.д.
    """
    def checker(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Недостаточно прав. Требуется одна из ролей: {', '.join(r.value for r in allowed_roles)}.",
            )
        return current_user
    return checker


# ---------------------------------------------------------------------------
# Rate-limiting входа
# ---------------------------------------------------------------------------

LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "900"))  # 15 минут


class LoginRateLimiter:
    """
    In-memory ограничитель попыток входа по ключу (IP, username).

    Хранит времена НЕУДАЧНЫХ попыток в скользящем окне; при превышении лимита
    временно блокирует ключ. Успешный вход сбрасывает счётчик.

    Ключ — пара (IP, username), а не только IP: иначе целый офис за одним
    NAT-адресом можно случайно заблокировать, если один сотрудник ошибётся
    паролем. При этом перебор одного логина с одного адреса всё равно ловится.

    Ограничение: состояние живёт в памяти процесса — не переживает рестарт и
    не делится между воркерами uvicorn. Для многопроцессной/облачной установки
    вынести в Redis. Для текущего однопроцессного запуска на Windows достаточно.
    """

    def __init__(self, max_failures: int, window_seconds: int):
        self.max_failures = max_failures
        self.window = window_seconds
        self._fails: dict[tuple, deque] = defaultdict(deque)
        self._lock = Lock()

    def _prune(self, dq: deque, now: float) -> None:
        while dq and now - dq[0] > self.window:
            dq.popleft()

    def seconds_until_unblocked(self, key: tuple) -> Optional[int]:
        """None — можно пробовать; иначе секунды до разблокировки."""
        now = time.monotonic()
        with self._lock:
            dq = self._fails[key]
            self._prune(dq, now)
            if len(dq) >= self.max_failures:
                return max(int(self.window - (now - dq[0])) + 1, 1)
        return None

    def record_failure(self, key: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            self._fails[key].append(now)

    def reset(self, key: tuple) -> None:
        with self._lock:
            self._fails.pop(key, None)


login_rate_limiter = LoginRateLimiter(LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS)
