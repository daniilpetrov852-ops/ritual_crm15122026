"""
models.py — SQLAlchemy 2.0 ORM-модели для CRM ритуальных услуг (SaaS / мультитенант).

Совместимость:
  - SQLAlchemy >= 2.0
  - PostgreSQL (prod) / SQLite (dev/test)
  - Alembic-ready: все таблицы используют Base.metadata

Запуск быстрого smoke-теста:
  python models.py
"""

from __future__ import annotations

import enum
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------

class Base(DeclarativeBase):
    """Общий базовый класс для всех ORM-моделей."""
    pass


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class UserRole(str, enum.Enum):
    owner     = "owner"      # владелец магазина
    manager   = "manager"    # менеджер / оператор


class OrderStatus(str, enum.Enum):
    new       = "new"        # заказ принят
    completed = "completed"  # заказ выполнен


class OrderType(str, enum.Enum):
    """
    Тип изделия/заказа. От него зависит, показывать ли «памятниковые» поля
    (размеры стелы, религиозный знак, рамка и т.п.) и как формировать бланк.
    Позиции заказа (order_items) и оплата — общие для всех типов.
    """
    monument    = "monument"     # памятник
    fence       = "fence"        # ограда
    platform    = "platform"     # площадка / плитка
    improvement = "improvement"  # благоустройство
    wreath      = "wreath"       # венок
    photoceramic = "photoceramic" # фотокерамика
    other       = "other"        # другое
    retail       = "retail"       # быстрая продажа готовых товаров

    @classmethod
    def _missing_(cls, value):
        # Неизвестное значение из старых данных трактуем как памятник,
        # чтобы карточка не падала.
        return cls.monument


class SmsEvent(str, enum.Enum):
    """Событие, по которому клиенту ушла SMS (для журнала и дедупликации)."""
    order_accepted = "order_accepted"  # «Ваш заказ принят» — при создании
    order_ready    = "order_ready"     # «Ваша работа готова» — при готовности


class SmsStatus(str, enum.Enum):
    """Итог попытки отправки SMS."""
    sent    = "sent"     # отправлено провайдером/заглушкой без ошибки
    failed  = "failed"   # ошибка отправки (основную операцию не срываем)
    skipped = "skipped"  # не отправляли (нет телефона и т.п.)


class PaymentMethod(str, enum.Enum):
    """Способ оплаты (для журнала платежей и квитанции)."""
    cash     = "cash"      # наличные
    card     = "card"      # карта
    transfer = "transfer"  # безнал / перевод
    other    = "other"     # иное


class PaymentKind(str, enum.Enum):
    """Тип платежа в цепочке оплаты заказа."""
    deposit    = "deposit"     # задаток
    prepayment = "prepayment"  # предоплата
    balance    = "balance"     # остаток / доплата
    refund     = "refund"      # возврат (сумма отрицательная)
    other      = "other"       # прочее


class OrderSource(str, enum.Enum):
    """Откуда пришёл клиент (для аналитики)."""
    walk_in = "walk_in"   # сам пришёл в офис
    online  = "online"    # сайт / реклама
    repeat  = "repeat"    # повторный / по рекомендации
    other   = "other"     # прочее

    @classmethod
    def _missing_(cls, value):
        # Старое значение «agent» (агентов больше нет) трактуем как «прочее».
        return cls.other


class AuthTokenPurpose(str, enum.Enum):
    """Назначение одноразового токена (подтверждение email / сброс пароля)."""
    verify_email   = "verify_email"    # подтверждение адреса
    reset_password = "reset_password"  # сброс пароля


# ---------------------------------------------------------------------------
# Mixin: автоматические временны́е метки
# ---------------------------------------------------------------------------

class TimestampMixin:
    """Добавляет created_at и updated_at с автозаполнением на уровне БД."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ---------------------------------------------------------------------------
# 0. Организация (аккаунт владельца — над магазинами)
# ---------------------------------------------------------------------------

class Organization(TimestampMixin, Base):
    """
    Аккаунт владельца. Владелец может держать несколько магазинов (офисов)
    под одной организацией. Сотрудники и данные каждого магазина изолированы
    по shop_id, но принадлежат одной организации.
    """

    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # --- отношения ---
    shops: Mapped[List["Shop"]] = relationship(
        "Shop", back_populates="organization", cascade="all, delete-orphan"
    )
    users: Mapped[List["User"]] = relationship(
        "User", back_populates="organization", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Organization id={self.id} name={self.name!r}>"


# ---------------------------------------------------------------------------
# 1. Магазин / Тенант
# ---------------------------------------------------------------------------

class Shop(TimestampMixin, Base):
    """
    Тенант SaaS-платформы — отдельный магазин (офис) ритуальных услуг.
    Принадлежит организации (org_id). Мультитенантность — по shop_id.
    """

    __tablename__ = "shops"
    __table_args__ = (
        # Имя магазина уникально в пределах организации, а не глобально.
        UniqueConstraint("org_id", "name", name="uq_shops_org_name"),
        Index("ix_shops_org_id", "org_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    org_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # ---- Реквизиты для шапки БО-13 / бланка заказа (редактируются в настройках) ----
    legal_name: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="ИП ФИО / юр. наименование"
    )
    inn: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, comment="ИНН")
    ogrnip: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, comment="ОГРНИП")
    address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Адрес офиса")
    phone: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, comment="Телефон офиса")
    city: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, comment="Город")

    # --- отношения ---
    organization: Mapped["Organization"] = relationship("Organization", back_populates="shops")
    users: Mapped[List["User"]] = relationship(
        "User", back_populates="shop", cascade="all, delete-orphan"
    )
    customers: Mapped[List["Customer"]] = relationship(
        "Customer", back_populates="shop", cascade="all, delete-orphan"
    )
    orders: Mapped[List["Order"]] = relationship(
        "Order", back_populates="shop", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Shop id={self.id} name={self.name!r} org_id={self.org_id}>"


# ---------------------------------------------------------------------------
# 2. Пользователь
# ---------------------------------------------------------------------------

class User(Base):
    """
    Сотрудник магазина.

    Роли:
      owner     — владелец, полный доступ;
      manager   — менеджер, работа с клиентами и заказами;
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("shop_id", "username", name="uq_users_shop_username"),
        Index("ix_users_shop_id", "shop_id"),
        Index("ix_users_org_id", "org_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    org_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True
    )
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), nullable=False
    )
    username: Mapped[str] = mapped_column(String(150), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role"), nullable=False, default=UserRole.manager
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="Email подтверждён по ссылке"
    )
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0,
        comment="Версия токенов: инкремент делает все ранее выданные JWT недействительными",
    )

    # ---- Профиль (заполняется при регистрации владельца; у сотрудников может быть пустым) ----
    full_name: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="ФИО пользователя"
    )
    email: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="Email (уведомления / восстановление пароля)"
    )
    phone: Mapped[Optional[str]] = mapped_column(
        String(30), nullable=True, comment="Контактный телефон"
    )
    city: Mapped[Optional[str]] = mapped_column(
        String(120), nullable=True, comment="Город"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # --- отношения ---
    shop: Mapped["Shop"] = relationship("Shop", back_populates="users")
    organization: Mapped["Organization"] = relationship("Organization", back_populates="users")

    def __repr__(self) -> str:
        return f"<User id={self.id} username={self.username!r} role={self.role}>"


# ---------------------------------------------------------------------------
# 3. Клиент
# ---------------------------------------------------------------------------

class Customer(Base):
    """
    Клиент магазина (заказчик памятника).

    telegram_chat_id хранится для будущей интеграции с Telegram-ботом
    (автоматические уведомления о статусе заказа).
    """

    __tablename__ = "customers"
    __table_args__ = (
        Index("ix_customers_shop_id", "shop_id"),
        Index("ix_customers_phone", "shop_id", "phone"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), nullable=False
    )
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    address: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="Адрес заказчика")
    telegram_chat_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    # --- отношения ---
    shop: Mapped["Shop"] = relationship("Shop", back_populates="customers")
    orders: Mapped[List["Order"]] = relationship(
        "Order",
        back_populates="customer",
        # НЕТ delete-orphan: удаление клиента с заказами должно блокироваться
        # (FK Order.customer_id имеет ondelete="RESTRICT"), а не молча стирать
        # заказы. Заказ — деловой документ, его нельзя терять вслед за клиентом.
        passive_deletes="all",
    )

    def __repr__(self) -> str:
        return f"<Customer id={self.id} name={self.full_name!r} phone={self.phone!r}>"


# ---------------------------------------------------------------------------
# 4. Заказ
# ---------------------------------------------------------------------------

class Order(TimestampMixin, Base):
    """
    Заказ на изготовление и установку памятника.

    Разбит на логические группы полей:
      • Идентификация      — shop_id, customer_id, order_number
      • Данные усопшего    — deceased_name, birth_date, death_date
      • Комплектация       — monument_material, monument_size, engraving_details
      • Логистика          — cemetery_name, grave_sector, installation_date
      • Статус             — status (Enum OrderStatus)
      • Финансы            — total_price, advance_payment, is_paid
    """

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("shop_id", "order_number", name="uq_orders_shop_order_number"),
        Index("ix_orders_shop_id", "shop_id"),
        Index("ix_orders_customer_id", "customer_id"),
        Index("ix_orders_status", "status"),
        Index("ix_orders_installation_date", "installation_date"),
    )

    # ---- Идентификация ----
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), nullable=False
    )
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False
    )
    # Номер договора, уникален внутри магазина (см. UniqueConstraint выше)
    order_number: Mapped[str] = mapped_column(String(50), nullable=False)

    # ---- Тип изделия ----
    # Хранится строкой (значения OrderType), а не Enum-типом БД — так проще
    # с миграциями в SQLite/PostgreSQL, а допустимые значения валидирует API
    # (Pydantic OrderType). По умолчанию и для старых заказов — «памятник».
    order_type: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=OrderType.monument.value,
        default=OrderType.monument.value,
        comment="Тип изделия: monument/fence/platform/improvement/other",
    )

    # ---- Источник заказа ----
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=OrderSource.walk_in.value,
        default=OrderSource.walk_in.value, comment="Откуда клиент (значения OrderSource)",
    )

    # Кто последним менял заказ (продавцы могут править чужие заказы — это видно владельцу).
    updated_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="Кто последним менял заказ"
    )

    # Состав заказа (несколько видов сразу): monument,fence,improvement,other
    order_kinds: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, comment="Состав заказа через запятую"
    )
    # ТЗ на ограду под заказ (JSON: размеры, столбы, рисунок, калитка, покраска, крепление, примечание)
    fence_spec: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="ТЗ на ограду (JSON)")

    # Уточнение для значения «прочее»: что именно продаётся / откуда клиент.
    order_type_note: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="Что именно (если тип заказа «прочее»)"
    )
    source_note: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="Уточнение источника (если «прочее»)"
    )

    # Кто оформил заказ (для статистики продавцов). SET NULL при удалении сотрудника.
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="Продавец, оформивший заказ"
    )

    # ---- Данные усопшего ----
    deceased_name: Mapped[str] = mapped_column(String(255), nullable=False)
    birth_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    death_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    # ---- Комплектация ----
    monument_material: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
        comment="Материал памятника: гранит, мрамор, габбро и т.д."
    )
    monument_size: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
        comment="Габариты: например, 100×50×8 см"
    )
    engraving_details: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True,
        comment="Тип портрета, текст эпитафии, дополнительные элементы"
    )

    # ---- Художественное оформление (для производственного бланка) ----
    religious_symbol: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Религиозный знак")
    frame: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Рамка")
    back_side: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="Обратная сторона")
    protective_coating: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Защитное покрытие")
    pedestal_material: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Подставка из (материал)")

    # ---- Размеры стелы (Высота × Ширина × Толщина, см) ----
    stela_height: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, comment="Высота, см")
    stela_width: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, comment="Ширина, см")
    stela_thickness: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, comment="Толщина, см")

    # ---- Логистика ----
    cemetery_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    grave_sector: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    installation_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    # ---- Производство / оформление документов (БО-13) ----
    production_deadline: Mapped[Optional[date]] = mapped_column(Date, nullable=True, comment="Срок изготовления памятника")
    layout_drafted_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, comment="Макет набран")
    layout_approved_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, comment="Макет утверждён")
    photo_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="Фото отправлено")
    warranty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, comment="Срок гарантии")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="Прочее / примечания")

    # ---- Статус ----
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus, name="order_status"),
        nullable=False,
        default=OrderStatus.new,
    )

    # ---- Финансы ----
    # total_price здесь НЕТ — он вычисляется из суммы позиций (order_items),
    # см. @property total_price ниже. Единственный источник правды — позиции.
    advance_payment: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 2), nullable=True, comment="Внесённый аванс"
    )
    is_paid: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="Заказ полностью оплачен"
    )

    # --- отношения ---
    shop: Mapped["Shop"] = relationship("Shop", back_populates="orders")
    customer: Mapped["Customer"] = relationship("Customer", back_populates="orders")
    created_by: Mapped[Optional["User"]] = relationship("User", foreign_keys="Order.created_by_user_id", lazy="joined")
    updated_by: Mapped[Optional["User"]] = relationship("User", foreign_keys="Order.updated_by_user_id", lazy="joined")
    items: Mapped[List["OrderItem"]] = relationship(
        "OrderItem",
        back_populates="order",
        # Позиции целиком принадлежат заказу: удаление заказа удаляет позиции,
        # удаление позиции из коллекции удаляет её строку (delete-orphan).
        cascade="all, delete-orphan",
        order_by="OrderItem.id",
        passive_deletes=True,
    )
    payments: Mapped[List["Payment"]] = relationship(
        "Payment",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="Payment.id",
        passive_deletes=True,
    )

    # --- вычисляемые свойства (Python-уровень, не в БД) ---
    @property
    def total_price(self) -> Optional[Decimal]:
        """Полная стоимость = сумма строк позиций. None, если позиций нет."""
        if not self.items:
            return None
        return sum((item.line_total for item in self.items), Decimal("0"))

    @property
    def amount_paid(self) -> Decimal:
        """
        Сколько по заказу реально получено.

        Источник правды — журнал платежей (payments). Если платежей ещё нет
        (старые заказы), откатываемся на legacy-поле advance_payment. Так
        миграция бесшовна: до внесения первого платежа работает старое поле,
        после — сумма платежей.
        """
        if self.payments:
            return sum((p.amount for p in self.payments), Decimal("0"))
        return self.advance_payment or Decimal("0")

    @property
    def balance_due(self) -> Optional[Decimal]:
        """Остаток к оплате (total_price − amount_paid). None, если нет позиций."""
        total = self.total_price
        if total is None:
            return None
        return total - self.amount_paid

    @property
    def is_paid_effective(self) -> bool:
        """
        Заказ считается оплаченным, если явно помечен is_paid ИЛИ полученная
        сумма покрыла стоимость. Ручной флаг оставлен для совместимости и как
        override (например, «списали остаток»).
        """
        if self.is_paid:
            return True
        total = self.total_price
        return total is not None and total > 0 and self.amount_paid >= total

    def __repr__(self) -> str:
        return (
            f"<Order id={self.id} number={self.order_number!r} "
            f"status={self.status} paid={self.is_paid}>"
        )


# ---------------------------------------------------------------------------
# 5. Позиция заказа
# ---------------------------------------------------------------------------

class OrderItem(Base):
    """
    Отдельная позиция (строка) заказа: памятник, цветник, гравировка,
    установка и т.п. — каждая со своим количеством и ценой за единицу.

    Сумма строки (line_total) и полная стоимость заказа (Order.total_price)
    вычисляются из этих позиций, а не хранятся отдельным полем — так они
    не могут рассинхронизироваться.
    """

    __tablename__ = "order_items"
    __table_args__ = (
        Index("ix_order_items_order_id", "order_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="Наименование позиции"
    )
    # Количество. Numeric(12,3), а не Integer, — чтобы ограду «под заказ» можно
    # было считать за дробные погонные метры (например, 8.5 пог.м × цена/м).
    # Для штучных позиций это просто целое значение (1, 2, …).
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 3), nullable=False, default=Decimal("1"),
        comment="Количество (штук или погонных метров для ограды под заказ)",
    )
    unit_price: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"),
        comment="Цена за единицу (за штуку или за погонный метр)",
    )

    # --- отношения ---
    order: Mapped["Order"] = relationship("Order", back_populates="items")

    @property
    def line_total(self) -> Decimal:
        """Сумма строки = количество × цена за единицу."""
        return (self.quantity or Decimal("0")) * (self.unit_price or Decimal("0"))

    def __repr__(self) -> str:
        return (
            f"<OrderItem id={self.id} order_id={self.order_id} "
            f"name={self.name!r} qty={self.quantity} price={self.unit_price}>"
        )


# ---------------------------------------------------------------------------
# 5b. Платёж по заказу (история частичных оплат)
# ---------------------------------------------------------------------------

class Payment(Base):
    """
    Один платёж по заказу. Заказ оплачивается частями (задаток → предоплата →
    остаток), поэтому храним историю, а не одно поле. Сумма заказа «получено»
    (Order.amount_paid) считается как сумма платежей.

    refund моделируется отрицательной суммой (kind=refund). Привязан к магазину
    для изоляции мультитенанта; received_by — кто принял (SET NULL при удалении
    пользователя, чтобы платёж не терялся вслед за уволенным сотрудником).
    """

    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_order_id", "order_id"),
        Index("ix_payments_shop_id", "shop_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, comment="Сумма платежа (отрицательная — возврат)"
    )
    method: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=PaymentMethod.cash.value,
        default=PaymentMethod.cash.value, comment="Способ (значения PaymentMethod)",
    )
    kind: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=PaymentKind.prepayment.value,
        default=PaymentKind.prepayment.value, comment="Тип (значения PaymentKind)",
    )
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="Комментарий")
    received_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="Кто принял платёж"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    order: Mapped["Order"] = relationship("Order", back_populates="payments")

    def __repr__(self) -> str:
        return f"<Payment id={self.id} order_id={self.order_id} amount={self.amount} kind={self.kind}>"


class AuthToken(Base):
    """
    Одноразовый токен для подтверждения email и сброса пароля.

    Безопасность: в БД хранится НЕ сам токен, а его SHA-256-хэш (token_hash) —
    как и с паролями, утечка таблицы не даёт злоумышленнику готовых ссылок.
    Токен одноразовый (used_at) и с ограниченным сроком жизни (expires_at).
    """

    __tablename__ = "auth_tokens"
    __table_args__ = (
        Index("ix_auth_tokens_token_hash", "token_hash"),
        Index("ix_auth_tokens_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="SHA-256 хэш токена (сам токен не хранится)"
    )
    purpose: Mapped[AuthTokenPurpose] = mapped_column(
        Enum(AuthTokenPurpose, name="auth_token_purpose"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="Момент истечения (UTC)"
    )
    used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="Момент использования (None — не использован)"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AuthToken id={self.id} user_id={self.user_id} purpose={self.purpose} used={self.used_at is not None}>"


# ---------------------------------------------------------------------------
# 9. Журнал SMS-оповещений
# ---------------------------------------------------------------------------

class SmsLog(Base):
    """
    Журнал отправленных клиентам SMS. Нужен, чтобы:
      • не слать дубли (по паре order_id + event проверяем, было ли «sent»);
      • видеть историю отправок и ошибок (диагностика провайдера).

    Привязан к магазину (изоляция мультитенанта). customer_id/order_id —
    SET NULL при удалении, чтобы журнал переживал удаление заказа/клиента.
    """

    __tablename__ = "sms_log"
    __table_args__ = (
        Index("ix_sms_log_shop_id", "shop_id"),
        Index("ix_sms_log_order_event", "order_id", "event"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(
        ForeignKey("shops.id", ondelete="CASCADE"), nullable=False
    )
    customer_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    order_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    event: Mapped[str] = mapped_column(
        String(30), nullable=False, comment="Событие (значения SmsEvent)"
    )
    phone: Mapped[str] = mapped_column(String(30), nullable=False, comment="Номер получателя")
    text: Mapped[str] = mapped_column(Text, nullable=False, comment="Текст сообщения")
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, comment="Итог (значения SmsStatus): sent/failed/skipped"
    )
    provider: Mapped[Optional[str]] = mapped_column(
        String(30), nullable=True, comment="Провайдер/бэкенд (console/smsc/smsru)"
    )
    error: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="Текст ошибки, если отправка не удалась"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<SmsLog id={self.id} order_id={self.order_id} event={self.event} status={self.status}>"


# ---------------------------------------------------------------------------
# 16. Прайс-лист (простой: название и цена, без склада)
# ---------------------------------------------------------------------------

class PriceItem(Base):
    """Позиция прайса организации: быстрый выбор в смете и в «Быстрой продаже»."""

    __tablename__ = "price_items"
    __table_args__ = (Index("ix_price_items_org_id", "org_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="Наименование")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False, default=Decimal("0"), comment="Цена")
    unit: Mapped[str] = mapped_column(String(20), nullable=False, default="шт.", comment="Ед. изм.")
    is_popular: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="Показывать кнопкой быстрого добавления")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    def __repr__(self) -> str:
        return f"<PriceItem id={self.id} name={self.name!r} price={self.price}>"


if __name__ == "__main__":
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite:///:memory:", echo=True)
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        # Организация (аккаунт владельца)
        org = Organization(name="Округин Даниил Алексеевич")
        session.add(org)
        session.flush()

        # Магазин
        shop = Shop(name="Памятники Люкс", org_id=org.id, city="Уфа")
        session.add(shop)
        session.flush()

        # Владелец
        owner = User(
            org_id=org.id,
            shop_id=shop.id,
            username="admin",
            password_hash="$2b$12$placeholder_hash",
            role=UserRole.owner,
        )
        session.add(owner)

        # Клиент
        customer = Customer(
            shop_id=shop.id,
            full_name="Иванова Мария Петровна",
            phone="+79161234567",
            telegram_chat_id="123456789",
        )
        session.add(customer)
        session.flush()

        # Заказ
        order = Order(
            shop_id=shop.id,
            customer_id=customer.id,
            order_number="ДГ-2024-001",
            deceased_name="Иванов Пётр Сергеевич",
            birth_date=date(1945, 5, 9),
            death_date=date(2024, 1, 15),
            monument_material="Гранит чёрный",
            monument_size="120×60×8",
            engraving_details="Овальный портрет, эпитафия: «Вечная память»",
            cemetery_name="Митинское кладбище",
            grave_sector="Участок 14, ряд 3, место 7",
            installation_date=date(2024, 3, 20),
            status=OrderStatus.production,
            advance_payment=Decimal("40000.00"),
            items=[
                OrderItem(name="Памятник гранит 120×60×8", quantity=1, unit_price=Decimal("65000.00")),
                OrderItem(name="Гравировка портрета", quantity=1, unit_price=Decimal("12000.00")),
                OrderItem(name="Установка", quantity=1, unit_price=Decimal("8000.00")),
            ],
        )
        session.add(order)
        session.commit()

        # Проверка
        result = session.get(Order, order.id)
        print("\n✅ Smoke-тест прошёл успешно!")
        print(f"   {result}")
        print(f"   Остаток к оплате: {result.balance_due} руб.")
        print(f"   Клиент: {result.customer.full_name}")
        print(f"   Магазин: {result.shop.name}")
