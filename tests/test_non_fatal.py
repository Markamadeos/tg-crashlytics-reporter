from datetime import date, datetime, timezone

import pytest

from crashdigest.crashlytics import IssueRow
from crashdigest.non_fatal import (
    build_report,
    list_dates,
    load_report,
    miniapp_button,
    miniapp_link,
    prune_reports,
    save_report,
)


def nf_row(issue_id, events, *, uri="", subtitle="pkg.MyError - boom", title="pkg.Foo.bar"):
    return IssueRow(
        issue_id=issue_id,
        title=title,
        subtitle=subtitle,
        error_type="NON_FATAL",
        state="OPEN",
        last_seen_version="5.17.0",
        first_seen_version="5.15.0",
        events_count=events,
        impacted_users=events // 2,
        uri=uri,
        impacted_sessions=events,
        total_users=500000,
        total_sessions=1000000,
        crash_free_users_pct=91.2345,
    )


def test_build_report_sorts_by_events_and_uses_uri_fallback():
    start = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    rows = [
        nf_row("small", 10, uri=""),
        nf_row("big", 500, uri="https://console.firebase.google.com/custom"),
    ]
    report = build_report(
        rows,
        report_date="2026-11-30",
        app_name="SberKids",
        project="proj",
        app_id="app1",
        start=start,
        end=end,
        versions=["5.17.0", "5.16.0"],
    )
    assert report["issues_count"] == 2
    assert report["total_events"] == 510
    assert report["total_users"] == 500000
    assert [i["id"] for i in report["issues"]] == ["big", "small"]
    assert report["issues"][0]["class"] == "MyError"
    assert report["issues"][0]["message"] == "boom"
    assert report["issues"][0]["url"] == "https://console.firebase.google.com/custom"
    assert report["issues"][0]["crash_free_users_pct"] == 91.23
    assert report["issues"][1]["url"].endswith("/proj/crashlytics/app/app1/issues/small")


def test_save_list_load_and_prune(tmp_path):
    start = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    for day in ("2026-10-01", "2026-11-15", "2026-11-30"):
        rep = build_report(
            [nf_row("i1", 5)],
            report_date=day, app_name="App", project="p", app_id="a",
            start=start, end=end, versions=["1.0"],
        )
        save_report(tmp_path, rep)

    # Посторонний файл не мешает и не удаляется
    (tmp_path / "notes.json").write_text("{}", encoding="utf-8")

    assert list_dates(tmp_path) == ["2026-11-30", "2026-11-15", "2026-10-01"]
    assert load_report(tmp_path, "2026-11-30")["issues_count"] == 1
    assert load_report(tmp_path, "../etc/passwd") is None
    assert load_report(tmp_path, "2026-11-29") is None

    removed = prune_reports(tmp_path, keep_days=30, today=date(2026, 11, 30))
    assert removed == 1
    assert list_dates(tmp_path) == ["2026-11-30", "2026-11-15"]
    assert (tmp_path / "notes.json").exists()


def test_save_rejects_bad_date(tmp_path):
    with pytest.raises(ValueError):
        save_report(tmp_path, {"date": "../evil"})


def test_miniapp_link_and_button():
    url = miniapp_link("https://t.me/my_bot/reports", "2026-11-30")
    assert url == "https://t.me/my_bot/reports?startapp=2026-11-30"
    btn = miniapp_button("https://t.me/my_bot/reports", "2026-11-30", 32)
    item = btn["inline_keyboard"][0][0]
    assert item["url"] == url
    assert "32" in item["text"]
    assert "день" in item["text"]

    wbtn = miniapp_button("https://t.me/my_bot/reports", "w_2026-11-30", 45, kind="weekly")
    witem = wbtn["inline_keyboard"][0][0]
    assert witem["url"] == "https://t.me/my_bot/reports?startapp=w_2026-11-30"
    assert "неделю" in witem["text"] and "45" in witem["text"]


def test_weekly_report_computes_deltas_and_prunes(tmp_path):
    cur_start = datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc)
    cur_end = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    prev_start = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)

    rep = build_report(
        [nf_row("a", 200), nf_row("b", 50)],
        report_date="w_2026-11-30",
        app_name="App", project="p", app_id="a",
        start=cur_start, end=cur_end, versions=["5.17.0"],
        kind="weekly",
        previous_rows=[nf_row("a", 120)],
        previous_period=(prev_start, cur_start),
    )
    assert rep["kind"] == "weekly"
    assert rep["prev_total_events"] == 120
    by_id = {i["id"]: i for i in rep["issues"]}
    assert by_id["a"]["prev_events"] == 120 and by_id["a"]["delta"] == 80
    assert by_id["b"]["prev_events"] == 0 and by_id["b"]["delta"] == 50

    save_report(tmp_path, rep)
    save_report(tmp_path, {**rep, "date": "2026-11-30", "kind": "daily"})
    save_report(tmp_path, {**rep, "date": "w_2026-10-01"})

    assert list_dates(tmp_path) == ["2026-11-30", "w_2026-11-30", "w_2026-10-01"]
    assert prune_reports(tmp_path, keep_days=30, today=date(2026, 11, 30)) == 1
    assert list_dates(tmp_path) == ["2026-11-30", "w_2026-11-30"]
