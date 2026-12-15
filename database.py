"""
database.py — настройка подключения к БД, engine, сессии и DI-зависимость для FastAPI.

Переключение между SQLite (dev) и PostgreSQL (prod) — через переменную окружения:
  DATABASE_URL=postgresql+psycopg2://user:pass@localhost/crm_db

По умолчанию используется SQLite-файл ./crm_dev.db (удобно для локального запуска без Docker).
"""

import os
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

# ---------------------------------------------------------------------------
# URL подключения
# ---------------------------------------------------------------------------

DATABASE_URL: str = os.getenv(
    "DATABASE_URL",
    "sqlite:///./crm_dev.db",  # дефолт для локальной разработки
)

# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

# SQLite требует connect_args={"check_same_thread": False}, т.к. FastAPI
# обслуживает запросы в нескольких потоках/корутинах.
# Для PostgreSQL этот аргумент не передаётся.
_is_sqlite = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if _is_sqlite else {}

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    # pool_pre_ping=True помогает обнаружить «мёртвые» соединения в PostgreSQL.
    pool_pre_ping=True,
    # echo=True — логирует все SQL-запросы (могут содержать данные!).
    # По умолчанию выключено; включить для отладки через SQL_ECHO=true.
    echo=bool(os.getenv("SQL_ECHO", "false").lower() in ("1", "true", "yes")),
)

# Включаем поддержку внешних ключей в SQLite (по умолчанию они отключены).
# PostgreSQL не понимает PRAGMA foreign_keys, поэтому вешаем только для sqlite.
if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

# ---------------------------------------------------------------------------
# SessionLocal
# ---------------------------------------------------------------------------

SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,   # транзакции управляются явно (commit / rollback)
    autoflush=False,    # flush только перед commit — меньше неожиданных запросов
    expire_on_commit=False,  # объекты доступны после commit без повторного запроса
)

# ---------------------------------------------------------------------------
# Автоматическое создание таблиц при старте (только dev/test!)
# В production используйте Alembic-миграции вместо этого вызова.
# ---------------------------------------------------------------------------

def init_db() -> None:
    """Создаёт все таблицы, описанные в Base.metadata, если они ещё не существуют."""
    from models import Base  # импорт здесь, чтобы избежать циклических зависимостей
    Base.metadata.create_all(bind=engine)
    _upgrade_existing_schema()


def _upgrade_existing_schema() -> None:
    """
    Лёгкая «доводка» уже существующей БД (dev, AUTO_CREATE_TABLES=true):
      • добавляет новые колонки orders.order_type_note / orders.source_note;
      • переводит старые статусы (design/production/ready/installing) в «new»,
        а старые роли мастер/установщик — в «manager»;
      •
        (у заказа теперь только два положения: принят и выполнен).
    Для production используйте Alembic — этот код там ничего не ломает.
    """
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    if "orders" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("orders")}
    with engine.begin() as conn:
        for name, typ in (("order_type_note", "VARCHAR(255)"), ("source_note", "VARCHAR(255)"),
                          ("updated_by_user_id", "INTEGER"), ("order_kinds", "VARCHAR(100)"),
                          ("fence_spec", "TEXT")):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE orders ADD COLUMN {name} {typ}"))
        conn.execute(text("UPDATE orders SET status = 'new' WHERE status NOT IN ('new', 'completed')"))
        conn.execute(text("UPDATE users SET role = 'manager' WHERE role NOT IN ('owner', 'manager')"))


# ---------------------------------------------------------------------------
# FastAPI Dependency Injection
# ---------------------------------------------------------------------------

def get_db() -> Generator[Session, None, None]:
    """
    Генератор сессии БД для FastAPI Depends().

    Паттерн:
        db = Depends(get_db)

    Сессия автоматически закрывается после обработки запроса (блок finally).
    При возникновении необработанного исключения транзакция откатывается.
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
