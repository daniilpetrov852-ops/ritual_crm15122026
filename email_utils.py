"""
email_utils.py — абстракция отправки писем.

Сейчас провайдера (SMTP/SendGrid/Mailgun/Postmark) нет, поэтому используется
dev-заглушка: письмо печатается в лог сервера, а сам токен (код активации /
ссылка сброса пароля) дополнительно возвращается в ответе API в DEV_MODE —
это сделано специально, чтобы фронтенд и весь флоу можно было протестировать
без реального почтового сервиса.

Когда появится провайдер: реализуйте `_send_via_provider()` и переключите
`EMAIL_BACKEND=production` через переменную окружения — остальной код менять
не придётся, т.к. все вызовы идут через send_verification_email() /
send_password_reset_email().
"""

import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

# "console" — печатает в лог сервера (dev, провайдер не нужен).
# "production" — реальная отправка по SMTP (см. переменные SMTP_* ниже).
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "console")

FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "http://127.0.0.1:5500/kanban.html")

# --- Настройки SMTP (используются только при EMAIL_BACKEND=production) ---
# Пример для Яндекс 360:   SMTP_HOST=smtp.yandex.ru  SMTP_PORT=465  SMTP_SECURITY=ssl
# Пример для Mail.ru:      SMTP_HOST=smtp.mail.ru     SMTP_PORT=465  SMTP_SECURITY=ssl
# Пример для обычного 587: SMTP_PORT=587              SMTP_SECURITY=starttls
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
# Адрес отправителя (обычно совпадает с SMTP_USER). Можно "Имя <mail@dom.ru>".
SMTP_FROM = os.getenv("SMTP_FROM", "") or SMTP_USER
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "Ритуал-CRM")
SMTP_SECURITY = os.getenv("SMTP_SECURITY", "starttls").lower()  # starttls | ssl | none
SMTP_TIMEOUT = int(os.getenv("SMTP_TIMEOUT", "20"))


def dev_mode() -> bool:
    """True, если провайдер писем не подключён (dev-заглушка в консоль)."""
    return EMAIL_BACKEND != "production"


def _send_via_provider(to_email: str, subject: str, body: str) -> None:
    """
    Реальная отправка письма по SMTP. Все параметры берутся из переменных
    окружения SMTP_* (см. верх файла) — код и секреты не смешиваются.

    Поддерживает три режима безопасности соединения:
      • ssl      — сразу зашифрованное соединение (обычно порт 465);
      • starttls — открытое соединение с апгрейдом до TLS (обычно порт 587);
      • none     — без шифрования (только для внутренних релеев).
    """
    if not SMTP_HOST or not SMTP_FROM:
        raise RuntimeError(
            "SMTP не настроен: задайте SMTP_HOST, SMTP_USER, SMTP_PASSWORD, SMTP_FROM "
            "(и SMTP_PORT/SMTP_SECURITY при необходимости)."
        )

    msg = EmailMessage()
    msg["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM)) if SMTP_FROM_NAME else SMTP_FROM
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if SMTP_SECURITY == "ssl":
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=SMTP_TIMEOUT) as server:
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
            server.ehlo()
            if SMTP_SECURITY == "starttls":
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)


def _dispatch(to_email: str, subject: str, body: str) -> None:
    if EMAIL_BACKEND == "production":
        _send_via_provider(to_email, subject, body)
    else:
        # DEV-режим: просто логируем письмо в консоль сервера.
        print(f"\n--- 📧 [DEV EMAIL] ---\nTo: {to_email}\nSubject: {subject}\n\n{body}\n----------------------\n")


def send_verification_email(to_email: str, token: str) -> None:
    link = f"{FRONTEND_BASE_URL}?verify_token={token}"
    body = (
        f"Здравствуйте!\n\n"
        f"Для активации аккаунта в Ритуал-CRM перейдите по ссылке:\n{link}\n\n"
        f"Ссылка действительна 48 часов."
    )
    _dispatch(to_email, "Подтверждение регистрации — Ритуал-CRM", body)


def send_password_reset_email(to_email: str, token: str) -> None:
    link = f"{FRONTEND_BASE_URL}?reset_token={token}"
    body = (
        f"Здравствуйте!\n\n"
        f"Для сброса пароля в Ритуал-CRM перейдите по ссылке:\n{link}\n\n"
        f"Ссылка действительна 2 часа. Если вы не запрашивали сброс пароля — проигнорируйте это письмо."
    )
    _dispatch(to_email, "Восстановление пароля — Ритуал-CRM", body)
