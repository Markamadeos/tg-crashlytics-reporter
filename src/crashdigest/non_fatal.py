"""Хранилище дневных и недельных отчётов non-fatal (JSON + ротация архива)."""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Sequence

from crashdigest.crashlytics import IssueRow
from crashdigest.digest import issue_url

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REPORT_ID_RE = re.compile(r"^(?:w_)?\d{4}-\d{2}-\d{2}$")


def _split_subtitle(subtitle: str) -> tuple[str, str]:
    cls, sep, msg = subtitle.partition(" - ")
    if not sep:
        cls, msg = subtitle, ""
    short_cls = cls.rsplit(".", 1)[-1] or cls
    return short_cls, msg


def _date_part(report_id: str) -> str:
    return report_id.removeprefix("w_")


def build_report(
    rows: Sequence[IssueRow],
    *,
    report_date: str,
    app_name: str,
    project: str,
    app_id: str,
    start: datetime,
    end: datetime,
    versions: Sequence[str],
    kind: str = "daily",
    previous_rows: Sequence[IssueRow] | None = None,
    previous_period: tuple[datetime, datetime] | None = None,
) -> dict:
    """Сериализуемый словарь дневного или недельного отчёта non-fatal."""
    if not REPORT_ID_RE.match(report_date):
        raise ValueError(f"некорректный идентификатор отчёта: {report_date!r}")

    prev_events_by_id = (
        {r.issue_id: r.events_count for r in previous_rows}
        if previous_rows is not None
        else None
    )

    ordered = sorted(rows, key=lambda r: r.events_count, reverse=True)
    items = []
    for row in ordered:
        cls_name, msg = _split_subtitle(row.subtitle)
        item = {
            "id": row.issue_id,
            "class": cls_name,
            "message": msg,
            "subtitle": row.subtitle,
            "title": row.title,
            "events": row.events_count,
            "users": row.impacted_users,
            "sessions": row.impacted_sessions,
            "crash_free_users_pct": (
                round(row.crash_free_users_pct, 2)
                if row.crash_free_users_pct is not None
                else None
            ),
            "first_seen": row.first_seen_version,
            "last_seen": row.last_seen_version,
            "state": row.state,
            "url": row.uri or issue_url(project, app_id, row.issue_id),
        }
        if prev_events_by_id is not None:
            was = prev_events_by_id.get(row.issue_id, 0)
            item["prev_events"] = was
            item["delta"] = row.events_count - was
        items.append(item)

    report = {
        "date": report_date,
        "kind": kind,
        "app_name": app_name,
        "start": start.astimezone(end.tzinfo).isoformat(timespec="seconds"),
        "end": end.isoformat(timespec="seconds"),
        "versions": list(versions),
        "total_users": max((r.total_users for r in ordered), default=0),
        "total_sessions": max((r.total_sessions for r in ordered), default=0),
        "total_events": sum(r.events_count for r in ordered),
        "issues_count": len(items),
        "issues": items,
    }
    if previous_rows is not None:
        report["prev_total_events"] = sum(r.events_count for r in previous_rows)
    if previous_period is not None:
        p_start, p_end = previous_period
        report["prev_start"] = p_start.astimezone(end.tzinfo).isoformat(timespec="seconds")
        report["prev_end"] = p_end.astimezone(end.tzinfo).isoformat(timespec="seconds")
    return report


def save_report(directory: str | os.PathLike, report: dict) -> Path:
    """Атомарно сохраняет `<directory>/<report_id>.json`."""
    report_id = report.get("date", "")
    if not REPORT_ID_RE.match(report_id):
        raise ValueError(f"некорректный идентификатор отчёта: {report_id!r}")

    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{report_id}.json"
    tmp = root / f".{report_id}.json.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


def prune_reports(directory: str | os.PathLike, keep_days: int, *, today: date) -> int:
    """Удаляет файлы отчётов (дневных и недельных) старше `keep_days` дней."""
    root = Path(directory)
    if not root.is_dir():
        return 0
    cutoff = today - timedelta(days=keep_days)
    removed = 0
    for path in root.iterdir():
        if path.suffix != ".json" or not REPORT_ID_RE.match(path.stem):
            continue
        try:
            file_date = date.fromisoformat(_date_part(path.stem))
        except ValueError:
            continue
        if file_date < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def list_dates(directory: str | os.PathLike) -> list[str]:
    """Доступные идентификаторы отчётов архива, от новых к старым."""
    root = Path(directory)
    if not root.is_dir():
        return []
    ids = [
        path.stem
        for path in root.iterdir()
        if path.is_file() and path.suffix == ".json" and REPORT_ID_RE.match(path.stem)
    ]
    # Внутри одной даты дневной идёт выше недельного, даты — от новых к старым.
    ids.sort(key=lambda s: (_date_part(s), 0 if s.startswith("w_") else 1), reverse=True)
    return ids


def load_report(directory: str | os.PathLike, report_id: str) -> dict | None:
    """Читает отчёт по идентификатору. Строгое имя файла — без path traversal."""
    if not REPORT_ID_RE.match(report_id):
        return None
    path = Path(directory) / f"{report_id}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def miniapp_link(base_url: str, report_id: str) -> str:
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}startapp={report_id}"


def miniapp_button(
    base_url: str, report_id: str, issues_count: int, *, kind: str = "daily"
) -> dict:
    label = (
        f"📈 Non-fatal за неделю ({issues_count})"
        if kind == "weekly"
        else f"📊 Non-fatal за день ({issues_count})"
    )
    return {
        "inline_keyboard": [[{
            "text": label,
            "url": miniapp_link(base_url, report_id),
            "style": "primary",
        }]]
    }
