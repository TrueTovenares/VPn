"""Фабрика Flask-приложения и защитные middleware панели."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from flask import Flask, Response, abort, request
from werkzeug.serving import WSGIRequestHandler

from awgweb.core.config import ConfigError, PanelConfig, get_config, set_config
from awgweb.core.logging import get_logger, setup_logging

logger = get_logger("web")

_fails: dict[str, deque[float]] = defaultdict(deque)
_fails_lock = threading.Lock()


class QuietHandler(WSGIRequestHandler):
    """Скрыть версию Werkzeug/Python в заголовке Server."""

    def version_string(self) -> str:
        """Вернуть нейтральное имя сервера."""
        return "awg"


def client_ip() -> str:
    """IP клиента для rate-limit."""
    return request.remote_addr or "unknown"


def rate_limited(ip: str) -> bool:
    """Превышен ли лимит неудачных попыток входа для IP."""
    cfg = get_config()
    now = time.time()
    with _fails_lock:
        dq = _fails.get(ip)
        if not dq:
            return False
        while dq and now - dq[0] > cfg.fail_window:
            dq.popleft()
        if not dq:
            _fails.pop(ip, None)
            return False
        return len(dq) >= cfg.fail_max


def record_fail(ip: str) -> None:
    """Зафиксировать неудачную попытку входа."""
    cfg = get_config()
    now = time.time()
    with _fails_lock:
        dq = _fails[ip]
        while dq and now - dq[0] > cfg.fail_window:
            dq.popleft()
        dq.append(now)


def clear_fails(ip: str) -> None:
    """Сбросить счётчик неудачных попыток для IP."""
    with _fails_lock:
        _fails.pop(ip, None)


def clear_rate_limits() -> None:
    """Полностью очистить rate-limit (для тестов)."""
    with _fails_lock:
        _fails.clear()


def csrf_token() -> str:
    """CSRF-токен, производный от пароля панели."""
    cfg = get_config()
    return hmac.new(
        cfg.web_password.encode("utf-8"), b"awg-web-csrf-v1", hashlib.sha256
    ).hexdigest()


def _public_asset(path: str) -> bool:
    """Служебные иконки, которые iOS/Safari запрашивает без Basic-кредов."""
    return path == "/favicon.ico" or path.startswith("/apple-touch-icon")


def _auth_hook() -> Response | None:
    # Safari на iOS тянет favicon/apple-touch-icon отдельным процессом
    # (NetworkingExtension) без Authorization. Ответ 401 с WWW-Authenticate
    # вызывает второе окно пароля сразу после успешного входа. Отдаём 204.
    if request.method == "GET" and _public_asset(request.path):
        return Response(status=204)
    # Healthcheck для systemd/мониторинга: без пароля и без данных.
    if request.method == "GET" and request.path == "/healthz":
        return Response("ok\n", mimetype="text/plain")
    cfg = get_config()
    ip = client_ip()
    if rate_limited(ip):
        return Response(
            "Too many failed login attempts. Try again later.\n",
            429,
            {
                "Retry-After": str(cfg.fail_window),
                "Content-Type": "text/plain",
            },
        )
    authorization = request.authorization
    if authorization is not None:
        user_ok = hmac.compare_digest(
            (authorization.username or "").encode("utf-8"),
            cfg.web_user.encode("utf-8"),
        )
        pass_ok = hmac.compare_digest(
            (authorization.password or "").encode("utf-8"),
            cfg.web_password.encode("utf-8"),
        )
        if user_ok and pass_ok:
            clear_fails(ip)
            return None
        record_fail(ip)
    return Response(
        "Auth required",
        401,
        {"WWW-Authenticate": 'Basic realm="AWG", charset="UTF-8"'},
    )


def _csrf_hook() -> None:
    if request.method == "POST":
        token = request.form.get("csrf", "")
        expected = csrf_token()
        if not hmac.compare_digest(
            token.encode("utf-8"), expected.encode("utf-8")
        ):
            abort(400)


def _security_headers(response: Response) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return response


def create_app(cfg: PanelConfig | None = None) -> Flask:
    """Создать и настроить Flask-приложение панели.

    Параметры:
        cfg: готовая конфигурация; по умолчанию читается из окружения.

    Возвращает:
        Настроенный ``Flask`` с зарегистрированными маршрутами.

    Исключения:
        SystemExit: конфигурация некорректна (чтобы gunicorn показал причину).
    """
    setup_logging()
    if cfg is not None:
        set_config(cfg)
    try:
        active_cfg = get_config()
    except ConfigError as exc:
        raise SystemExit(f"FATAL: {exc}") from exc

    templates = Path(__file__).resolve().parents[1] / "templates"
    app = Flask(__name__, template_folder=str(templates))
    app.config["MAX_CONTENT_LENGTH"] = active_cfg.max_content_length
    clear_rate_limits()

    app.before_request(_auth_hook)
    app.before_request(_csrf_hook)
    app.after_request(_security_headers)

    from awgweb.web.routes import register_routes

    register_routes(app)
    logger.info("panel initialized on %s:%s", active_cfg.web_bind, active_cfg.web_port)
    return app
