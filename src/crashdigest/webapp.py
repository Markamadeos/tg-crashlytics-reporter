"""HTTP-сервер Telegram Mini App для просмотра дневных non-fatal отчётов."""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, parse_qsl, urlparse

from crashdigest.non_fatal import REPORT_ID_RE, list_dates, load_report

INIT_DATA_MAX_AGE = 86400  # 24 часа: сессия Mini App должна обновляться
INIT_DATA_FUTURE_SKEW = 300
_HTML_PATH = Path(__file__).with_name("miniapp.html")


class AuthError(Exception):
    """Невалидный или просроченный Telegram initData."""


def verify_init_data(
    init_data: str,
    bot_token: str,
    *,
    now: float | None = None,
    max_age: int = INIT_DATA_MAX_AGE,
) -> int:
    """Проверяет криптографическую подпись Telegram WebApp initData и возвращает user_id."""
    if not init_data or not bot_token:
        raise AuthError("отсутствует initData")

    pairs = parse_qsl(init_data, keep_blank_values=True)
    received_hash = None
    data_pairs: list[tuple[str, str]] = []
    values: dict[str, str] = {}
    for key, value in pairs:
        if key == "hash":
            received_hash = value
        else:
            data_pairs.append((key, value))
            values[key] = value

    if not received_hash:
        raise AuthError("в initData отсутствует hash")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data_pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise AuthError("неверная подпись initData")

    try:
        auth_date = int(values.get("auth_date", ""))
    except ValueError:
        raise AuthError("некорректный auth_date") from None

    current = time.time() if now is None else now
    if current - auth_date > max_age or auth_date - current > INIT_DATA_FUTURE_SKEW:
        raise AuthError("initData просрочен")

    try:
        user = json.loads(values.get("user", ""))
    except ValueError:
        raise AuthError("некорректное поле user") from None

    user_id = user.get("id") if isinstance(user, dict) else None
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        raise AuthError("в initData нет числового user.id")
    return user_id


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(
    host: str,
    port: int,
    *,
    reports_dir: str | Path,
    bot_token: str,
    is_member: Callable[[int], bool],
    clock: Callable[[], float] = time.time,
) -> ThreadingHTTPServer:
    html_bytes = _HTML_PATH.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 — сигнатура stdlib
            # Никогда не логируем заголовки (там initData) и не шумим на /healthz.
            if self.path == "/healthz":
                return
            super().log_message(format, *args)

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _authorize(self) -> int | None:
            init_data = self.headers.get("X-Telegram-Init-Data", "")
            try:
                user_id = verify_init_data(init_data, bot_token, now=clock())
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
                return None

            try:
                allowed = is_member(user_id)
            except Exception:  # noqa: BLE001
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "не удалось проверить членство в канале"},
                )
                return None

            if not allowed:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "доступ только для участников канала"},
                )
                return None
            return user_id

        def do_GET(self) -> None:  # noqa: N802 — метод stdlib
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                # Telegram всегда передаёт tgWebAppStartParam при открытии Direct Link
                # кнопкой из канала. Прямой заход в браузере на / получает честный 404.
                start_param = (query.get("tgWebAppStartParam") or [""])[0].strip()
                if not REPORT_ID_RE.match(start_param):
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"404 Not Found"
                    )
                    return
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                return

            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/dates":
                if self._authorize() is None:
                    return
                self._send_json(HTTPStatus.OK, {"dates": list_dates(reports_dir)})
                return

            if path == "/api/report":
                if self._authorize() is None:
                    return
                requested = (query.get("date") or [""])[0].strip()
                if not requested:
                    dates = list_dates(reports_dir)
                    if not dates:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "отчётов пока нет"})
                        return
                    requested = dates[0]
                elif not REPORT_ID_RE.match(requested):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "некорректная дата"})
                    return

                report = load_report(reports_dir, requested)
                if report is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "отчёт за эту дату не найден"})
                    return
                self._send_json(HTTPStatus.OK, report)
                return

            self._send_bytes(
                HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"404 Not Found"
            )

    return _ReusableThreadingHTTPServer((host, port), Handler)


def start_in_background(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, name="miniapp-web", daemon=True)
    thread.start()
    return thread
