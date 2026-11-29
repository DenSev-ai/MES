"""Защита локального интерфейса (MES-D117, MES-D156).

Правила:
- каждый POST (и любой другой небезопасный метод) принимается только с
  действующим CSRF-токеном; токен выводится в форму и проверяется на сервере;
- разрешён только локальный `Host` `127.0.0.1` с фактическим портом;
- `Origin`, если браузер его прислал, должен совпадать с локальным адресом;
- ответы получают защитные заголовки, встраивание во фрейм запрещено.

Токен связан с сессионной куки, подписан ключом процесса и живёт только в
памяти и в HTML-форме. Он не попадает в URL, журналы и SQLite. После
перезапуска приложения открытые формы нужно обновить.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import HTMLResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import Settings
from ..infra.clock import clock
from ..infra.db import connect
from ..infra.logging import Journal
from ..infra.sanitize import sanitize_text

CSRF_FIELD = "csrf_token"
SESSION_COOKIE = "mes_session"
SESSION_MAX_AGE = 12 * 3600
CSRF_TTL_SECONDS = 12 * 3600
MAX_FORM_BYTES = 512 * 1024
MAX_UPLOAD_BYTES = 6 * 1024 * 1024
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MODULE = "MOD-SECURITY"

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Frame-Options", "DENY"),
    (
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;"
        " connect-src 'self'; form-action 'self'; frame-ancestors 'none';"
        " base-uri 'none'; object-src 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)

REJECTION_MESSAGES: dict[str, str] = {
    "security.host_rejected": "Недопустимый Host: откройте MES по адресу http://127.0.0.1:порт.",
    "security.origin_rejected": "Запрос отклонён: Origin не совпадает с локальным адресом MES.",
    "security.csrf_rejected": "Форма устарела или отправлена не из MES. Обновите страницу и повторите.",
    "security.body_too_large": "Слишком большой размер формы.",
}


def _sign(secret: bytes, session_id: str, issued: str, nonce: str) -> str:
    payload = f"{session_id}.{issued}.{nonce}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def make_csrf_token(session_id: str, secret: bytes, now: float | None = None) -> str:
    """Новый токен для сессии: время выпуска, случайная часть и подпись."""
    issued = str(int(now if now is not None else time.time()))
    nonce = secrets.token_hex(16)
    return f"{issued}.{nonce}.{_sign(secret, session_id, issued, nonce)}"


def csrf_token_valid(
    token: str | None,
    session_id: str | None,
    secret: bytes,
    now: float | None = None,
    ttl: int = CSRF_TTL_SECONDS,
) -> bool:
    """Проверяет подпись и срок действия токена для указанной сессии."""
    if not token or not session_id:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued, nonce, signature = parts
    if not issued.isdigit() or len(nonce) != 32:
        return False
    moment = now if now is not None else time.time()
    if abs(moment - int(issued)) > ttl:
        return False
    return hmac.compare_digest(signature, _sign(secret, session_id, issued, nonce))


def csrf_field(request: Request) -> Markup:
    """Скрытое поле формы с токеном текущего запроса."""
    token = getattr(request.state, "csrf_token", "")
    if not token:
        return Markup("")
    return Markup(f'<input type="hidden" name="{CSRF_FIELD}" value="{escape(token)}">')


def templates_for(directory: str | None = None) -> Jinja2Templates:
    """Шаблоны с доступом к `csrf_field` во всех формах."""
    from ..config import settings as app_settings

    templates = Jinja2Templates(directory=directory or str(app_settings.templates_dir))
    templates.env.globals["csrf_field"] = csrf_field
    return templates


def _cookie_value(header: str, name: str) -> str | None:
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name and value:
            return value
    return None


def _is_multipart(content_type: str) -> bool:
    return (content_type or "").split(";", 1)[0].strip().lower() == "multipart/form-data"


def _boundary(content_type: str) -> str:
    for part in (content_type or "").split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.strip().lower() == "boundary":
            return value.strip().strip('"')
    return ""


def _multipart_token(body: bytes, boundary: str) -> str:
    """Токен из многочастной формы (MES-D196).

    Ищется только служебная часть с именем токена: содержимое файлов не
    разбирается и не декодируется, маршрут получает исходное тело.
    """
    if not boundary:
        return ""
    marker = f'name="{CSRF_FIELD}"'.encode("utf-8")
    index = body.find(marker)
    if index < 0:
        return ""
    start = body.find(b"\r\n\r\n", index)
    if start < 0:
        return ""
    start += 4
    end = body.find(b"\r\n--" + boundary.encode("ascii", "ignore"), start)
    if end < 0:
        return ""
    try:
        return body[start:end].decode("utf-8").strip()
    except UnicodeDecodeError:
        return ""


def _form_token(body: bytes, content_type: str = "") -> str:
    """Токен из тела формы (urlencoded или multipart); при нечитаемом теле — пусто."""
    if _is_multipart(content_type):
        return _multipart_token(body, _boundary(content_type))
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return ""
    values = parsed.get(CSRF_FIELD) or []
    return values[0].strip() if values else ""


async def _read_body(receive: Receive, limit: int = MAX_FORM_BYTES) -> tuple[bytes, bool]:
    """Читает тело формы; второй признак — превышен допустимый размер."""
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > limit:
            return b"", True
        chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks), False


def _replay_receive(body: bytes, receive: Receive) -> Receive:
    """Возвращает тело маршруту после проверки токена."""
    replayed = False

    async def replay() -> Message:
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


class SecurityMiddleware:
    """Единая проверка Host, Origin и CSRF для всех маршрутов этапов 1–3."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        host: str,
        port: int,
        settings: Settings | None = None,
    ) -> None:
        self.app = app
        self.host = host.lower()
        self.port = port
        local_hosts = {f"{self.host}:{port}"}
        if port == 80:
            local_hosts.add(self.host)
        self.allowed_hosts = frozenset(local_hosts)
        self.settings = settings
        self._secret = secrets.token_bytes(32)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if not self._host_allowed(headers.get("host", "")):
            await self._reject(scope, receive, send, 400, "security.host_rejected")
            return

        method = str(scope.get("method", "GET")).upper()
        if method in UNSAFE_METHODS:
            origin = headers.get("origin")
            if origin is not None and not self._origin_allowed(
                origin, headers.get("sec-fetch-site")
            ):
                await self._reject(
                    scope, receive, send, 403, "security.origin_rejected", origin=origin
                )
                return

        session_id = _cookie_value(headers.get("cookie", ""), SESSION_COOKIE)
        new_session = session_id is None
        if session_id is None:
            session_id = secrets.token_hex(32)
        token = make_csrf_token(session_id, self._secret)
        scope.setdefault("state", {})["csrf_token"] = token

        downstream_receive = receive
        if method in UNSAFE_METHODS:
            content_type = headers.get("content-type", "")
            limit = MAX_UPLOAD_BYTES if _is_multipart(content_type) else MAX_FORM_BYTES
            body, too_large = await _read_body(receive, limit)
            if too_large:
                await self._reject(scope, receive, send, 413, "security.body_too_large")
                return
            if not csrf_token_valid(
                _form_token(body, content_type), session_id, self._secret
            ):
                await self._reject(scope, receive, send, 403, "security.csrf_rejected")
                return
            downstream_receive = _replay_receive(body, receive)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    response_headers.setdefault(name, value)
                content_type = response_headers.get("content-type", "")
                if "text/html" in content_type or "application/json" in content_type:
                    response_headers.setdefault("Cache-Control", "no-store")
                if new_session:
                    response_headers.append(
                        "set-cookie",
                        f"{SESSION_COOKIE}={session_id}; Path=/; HttpOnly;"
                        f" SameSite=Strict; Max-Age={SESSION_MAX_AGE}",
                    )
            await send(message)

        await self.app(scope, downstream_receive, send_with_headers)


    def _host_allowed(self, value: str) -> bool:
        return value.strip().lower() in self.allowed_hosts

    def _origin_allowed(self, value: str, fetch_site: str | None = None) -> bool:
        """Сравнивает Origin по схеме, хосту и порту (без строкового совпадения).

        Браузеры и расширения присылают один и тот же Origin по-разному:
        с завершающим слэшем или в другом регистре. `null`, чужая схема,
        хост или порт отклоняются.

        Отдельный случай — `Origin: null`: Chromium (включая Яндекс Браузер)
        обнуляет Origin у отправки формы, если документ отдан с
        `Referrer-Policy: no-referrer`, а этот заголовок требует MES-D117.
        Поэтому `null` принимается как «заголовок недоступен»: основной
        защитой остаётся CSRF-токен, а переходы, которые браузер помечает
        как `cross-site`, отклоняются.
        """
        text = value.strip()
        if not text or len(text) > 200:
            return False
        if text.lower() == "null":
            if fetch_site is None:
                return True
            return fetch_site.strip().lower() in {"same-origin", "none"}
        parts = urlsplit(text)
        if parts.scheme.lower() != "http" or parts.hostname is None:
            return False
        if parts.username or parts.password or parts.query or parts.fragment:
            return False
        if parts.path not in ("", "/"):
            return False
        try:
            port = parts.port or 80
        except ValueError:
            return False
        return parts.hostname.lower() == self.host and port == self.port

    async def _reject(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        status: int,
        code: str,
        *,
        origin: str | None = None,
    ) -> None:
        self._log_rejection(code, scope, origin)
        message = REJECTION_MESSAGES.get(code, "Запрос отклонён.")
        body = (
            '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            f"<title>{status} — MES</title></head><body>"
            f"<h1>Запрос отклонён</h1><p>{message}</p>"
            '<p><a href="/">На главную</a></p></body></html>'
        )
        response = HTMLResponse(
            body,
            status_code=status,
            headers={name: value for name, value in SECURITY_HEADERS},
        )
        response.headers["Cache-Control"] = "no-store"
        await response(scope, receive, send)

    def _log_rejection(self, code: str, scope: Scope, origin: str | None = None) -> None:
        """Запись отказа в техжурнал без токена и тела формы.

        Для отказа по Origin сохраняется полученное значение (URL без ПД),
        чтобы оператор видел причину; токен, куки и данные формы не пишутся.
        """
        if self.settings is None:
            return
        try:
            if not self.settings.db_path.exists():
                return
            details = {
                "method": str(scope.get("method", "")).upper(),
                "path": str(scope.get("path", ""))[:120],
            }
            if origin is not None:
                details["origin"] = sanitize_text(origin)[:120]
            conn = connect(self.settings.db_path)
            try:
                Journal(conn, self.settings.logs_dir, clock).tech(
                    "warning",
                    MODULE,
                    code,
                    REJECTION_MESSAGES.get(code, "Запрос отклонён"),
                    details,
                )
            finally:
                conn.close()
        except Exception:  # журналирование не должно влиять на сам отказ
            return


def install_security(app: FastAPI, settings: Settings) -> None:
    """Подключает защиту ко всем маршрутам приложения."""
    app.add_middleware(
        SecurityMiddleware, host=settings.host, port=settings.port, settings=settings
    )
