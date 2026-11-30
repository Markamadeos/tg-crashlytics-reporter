import hashlib
import hmac
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlencode

import pytest

from crashdigest.crashlytics import IssueRow
from crashdigest.non_fatal import build_report, save_report
from crashdigest.webapp import AuthError, create_server, start_in_background, verify_init_data

BOT_TOKEN = "123456:TEST-BOT-TOKEN"
NOW = 1_700_000_000


def make_init_data(
    *,
    user_id=42,
    auth_date=NOW - 60,
    bot_token=BOT_TOKEN,
    extra=None,
):
    data = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Magway"}, separators=(",", ":")),
    }
    if extra:
        data.update(extra)
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**data, "hash": sig})


def test_verify_init_data_accepts_valid_signature():
    raw = make_init_data(user_id=777, auth_date=NOW - 10)
    assert verify_init_data(raw, BOT_TOKEN, now=NOW) == 777


def test_verify_init_data_rejects_wrong_token():
    raw = make_init_data(bot_token="other-token")
    with pytest.raises(AuthError):
        verify_init_data(raw, BOT_TOKEN, now=NOW)


def test_verify_init_data_rejects_tampered_user():
    raw = make_init_data(user_id=42).replace("42", "99")
    with pytest.raises(AuthError):
        verify_init_data(raw, BOT_TOKEN, now=NOW)


def test_verify_init_data_rejects_expired():
    raw = make_init_data(auth_date=NOW - 90_000)
    with pytest.raises(AuthError, match="просрочен"):
        verify_init_data(raw, BOT_TOKEN, now=NOW)


def test_verify_init_data_rejects_missing_hash():
    with pytest.raises(AuthError):
        verify_init_data("auth_date=100&user={}", BOT_TOKEN, now=NOW)


def _http_get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


@pytest.fixture
def running_server(tmp_path):
    start = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    row = IssueRow(
        issue_id="iss1", title="pkg.Foo.bar", subtitle="Err - msg",
        error_type="NON_FATAL", state="OPEN",
        last_seen_version="5.17.0", first_seen_version="5.15.0",
        events_count=123, impacted_users=45,
    )
    save_report(
        tmp_path,
        build_report(
            [row], report_date="2026-11-30", app_name="SberKids",
            project="p", app_id="a", start=start, end=end, versions=["5.17.0"],
        ),
    )

    state = {"allowed": {42}, "fail": False}

    def is_member(uid: int) -> bool:
        if state["fail"]:
            raise RuntimeError("telegram unreachable")
        return uid in state["allowed"]

    server = create_server(
        "127.0.0.1", 0,
        reports_dir=tmp_path,
        bot_token=BOT_TOKEN,
        is_member=is_member,
        clock=lambda: NOW,
    )
    port = server.server_address[1]
    start_in_background(server)
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def test_webapp_returns_404_without_telegram_start_param(running_server):
    base, _ = running_server
    # Прямой заход из браузера на / или с кривым параметром -> 404
    status, body = _http_get(f"{base}/")
    assert status == 404
    assert body == "404 Not Found"

    status, _ = _http_get(f"{base}/?tgWebAppStartParam=../evil")
    assert status == 404

    # С валидным start_param (дневным и недельным) отдаётся оболочка Mini App
    status, html = _http_get(f"{base}/?tgWebAppStartParam=2026-11-30")
    assert status == 200
    assert "telegram-web-app.js" in html
    assert "iss1" not in html  # данные не вшиваются в публичный HTML

    status, _ = _http_get(f"{base}/?tgWebAppStartParam=w_2026-11-30")
    assert status == 200

    status, body = _http_get(f"{base}/healthz")
    assert status == 200
    assert json.loads(body) == {"ok": True}


def test_webapp_enforces_init_data_and_channel_membership(running_server):
    base, state = running_server

    # Без авторизации -> 401
    status, _ = _http_get(f"{base}/api/dates")
    assert status == 401

    # Подпись валидна, но не участник канала -> 403
    outsider = make_init_data(user_id=999)
    status, _ = _http_get(f"{base}/api/dates", {"X-Telegram-Init-Data": outsider})
    assert status == 403

    # Участник канала -> 200
    member = make_init_data(user_id=42)
    status, body = _http_get(f"{base}/api/dates", {"X-Telegram-Init-Data": member})
    assert status == 200
    assert json.loads(body) == {"dates": ["2026-11-30"]}

    status, body = _http_get(f"{base}/api/report", {"X-Telegram-Init-Data": member})
    assert status == 200
    report = json.loads(body)
    assert report["date"] == "2026-11-30"
    assert report["issues"][0]["events"] == 123

    # Кривая дата -> 400, несуществующая -> 404
    status, _ = _http_get(f"{base}/api/report?date=../secret", {"X-Telegram-Init-Data": member})
    assert status == 400
    status, _ = _http_get(f"{base}/api/report?date=2026-01-01", {"X-Telegram-Init-Data": member})
    assert status == 404

    # Сбой Telegram API -> 503
    state["fail"] = True
    status, _ = _http_get(f"{base}/api/dates", {"X-Telegram-Init-Data": member})
    assert status == 503
