from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from crashdigest.config import Config
from crashdigest.crashlytics import (
    CrashEvent,
    CrashlyticsError,
    EventException,
    EventFrame,
    IssueRow,
)
from crashdigest.main import (
    Deps,
    _analyze_one,
    _catch_up_due,
    _log_startup_info,
    _run_startup_catch_up,
    _weekly_due,
    build_deps,
    run_once,
)
from crashdigest.state import State
from crashdigest.versions import AppVersion

NOW = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)

CFG = Config(
    project="example-prod", app_id="app-1",
    credentials_path="/secrets/google-service-account.json",
    bot_token="bt", chat_id="-100", proxy=None,
    error_types=("FATAL", "ANR"), schedule="0 10 * * *",
    state_path=":memory:", app_name="Example",
    version_window=3, weekly_top=5, weekly_weekday=0,
)


def row(issue_id):
    return IssueRow(
        issue_id=issue_id, title="t", subtitle="cls - msg", error_type="FATAL",
        state="OPEN", last_seen_version="5.0.0", first_seen_version="5.0.0",
        events_count=5, impacted_users=3,
    )


DEFAULT_FAKE_VERSIONS = [AppVersion("1.0.0", "1", "1.0.0 (1)")]

DEFAULT_FAKE_EVENT = CrashEvent(
    event_time="2026-08-26T09:00:00Z", platform="ANDROID",
    issue_title="SourceFile - a.b", issue_subtitle="cls - msg",
    exceptions=(EventException(
        type="java.lang.IllegalStateException", message="msg",
        frames=(EventFrame("com.example.Foo.bar", "Foo.kt", "10", "",
                           "DEVELOPER", True),),
        blamed=True, nested=False),),
    threads=(), blame_frame=None, app_version="5.15.0 (515)",
    device="Redmi 9", operating_system="Android (11)", os_version="11", memory="",
    process_state="FOREGROUND", orientation="portrait",
    breadcrumbs=(), logs=(), custom_keys=(), user="",
)

ANSWER = {"what_happened": "сломалось", "likely_cause": "потому что",
          "checks": ["проверить раз", "проверить два"]}

# Разбор включён: есть адрес шлюза, ключ и лимит. Лимит 2 — чтобы на трёх
# новых падениях было видно, что он соблюдается.
CFG_ANALYSIS = replace(
    CFG, llm_base_url="http://gw:3000/v1", llm_api_key="ag-key",
    llm_model="model-x", analyze_top=2,
)


class FakeLlm:
    def __init__(self, answer=None, error=None, answers=None):
        self.answer = ANSWER if answer is None else answer
        self.answers = answers
        self.error = error
        self.prompts = []

    def json_object(self, system, user):
        self.prompts.append(user)
        if self.answers is not None:
            item = self.answers.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if self.error:
            raise self.error
        return self.answer


class FakeCrashlytics:
    """Версии по умолчанию непустые: `_tracked_versions` теперь считается на
    каждом пути (включая bootstrap) и останавливает прогон, если каталог
    версий пуст — тесты этого файла, которым сам список версий безразличен,
    не должны спотыкаться об эту проверку.
    """

    def __init__(self, rows=None, error=None, versions=None, events=None,
                 event_error=None):
        self.rows = rows or []
        self.error = error
        self.calls = []
        self.versions = DEFAULT_FAKE_VERSIONS if versions is None else versions
        self.events = events or {}
        self.event_error = event_error
        self.event_calls = []

    def sample_event(self, issue_id, start, end, *, context):
        self.event_calls.append((issue_id, context))
        if self.event_error:
            raise self.event_error
        return self.events.get(issue_id, DEFAULT_FAKE_EVENT)

    def top_issues(self, start, end, error_types, versions=None):
        self.calls.append((start, end, error_types))
        if self.error:
            raise self.error
        return self.rows

    def list_versions(self, start, end):
        return self.versions


class FakeTelegram:
    """`linked`/`forward_id`/`cursor_error` настраивают путь комментариев;
    `trace` хранит порядок вызовов — он сам по себе инвариант (курсор обязан
    сниматься до отправки поста).
    """

    def __init__(self, error=None, linked="-1002222", forward_id=42,
                 cursor_error=None, comment_error=None):
        self.sent = []
        self.comments = []
        self.trace = []
        self.error = error
        self.linked = linked
        self.forward_id = forward_id
        self.cursor_error = cursor_error
        self.comment_error = comment_error

    def send(self, messages):
        if self.error:
            raise self.error
        self.trace.append("send")
        self.sent.extend(messages)
        return [1000 + index for index, _ in enumerate(messages)]

    def send_plain(self, messages):
        if self.error:
            raise self.error
        self.sent.extend(messages)

    def linked_chat_id(self):
        self.trace.append("linked")
        return self.linked

    def updates_cursor(self):
        self.trace.append("cursor")
        if self.cursor_error:
            raise self.cursor_error
        return 7

    def find_discussion_copy(self, post_id, *, cursor):
        self.trace.append(("find", post_id, cursor))
        return self.forward_id

    def send_comment(self, message, *, chat_id, reply_to):
        if self.comment_error:
            raise self.comment_error
        self.trace.append("comment")
        self.comments.append((message, chat_id, reply_to))


@pytest.fixture
def state(tmp_path):
    st = State(str(tmp_path / "s.db"))
    yield st
    st.close()


def test_new_issues_are_sent_and_recorded(state):
    tg = FakeTelegram()
    deps = Deps(crashlytics=FakeCrashlytics([row("a")]), state=state, telegram=tg)

    run_once(CFG, deps, now=NOW)

    assert tg.sent and "cls" in tg.sent[0]
    assert state.diff_new([row("a")]) == []
    assert state.window(NOW + timedelta(days=1))[0] == NOW


def test_second_run_reports_nothing_new(state):
    deps = Deps(crashlytics=FakeCrashlytics([row("a")]), state=state, telegram=FakeTelegram())
    run_once(CFG, deps, now=NOW)

    tg = FakeTelegram()
    deps2 = Deps(crashlytics=FakeCrashlytics([row("a")]), state=state, telegram=tg)
    run_once(CFG, deps2, now=NOW + timedelta(days=1))

    assert "нет" in tg.sent[0].lower()


def test_failed_delivery_does_not_advance_window(state):
    tg = FakeTelegram(error=RuntimeError("telegram down"))
    deps = Deps(crashlytics=FakeCrashlytics([row("a")]), state=state, telegram=tg)

    with pytest.raises(RuntimeError):
        run_once(CFG, deps, now=NOW)

    start, _, _ = state.window(NOW + timedelta(hours=1))
    assert start == NOW + timedelta(hours=1) - timedelta(days=1)


def test_api_failure_is_reported_to_channel_and_reraised(state):
    tg = FakeTelegram()
    deps = Deps(
        crashlytics=FakeCrashlytics(error=CrashlyticsError("HTTP 403: denied")),
        state=state, telegram=tg,
    )

    with pytest.raises(CrashlyticsError):
        run_once(CFG, deps, now=NOW)

    assert tg.sent and "403" in tg.sent[0]


def test_bootstrap_records_without_listing(state):
    tg = FakeTelegram()
    rows = [row(f"id{i}") for i in range(5)]
    deps = Deps(crashlytics=FakeCrashlytics(rows), state=state, telegram=tg)

    run_once(CFG, deps, now=NOW, bootstrap=True)

    assert "5" in tg.sent[0]
    assert "id0" not in tg.sent[0]
    assert state.diff_new(rows) == []


def test_failed_bootstrap_delivery_records_nothing(state):
    rows = [row(f"id{i}") for i in range(3)]
    tg = FakeTelegram(error=RuntimeError("telegram down"))
    deps = Deps(crashlytics=FakeCrashlytics(rows), state=state, telegram=tg)

    with pytest.raises(RuntimeError):
        run_once(CFG, deps, now=NOW, bootstrap=True)

    assert state.known_count() == 0          # ничего не запомнили
    assert state.diff_new(rows) == rows      # всё ещё новое


def test_bootstrap_uses_ninety_day_window(state):
    crash = FakeCrashlytics([])
    deps = Deps(crashlytics=crash, state=state, telegram=FakeTelegram())

    run_once(CFG, deps, now=NOW, bootstrap=True)

    start, end, error_types = crash.calls[0]
    assert (end - start).days == 90
    assert error_types == ("FATAL", "ANR")


def test_build_deps_uses_provided_telegram_when_given(service_account_key):
    sentinel = FakeTelegram()
    deps = build_deps(replace(CFG, credentials_path=service_account_key), telegram=sentinel)
    try:
        assert deps.telegram is sentinel
    finally:
        deps.state.close()


def test_build_deps_builds_default_telegram_when_not_given(service_account_key):
    deps = build_deps(replace(CFG, credentials_path=service_account_key))
    try:
        assert deps.telegram is not None
        assert deps.telegram is not deps.crashlytics
    finally:
        deps.state.close()


def test_build_deps_wires_llm_client_from_config(service_account_key):
    """Проводка config → LlmClient: адрес, ключ и модель должны доехать до
    клиента, иначе параметр compose не управляет ничем."""
    cfg = replace(CFG_ANALYSIS, credentials_path=service_account_key)
    deps = build_deps(cfg, telegram=FakeTelegram())
    try:
        assert deps.llm is not None
        assert deps.llm.model == "model-x"
    finally:
        deps.state.close()


def test_build_deps_leaves_llm_unset_when_analysis_is_off(service_account_key):
    deps = build_deps(replace(CFG, credentials_path=service_account_key),
                      telegram=FakeTelegram())
    try:
        assert deps.llm is None
    finally:
        deps.state.close()


def test_catch_up_due_when_never_succeeded():
    assert _catch_up_due(None, NOW, "0 10 * * *") is True


def test_catch_up_due_when_next_scheduled_run_already_passed():
    last = datetime(2026, 8, 24, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 8, 26, 11, 0, tzinfo=timezone.utc)  # прогон 25-го пропущен
    assert _catch_up_due(last, now, "0 10 * * *") is True


def test_catch_up_not_due_when_next_scheduled_run_still_ahead():
    last = datetime(2026, 8, 26, 9, 0, tzinfo=timezone.utc)
    now = datetime(2026, 8, 26, 9, 30, tzinfo=timezone.utc)
    assert _catch_up_due(last, now, "0 10 * * *") is False


def test_catch_up_not_due_on_evening_restart_when_last_success_stored_in_utc():
    """Регрессия: State хранит last_success_at в UTC (07:00 UTC = 10:00 MSK).

    Вечерний перезапуск в 22:50 MSK в тот же день НЕ должен считать, что
    дневной отчёт пропущен: без перевода last_success в локальную зону
    croniter видел 07:00 и назначал следующий запуск на 10:00 UTC (13:00 MSK).
    """
    msk = ZoneInfo("Europe/Moscow")
    last_utc = datetime(2026, 11, 23, 7, 0, 2, tzinfo=timezone.utc)  # 10:00:02 MSK
    evening_msk = datetime(2026, 11, 23, 22, 50, tzinfo=msk)
    assert _catch_up_due(last_utc, evening_msk, "0 10 * * *") is False


def test_catch_up_due_next_day_evening_when_last_success_stored_in_utc():
    """Настоящий пропуск: последний прогон был вчера в 10:00 MSK, сегодня 10:00 пропущено."""
    msk = ZoneInfo("Europe/Moscow")
    yesterday_utc = datetime(2026, 11, 22, 7, 0, 2, tzinfo=timezone.utc)
    today_evening_msk = datetime(2026, 11, 23, 22, 50, tzinfo=msk)
    assert _catch_up_due(yesterday_utc, today_evening_msk, "0 10 * * *") is True


def test_catch_up_not_due_with_negative_utc_offset():
    """Проверка обратной стороны: отрицательное смещение UTC (например, New York)."""
    ny = ZoneInfo("America/New_York")
    # 10:00:02 EST = 15:00:02 UTC
    last_utc = datetime(2026, 11, 23, 15, 0, 2, tzinfo=timezone.utc)
    evening_ny = datetime(2026, 11, 23, 22, 0, tzinfo=ny)
    assert _catch_up_due(last_utc, evening_ny, "0 10 * * *") is False


def test_log_startup_info_writes_stdout_without_telegram(state, capsys):
    tg = FakeTelegram()
    deps = Deps(crashlytics=FakeCrashlytics(), state=state, telegram=tg)

    _log_startup_info(CFG, deps, now=NOW)

    out = capsys.readouterr().out
    assert "0 10 * * *" in out
    assert "ещё не было" in out
    assert tg.sent == []


def test_log_startup_info_reports_last_success_and_model(state, capsys):
    last = NOW - timedelta(days=1)
    state.mark_success(last)
    tg = FakeTelegram()
    deps = Deps(crashlytics=FakeCrashlytics(), state=state, telegram=tg)

    _log_startup_info(CFG_ANALYSIS, deps, now=NOW)

    out = capsys.readouterr().out
    assert last.astimezone(NOW.tzinfo).isoformat(timespec="seconds") in out
    assert "model-x" in out
    assert tg.sent == []


def test_daemon_startup_sends_nothing_on_evening_restart(monkeypatch, tmp_path):
    """Сквозная проверка daemon-старта: ни стартового сообщения, ни лишнего
    вечернего дейли-отчёта, если сегодняшний прогон уже был в 10:00 MSK."""
    msk = ZoneInfo("Europe/Moscow")
    db_path = str(tmp_path / "state.db")
    st = State(db_path)
    st.mark_success(datetime(2026, 11, 23, 7, 0, 2, tzinfo=timezone.utc))
    st.close()

    monkeypatch.setenv("TZ", "Europe/Moscow")
    monkeypatch.setenv("CRASHLYTICS_PROJECT", "p")
    monkeypatch.setenv("CRASHLYTICS_APP_ID", "a")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/secrets/sa.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bt")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setenv("SCHEDULE", "0 10 * * *")
    monkeypatch.setenv("STATE_PATH", db_path)

    tg = FakeTelegram()
    crash = FakeCrashlytics([row("a")])

    import crashdigest.main as main_mod

    monkeypatch.setattr(main_mod, "Telegram", lambda *a, **kw: tg)
    monkeypatch.setattr(
        main_mod, "build_deps",
        lambda cfg, telegram=None: Deps(crashlytics=crash, state=State(cfg.state_path), telegram=tg),
    )
    monkeypatch.setattr(main_mod, "local_clock", lambda: datetime(2026, 11, 23, 22, 50, tzinfo=msk))
    monkeypatch.setattr(main_mod, "install_sigterm_handler", lambda: (lambda: True))

    code = main_mod.main([])

    assert code == 0
    assert tg.sent == []
    assert crash.calls == []


def test_startup_catch_up_runs_job_when_never_succeeded(state):
    tg = FakeTelegram()
    crash = FakeCrashlytics([row("a")])
    deps = Deps(crashlytics=crash, state=state, telegram=tg)

    _run_startup_catch_up(CFG, deps, now=NOW)

    assert crash.calls
    assert tg.sent


def test_startup_catch_up_skips_when_not_overdue(state):
    state.mark_success(NOW - timedelta(minutes=5))
    tg = FakeTelegram()
    crash = FakeCrashlytics([row("a")])
    deps = Deps(crashlytics=crash, state=state, telegram=tg)

    _run_startup_catch_up(CFG, deps, now=NOW - timedelta(minutes=4))

    assert not crash.calls


def test_startup_catch_up_failure_does_not_prevent_daemon_start(state):
    tg = FakeTelegram(error=RuntimeError("down"))
    crash = FakeCrashlytics([row("a")])
    deps = Deps(crashlytics=crash, state=state, telegram=tg)

    _run_startup_catch_up(CFG, deps, now=NOW)  # не бросает наружу


def test_main_reports_build_deps_failure_to_channel_and_exits_1(monkeypatch):
    """`State(cfg.state_path)` может упасть (/data read-only), и это не
    должно кончиться голым traceback + перезапуском по кругу.
    """
    monkeypatch.setenv("CRASHLYTICS_PROJECT", "p")
    monkeypatch.setenv("CRASHLYTICS_APP_ID", "a")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/secrets/google-service-account.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bt")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")

    sent = []

    class FakeTG:
        def __init__(self, *a, **kw):
            pass

        def send(self, messages):
            sent.extend(messages)

        def send_plain(self, messages):
            sent.extend(messages)

    def boom(cfg, *, telegram=None):
        raise RuntimeError("disk is read-only")

    monkeypatch.setattr("crashdigest.main.Telegram", FakeTG)
    monkeypatch.setattr("crashdigest.main.build_deps", boom)

    import crashdigest.main as main_mod

    code = main_mod.main(["--once"])

    assert code == 1
    assert sent and "disk is read-only" in sent[0]


def test_build_deps_failure_reports_through_send_plain_not_send(monkeypatch):
    """`main.py:298` шлёт «контейнер не запустился» через sendMessage, а не
    rich: это может быть отказ именно rich-формата, и его обязан пережить
    другой канал доставки.

    В отличие от `test_main_reports_build_deps_failure_to_channel_and_exits_1`,
    FakeTG здесь считает вызовы `send` и `send_plain` раздельно — общий
    список `sent` не различает, каким методом ушло сообщение.
    """
    monkeypatch.setenv("CRASHLYTICS_PROJECT", "p")
    monkeypatch.setenv("CRASHLYTICS_APP_ID", "a")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/secrets/google-service-account.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bt")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")

    calls = {"rich": 0, "plain": 0}

    class FakeTG:
        def __init__(self, *a, **kw):
            pass

        def send(self, messages):
            calls["rich"] += 1

        def send_plain(self, messages):
            calls["plain"] += 1

    def boom(cfg, *, telegram=None):
        raise RuntimeError("disk is read-only")

    monkeypatch.setattr("crashdigest.main.Telegram", FakeTG)
    monkeypatch.setattr("crashdigest.main.build_deps", boom)

    import crashdigest.main as main_mod

    code = main_mod.main(["--once"])

    assert code == 1
    assert calls["plain"] == 1, "сбой старта обязан идти через sendMessage"
    assert calls["rich"] == 0, "sendRichMessage мог сломаться сам — им нельзя сообщать о его же отказе"


class FakeCrashlyticsWithVersions:
    def __init__(self, versions, issues_by_call=None, error=None):
        self.versions = versions
        self.issues_by_call = issues_by_call or []
        self.error = error
        self.calls = []
        self.version_calls = []

    def list_versions(self, start, end):
        self.version_calls.append((start, end))
        return self.versions

    def top_issues(self, start, end, error_types, versions=None):
        self.calls.append((start, end, error_types, versions))
        if self.error:
            raise self.error
        if self.issues_by_call:
            return self.issues_by_call.pop(0)
        return []


def av(display, build):
    return AppVersion(display, build, f"{display} ({build})")


VERSIONS = [av("5.15.0", "2026082001"), av("5.14.0", "2026072901"),
            av("5.13.1", "2026063001"), av("4.7.0", "10430")]


def test_daily_run_filters_by_recent_versions(state):
    crash = FakeCrashlyticsWithVersions(VERSIONS, [[row("a")]])
    tg = FakeTelegram()
    run_once(CFG, Deps(crashlytics=crash, state=state, telegram=tg), now=NOW)

    _, _, _, versions = crash.calls[0]
    assert versions == [
        "5.15.0 (2026082001)",
        "5.14.0 (2026072901)",
        "5.13.1 (2026063001)",
    ]
    assert "5\\.15\\.0, 5\\.14\\.0, 5\\.13\\.1" in tg.sent[0]


def test_weekly_report_sent_on_configured_weekday(state):
    """В понедельник уходит недельный отчёт, и версии в нём в обеих формах."""
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)
    assert monday.weekday() == 0
    crash = FakeCrashlyticsWithVersions(VERSIONS, [[row("a")], [row("a")], []])
    tg = FakeTelegram()

    run_once(CFG, Deps(crashlytics=crash, state=state, telegram=tg), now=monday)

    assert any("Фон за неделю" in m for m in tg.sent)

    # Оба недельных запроса, как и дневной, обязаны уйти с билд-номерами:
    # без них фильтр не сузит выборку и числа «было → стало» посчитаются
    # по всем версиям.
    expected = [
        "5.15.0 (2026082001)",
        "5.14.0 (2026072901)",
        "5.13.1 (2026063001)",
    ]
    daily_call, weekly_cur_call, weekly_prev_call = crash.calls[:3]
    assert daily_call[3] == expected
    assert weekly_cur_call[3] == expected
    assert weekly_prev_call[3] == expected

    # А в сообщении — голые версии без билдов.
    # В новом Markdown-формате версии с экранированными точками: 5\.15\.0, 5\.14\.0, 5\.13\.1
    # This matches the sibling daily test's strength: check the complete list, not just first version.
    assert "5\\.15\\.0, 5\\.14\\.0, 5\\.13\\.1" in tg.sent[1]


def test_weekly_report_not_sent_on_other_days(state):
    tuesday = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    assert tuesday.weekday() == 1
    crash = FakeCrashlyticsWithVersions(VERSIONS, [[row("a")]])
    tg = FakeTelegram()

    run_once(CFG, Deps(crashlytics=crash, state=state, telegram=tg), now=tuesday)

    assert not any("Фон за неделю" in m for m in tg.sent)


def test_weekly_failure_does_not_break_daily(state):
    """Недельный отчёт — дополнение; его падение не должно ронять прогон."""
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)

    class HalfBroken(FakeCrashlyticsWithVersions):
        def top_issues(self, start, end, error_types, versions=None):
            self.calls.append((start, end, error_types, versions))
            if len(self.calls) == 1:
                return [row("a")]
            raise CrashlyticsError("недельный запрос упал")

    crash = HalfBroken(VERSIONS)
    tg = FakeTelegram()
    run_once(CFG, Deps(crashlytics=crash, state=state, telegram=tg), now=monday)

    assert state.last_success_at() == monday      # дневной прогон засчитан
    assert any("Новые падения" in m or "новых падений нет" in m for m in tg.sent)
    assert any("Недельный отчёт не собран" in m for m in tg.sent)


def test_empty_version_list_stops_the_run(state):
    """Пустой каталог версий обязан останавливать прогон, а не отключать фильтр.

    Без этой проверки запрос уходил бы без filter.version.displayNames: числа
    считались бы по всем версиям, сообщение выглядело бы здоровым, а record()
    необратимо записал бы старые issue в состояние.
    """
    tg = FakeTelegram()
    deps = Deps(crashlytics=FakeCrashlyticsWithVersions([]), state=state, telegram=tg)

    with pytest.raises(CrashlyticsError):
        run_once(CFG, deps, now=NOW)

    assert state.last_success_at() is None
    assert tg.sent, "об отказе обязаны сообщить в канал"


def test_list_versions_failure_stops_the_run(state):
    class Broken(FakeCrashlyticsWithVersions):
        def list_versions(self, start, end):
            raise CrashlyticsError("HTTP 500")

    tg = FakeTelegram()
    deps = Deps(crashlytics=Broken(VERSIONS), state=state, telegram=tg)

    with pytest.raises(CrashlyticsError):
        run_once(CFG, deps, now=NOW)

    assert state.last_success_at() is None
    assert tg.sent


def test_bootstrap_is_version_filtered(state):
    crash = FakeCrashlyticsWithVersions(VERSIONS, [[row("a")]])
    deps = Deps(crashlytics=crash, state=state, telegram=FakeTelegram())

    run_once(CFG, deps, now=NOW, bootstrap=True)

    _, _, _, versions = crash.calls[0]
    assert versions == [
        "5.15.0 (2026082001)",
        "5.14.0 (2026072901)",
        "5.13.1 (2026063001)",
    ]


def test_weekly_due_on_the_configured_weekday_when_never_sent():
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)
    assert _weekly_due(None, monday, 0) is True


def test_weekly_not_due_on_other_days_when_never_sent():
    tuesday = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    assert _weekly_due(None, tuesday, 0) is False


def test_weekly_not_due_again_the_same_day():
    """Рестарт в понедельник не должен слать отчёт дважды."""
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)
    sent = datetime(2026, 8, 31, 8, 0, tzinfo=timezone.utc)
    assert _weekly_due(sent, monday, 0) is False


def test_weekly_due_after_a_missed_week_even_on_another_day():
    """Пропущенный понедельник не теряется: неделя прошла — шлём."""
    sent = datetime(2026, 8, 24, 10, 0, tzinfo=timezone.utc)
    tuesday = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    assert _weekly_due(sent, tuesday, 0) is True




def test_catch_up_send_does_not_move_the_anchor_day():
    """Догоняющая отправка во вторник не должна утащить якорь на вторник.

    Следующий плановый понедельник наступает через шесть дней, а не семь,
    поэтому условие «прошла неделя» его бы пропустило — и дальше отчёт
    навсегда уезжал бы на вторник, потом на среду и так далее.
    """
    caught_up_tuesday = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    next_monday = datetime(2026, 9, 7, 10, 0, tzinfo=timezone.utc)
    assert (next_monday - caught_up_tuesday).days == 6
    assert _weekly_due(caught_up_tuesday, next_monday, 0) is True


def test_weekly_send_is_recorded_in_state(state):
    """Без записи факта отправки рестарт в понедельник шлёт отчёт дважды."""
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)
    crash = FakeCrashlyticsWithVersions(VERSIONS, [[row("a")], [row("a")], []])

    run_once(CFG, Deps(crashlytics=crash, state=state, telegram=FakeTelegram()), now=monday)

    assert state.last_weekly_at() == monday

    # Второй прогон в тот же понедельник — уже без отчёта.
    crash2 = FakeCrashlyticsWithVersions(VERSIONS, [[row("b")], [row("b")], []])
    tg2 = FakeTelegram()
    run_once(CFG, Deps(crashlytics=crash2, state=state, telegram=tg2),
             now=monday.replace(hour=11))

    assert not any("Фон за неделю" in m for m in tg2.sent)


def test_failures_go_through_send_plain(state):
    """Сообщение об отказе обязано идти старым методом, а не rich."""
    calls = {"rich": 0, "plain": 0}

    class TG:
        def send(self, messages):
            calls["rich"] += 1

        def send_plain(self, messages):
            calls["plain"] += 1

    class Broken(FakeCrashlyticsWithVersions):
        def list_versions(self, start, end):
            raise CrashlyticsError("HTTP 500")

    deps = Deps(crashlytics=Broken(VERSIONS), state=state, telegram=TG())
    with pytest.raises(CrashlyticsError):
        run_once(CFG, deps, now=NOW)

    assert calls["plain"] == 1, "об отказе сообщаем через sendMessage"
    assert calls["rich"] == 0


def test_main_reports_unreadable_key_to_channel_at_startup(monkeypatch, tmp_path):
    """Ключ читается при сборке зависимостей: не смонтированный файл должен
    прийти в канал сразу при старте, а не в плановый час прогона.
    """
    missing = str(tmp_path / "google-service-account.json")
    monkeypatch.setenv("CRASHLYTICS_PROJECT", "p")
    monkeypatch.setenv("CRASHLYTICS_APP_ID", "a")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", missing)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bt")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setenv("STATE_PATH", ":memory:")

    sent = []

    class FakeTG:
        def __init__(self, *a, **kw):
            pass

        def send(self, messages):
            sent.extend(messages)

        def send_plain(self, messages):
            sent.extend(messages)

    monkeypatch.setattr("crashdigest.main.Telegram", FakeTG)

    import crashdigest.main as main_mod

    code = main_mod.main(["--once"])

    assert code == 1
    assert sent and missing in sent[0]


# --- разбор крашей в комментариях ------------------------------------------

def analysis_deps(state, *, rows=None, tg=None, llm=None, crashlytics=None):
    return Deps(
        crashlytics=crashlytics or FakeCrashlytics(rows if rows is not None else [row("id1")]),
        state=state,
        telegram=tg or FakeTelegram(),
        llm=llm or FakeLlm(),
    )


def test_comment_is_posted_under_the_digest_post(state):
    tg, llm = FakeTelegram(), FakeLlm()
    deps = analysis_deps(state, tg=tg, llm=llm)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert len(tg.comments) == 1
    message, chat_id, reply_to = tg.comments[0]
    assert chat_id == "-1002222"        # группа обсуждений, не канал
    assert reply_to == 42               # автофорвард поста, не сам пост
    assert "Что произошло" in message
    assert "сломалось" in message


def test_cursor_is_taken_before_the_post_is_sent(state):
    """Иначе автофорвард может прийти раньше, чем мы узнаем, с какого места
    смотреть обновления, — и мы его не увидим."""
    tg = FakeTelegram()
    run_once(CFG_ANALYSIS, analysis_deps(state, tg=tg), now=NOW)
    assert tg.trace.index("cursor") < tg.trace.index("send")


def test_analysis_respects_the_limit(state):
    rows = [row("id1"), row("id2"), row("id3")]
    tg = FakeTelegram()
    deps = analysis_deps(state, rows=rows, tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert len(tg.comments) == CFG_ANALYSIS.analyze_top == 2


def test_configured_context_reaches_the_parser(state):
    """CRASH_CONTEXT — единственный рубеж приватности: readMask живой API не
    принимает, и отбор блоков делает parse_event по этому значению."""
    crashlytics = FakeCrashlytics([row("id1")])
    deps = analysis_deps(state, crashlytics=crashlytics)

    run_once(replace(CFG_ANALYSIS, crash_context=("logs",)), deps, now=NOW)

    _, context = crashlytics.event_calls[0]
    assert context == ("logs",)


def test_one_broken_analysis_does_not_lose_the_others(state):
    """Поштучная изоляция: один отказ шлюза не должен лишить разбора
    остальные падения того же прогона."""
    tg = FakeTelegram()
    llm = FakeLlm(answers=[RuntimeError("шлюз икнул"), ANSWER])
    deps = analysis_deps(state, rows=[row("id1"), row("id2")], tg=tg, llm=llm)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert len(tg.comments) == 1
    assert not any("не собран" in m for m in tg.sent)   # в канал не паникуем


def test_issue_without_sample_event_is_skipped_quietly(state):
    tg = FakeTelegram()
    crashlytics = FakeCrashlytics([row("id1")], events={"id1": None})
    deps = analysis_deps(state, tg=tg, crashlytics=crashlytics)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert tg.comments == []
    assert any("Новые падения" in m for m in tg.sent)


def test_digest_survives_channel_without_discussion_group(state):
    """Главный инвариант: разбор — надстройка. Его отказ не отменяет ни
    доставленный пост, ни зафиксированное состояние."""
    tg = FakeTelegram(linked=None)
    deps = analysis_deps(state, tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert any("Новые падения" in m for m in tg.sent)
    assert any("Разбор крашей не собран" in m for m in tg.sent)
    assert tg.comments == []
    assert state.last_success_at() is not None


def test_digest_survives_missing_automatic_forward(state):
    tg = FakeTelegram(forward_id=None)
    deps = analysis_deps(state, tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert any("Новые падения" in m for m in tg.sent)
    assert any("Разбор крашей не собран" in m for m in tg.sent)
    assert state.last_success_at() is not None


def test_failure_message_names_the_admin_rights_cause(state):
    tg = FakeTelegram(forward_id=None)
    run_once(CFG_ANALYSIS, analysis_deps(state, tg=tg), now=NOW)
    assert any("не админ в группе обсуждений" in m for m in tg.sent)


def test_digest_survives_unreachable_updates_api(state):
    """getUpdates нужен только разбору. Пост с таблицей обязан уйти даже при
    висящем webhook'е — иначе новая возможность ломает старую."""
    tg = FakeTelegram(cursor_error=RuntimeError("webhook активен"))
    deps = analysis_deps(state, tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert any("Новые падения" in m for m in tg.sent)
    assert state.last_success_at() is not None


def test_sample_event_failure_does_not_break_the_run(state):
    tg = FakeTelegram()
    crashlytics = FakeCrashlytics([row("id1")],
                                 event_error=CrashlyticsError("403"))
    deps = analysis_deps(state, tg=tg, crashlytics=crashlytics)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert any("Новые падения" in m for m in tg.sent)
    assert state.last_success_at() is not None
    assert tg.comments == []


def test_analysis_disabled_touches_nothing(state):
    """Предохранитель для прода: без ключа шлюза контейнер обязан вести себя
    в точности как до появления разбора."""
    tg, llm = FakeTelegram(), FakeLlm()
    crashlytics = FakeCrashlytics([row("id1")])
    deps = Deps(crashlytics=crashlytics, state=state, telegram=tg, llm=llm)

    run_once(CFG, deps, now=NOW)       # CFG без LLM_API_KEY

    assert tg.comments == []
    assert llm.prompts == []
    assert crashlytics.event_calls == []
    assert "cursor" not in tg.trace and "linked" not in tg.trace


def test_bootstrap_does_not_analyze(state):
    tg = FakeTelegram()
    deps = analysis_deps(state, tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW, bootstrap=True)

    assert tg.comments == []


def test_no_new_crashes_means_no_comments(state):
    tg = FakeTelegram()
    deps = analysis_deps(state, rows=[], tg=tg)

    run_once(CFG_ANALYSIS, deps, now=NOW)

    assert tg.comments == []
    # Курсор в тихие сутки не снимается вовсе: разбирать нечего, и запрос был
    # бы ежедневной тратой, умеющей отказывать на пустом месте.
    assert "cursor" not in tg.trace


def test_log_startup_info_stays_silent_about_disabled_analysis(state, capsys):
    deps = Deps(crashlytics=FakeCrashlytics(), state=state, telegram=FakeTelegram())
    _log_startup_info(CFG, deps, now=NOW)
    assert "разбор=" not in capsys.readouterr().out


# --- отладочный путь --analyze --------------------------------------------

def test_analyze_one_prints_without_sending(state, capsys):
    tg = FakeTelegram()
    deps = analysis_deps(state, tg=tg)

    assert _analyze_one(CFG_ANALYSIS, deps, "id1", now=NOW, dry_run=True) == 0

    assert "Что произошло" in capsys.readouterr().out
    assert tg.sent == [] and tg.comments == []


def test_analyze_one_sends_as_plain_message(state):
    """У разбора по требованию нет поста, под которым он был бы
    комментарием, — уходит обычным сообщением."""
    tg = FakeTelegram()
    deps = analysis_deps(state, tg=tg)

    assert _analyze_one(CFG_ANALYSIS, deps, "id1", now=NOW, dry_run=False) == 0

    assert len(tg.sent) == 1 and "Что произошло" in tg.sent[0]
    assert tg.comments == []


def test_analyze_one_uses_real_issue_numbers(state):
    deps = analysis_deps(state, rows=[row("id1")])
    _analyze_one(CFG_ANALYSIS, deps, "id1", now=NOW, dry_run=True)
    assert "Событий: 5, затронуто пользователей: 3" in deps.llm.prompts[0]


def test_analyze_one_works_for_issue_absent_from_report(state, capsys):
    """Руками разбирают как раз то, чего нет в отслеживаемых версиях. Отсутствие
    строки отчёта обедняет числа, но не отменяет разбор по стектрейсу."""
    deps = analysis_deps(state, rows=[row("other")])

    assert _analyze_one(CFG_ANALYSIS, deps, "id1", now=NOW, dry_run=True) == 0
    assert "Что произошло" in capsys.readouterr().out


def test_analyze_one_reports_when_no_event_found(state):
    crashlytics = FakeCrashlytics([row("id1")], events={"id1": None})
    deps = analysis_deps(state, crashlytics=crashlytics)
    assert _analyze_one(CFG_ANALYSIS, deps, "id1", now=NOW, dry_run=True) == 1


# --- non-fatal Mini App отчёт ----------------------------------------------

def test_non_fatal_report_saved_and_button_attached(state, tmp_path):
    nf_dir = tmp_path / "non_fatal"
    cfg = replace(
        CFG,
        non_fatal_miniapp_url="https://t.me/test_bot/reports",
        non_fatal_dir=str(nf_dir),
    )
    nf_row = replace(row("nf-1"), error_type="NON_FATAL", events_count=99)

    class MultiCrash(FakeCrashlytics):
        def top_issues(self, start, end, error_types, versions=None):
            self.calls.append((start, end, error_types))
            return [nf_row] if error_types == ("NON_FATAL",) else [row("fat-1")]

    markups = []

    class CaptureTG(FakeTelegram):
        def send(self, messages, *, reply_markup=None):
            markups.append(reply_markup)
            return super().send(messages)

    tg = CaptureTG()
    run_once(cfg, Deps(crashlytics=MultiCrash(), state=state, telegram=tg), now=NOW)

    # Non-fatal сохранился, кнопка ушла с постом, а state.db не тронут non-fatal'ом.
    assert (nf_dir / "2026-08-26.json").is_file()
    assert markups[0]["inline_keyboard"][0][0]["url"] == (
        "https://t.me/test_bot/reports?startapp=2026-08-26"
    )
    assert state.diff_new([nf_row]) == [nf_row]


def test_non_fatal_failure_does_not_block_fatal_digest(state, tmp_path):
    cfg = replace(
        CFG,
        non_fatal_miniapp_url="https://t.me/test_bot/reports",
        non_fatal_dir=str(tmp_path / "nf"),
    )

    class FailingNF(FakeCrashlytics):
        def top_issues(self, start, end, error_types, versions=None):
            if error_types == ("NON_FATAL",):
                raise CrashlyticsError("nf boom")
            return [row("fat-1")]

    tg = FakeTelegram()
    run_once(cfg, Deps(crashlytics=FailingNF(), state=state, telegram=tg), now=NOW)

    assert any("Новые падения" in m for m in tg.sent)
    assert any("Non-fatal отчёт не собран" in m for m in tg.sent)
    assert state.last_success_at() == NOW


def test_weekly_non_fatal_report_saved_and_button_attached(state, tmp_path):
    monday = datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc)
    nf_dir = tmp_path / "non_fatal"
    cfg = replace(
        CFG,
        non_fatal_miniapp_url="https://t.me/test_bot/reports",
        non_fatal_dir=str(nf_dir),
    )
    nf_cur = replace(row("nf-1"), error_type="NON_FATAL", events_count=200)
    nf_prev = replace(row("nf-1"), error_type="NON_FATAL", events_count=150)

    class WeeklyCrash(FakeCrashlytics):
        def __init__(self):
            super().__init__([row("fat-1")])
            self.nf_calls = 0

        def top_issues(self, start, end, error_types, versions=None):
            self.calls.append((start, end, error_types))
            if error_types == ("NON_FATAL",):
                self.nf_calls += 1
                # 1-й — дневной, 2-й — текущая неделя, 3-й — прошлая неделя
                return [nf_prev] if self.nf_calls == 3 else [nf_cur]
            return [row("fat-1")]

    markups = []

    class CaptureTG(FakeTelegram):
        def send(self, messages, *, reply_markup=None):
            markups.append(reply_markup)
            return super().send(messages)

    tg = CaptureTG()
    run_once(cfg, Deps(crashlytics=WeeklyCrash(), state=state, telegram=tg), now=monday)

    assert (nf_dir / "2026-08-31.json").is_file()
    assert (nf_dir / "w_2026-08-31.json").is_file()
    # Первый пост — дневной, второй — недельный со своей кнопкой
    assert len(markups) == 2
    assert markups[0]["inline_keyboard"][0][0]["url"].endswith("startapp=2026-08-31")
    assert markups[1]["inline_keyboard"][0][0]["url"].endswith("startapp=w_2026-08-31")
    assert "неделю" in markups[1]["inline_keyboard"][0][0]["text"]


def test_analysis_appends_comments_button_when_miniapp_button_present(state, tmp_path):
    """Inline-кнопка Mini App скрывает плашку комментариев в канале — после
    отправки разборов пост получает вторую кнопку со ссылкой на ветку."""
    cfg = replace(
        CFG_ANALYSIS,
        non_fatal_miniapp_url="https://t.me/test_bot/reports",
        non_fatal_dir=str(tmp_path / "nf"),
    )
    nf_row = replace(row("nf-1"), error_type="NON_FATAL", events_count=99)

    class MultiCrash(FakeCrashlytics):
        def top_issues(self, start, end, error_types, versions=None):
            return [nf_row] if error_types == ("NON_FATAL",) else [row("a"), row("b")]

    class MarkupTG(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.edited = []

        def send(self, messages, *, reply_markup=None):
            return super().send(messages)

        def send_comment(self, message, *, chat_id, reply_to):
            super().send_comment(message, chat_id=chat_id, reply_to=reply_to)
            return 500 + len(self.comments)

        def comment_url(self, post_id, comment_id):
            return f"https://t.me/c/999/{post_id}?comment={comment_id}"

        def edit_reply_markup(self, message_id, reply_markup):
            self.edited.append((message_id, reply_markup))

    tg = MarkupTG()
    deps = analysis_deps(state, crashlytics=MultiCrash(), tg=tg)
    run_once(cfg, deps, now=NOW)

    assert len(tg.comments) == 2
    assert len(tg.edited) == 1
    msg_id, markup = tg.edited[0]
    assert msg_id == 1000
    kb = markup["inline_keyboard"]
    assert len(kb) == 2
    assert kb[0][0]["url"] == "https://t.me/test_bot/reports?startapp=2026-08-26"
    assert kb[1][0]["text"] == "💬 Разбор от LLM (2)"
    assert kb[1][0]["url"] == "https://t.me/c/999/1000?comment=501"


def test_analysis_without_miniapp_does_not_edit_reply_markup(state):
    """Без кнопки Mini App нативная плашка комментариев в канале на месте."""
    class GuardTG(FakeTelegram):
        def send_comment(self, message, *, chat_id, reply_to):
            super().send_comment(message, chat_id=chat_id, reply_to=reply_to)
            return 501

        def edit_reply_markup(self, message_id, reply_markup):
            raise AssertionError("edit_reply_markup не должен вызываться без reply_markup")

    deps = analysis_deps(state, rows=[row("a")], tg=GuardTG())
    run_once(CFG_ANALYSIS, deps, now=NOW)
    assert len(deps.telegram.comments) == 1


def test_edit_reply_markup_failure_does_not_fail_run(state, tmp_path):
    cfg = replace(
        CFG_ANALYSIS,
        non_fatal_miniapp_url="https://t.me/test_bot/reports",
        non_fatal_dir=str(tmp_path / "nf"),
    )

    class BrokenEditTG(FakeTelegram):
        def send(self, messages, *, reply_markup=None):
            return super().send(messages)

        def send_comment(self, message, *, chat_id, reply_to):
            super().send_comment(message, chat_id=chat_id, reply_to=reply_to)
            return 501

        def comment_url(self, post_id, comment_id):
            return f"https://t.me/c/999/{post_id}?comment={comment_id}"

        def edit_reply_markup(self, message_id, reply_markup):
            raise TelegramError("edit failed")

    tg = BrokenEditTG()
    deps = analysis_deps(state, rows=[row("a")], tg=tg)
    run_once(cfg, deps, now=NOW)

    assert len(tg.comments) == 1
    assert not any("Разбор крашей не собран" in m for m in tg.sent)
