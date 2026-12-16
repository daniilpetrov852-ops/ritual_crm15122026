"""
main.py — главный файл FastAPI-приложения CRM ритуальных услуг.

Запуск:
    uvicorn main:app --reload

Документация:
    http://127.0.0.1:8000/docs   (Swagger UI)
    http://127.0.0.1:8000/redoc  (ReDoc)

Эндпоинты заказов:
    POST   /orders/                     — создать заказ
    GET    /orders/?shop_id=1           — список заказов магазина
    PUT    /orders/{order_id}/status    — обновить статус заказа
"""

from __future__ import annotations

import json
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, selectinload

from database import get_db, init_db
from models import AuthToken, AuthTokenPurpose, Customer, Order, OrderItem, OrderSource, OrderStatus, OrderType, Organization, Payment, PaymentKind, PaymentMethod, PriceItem, Shop, SmsEvent, SmsLog, SmsStatus, User, UserRole
from auth import (
    CurrentUser,
    RESET_TOKEN_TTL_HOURS,
    VERIFY_TOKEN_TTL_HOURS,
    authenticate_user,
    create_access_token,
    generate_token,
    get_current_user,
    hash_password,
    hash_token,
    login_rate_limiter,
    require_roles,
)
from email_utils import send_password_reset_email, send_verification_email
import sms_utils


# ===========================================================================
# Lifespan: инициализация БД при старте приложения
# ===========================================================================

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """
    В dev автоматически создаём таблицы (удобно для локального запуска).

    В production установите AUTO_CREATE_TABLES=false и управляйте схемой
    через Alembic:  alembic upgrade head
    """
    if os.getenv("AUTO_CREATE_TABLES", "true").lower() in ("1", "true", "yes"):
        init_db()
    yield
    # место для teardown-логики при остановке (закрытие пулов и т.д.)


# ===========================================================================
# FastAPI App
# ===========================================================================

app = FastAPI(
    title="CRM Ритуальных Услуг",
    description="SaaS-система для магазинов по изготовлению и установке памятников.",
    version="0.1.0",
    lifespan=lifespan,
)

# Разрешаем запросы из браузера (например, при открытии kanban.html напрямую
# как файла file:// или с другого порта).
#
# По умолчанию "*" — удобно для локальной разработки. В production задайте
# CORS_ORIGINS через переменную окружения (список через запятую), например:
#   CORS_ORIGINS="https://crm.example.com,https://app.example.com"
#
# allow_credentials=False намеренно: авторизация у нас на Bearer-токенах в
# заголовке Authorization, куки не используются. Комбинация origins="*" +
# credentials=True невалидна по спецификации CORS и всё равно режется браузером.
_cors_env = os.getenv("CORS_ORIGINS", "*")
_cors_origins = ["*"] if _cors_env.strip() == "*" else [o.strip() for o in _cors_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", response_class=HTMLResponse)
async def root():
    return (Path(__file__).parent / "kanban.html").read_text(encoding="utf-8")


# ===========================================================================
# Pydantic-схемы
# ===========================================================================

# ---------------------------------------------------------------------------
# Позиции заказа
# ---------------------------------------------------------------------------

class OrderItemCreate(BaseModel):
    """Позиция заказа во входящих данных (создание/замена)."""
    name: str = Field(..., max_length=255, examples=["Памятник гранит 120×60×8"])
    # quantity — Decimal, а не int: ограда «под заказ» считается за дробные
    # погонные метры (8.5 пог.м × цена/м). Для штучных позиций это целое число.
    quantity: Decimal = Field(Decimal("1"), gt=0, decimal_places=3, examples=["1"])
    unit_price: Decimal = Field(..., ge=0, decimal_places=2, examples=["65000.00"])


class OrderItemResponse(BaseModel):
    """Позиция заказа в ответе. line_total — вычисляемое поле из ORM."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    quantity: Decimal
    unit_price: Optional[Decimal] = None   # обнуляется для не-финансовых ролей
    line_total: Optional[Decimal] = None   # обнуляется для не-финансовых ролей


# ---------------------------------------------------------------------------
# Общие поля заказа (базовый класс)
# ---------------------------------------------------------------------------

def _check_json_object(v: Optional[str]) -> Optional[str]:
    """ТЗ на ограду хранится JSON-объектом в текстовом поле."""
    if v in (None, ""):
        return None
    try:
        ok = isinstance(json.loads(v), dict)
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("fence_spec должен быть JSON-объектом")
    return v


class OrderBase(BaseModel):
    """Поля, которые есть и при создании, и в ответе."""

    # Идентификация
    order_number: str = Field(..., max_length=50, examples=["ДГ-2024-001"])
    customer_id: int = Field(..., gt=0)

    # Тип изделия. По умолчанию — памятник (совместимость со старыми заказами).
    # От типа зависит показ «памятниковых» полей на карточке и в бланке.
    order_type: OrderType = OrderType.monument

    # Источник заказа (опционально).
    source: OrderSource = OrderSource.walk_in
    order_type_note: Optional[str] = Field(None, max_length=255)   # что именно, если тип «прочее»
    order_kinds: Optional[str] = Field(None, max_length=100)       # состав заказа: monument,fence,improvement,other
    fence_spec: Optional[str] = Field(None, max_length=4000)       # ТЗ на ограду (JSON)
    source_note: Optional[str] = Field(None, max_length=255)       # уточнение источника «прочее»

    # Данные усопшего
    deceased_name: Optional[str] = Field(None, max_length=255, examples=["Иванов Пётр Сергеевич"])
    birth_date: Optional[date] = None
    death_date: Optional[date] = None

    # Комплектация
    monument_material: Optional[str] = Field(None, max_length=100, examples=["Гранит чёрный"])
    monument_size: Optional[str] = Field(None, max_length=100, examples=["120×60×8"])
    engraving_details: Optional[str] = Field(None, examples=["Овальный портрет, эпитафия: «Вечная память»"])

    # Художественное оформление (производственный бланк)
    religious_symbol: Optional[str] = Field(None, max_length=255)
    frame: Optional[str] = Field(None, max_length=255)
    back_side: Optional[str] = None
    protective_coating: Optional[str] = Field(None, max_length=255)
    pedestal_material: Optional[str] = Field(None, max_length=255)

    # Размеры стелы (см)
    stela_height: Optional[str] = Field(None, max_length=20)
    stela_width: Optional[str] = Field(None, max_length=20)
    stela_thickness: Optional[str] = Field(None, max_length=20)

    # Логистика
    cemetery_name: Optional[str] = Field(None, max_length=255)
    grave_sector: Optional[str] = Field(None, max_length=100, examples=["Участок 14, ряд 3, место 7"])
    installation_date: Optional[date] = None

    # Производство / документы (БО-13)
    production_deadline: Optional[date] = None
    layout_drafted_date: Optional[date] = None
    layout_approved_date: Optional[date] = None
    photo_sent: bool = False
    warranty: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None

    # Финансы
    # total_price убран из входных данных — он вычисляется из позиций (items).
    advance_payment: Optional[Decimal] = Field(None, ge=0, decimal_places=2)
    is_paid: bool = False

    @field_validator("fence_spec")
    @classmethod
    def _fence_spec_json(cls, v):
        return _check_json_object(v)

    @field_validator("death_date")
    @classmethod
    def death_after_birth(cls, death: Optional[date], info) -> Optional[date]:
        """Дата смерти не может быть раньше даты рождения."""
        birth = info.data.get("birth_date")
        if death and birth and death < birth:
            raise ValueError("death_date не может быть раньше birth_date")
        return death


# ---------------------------------------------------------------------------
# Схема создания заказа (входящие данные)
# ---------------------------------------------------------------------------

class OrderCreate(OrderBase):
    """
    Тело запроса POST /orders/.

    shop_id больше не передаётся клиентом — он извлекается из JWT-токена
    авторизованного пользователя, поэтому подменить чужой магазин из браузера
    невозможно даже подделав запрос.
    """
    status: OrderStatus = OrderStatus.new
    items: List[OrderItemCreate] = Field(default_factory=list)
    payment_method: PaymentMethod = PaymentMethod.cash   # способ оплаты аванса / быстрой продажи


# ---------------------------------------------------------------------------
# Схемы авторизации
# ---------------------------------------------------------------------------

class ShopRegister(BaseModel):
    """
    Регистрация нового магазина вместе с первым пользователем (владельцем).

    Это единая операция: владелец гранитной мастерской заполняет одну форму
    и получает и магазин, и учётную запись с ролью owner.
    """
    shop_name: str = Field(..., max_length=255, examples=["Гранит Мастер"])
    username: str = Field(..., max_length=150, examples=["admin"])
    password: str = Field(..., min_length=6, max_length=72)
    # Профиль владельца
    full_name: str = Field(..., max_length=255, examples=["Иванов Иван Иванович"])
    email: str = Field(..., max_length=255, examples=["owner@example.com"])
    phone: str = Field(..., max_length=30, examples=["+7 900 000-00-00"])
    city: str = Field(..., max_length=120, examples=["Москва"])

    @field_validator("email")
    @classmethod
    def email_looks_valid(cls, v: str) -> str:
        v = v.strip()
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("Некорректный email")
        return v


class LoginRequest(BaseModel):
    username: str
    password: str


# ---------------------------------------------------------------------------
# Схемы восстановления пароля и подтверждения email
# ---------------------------------------------------------------------------

class PasswordResetRequest(BaseModel):
    """Запрос ссылки на сброс пароля. login — это username ИЛИ email."""
    login: str = Field(..., max_length=255)


class PasswordResetConfirm(BaseModel):
    """Установка нового пароля по токену из письма."""
    token: str = Field(..., max_length=128)
    new_password: str = Field(..., min_length=6, max_length=72)


class EmailVerifyRequest(BaseModel):
    """Подтверждение email по токену из письма."""
    token: str = Field(..., max_length=128)


class SimpleMessage(BaseModel):
    """Универсальный ответ на действия с токенами (нейтральный текст, без токена)."""
    detail: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    shop_id: int
    org_id: Optional[int] = None
    role: str
    username: str


class UserCreate(BaseModel):
    """Создание сотрудника владельцем/менеджером магазина."""
    username: str = Field(..., max_length=150)
    password: str = Field(..., min_length=6, max_length=72)
    role: UserRole = UserRole.manager
    full_name: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=30)
    city: Optional[str] = Field(None, max_length=120)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    role: UserRole
    is_active: bool
    email_verified: bool = False
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None
    shop_id: Optional[int] = None


class UserUpdate(BaseModel):
    """Правка сотрудника владельцем/менеджером (роль, данные, активность, пароль)."""
    role: Optional[UserRole] = None
    full_name: Optional[str] = Field(None, max_length=255)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=30)
    city: Optional[str] = Field(None, max_length=120)
    is_active: Optional[bool] = None
    new_password: Optional[str] = Field(None, min_length=6, max_length=72)


# ---------------------------------------------------------------------------
# Схемы магазина (офиса)
# ---------------------------------------------------------------------------

class ShopResponse(BaseModel):
    """Магазин с реквизитами (для переключателя и печати БО-13)."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    is_active: bool
    legal_name: Optional[str] = None
    inn: Optional[str] = None
    ogrnip: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None


class ShopCreate(BaseModel):
    """Создание нового магазина в организации (доступно владельцу)."""
    name: str = Field(..., max_length=255, examples=["Офис на Ленина"])
    city: Optional[str] = Field(None, max_length=120)


class ShopSettingsUpdate(BaseModel):
    """Редактирование магазина и реквизитов (настройки)."""
    name: Optional[str] = Field(None, max_length=255)
    legal_name: Optional[str] = Field(None, max_length=255)
    inn: Optional[str] = Field(None, max_length=20)
    ogrnip: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=30)
    city: Optional[str] = Field(None, max_length=120)


# ---------------------------------------------------------------------------
# Схемы дашборда (сводка по всем магазинам организации — только владелец)
# ---------------------------------------------------------------------------

class DashboardShopSummary(BaseModel):
    """Сводка по одному магазину организации за период."""
    shop_id: int
    name: str
    city: Optional[str] = None
    orders_count: int
    revenue: Decimal        # стоимость заказов за период (Σ позиций)
    collected: Decimal      # получено: аванс, а по оплаченным заказам — вся сумма
    outstanding: Decimal    # долг клиентов: (стоимость − аванс) по неоплаченным
    by_status: dict[str, int]  # число заказов по каждому статусу


class DashboardTotals(BaseModel):
    """Итог по всей организации (сумма показателей всех магазинов)."""
    shops_count: int
    orders_count: int
    revenue: Decimal
    collected: Decimal
    outstanding: Decimal
    by_status: dict[str, int]


class DashboardResponse(BaseModel):
    """
    Ответ GET /dashboard/summary. Инвариант по каждому магазину и по итогу:
    revenue == collected + outstanding (получено + долг = вся стоимость).
    """
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    generated_at: datetime
    totals: DashboardTotals
    shops: List[DashboardShopSummary]


# ---------------------------------------------------------------------------
# Схема журнала SMS
# ---------------------------------------------------------------------------

class SmsLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    customer_id: Optional[int] = None
    order_id: Optional[int] = None
    event: str
    phone: str
    text: str
    status: str
    provider: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime


# ---------------------------------------------------------------------------
# Схема обновления статуса
# ---------------------------------------------------------------------------

class NextNumberResponse(BaseModel):
    order_number: str


class OrderStatusUpdate(BaseModel):
    """Тело запроса PUT /orders/{order_id}/status."""
    status: OrderStatus


# ---------------------------------------------------------------------------
# Схема полного обновления заказа (редактирование карточки)
# ---------------------------------------------------------------------------

class OrderUpdate(BaseModel):
    """
    Тело запроса PUT /orders/{order_id}.

    Все поля опциональны — отправляйте только то, что меняется (partial update).
    customer_id и shop_id сюда намеренно не входят: смена клиента/магазина
    у существующего заказа — отдельная операция, не часть редактирования карточки.
    """
    order_number: Optional[str] = Field(None, max_length=50)
    order_type: Optional[OrderType] = None
    source: Optional[OrderSource] = None
    order_type_note: Optional[str] = Field(None, max_length=255)
    order_kinds: Optional[str] = Field(None, max_length=100)
    fence_spec: Optional[str] = Field(None, max_length=4000)
    source_note: Optional[str] = Field(None, max_length=255)
    deceased_name: Optional[str] = Field(None, max_length=255)
    birth_date: Optional[date] = None
    death_date: Optional[date] = None
    monument_material: Optional[str] = Field(None, max_length=100)
    monument_size: Optional[str] = Field(None, max_length=100)
    engraving_details: Optional[str] = None
    religious_symbol: Optional[str] = Field(None, max_length=255)
    frame: Optional[str] = Field(None, max_length=255)
    back_side: Optional[str] = None
    protective_coating: Optional[str] = Field(None, max_length=255)
    pedestal_material: Optional[str] = Field(None, max_length=255)
    stela_height: Optional[str] = Field(None, max_length=20)
    stela_width: Optional[str] = Field(None, max_length=20)
    stela_thickness: Optional[str] = Field(None, max_length=20)
    cemetery_name: Optional[str] = Field(None, max_length=255)
    grave_sector: Optional[str] = Field(None, max_length=100)
    installation_date: Optional[date] = None
    production_deadline: Optional[date] = None
    layout_drafted_date: Optional[date] = None
    layout_approved_date: Optional[date] = None
    photo_sent: Optional[bool] = None
    warranty: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    status: Optional[OrderStatus] = None
    advance_payment: Optional[Decimal] = Field(None, ge=0, decimal_places=2)
    is_paid: Optional[bool] = None
    # items=None  → позиции не трогаем (частичное обновление);
    # items=[...] → ПОЛНАЯ замена набора позиций заказа.
    items: Optional[List[OrderItemCreate]] = None

    @field_validator("fence_spec")
    @classmethod
    def _fence_spec_json(cls, v):
        return _check_json_object(v)


# ---------------------------------------------------------------------------
# Схема клиента (для выпадающего списка на фронтенде)
# ---------------------------------------------------------------------------

class CustomerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    full_name: str
    phone: str
    address: Optional[str] = None
    orders_count: int = 0                 # заказов у клиента
    total: Decimal = Decimal("0")         # сумма заказов
    debt: Decimal = Decimal("0")          # не оплачено


class CustomerCreate(BaseModel):
    full_name: str = Field(..., max_length=255)
    phone: str = Field(..., max_length=20)
    address: Optional[str] = Field(None, max_length=500)
    telegram_chat_id: Optional[str] = None


class CustomerUpdate(BaseModel):
    full_name: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=20)
    address: Optional[str] = Field(None, max_length=500)
    telegram_chat_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Схемы платежей (история частичных оплат)
# ---------------------------------------------------------------------------

class PaymentCreate(BaseModel):
    """Приём платежа по заказу. Отрицательная сумма (kind=refund) — возврат."""
    amount: Decimal = Field(..., decimal_places=2, examples=["40000.00"])
    method: PaymentMethod = PaymentMethod.cash
    kind: PaymentKind = PaymentKind.prepayment
    note: Optional[str] = Field(None, max_length=255)

    @field_validator("amount")
    @classmethod
    def not_zero(cls, v: Decimal) -> Decimal:
        if v == 0:
            raise ValueError("Сумма платежа не может быть нулевой.")
        return v


class PaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    amount: Decimal
    method: str
    kind: str
    note: Optional[str] = None
    received_by_user_id: Optional[int] = None
    created_at: datetime


# ---------------------------------------------------------------------------
# Схемы фотофиксации и гарантийных обращений
# ---------------------------------------------------------------------------

class SellerLine(BaseModel):
    seller_user_id: Optional[int] = None
    username: Optional[str] = None
    orders_count: int
    revenue: Decimal          # сумма заказов продавца
    collected: Decimal        # из них получено


class SellerReportResponse(BaseModel):
    total_orders: int
    total_revenue: Decimal
    total_collected: Decimal
    by_seller: List[SellerLine] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Схема ответа (исходящие данные)
# ---------------------------------------------------------------------------

class OrderResponse(OrderBase):
    """
    Полное представление заказа, возвращаемое API.

    model_config = ConfigDict(from_attributes=True) позволяет создавать
    схему напрямую из ORM-объекта: OrderResponse.model_validate(order_orm).
    """
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    status: OrderStatus
    items: List[OrderItemResponse] = Field(default_factory=list)
    total_price: Optional[Decimal] = None   # вычисляется из позиций (ORM @property)
    amount_paid: Optional[Decimal] = None    # сумма платежей (ORM @property; фолбэк на advance)
    balance_due: Optional[Decimal] = None   # вычисляется из ORM @property
    is_paid_effective: bool = False          # оплачен по факту (флаг is_paid ИЛИ покрыта сумма)
    payments: List[PaymentResponse] = Field(default_factory=list)  # история оплат (гейтится по роли)
    created_by_user_id: Optional[int] = None              # продавец, оформивший заказ
    created_by_name: Optional[str] = None                 # его имя (для списка)
    updated_by_user_id: Optional[int] = None              # кто менял последним
    updated_by_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime


# ===========================================================================
# Вспомогательные функции
# ===========================================================================

def get_order_or_404(order_id: int, shop_id: int, db: Session) -> Order:
    """
    Возвращает заказ по id, проверяя принадлежность к магазину.
    Бросает 404, если заказ не найден или принадлежит другому магазину
    (намеренно не различаем эти два случая — безопасность через неразличимость).
    """
    order = db.execute(
        select(Order).where(Order.id == order_id, Order.shop_id == shop_id)
    ).scalar_one_or_none()

    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Заказ #{order_id} не найден.",
        )
    return order


# ---------------------------------------------------------------------------
# Ролевая политика
# ---------------------------------------------------------------------------

# Роли, которым положено видеть финансовую часть заказа.
# Остальные (мастер, установщик) финансов не видят вообще.
FINANCE_VISIBLE_ROLES = frozenset({UserRole.owner, UserRole.manager})

# Роли, которым разрешено создавать и редактировать карточки заказов.
ORDER_EDIT_ROLES = (UserRole.owner, UserRole.manager)


def get_active_shop_id(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> int:
    """
    Определяет, с каким магазином работает запрос.

    • Сотрудник (manager) заперт в своём магазине —
      заголовок игнорируется, всегда возвращается его shop_id.
    • Владелец может переключаться между магазинами своей организации:
      фронтенд передаёт заголовок X-Shop-Id. Сервер проверяет, что этот
      магазин принадлежит организации владельца (защита от подмены).
      Если заголовок не задан — берётся «домашний» магазин владельца.
    """
    if current.role != UserRole.owner:
        return current.shop_id

    header = request.headers.get("X-Shop-Id")
    if header:
        try:
            sid = int(header)
        except ValueError:
            raise HTTPException(status_code=400, detail="Некорректный X-Shop-Id.")
        shop = db.get(Shop, sid)
        if shop is None or shop.org_id != current.org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Магазин не принадлежит вашей организации.",
            )
        return sid

    # По умолчанию — домашний магазин владельца.
    return current.shop_id


def _person_name(u: Optional[User]) -> Optional[str]:
    return (u.full_name or u.username) if u is not None else None


def touch_order(order: Order, current: CurrentUser, db: Session) -> None:
    """Запоминает, кто последним менял заказ (продавец может править чужие заказы)."""
    order.updated_by = db.get(User, current.user_id)


def serialize_order(order: Order, role: UserRole) -> OrderResponse:
    """
    Превращает ORM-заказ в схему ответа, вырезая финансовые поля для ролей,
    которым они не положены.

    Ключевой момент: фильтрация происходит ЗДЕСЬ, на слое сериализации, а не
    на фронтенде. Поэтому мастер или установщик не увидит цен и остатков,
    даже дёрнув API напрямую (curl / DevTools) в обход интерфейса. Названия и
    количества позиций им видны (нужны для работы), а цены строк — нет.
    """
    data = OrderResponse.model_validate(order)
    data.created_by_name = _person_name(order.created_by)
    data.updated_by_name = _person_name(order.updated_by)
    if role not in FINANCE_VISIBLE_ROLES:
        data.total_price = None
        data.advance_payment = None
        data.amount_paid = None
        data.balance_due = None
        data.is_paid = False
        data.is_paid_effective = False
        data.payments = []
        for item in data.items:
            item.unit_price = None
            item.line_total = None
    return data


def build_order_items(items: List[OrderItemCreate]) -> List[OrderItem]:
    """Превращает входные позиции в ORM-объекты OrderItem."""
    return [
        OrderItem(name=i.name, quantity=i.quantity, unit_price=i.unit_price)
        for i in items
    ]


def validate_advance_not_exceeds_total(
    advance: Optional[Decimal], items: List[OrderItemCreate]
) -> None:
    """Аванс не может превышать сумму позиций заказа."""
    if advance is None or not items:
        return
    total = sum((i.quantity * i.unit_price for i in items), Decimal("0"))
    if advance > total:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Аванс ({advance}) не может превышать сумму позиций ({total}).",
        )


# ===========================================================================
# SMS-оповещения клиенту (создание заказа / готовность работы)
# ===========================================================================

# На каких статусах слать «Ваша работа готова». По умолчанию — только «Готов
# на складе» (ready). Легко расширить через env, напр. SMS_READY_STATUSES="ready,completed".
_sms_ready_env = os.getenv("SMS_READY_STATUSES", OrderStatus.completed.value)
SMS_READY_STATUSES: frozenset[OrderStatus] = frozenset(
    OrderStatus(s.strip()) for s in _sms_ready_env.split(",")
    if s.strip() in OrderStatus._value2member_map_
) or frozenset({OrderStatus.completed})


def _phone_is_sendable(phone: Optional[str]) -> bool:
    """Телефон пригоден для отправки, если в нём есть хотя бы несколько цифр."""
    if not phone:
        return False
    digits = [c for c in phone if c.isdigit()]
    return len(digits) >= 5


def _sms_already_sent(db: Session, order_id: int, event: SmsEvent) -> bool:
    """Уже была успешная отправка этого события по заказу — не дублируем."""
    row = db.execute(
        select(SmsLog.id).where(
            SmsLog.order_id == order_id,
            SmsLog.event == event.value,
            SmsLog.status == SmsStatus.sent.value,
        ).limit(1)
    ).first()
    return row is not None


def notify_customer_sms(db: Session, order: Order, event: SmsEvent) -> None:
    """
    Шлёт клиенту SMS по событию и пишет запись в журнал sms_log.

    Гарантии:
      • НИКОГДА не бросает исключение наружу — ошибка отправки не должна
        срывать создание заказа или смену статуса (всё логируется);
      • шлёт только если у клиента есть телефон (иначе status=skipped);
      • не дублирует уже успешно отправленное событие по этому заказу.
    """
    try:
        if _sms_already_sent(db, order.id, event):
            return

        customer = db.get(Customer, order.customer_id)
        phone = (customer.phone if customer else None) or ""
        shop = db.get(Shop, order.shop_id)
        shop_name = (shop.legal_name or shop.name) if shop else ""
        name = customer.full_name if customer else ""

        if event == SmsEvent.order_accepted:
            text = sms_utils.render_accepted(name, order.order_number, shop_name)
        else:
            text = sms_utils.render_ready(name, order.order_number, shop_name)

        # Нет телефона — фиксируем «skipped» и выходим.
        if not _phone_is_sendable(phone):
            db.add(SmsLog(
                shop_id=order.shop_id, customer_id=order.customer_id, order_id=order.id,
                event=event.value, phone=phone, text=text,
                status=SmsStatus.skipped.value, provider=sms_utils.current_provider(),
                error="У клиента не указан телефон",
            ))
            return

        status_val, err = SmsStatus.sent.value, None
        try:
            sms_utils.send_sms(phone, text)
        except Exception as e:  # noqa: BLE001 — намеренно глушим, чтобы не сорвать заказ
            status_val, err = SmsStatus.failed.value, str(e)[:500]

        db.add(SmsLog(
            shop_id=order.shop_id, customer_id=order.customer_id, order_id=order.id,
            event=event.value, phone=phone, text=text,
            status=status_val, provider=sms_utils.current_provider(), error=err,
        ))
    except Exception:  # noqa: BLE001 — журнал не должен ронять основную операцию
        # Крайний предохранитель: даже сбой в самом уведомлении не срывает заказ.
        pass


# ===========================================================================
# Одноразовые токены: создание и погашение
# ===========================================================================

def _utcnow_naive() -> datetime:
    """
    Текущее время UTC без tzinfo. SQLite не хранит смещение и возвращает
    naive-datetime, поэтому по всему коду токенов работаем в naive-UTC —
    так сравнения expires_at не падают с «can't compare offset-naive/aware».
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive(dt: datetime) -> datetime:
    """Приводит значение из БД к naive-UTC (SQLite отдаёт naive, PostgreSQL — aware)."""
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def create_auth_token(db: Session, user: User, purpose: AuthTokenPurpose, ttl_hours: int) -> str:
    """
    Создаёт одноразовый токен и сохраняет в БД только его хэш. Возвращает сам
    (сырой) токен — его нужно вложить в ссылку письма; в БД он не хранится.
    """
    raw = generate_token()
    db.add(AuthToken(
        user_id=user.id,
        token_hash=hash_token(raw),
        purpose=purpose,
        expires_at=_utcnow_naive() + timedelta(hours=ttl_hours),
    ))
    return raw


def consume_auth_token(db: Session, raw_token: str, purpose: AuthTokenPurpose) -> User:
    """
    Проверяет токен нужного назначения (существует, не использован, не истёк),
    помечает его использованным и возвращает владельца. Иначе — 400 с
    нейтральной формулировкой (не раскрываем, какая именно проверка не прошла).
    """
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Ссылка недействительна или устарела. Запросите новую.",
    )
    tok = db.execute(
        select(AuthToken).where(
            AuthToken.token_hash == hash_token(raw_token),
            AuthToken.purpose == purpose,
        )
    ).scalar_one_or_none()

    if tok is None or tok.used_at is not None or _as_naive(tok.expires_at) < _utcnow_naive():
        raise invalid

    user = db.get(User, tok.user_id)
    if user is None or not user.is_active:
        raise invalid

    tok.used_at = _utcnow_naive()
    return user


# ===========================================================================
# Роуты: /auth/ — регистрация и вход
# ===========================================================================

@app.post(
    "/auth/register-shop",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Регистрация нового магазина и владельца",
    tags=["Авторизация"],
)
def register_shop(payload: ShopRegister, db: Session = Depends(get_db)) -> TokenResponse:
    """
    Единая точка входа для нового клиента SaaS: создаёт организацию (аккаунт
    владельца), её первый магазин и учётную запись владельца (роль owner),
    возвращает готовый токен. Остальные магазины владелец добавит в настройках.
    """
    # Организация владельца.
    org = Organization(name=payload.full_name or payload.shop_name)
    db.add(org)
    db.flush()

    # Первый магазин организации. Имя уникально в пределах организации,
    # поэтому глобальная проверка уникальности больше не нужна.
    shop = Shop(org_id=org.id, name=payload.shop_name, city=payload.city)
    db.add(shop)
    db.flush()

    owner = User(
        org_id=org.id,
        shop_id=shop.id,   # «домашний» магазин владельца
        username=payload.username,
        password_hash=hash_password(payload.password),
        role=UserRole.owner,
        full_name=payload.full_name,
        email=payload.email,
        phone=payload.phone,
        city=payload.city,
    )
    db.add(owner)
    db.flush()

    # Письмо-подтверждение email (в dev печатается в консоль uvicorn).
    verify_token = create_auth_token(db, owner, AuthTokenPurpose.verify_email, VERIFY_TOKEN_TTL_HOURS)
    try:
        send_verification_email(owner.email, verify_token)
    except Exception:
        # Проблемы почтового провайдера не должны срывать регистрацию —
        # владелец сможет запросить письмо повторно из интерфейса.
        pass

    token = create_access_token(owner)
    return TokenResponse(
        access_token=token, shop_id=shop.id, org_id=org.id,
        role=owner.role.value, username=owner.username,
    )


@app.post(
    "/auth/login",
    response_model=TokenResponse,
    summary="Вход в систему",
    tags=["Авторизация"],
)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> TokenResponse:
    """Проверяет логин/пароль и возвращает JWT-токен с зашитым shop_id и ролью."""
    client_ip = request.client.host if request.client else "unknown"
    rl_key = (client_ip, payload.username)

    # Блокируем перебор: слишком много неудачных попыток по (IP, логин).
    retry_after = login_rate_limiter.seconds_until_unblocked(rl_key)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Слишком много попыток входа. Повторите через {retry_after} с.",
            headers={"Retry-After": str(retry_after)},
        )

    user = authenticate_user(db, payload.username, payload.password)
    if user is None:
        login_rate_limiter.record_failure(rl_key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    login_rate_limiter.reset(rl_key)  # успех — сбрасываем счётчик
    token = create_access_token(user)
    return TokenResponse(access_token=token, shop_id=user.shop_id, org_id=user.org_id, role=user.role.value, username=user.username)


@app.get(
    "/auth/me",
    response_model=UserResponse,
    summary="Текущий авторизованный пользователь",
    tags=["Авторизация"],
)
def get_me(current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> UserResponse:
    """Используется фронтендом, чтобы проверить валидность токена и узнать роль."""
    user = db.get(User, current.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден.")
    return UserResponse.model_validate(user)


# ===========================================================================
# Роуты: /auth/ — подтверждение email и восстановление пароля
# ===========================================================================

@app.post(
    "/auth/request-email-verification",
    response_model=SimpleMessage,
    summary="Запросить письмо для подтверждения email",
    tags=["Авторизация"],
)
def request_email_verification(
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SimpleMessage:
    """Повторно отправляет письмо со ссылкой подтверждения текущему пользователю."""
    user = db.get(User, current.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден.")
    if user.email_verified:
        return SimpleMessage(detail="Email уже подтверждён.")
    if not user.email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="У аккаунта не указан email.")

    raw = create_auth_token(db, user, AuthTokenPurpose.verify_email, VERIFY_TOKEN_TTL_HOURS)
    try:
        send_verification_email(user.email, raw)
    except Exception:
        pass
    return SimpleMessage(detail="Письмо для подтверждения отправлено. Проверьте почту.")


@app.post(
    "/auth/verify-email",
    response_model=SimpleMessage,
    summary="Подтвердить email по токену",
    tags=["Авторизация"],
)
def verify_email(payload: EmailVerifyRequest, db: Session = Depends(get_db)) -> SimpleMessage:
    """Помечает email подтверждённым. Токен приходит из ссылки в письме (?verify_token=)."""
    user = consume_auth_token(db, payload.token, AuthTokenPurpose.verify_email)
    user.email_verified = True
    db.flush()
    return SimpleMessage(detail="Email успешно подтверждён.")


@app.post(
    "/auth/request-password-reset",
    response_model=SimpleMessage,
    summary="Запросить ссылку для сброса пароля",
    tags=["Авторизация"],
)
def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> SimpleMessage:
    """
    Отправляет письмо со ссылкой сброса пароля. login — это username ИЛИ email.

    Ответ всегда одинаков и не раскрывает, существует ли такой аккаунт
    (защита от перебора логинов/адресов). Лёгкий rate-limit по (IP, login)
    защищает от спама письмами.
    """
    generic = SimpleMessage(
        detail="Если аккаунт с такими данными существует, мы отправили письмо со ссылкой для сброса пароля."
    )

    login = payload.login.strip()
    client_ip = request.client.host if request.client else "unknown"
    rl_key = (client_ip, f"pwreset:{login}")
    if login_rate_limiter.seconds_until_unblocked(rl_key) is not None:
        # Молча возвращаем нейтральный ответ — не подсказываем перебор.
        return generic
    login_rate_limiter.record_failure(rl_key)

    user = db.execute(
        select(User).where(
            User.is_active == True,  # noqa: E712
            or_(User.username == login, User.email == login),
        )
    ).scalars().first()

    if user is not None:
        # Аннулируем прошлые невыданные/неиспользованные токены сброса — активной
        # ссылкой остаётся только последняя.
        db.execute(
            update(AuthToken)
            .where(
                AuthToken.user_id == user.id,
                AuthToken.purpose == AuthTokenPurpose.reset_password,
                AuthToken.used_at.is_(None),
            )
            .values(used_at=_utcnow_naive())
        )
        raw = create_auth_token(db, user, AuthTokenPurpose.reset_password, RESET_TOKEN_TTL_HOURS)
        if user.email:
            try:
                send_password_reset_email(user.email, raw)
            except Exception:
                pass
        # ВАЖНО: сам токен наружу (в ответ API) не отдаём никогда — только письмом.
        # Иначе сброс пароля превратился бы в обход почты по одному логину.

    return generic


@app.post(
    "/auth/reset-password",
    response_model=SimpleMessage,
    summary="Установить новый пароль по токену",
    tags=["Авторизация"],
)
def reset_password(payload: PasswordResetConfirm, db: Session = Depends(get_db)) -> SimpleMessage:
    """
    Устанавливает новый пароль по токену из письма (?reset_token=). Токен
    одноразовый; все прочие невыданные токены сброса этого пользователя тоже
    аннулируются.
    """
    user = consume_auth_token(db, payload.token, AuthTokenPurpose.reset_password)
    user.password_hash = hash_password(payload.new_password)
    # Смена пароля обрывает все ранее выданные сессии этого пользователя.
    user.token_version = (user.token_version or 0) + 1
    db.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user.id,
            AuthToken.purpose == AuthTokenPurpose.reset_password,
            AuthToken.used_at.is_(None),
        )
        .values(used_at=_utcnow_naive())
    )
    db.flush()
    return SimpleMessage(detail="Пароль обновлён. Войдите с новым паролем.")


@app.post(
    "/auth/logout-all",
    response_model=SimpleMessage,
    summary="Выйти на всех устройствах",
    tags=["Авторизация"],
)
def logout_all(
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SimpleMessage:
    """
    Инвалидирует все активные сессии пользователя (в т.ч. текущую): увеличивает
    token_version, из-за чего каждый ранее выданный JWT перестаёт действовать.
    После вызова нужно войти заново.
    """
    user = db.get(User, current.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден.")
    user.token_version = (user.token_version or 0) + 1
    db.flush()
    return SimpleMessage(detail="Все сессии завершены. Войдите заново.")


# ===========================================================================
# Роуты: /users/ — управление сотрудниками магазина
# ===========================================================================

@app.post(
    "/users/",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Добавить сотрудника",
    tags=["Сотрудники"],
)
def create_user(
    payload: UserCreate,
    current: CurrentUser = Depends(get_current_user),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Создаёт нового сотрудника в активном магазине. Владелец добавляет сотрудника
    в выбранный магазин (X-Shop-Id), менеджер — в свой. Мастера и установщики
    сотрудников не заводят.
    """
    if current.role not in (UserRole.owner, UserRole.manager):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Добавлять сотрудников может только владелец или менеджер.",
        )

    existing = db.execute(
        select(User).where(User.shop_id == active_shop_id, User.username == payload.username)
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Логин «{payload.username}» уже занят в этом магазине.",
        )

    user = User(
        org_id=current.org_id,
        shop_id=active_shop_id,
        username=payload.username,
        password_hash=hash_password(payload.password),
        role=payload.role,
        full_name=payload.full_name,
        email=payload.email,
        phone=payload.phone,
        city=payload.city,
    )
    db.add(user)
    db.flush()
    return UserResponse.model_validate(user)


@app.get(
    "/users/",
    response_model=List[UserResponse],
    summary="Список сотрудников магазина",
    tags=["Сотрудники"],
)
def list_users(
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> List[UserResponse]:
    """Возвращает сотрудников активного магазина."""
    users = db.execute(select(User).where(User.shop_id == active_shop_id).order_by(User.id)).scalars().all()
    return [UserResponse.model_validate(u) for u in users]


@app.put(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Редактировать сотрудника",
    tags=["Сотрудники"],
)
def update_user(
    user_id: int,
    payload: UserUpdate,
    current: CurrentUser = Depends(get_current_user),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Правка сотрудника (роль, данные, активность, пароль). Доступно владельцу и
    менеджеру, только для сотрудников своего магазина. Смена пароля/роли/деактивация
    сбрасывают активные сессии сотрудника (token_version). Себя нельзя понизить или
    отключить, чтобы не потерять доступ.
    """
    if current.role not in (UserRole.owner, UserRole.manager):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Редактировать сотрудников может владелец или менеджер.")

    user = db.get(User, user_id)
    if user is None or user.shop_id != active_shop_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Сотрудник не найден.")

    data = payload.model_dump(exclude_unset=True)
    new_password = data.pop("new_password", None)

    # Защита от самоблокировки.
    if user.id == current.user_id:
        if data.get("is_active") is False:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя отключить самого себя.")
        if "role" in data and data["role"] != UserRole.owner and current.role == UserRole.owner:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя понизить свою роль владельца.")

    invalidate = False
    if "role" in data and isinstance(data["role"], UserRole):
        if data["role"] != user.role:
            invalidate = True
        data["role"] = data["role"]
    if data.get("is_active") is False and user.is_active:
        invalidate = True

    for f, v in data.items():
        setattr(user, f, v)

    if new_password:
        user.password_hash = hash_password(new_password)
        invalidate = True

    # Сброс активных сессий сотрудника при смене роли/пароля/деактивации.
    if invalidate:
        user.token_version = (user.token_version or 0) + 1

    db.flush()
    return UserResponse.model_validate(user)


# ===========================================================================
# Роуты: /shops/ — магазины организации
# ===========================================================================

def get_shop_in_org_or_404(shop_id: int, current: CurrentUser, db: Session) -> Shop:
    """Возвращает магазин, проверяя принадлежность организации текущего пользователя."""
    shop = db.get(Shop, shop_id)
    if shop is None or shop.org_id != current.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Магазин не найден.")
    return shop


@app.get(
    "/shops/",
    response_model=List[ShopResponse],
    summary="Список магазинов организации",
    tags=["Магазины"],
)
def list_shops(
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[ShopResponse]:
    """
    Владелец видит все магазины своей организации (для переключателя).
    Сотрудник — только свой магазин.
    """
    if current.role == UserRole.owner:
        shops = db.execute(
            select(Shop).where(Shop.org_id == current.org_id).order_by(Shop.id)
        ).scalars().all()
    else:
        shops = db.execute(select(Shop).where(Shop.id == current.shop_id)).scalars().all()
    return [ShopResponse.model_validate(s) for s in shops]


@app.post(
    "/shops/",
    response_model=ShopResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Добавить магазин в организацию",
    tags=["Магазины"],
)
def create_shop(
    payload: ShopCreate,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> ShopResponse:
    """Создаёт новый магазин (офис) в организации владельца."""
    existing = db.execute(
        select(Shop).where(Shop.org_id == current.org_id, Shop.name == payload.name)
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Магазин «{payload.name}» уже есть в вашей организации.",
        )
    shop = Shop(org_id=current.org_id, name=payload.name, city=payload.city)
    db.add(shop)
    db.flush()
    return ShopResponse.model_validate(shop)


@app.put(
    "/shops/{shop_id}",
    response_model=ShopResponse,
    summary="Настройки магазина и реквизиты (для БО-13)",
    tags=["Магазины"],
)
def update_shop(
    shop_id: int,
    payload: ShopSettingsUpdate,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> ShopResponse:
    """Редактирует название и реквизиты магазина (ИП, ИНН, ОГРНИП, адрес, телефон, город)."""
    shop = get_shop_in_org_or_404(shop_id, current, db)

    update_data = payload.model_dump(exclude_unset=True)
    if "name" in update_data:
        clash = db.execute(
            select(Shop).where(
                Shop.org_id == current.org_id,
                Shop.name == update_data["name"],
                Shop.id != shop_id,
            )
        ).scalar_one_or_none()
        if clash:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Магазин «{update_data['name']}» уже есть в вашей организации.",
            )

    for field, value in update_data.items():
        setattr(shop, field, value)
    db.flush()
    return ShopResponse.model_validate(shop)


# ===========================================================================
# Отчёты
# ===========================================================================

@app.get("/reports/sellers", response_model=SellerReportResponse,
         summary="Статистика продаж по продавцам (владелец)", tags=["Отчёты"])
def sellers_report(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> SellerReportResponse:
    """Кто из сотрудников сколько заказов оформил и на какую сумму (активный магазин, период)."""
    query = (
        select(Order)
        .where(Order.shop_id == active_shop_id)
        .options(selectinload(Order.items), selectinload(Order.payments))
    )
    if date_from:
        query = query.where(Order.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.where(Order.created_at < datetime.combine(date_to, datetime.min.time()) + timedelta(days=1))

    acc: dict = {}
    total_orders = 0
    total_revenue = Decimal("0")
    total_collected = Decimal("0")
    for order in db.execute(query).scalars():
        total = order.total_price or Decimal("0")
        collected = order.amount_paid if not order.is_paid_effective else total
        collected = min(collected, total) if total > 0 else collected
        total_orders += 1
        total_revenue += total
        total_collected += collected
        a = acc.setdefault(order.created_by_user_id, {"count": 0, "rev": Decimal("0"), "col": Decimal("0")})
        a["count"] += 1
        a["rev"] += total
        a["col"] += collected

    ids = [uid for uid in acc if uid is not None]
    names = {}
    if ids:
        for u in db.execute(select(User).where(User.id.in_(ids))).scalars():
            names[u.id] = u.username

    by_seller = [
        SellerLine(seller_user_id=uid, username=names.get(uid) or ("—" if uid is None else f"#{uid}"),
                   orders_count=v["count"], revenue=v["rev"], collected=v["col"])
        for uid, v in acc.items()
    ]
    by_seller.sort(key=lambda x: x.revenue, reverse=True)
    return SellerReportResponse(
        total_orders=total_orders, total_revenue=total_revenue,
        total_collected=total_collected, by_seller=by_seller,
    )


# ===========================================================================
# Роуты: /orders/
# ===========================================================================

@app.post(
    "/orders/",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Создать новый заказ",
    tags=["Заказы"],
)
def create_order(
    payload: OrderCreate,
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """
    Создаёт новый заказ в активном магазине.

    **Мультитенантность:** shop_id определяется сервером (у сотрудника — его
    магазин, у владельца — выбранный через X-Shop-Id, с проверкой принадлежности
    организации). Подделать чужой магазин из тела запроса невозможно.

    **Доступ:** только владелец и менеджер.
    """
    existing = db.execute(
        select(Order).where(
            Order.shop_id == active_shop_id,
            Order.order_number == payload.order_number,
        )
    ).scalar_one_or_none()

    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Номер договора «{payload.order_number}» уже существует в этом магазине.",
        )

    validate_advance_not_exceeds_total(payload.advance_payment, payload.items)

    order_data = payload.model_dump(exclude={"items", "payment_method"})
    # Enum-поля → строковые значения для строковых колонок.
    order_data["order_type"] = payload.order_type.value
    order_data["source"] = payload.source.value
    # ФИО усопшего необязательно (можно продать ограду/венок без усопшего).
    if order_data.get("deceased_name") is None:
        order_data["deceased_name"] = ""
    is_retail = payload.order_type == OrderType.retail
    order = Order(shop_id=active_shop_id, created_by_user_id=current.user_id, **order_data)
    order.items = build_order_items(payload.items)
    db.add(order)
    db.flush()

    # Аванс, введённый при оформлении, сразу заносим в журнал платежей — иначе
    # после первого платежа через реестр он бы «исчез» (amount_paid берёт журнал,
    # а к legacy-полю advance_payment откатывается только при пустом журнале).
    if order.advance_payment and order.advance_payment > 0:
        db.add(Payment(
            shop_id=active_shop_id, order_id=order.id, amount=order.advance_payment,
            kind=(PaymentKind.balance.value if is_retail else PaymentKind.deposit.value), method=payload.payment_method.value,
            note=("Оплата при продаже" if is_retail else "Аванс при оформлении"), received_by_user_id=current.user_id,
        ))
        db.flush()

    db.flush()

    # Клиенту — SMS «заказ принят» (не срывает создание при ошибке отправки).
    if not is_retail:
        notify_customer_sms(db, order, SmsEvent.order_accepted)

    return serialize_order(order, current.role)


@app.get(
    "/orders/",
    response_model=List[OrderResponse],
    summary="Список заказов магазина",
    tags=["Заказы"],
)
def list_orders(
    status_filter: Optional[OrderStatus] = Query(
        None, alias="status", description="Фильтр по статусу"
    ),
    skip: int = Query(0, ge=0, description="Сколько записей пропустить (offset)"),
    limit: int = Query(50, ge=1, le=200, description="Максимум записей в ответе"),
    current: CurrentUser = Depends(get_current_user),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> List[OrderResponse]:
    """
    Возвращает список заказов активного магазина.

    Поддерживает фильтрацию по статусу (`?status=production`) и пагинацию.
    """
    query = select(Order).where(Order.shop_id == active_shop_id)

    if status_filter is not None:
        query = query.where(Order.status == status_filter)

    query = query.order_by(Order.created_at.desc()).offset(skip).limit(limit)

    orders = db.execute(query).scalars().all()
    return [serialize_order(o, current.role) for o in orders]


def _next_order_number(last: Optional[str], existing: set) -> str:
    """
    Следующий номер по порядку: берём номер последнего заказа и увеличиваем его
    последнее число с сохранением префикса/ширины («ДГ-2024-009» → «ДГ-2024-010»).
    Если чисел нет — количество заказов + 1. Занятые номера пропускаются.
    """
    def bump(n: str) -> str:
        mt = re.match(r"^(.*?)(\d+)(\D*)$", n, re.S)
        if not mt:
            return str(len(existing) + 1)
        pre, digits, suf = mt.groups()
        return f"{pre}{str(int(digits) + 1).zfill(len(digits))}{suf}"

    cand = bump(last) if last else "1"
    while cand in existing:
        cand = bump(cand)
    return cand


@app.get(
    "/orders/next-number",
    response_model=NextNumberResponse,
    summary="Следующий номер договора по порядку",
    tags=["Заказы"],
)
def next_order_number(
    retail: bool = Query(False, description="Номер для быстрой продажи"),
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> NextNumberResponse:
    """
    Подсказка номера для нового заказа (можно изменить вручную при сохранении).
    Быстрые продажи нумеруются отдельно: «Р-1», «Р-2», …
    """
    existing = set(db.execute(select(Order.order_number).where(Order.shop_id == active_shop_id)).scalars())
    q = select(Order.order_number).where(Order.shop_id == active_shop_id)
    if retail:
        q = q.where(Order.order_type == OrderType.retail.value)
    else:
        q = q.where(Order.order_type != OrderType.retail.value)
    last = db.execute(q.order_by(Order.id.desc()).limit(1)).scalar_one_or_none()
    if retail and not last:
        last = "Р-0"
    return NextNumberResponse(order_number=_next_order_number(last, existing))


@app.get(
    "/orders/{order_id}",
    response_model=OrderResponse,
    summary="Получить один заказ",
    tags=["Заказы"],
)
def get_order(
    order_id: int,
    current: CurrentUser = Depends(get_current_user),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """Возвращает один заказ — используется при открытии карточки на редактирование."""
    order = get_order_or_404(order_id, active_shop_id, db)
    return serialize_order(order, current.role)


@app.put(
    "/orders/{order_id}",
    response_model=OrderResponse,
    summary="Обновить заказ (редактирование карточки)",
    tags=["Заказы"],
)
def update_order(
    order_id: int,
    payload: OrderUpdate,
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """
    Полное (частичное) обновление заказа — используется модальным окном
    редактирования карточки на Kanban-доске.

    Отправляйте только изменившиеся поля — остальные останутся как были.

    **Доступ:** только владелец и менеджер. Производственные роли меняют
    лишь статус через отдельный эндпоинт PUT /orders/{id}/status.
    """
    order = get_order_or_404(order_id, active_shop_id, db)
    old_status = order.status
    touch_order(order, current, db)

    update_data = payload.model_dump(exclude_unset=True)
    new_items = update_data.pop("items", None)  # позиции обрабатываем отдельно

    # order_type приходит Enum'ом — в БД кладём строковое значение.
    if isinstance(update_data.get("order_type"), OrderType):
        update_data["order_type"] = update_data["order_type"].value
    if isinstance(update_data.get("source"), OrderSource):
        update_data["source"] = update_data["source"].value
    # ФИО усопшего может прийти пустым (не-памятниковый заказ) — не пишем NULL.
    if "deceased_name" in update_data and update_data["deceased_name"] is None:
        update_data["deceased_name"] = ""

    if "order_number" in update_data:
        existing = db.execute(
            select(Order).where(
                Order.shop_id == active_shop_id,
                Order.order_number == update_data["order_number"],
                Order.id != order_id,
            )
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Номер договора «{update_data['order_number']}» уже занят.",
            )

    for field, value in update_data.items():
        setattr(order, field, value)

    # Полная замена набора позиций, если items переданы (в т.ч. пустым списком).
    if new_items is not None:
        order.items = [
            OrderItem(name=i["name"], quantity=i["quantity"], unit_price=i["unit_price"])
            for i in new_items
        ]

    # Аванс не может превышать итоговую сумму позиций (после всех изменений).
    if (order.advance_payment is not None and order.total_price is not None
            and order.advance_payment > order.total_price):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Аванс ({order.advance_payment}) не может превышать сумму позиций ({order.total_price}).",
        )


    db.flush()


    # Если карточку перевели в статус готовности прямо из редактирования —
    # тоже уведомляем клиента (дедупликация не даст задвоить с /status).
    if order.status in SMS_READY_STATUSES and old_status != order.status:
        notify_customer_sms(db, order, SmsEvent.order_ready)

    return serialize_order(order, current.role)


@app.put(
    "/orders/{order_id}/status",
    response_model=OrderResponse,
    summary="Обновить статус заказа",
    tags=["Заказы"],
)
def update_order_status(
    order_id: int,
    payload: OrderStatusUpdate,
    current: CurrentUser = Depends(get_current_user),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """
    Обновляет статус заказа.

    Допустимый прогресс статусов:
    `new (заказ принят) → completed (заказ выполнен)`

    **Доступ:** статус меняют только владелец и менеджер.
    """
    order = get_order_or_404(order_id, active_shop_id, db)

    old_status = order.status


    order.status = payload.status
    touch_order(order, current, db)
    db.flush()


    # Переход в статус готовности → SMS клиенту «работа готова».
    if payload.status in SMS_READY_STATUSES and old_status != payload.status:
        notify_customer_sms(db, order, SmsEvent.order_ready)

    return serialize_order(order, current.role)


# ===========================================================================
# Роуты: /orders/{id}/payments — история частичных оплат
# ===========================================================================

@app.post(
    "/orders/{order_id}/payments",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Принять платёж по заказу",
    tags=["Платежи"],
)
def add_payment(
    order_id: int,
    payload: PaymentCreate,
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """
    Регистрирует платёж (задаток/предоплата/остаток/возврат) и возвращает заказ
    с пересчитанными «получено» и «остаток». Доступ — владелец/менеджер.
    """
    order = get_order_or_404(order_id, active_shop_id, db)
    touch_order(order, current, db)
    order.payments.append(Payment(
        shop_id=active_shop_id,
        order_id=order.id,
        amount=payload.amount,
        method=payload.method.value,
        kind=payload.kind.value,
        note=payload.note,
        received_by_user_id=current.user_id,
    ))
    db.flush()
    return serialize_order(order, current.role)


@app.get(
    "/orders/{order_id}/payments",
    response_model=List[PaymentResponse],
    summary="История платежей по заказу",
    tags=["Платежи"],
)
def list_payments(
    order_id: int,
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> List[PaymentResponse]:
    """Список платежей заказа. Финансовые данные — только владелец/менеджер."""
    order = get_order_or_404(order_id, active_shop_id, db)
    return [PaymentResponse.model_validate(p) for p in order.payments]


@app.delete(
    "/orders/{order_id}/payments/{payment_id}",
    response_model=OrderResponse,
    summary="Удалить платёж",
    tags=["Платежи"],
)
def delete_payment(
    order_id: int,
    payment_id: int,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """Удаляет ошибочный платёж. Доступно только владельцу."""
    order = get_order_or_404(order_id, active_shop_id, db)
    payment = next((p for p in order.payments if p.id == payment_id), None)
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Платёж не найден.")
    touch_order(order, current, db)
    order.payments.remove(payment)
    db.flush()
    return serialize_order(order, current.role)


@app.delete(
    "/orders/{order_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить заказ",
    tags=["Заказы"],
)
def delete_order(
    order_id: int,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> None:
    """Безвозвратно удаляет заказ. Доступно только владельцу магазина."""
    order = get_order_or_404(order_id, active_shop_id, db)
    db.delete(order)
    db.flush()


# ===========================================================================
# Роуты: /customers/
# ===========================================================================

@app.get(
    "/customers/",
    response_model=List[CustomerResponse],
    summary="Список клиентов магазина",
    tags=["Клиенты"],
)
def list_customers(
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> List[CustomerResponse]:
    """Клиенты магазина со сводкой по заказам: сколько заказов, на какую сумму и сколько не оплачено."""
    ZERO = Decimal("0")
    customers = db.execute(
        select(Customer).where(Customer.shop_id == active_shop_id).order_by(Customer.full_name)
    ).scalars().all()
    orders = db.execute(
        select(Order).where(Order.shop_id == active_shop_id)
        .options(selectinload(Order.items), selectinload(Order.payments))
    ).scalars().all()
    stats: dict = {}
    for o in orders:
        total = o.total_price or ZERO
        paid = total if o.is_paid_effective else (min(o.amount_paid, total) if total > 0 else o.amount_paid)
        st = stats.setdefault(o.customer_id, [0, ZERO, ZERO])
        st[0] += 1
        st[1] += total
        st[2] += max(total - paid, ZERO)
    result = []
    for c in customers:
        r = CustomerResponse.model_validate(c)
        st = stats.get(c.id)
        if st:
            r.orders_count, r.total, r.debt = st
        result.append(r)
    return result


@app.post(
    "/customers/",
    response_model=CustomerResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Создать клиента",
    tags=["Клиенты"],
)
def create_customer(
    payload: CustomerCreate,
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> CustomerResponse:
    """Быстрое создание клиента прямо из формы заказа, если его ещё нет в базе."""
    customer = Customer(shop_id=active_shop_id, **payload.model_dump())
    db.add(customer)
    db.flush()
    return CustomerResponse.model_validate(customer)


@app.post(
    "/customers/retail",
    response_model=CustomerResponse,
    summary="«Розничный покупатель» магазина (создаётся при первом обращении)",
    tags=["Клиенты"],
)
def get_retail_customer(
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> CustomerResponse:
    """Общий клиент для быстрых продаж без оформления покупателя."""
    c = db.execute(
        select(Customer).where(Customer.shop_id == active_shop_id, Customer.full_name == "Розничный покупатель", Customer.phone == "")
    ).scalars().first()
    if c is None:
        c = Customer(shop_id=active_shop_id, full_name="Розничный покупатель", phone="")
        db.add(c)
        db.flush()
    return CustomerResponse.model_validate(c)


@app.put(
    "/customers/{customer_id}",
    response_model=CustomerResponse,
    summary="Редактировать клиента",
    tags=["Клиенты"],
)
def update_customer(
    customer_id: int,
    payload: CustomerUpdate,
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> CustomerResponse:
    """Правка карточки клиента (ФИО, телефон, адрес). Изоляция по магазину."""
    customer = db.get(Customer, customer_id)
    if customer is None or customer.shop_id != active_shop_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Клиент не найден.")
    for f, v in payload.model_dump(exclude_unset=True).items():
        setattr(customer, f, v)
    db.flush()
    return CustomerResponse.model_validate(customer)


# ===========================================================================
# Роуты: /prices/ — простой прайс-лист (название и цена, без склада)
# ===========================================================================

class PriceItemCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    price: Decimal = Field(..., ge=0, decimal_places=2)
    unit: str = Field("шт.", max_length=20)
    is_popular: bool = False


class PriceItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    price: Optional[Decimal] = Field(None, ge=0, decimal_places=2)
    unit: Optional[str] = Field(None, max_length=20)
    is_popular: Optional[bool] = None
    is_active: Optional[bool] = None


class PriceItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    price: Decimal
    unit: str
    is_popular: bool
    is_active: bool


def _get_price_or_404(price_id: int, org_id: int, db: Session) -> PriceItem:
    p = db.get(PriceItem, price_id)
    if p is None or p.org_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Позиция прайса не найдена.")
    return p


@app.get("/prices/", response_model=List[PriceItemResponse], summary="Прайс-лист", tags=["Прайс"])
def list_prices(
    only_active: bool = Query(True),
    current: CurrentUser = Depends(require_roles(*ORDER_EDIT_ROLES)),
    db: Session = Depends(get_db),
) -> List[PriceItemResponse]:
    q = select(PriceItem).where(PriceItem.org_id == current.org_id)
    if only_active:
        q = q.where(PriceItem.is_active.is_(True))
    return [PriceItemResponse.model_validate(p) for p in db.execute(q.order_by(PriceItem.name)).scalars()]


@app.post("/prices/", response_model=PriceItemResponse, status_code=status.HTTP_201_CREATED,
          summary="Добавить позицию в прайс", tags=["Прайс"])
def create_price(
    payload: PriceItemCreate,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> PriceItemResponse:
    p = PriceItem(org_id=current.org_id, **payload.model_dump())
    db.add(p)
    db.flush()
    return PriceItemResponse.model_validate(p)


@app.put("/prices/{price_id}", response_model=PriceItemResponse, summary="Изменить позицию прайса", tags=["Прайс"])
def update_price(
    price_id: int,
    payload: PriceItemUpdate,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> PriceItemResponse:
    p = _get_price_or_404(price_id, current.org_id, db)
    for f, v in payload.model_dump(exclude_unset=True).items():
        setattr(p, f, v)
    db.flush()
    return PriceItemResponse.model_validate(p)


@app.delete("/prices/{price_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Удалить позицию прайса", tags=["Прайс"])
def delete_price(
    price_id: int,
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> None:
    db.delete(_get_price_or_404(price_id, current.org_id, db))
    db.flush()


# ===========================================================================
# Роуты: /sms/ — журнал SMS-оповещений активного магазина (только владелец)
# ===========================================================================

@app.get(
    "/sms/",
    response_model=List[SmsLogResponse],
    summary="Журнал SMS-оповещений магазина",
    tags=["SMS"],
)
def list_sms_log(
    order_id: Optional[int] = Query(None, description="Фильтр по заказу"),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    active_shop_id: int = Depends(get_active_shop_id),
    db: Session = Depends(get_db),
) -> List[SmsLogResponse]:
    """
    История отправленных клиентам SMS в активном магазине (владелец).
    Изолировано по shop_id: чужие магазины недоступны. Можно отфильтровать по заказу.
    """
    query = select(SmsLog).where(SmsLog.shop_id == active_shop_id)
    if order_id is not None:
        query = query.where(SmsLog.order_id == order_id)
    query = query.order_by(SmsLog.id.desc()).offset(skip).limit(limit)
    rows = db.execute(query).scalars().all()
    return [SmsLogResponse.model_validate(r) for r in rows]


# ===========================================================================
# Роуты: /dashboard/ — сводка по всем магазинам (только владелец)
# ===========================================================================

# Все статусы в фиксированном порядке — чтобы в разбивке присутствовали даже
# нулевые колонки (фронту не приходится додумывать отсутствующие ключи).
_ALL_STATUSES: List[str] = [s.value for s in OrderStatus]


def _period_bounds(date_from: Optional[date], date_to: Optional[date]):
    """
    Границы фильтра по created_at. Обе включительны: нижняя — с 00:00 date_from,
    верхняя — строго до 00:00 следующего за date_to дня (то есть весь date_to
    попадает в период). Сравнение через datetime, а не func.date(), — чтобы
    работало одинаково и в SQLite (dev), и в PostgreSQL (prod).
    """
    lower = datetime.combine(date_from, datetime.min.time()) if date_from else None
    upper = (datetime.combine(date_to, datetime.min.time()) + timedelta(days=1)) if date_to else None
    return lower, upper


@app.get(
    "/dashboard/summary",
    response_model=DashboardResponse,
    summary="Сводка по всем магазинам организации",
    tags=["Дашборд"],
)
def dashboard_summary(
    date_from: Optional[date] = Query(None, description="Начало периода включительно (по дате создания заказа)"),
    date_to: Optional[date] = Query(None, description="Конец периода включительно (по дате создания заказа)"),
    shop_id: Optional[int] = Query(None, description="Только эта точка (по умолчанию — все)"),
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> DashboardResponse:
    """
    Агрегированная сводка владельца по ВСЕЙ организации: выручка, полученные
    деньги, долги клиентов, число заказов и разбивка по статусам — итого и в
    разрезе каждого магазина.

    Особенности:
    • Единственный эндпоинт, работающий поверх всех магазинов сразу — заголовок
      X-Shop-Id здесь не используется, агрегируем по организации владельца.
    • Доступ только у владельца (require_roles(owner)): финансовый гейтинг
      соблюдён, мастер/установщик сюда не попадают в принципе.
    • Стоимость заказа берётся из ORM-@property total_price (сумма позиций), тем
      же способом, что и в карточке заказа, — цифры дашборда совпадают с карточками.
    • Период фильтруется по created_at, обе границы включительны, любую можно опустить.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="date_from не может быть позже date_to.",
        )

    ZERO = Decimal("0")

    # Все магазины организации — чтобы даже магазин без заказов попал в сводку.
    shops = db.execute(
        select(Shop).where(Shop.org_id == current.org_id).order_by(Shop.id)
    ).scalars().all()
    if shop_id is not None:
        shops = [x for x in shops if x.id == shop_id]
    shop_ids = [s.id for s in shops]

    # Аккумуляторы на каждый магазин.
    acc: dict[int, dict] = {
        s.id: {
            "orders_count": 0,
            "revenue": ZERO,
            "collected": ZERO,
            "outstanding": ZERO,
            "by_status": {st: 0 for st in _ALL_STATUSES},
        }
        for s in shops
    }

    if shop_ids:
        # Заказы организации за период. Позиции и платежи подтягиваем сразу
        # (selectinload), иначе total_price/amount_paid дёргали бы БД по каждому
        # заказу (N+1).
        order_query = (
            select(Order)
            .where(Order.shop_id.in_(shop_ids))
            .options(selectinload(Order.items), selectinload(Order.payments))
        )
        lower, upper = _period_bounds(date_from, date_to)
        if lower is not None:
            order_query = order_query.where(Order.created_at >= lower)
        if upper is not None:
            order_query = order_query.where(Order.created_at < upper)

        for order in db.execute(order_query).scalars():
            a = acc[order.shop_id]
            total = order.total_price or ZERO
            a["orders_count"] += 1
            a["revenue"] += total
            if order.is_paid_effective:
                # Оплачен по факту (флаг или платежи покрыли сумму) — вся стоимость получена.
                a["collected"] += total
            else:
                # Получено — фактически внесённая сумма (сумма платежей / фолбэк на аванс),
                # но не больше стоимости (переплату в «получено по заказу» не раздуваем).
                paid = min(order.amount_paid, total) if total > 0 else order.amount_paid
                a["collected"] += paid
                a["outstanding"] += max(total - paid, ZERO)
            a["by_status"][order.status.value] += 1


    # Собираем ответ: сначала по магазинам, затем итог как их сумма.
    shop_summaries: List[DashboardShopSummary] = []
    t_orders = 0
    t_revenue = t_collected = t_outstanding = ZERO
    t_by_status = {st: 0 for st in _ALL_STATUSES}

    for s in shops:
        a = acc[s.id]
        shop_summaries.append(DashboardShopSummary(
            shop_id=s.id, name=s.name, city=s.city,
            orders_count=a["orders_count"],
            revenue=a["revenue"], collected=a["collected"], outstanding=a["outstanding"],
            by_status=a["by_status"],
        ))
        t_orders += a["orders_count"]
        t_revenue += a["revenue"]
        t_collected += a["collected"]
        t_outstanding += a["outstanding"]
        for st in _ALL_STATUSES:
            t_by_status[st] += a["by_status"][st]

    totals = DashboardTotals(
        shops_count=len(shops),
        orders_count=t_orders,
        revenue=t_revenue, collected=t_collected, outstanding=t_outstanding,
        by_status=t_by_status,
    )

    return DashboardResponse(
        date_from=date_from, date_to=date_to,
        generated_at=datetime.now(),
        totals=totals, shops=shop_summaries,
    )


class DebtorLine(BaseModel):
    order_id: int
    shop_id: int
    order_number: str
    shop_name: str
    customer_name: str
    customer_phone: Optional[str] = None
    total: Decimal
    paid: Decimal
    balance: Decimal


class OverdueLine(BaseModel):
    order_id: int
    shop_id: int
    order_number: str
    shop_name: str
    customer_name: str
    deadline: date
    days_late: int


class SellerOrgLine(BaseModel):
    seller_user_id: Optional[int] = None
    name: str
    orders_count: int
    revenue: Decimal
    collected: Decimal


class DashboardDetailsResponse(BaseModel):
    debtors_total: Decimal
    debtors: List[DebtorLine] = Field(default_factory=list)
    overdue: List[OverdueLine] = Field(default_factory=list)
    sellers: List[SellerOrgLine] = Field(default_factory=list)


@app.get(
    "/dashboard/details",
    response_model=DashboardDetailsResponse,
    summary="Сводка владельца: должники, просроченные, продавцы",
    tags=["Дашборд"],
)
def dashboard_details(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    shop_id: Optional[int] = Query(None),
    current: CurrentUser = Depends(require_roles(UserRole.owner)),
    db: Session = Depends(get_db),
) -> DashboardDetailsResponse:
    """
    По всей организации: кто должен (долги не зависят от периода), какие заказы
    просрочены по сроку изготовления, и кто из продавцов сколько оформил за период.
    """
    ZERO = Decimal("0")
    shops = {s.id: s for s in db.execute(select(Shop).where(Shop.org_id == current.org_id)).scalars()}
    if shop_id is not None:
        shops = {i: x for i, x in shops.items() if i == shop_id}
    if not shops:
        return DashboardDetailsResponse(debtors_total=ZERO)
    customers = {c.id: c for c in db.execute(select(Customer).where(Customer.shop_id.in_(list(shops)))).scalars()}
    orders = db.execute(
        select(Order).where(Order.shop_id.in_(list(shops)))
        .options(selectinload(Order.items), selectinload(Order.payments))
    ).scalars().all()

    lower, upper = _period_bounds(date_from, date_to)
    today = date.today()
    debtors: List[DebtorLine] = []
    overdue: List[OverdueLine] = []
    acc: dict = {}
    debt_sum = ZERO
    for o in orders:
        total = o.total_price or ZERO
        if o.is_paid_effective:
            paid = total
        else:
            paid = min(o.amount_paid, total) if total > 0 else o.amount_paid
        balance = max(total - paid, ZERO)
        cust = customers.get(o.customer_id)
        cname = cust.full_name if cust else f"Клиент #{o.customer_id}"
        sname = shops[o.shop_id].name
        if balance > 0:
            debt_sum += balance
            debtors.append(DebtorLine(
                order_id=o.id, shop_id=o.shop_id, order_number=o.order_number, shop_name=sname, customer_name=cname,
                customer_phone=cust.phone if cust else None, total=total, paid=paid, balance=balance))
        if o.status == OrderStatus.new and o.production_deadline and o.production_deadline < today:
            overdue.append(OverdueLine(
                order_id=o.id, shop_id=o.shop_id, order_number=o.order_number, shop_name=sname, customer_name=cname,
                deadline=o.production_deadline, days_late=(today - o.production_deadline).days))
        created = _as_naive(o.created_at) if o.created_at else None
        if created is not None and ((lower is not None and created < lower) or (upper is not None and created >= upper)):
            continue
        a = acc.setdefault(o.created_by_user_id, {"name": _person_name(o.created_by) or "Не указан",
                                                  "count": 0, "rev": ZERO, "col": ZERO})
        a["count"] += 1
        a["rev"] += total
        a["col"] += paid

    debtors.sort(key=lambda x: x.balance, reverse=True)
    overdue.sort(key=lambda x: x.days_late, reverse=True)
    sellers = [SellerOrgLine(seller_user_id=uid, name=v["name"], orders_count=v["count"],
                             revenue=v["rev"], collected=v["col"]) for uid, v in acc.items()]
    sellers.sort(key=lambda x: x.revenue, reverse=True)
    return DashboardDetailsResponse(debtors_total=debt_sum, debtors=debtors[:50], overdue=overdue[:50], sellers=sellers)


# ===========================================================================
# Health-check
# ===========================================================================

@app.get("/health", tags=["Служебные"], summary="Проверка работоспособности")
def health_check():
    return {"status": "ok", "service": "CRM Ритуальных Услуг"}
