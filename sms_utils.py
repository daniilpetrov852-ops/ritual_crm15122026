"""
sms_utils.py — абстракция отправки SMS клиенту (по образцу email_utils.py).

Провайдер подключается переменными окружения, секретов в коде нет:

  SMS_BACKEND   = console | production      (console — dev-заглушка в лог)
  SMS_PROVIDER  = smsru | smsc              (какой шлюз использовать в production)
  SMS_API_KEY   = <ключ/пароль шлюза>
  SMS_LOGIN     = <логин>                   (нужен только для SMSC.ru)
  SMS_SENDER    = <имя отправителя>         (согласованное в ЛК шлюза; опц.)
  SMS_TIMEOUT   = 10                        (таймаут HTTP-запроса, сек)

Тексты сообщений — тоже через env (плейсхолдеры {name}, {order}, {shop}):
  SMS_TEXT_ACCEPTED, SMS_TEXT_READY.

DEV-режим (SMS_BACKEND != production) печатает SMS в консоль uvicorn и ничего
никуда не шлёт — весь флоу работает без реального шлюза и без ключей.

Когда появится ключ: задайте SMS_BACKEND=production, SMS_PROVIDER и SMS_API_KEY
(для SMSC.ru ещё SMS_LOGIN). Остальной код менять не нужно — все вызовы идут
через render_* + send_sms().
"""

import os
import json
import urllib.parse
import urllib.request

# "console" — печатает в лог сервера (dev, шлюз не нужен).
# "production" — реальная отправка через выбранный SMS_PROVIDER.
SMS_BACKEND = os.getenv("SMS_BACKEND", "console")

# Шлюз для production: "smsru" (SMS.ru) или "smsc" (SMSC.ru).
SMS_PROVIDER = os.getenv("SMS_PROVIDER", "smsru").lower()

SMS_API_KEY = os.getenv("SMS_API_KEY", "")      # api_id (SMS.ru) или пароль/ключ (SMSC.ru)
SMS_LOGIN = os.getenv("SMS_LOGIN", "")          # логин (только SMSC.ru)
SMS_SENDER = os.getenv("SMS_SENDER", "")        # имя отправителя (опционально)
SMS_TIMEOUT = int(os.getenv("SMS_TIMEOUT", "10"))

# ---- Шаблоны текстов (легко поправить через env, не трогая код) ----
# Плейсхолдеры: {name} — имя клиента, {order} — номер договора, {shop} — магазин.
SMS_TEXT_ACCEPTED = os.getenv(
    "SMS_TEXT_ACCEPTED",
    "Здравствуйте, {name}! Ваш заказ №{order} принят в работу. {shop}",
)
SMS_TEXT_READY = os.getenv(
    "SMS_TEXT_READY",
    "Здравствуйте, {name}! Ваша работа по заказу №{order} готова. {shop}",
)


def dev_mode() -> bool:
    """True, если реальный шлюз не подключён (dev-заглушка в консоль)."""
    return SMS_BACKEND != "production"


def current_provider() -> str:
    """Метка бэкенда для записи в журнал (console/smsru/smsc)."""
    return "console" if dev_mode() else SMS_PROVIDER


def _fill(template: str, *, name: str, order: str, shop: str) -> str:
    """Подставляет плейсхолдеры, не падая на пустых значениях."""
    return template.format(name=(name or "").strip() or "клиент",
                           order=order or "",
                           shop=(shop or "").strip()).strip()


def render_accepted(name: str, order_number: str, shop_name: str = "") -> str:
    return _fill(SMS_TEXT_ACCEPTED, name=name, order=order_number, shop=shop_name)


def render_ready(name: str, order_number: str, shop_name: str = "") -> str:
    return _fill(SMS_TEXT_READY, name=name, order=order_number, shop=shop_name)


# ---------------------------------------------------------------------------
# Реальные провайдеры (production)
# ---------------------------------------------------------------------------

def _http_get_json(url: str) -> dict:
    """GET с таймаутом, ответ парсим как JSON (оба шлюза умеют JSON-формат)."""
    req = urllib.request.Request(url, headers={"User-Agent": "Ritual-CRM"})
    with urllib.request.urlopen(req, timeout=SMS_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Некоторые ответы шлюза приходят простым текстом — вернём как есть.
        return {"_raw": raw}


def _send_smsru(phone: str, text: str) -> None:
    """
    SMS.ru — HTTP API с api_id (ключ). Документация: https://sms.ru/api/send
    Успех: json['status'] == 'OK' и по номеру status_code == 100.
    """
    if not SMS_API_KEY:
        raise RuntimeError("SMS.ru не настроен: задайте SMS_API_KEY (api_id).")
    params = {"api_id": SMS_API_KEY, "to": phone, "msg": text, "json": 1}
    if SMS_SENDER:
        params["from"] = SMS_SENDER
    data = _http_get_json("https://sms.ru/sms/send?" + urllib.parse.urlencode(params))
    if data.get("status") != "OK":
        raise RuntimeError(f"SMS.ru отказал: {data.get('status_text') or data}")
    sms = (data.get("sms") or {}).get(phone, {})
    if sms and sms.get("status") != "OK":
        raise RuntimeError(f"SMS.ru не приняла номер {phone}: {sms.get('status_text')}")


def _send_smsc(phone: str, text: str) -> None:
    """
    SMSC.ru — HTTP API (login + пароль/ключ). Документация: https://smsc.ru/api/http/
    fmt=3 → JSON. Успех: в ответе есть 'id' и нет 'error'.
    """
    if not SMS_LOGIN or not SMS_API_KEY:
        raise RuntimeError("SMSC.ru не настроен: задайте SMS_LOGIN и SMS_API_KEY (пароль/ключ).")
    params = {
        "login": SMS_LOGIN, "psw": SMS_API_KEY,
        "phones": phone, "mes": text, "fmt": 3, "charset": "utf-8",
    }
    if SMS_SENDER:
        params["sender"] = SMS_SENDER
    data = _http_get_json("https://smsc.ru/sys/send.php?" + urllib.parse.urlencode(params))
    if data.get("error"):
        raise RuntimeError(f"SMSC.ru ошибка {data.get('error_code')}: {data.get('error')}")


def send_sms(phone: str, text: str) -> None:
    """
    Отправляет SMS. В dev — печатает в консоль. В production — через выбранный
    шлюз. Бросает исключение при ошибке — вызывающая сторона ловит его, чтобы
    ошибка отправки не срывала основную операцию (создание/смену статуса заказа).
    """
    if dev_mode():
        print(f"\n--- 📱 [DEV SMS] ---\nTo: {phone}\n\n{text}\n--------------------\n")
        return

    if SMS_PROVIDER == "smsru":
        _send_smsru(phone, text)
    elif SMS_PROVIDER == "smsc":
        _send_smsc(phone, text)
    else:
        raise RuntimeError(f"Неизвестный SMS_PROVIDER={SMS_PROVIDER!r} (ожидается smsru | smsc).")
