"""scripts/retention_rehearsal.py (RETENTION-REHEARSAL-1) over fakes: no bucket, no database."""

from __future__ import annotations

import importlib
import json
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from atlas.archive import ArchiveError

sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts"))
rehearsal = importlib.import_module("retention_rehearsal")

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)


def _bucket(monkeypatch, present: dict[str, list[str]]):
    """Fake listing/fetch: `present` maps 'YYYY-MM-DDTHH' to the networks with an object."""
    fetched = []

    def listing(_spaces, hour):
        names = present.get(f"{hour:%Y-%m-%dT%H}", [])
        return [f"raw-files/{hour:%Y/%m/%d/%H}/{n}.tar.zst" for n in names]

    def fetch(_spaces, hour, network, out):
        fetched.append((f"{hour:%Y-%m-%dT%H}", network, out))
        return {}

    monkeypatch.setattr(rehearsal.rawhours, "listing", listing)
    monkeypatch.setattr(rehearsal.rawhours, "fetch", fetch)
    return fetched


def test_fetch_lists_missing_hours_and_resumes(monkeypatch, tmp_path):
    fetched = _bucket(monkeypatch, {"2026-11-14T00": ["nova", "orbit"], "2026-11-14T05": ["nova"]})
    day = date(2026, 11, 14)
    first = rehearsal.fetch(None, ["nova", "orbit"], day, day, tmp_path)
    assert first["fetched"] == 3 and first["skipped"] == 0
    assert len(first["missing"]["nova"]) == 22 and len(first["missing"]["orbit"]) == 23
    assert [(h, n) for h, n, _ in fetched] == [
        ("2026-11-14T00", "nova"),
        ("2026-11-14T00", "orbit"),
        ("2026-11-14T05", "nova"),
    ]
    again = rehearsal.fetch(None, ["nova", "orbit"], day, day, tmp_path)
    assert again["fetched"] == 0 and again["skipped"] == 3 and len(fetched) == 3


def _database(monkeypatch, name: str):
    class Conn:
        def execute(self, _statement):
            return self

        def fetchone(self):
            return (name,)

    @contextmanager
    def connect(_database):
        yield Conn()

    monkeypatch.setattr(rehearsal, "connect", connect)


def _archive(monkeypatch, due: set[date]):
    """Fake archive job: the oldest day is 14 Nov; a day is due when it is in `due`."""
    purged = []

    def export_day(_database, day, work):
        path = Path(work, f"{day}.tar.gz")
        path.write_text("x")
        tables = [
            {"name": "test_runs", "role": "fact", "rows": day.day},
            {"name": "products", "role": "dimension", "rows": 9},
        ]
        return path, {"day": day.isoformat(), "tables": tables}

    def purge_day(_database, day, manifest, now):
        purged.append((day, manifest["day"], now))
        return {"day": day.isoformat(), "deleted": {"test_runs": day.day}}

    def waiting(_database, day, _now):
        return None if day in due else "not old enough"

    monkeypatch.setattr(rehearsal.job, "oldest_day", lambda _database: date(2026, 11, 14))
    monkeypatch.setattr(rehearsal.job, "waiting", waiting)
    monkeypatch.setattr(rehearsal.job, "export_day", export_day)
    monkeypatch.setattr(rehearsal.job, "purge_day", purge_day)
    return purged


def test_purge_refuses_any_database_but_staging(monkeypatch, tmp_path):
    _database(monkeypatch, "proxy_reviews")
    purged = _archive(monkeypatch, {date(2026, 11, 14)})
    with pytest.raises(ArchiveError, match="only on proxy_reviews_staging"):
        rehearsal.purge(Path("db.toml"), tmp_path, True, NOW)
    assert purged == []


def test_purge_dry_run_lists_due_days_and_deletes_nothing(monkeypatch, tmp_path):
    _database(monkeypatch, rehearsal.STAGING)
    purged = _archive(monkeypatch, {date(2026, 11, 14), date(2026, 11, 15)})
    report = rehearsal.purge(Path("db.toml"), tmp_path / "work", False, NOW)
    assert purged == [] and report["applied"] is False
    assert report["days"] == [
        {"day": "2026-11-14", "rows": {"test_runs": 14}},
        {"day": "2026-11-15", "rows": {"test_runs": 15}},
    ]
    assert report["stopped_at"] == "2026-11-16" and report["not_due"] == "not old enough"
    assert list((tmp_path / "work").iterdir()) == []


def test_purge_apply_deletes_each_due_day_with_its_manifest(monkeypatch, tmp_path):
    _database(monkeypatch, rehearsal.STAGING)
    purged = _archive(monkeypatch, {date(2026, 11, 14)})
    report = rehearsal.purge(Path("db.toml"), tmp_path, True, NOW)
    assert purged == [(date(2026, 11, 14), "2026-11-14", NOW)]
    assert report["days"][0]["purged"] == {"day": "2026-11-14", "deleted": {"test_runs": 14}}
    assert report["stopped_at"] == "2026-11-15"


def test_main_prints_the_summary_or_refuses(monkeypatch, tmp_path, capsys):
    _database(monkeypatch, "proxy_reviews")
    _archive(monkeypatch, set())
    args = ["purge", "--database-file", "db.toml", "--work-dir", str(tmp_path)]
    assert rehearsal.main(args) == 2
    assert "refused" in json.loads(capsys.readouterr().err)
    _database(monkeypatch, rehearsal.STAGING)
    assert rehearsal.main(args) == 0
    assert json.loads(capsys.readouterr().out)["not_due"] == "not old enough"
    _bucket(monkeypatch, {})
    monkeypatch.setattr(rehearsal.Spaces, "from_file", lambda _path, attempts: None)
    fetch = ["fetch", "--spaces-file", "s.toml", "--networks", "nova,", "--from", "2026-11-14"]
    assert rehearsal.main([*fetch, "--to", "2026-11-14", "--out", str(tmp_path / "spool")]) == 0
    assert len(json.loads(capsys.readouterr().out)["missing"]["nova"]) == 24


def test_purge_failure_keeps_the_days_already_purged(monkeypatch, tmp_path, capsys):
    _database(monkeypatch, rehearsal.STAGING)
    purged = _archive(monkeypatch, {date(2026, 11, 14), date(2026, 11, 15)})
    done = rehearsal.job.purge_day

    def purge_day(database, day, manifest, now):
        if day == date(2026, 11, 15):
            raise ArchiveError("2026-11-15 changed since it was archived")
        return done(database, day, manifest, now)

    monkeypatch.setattr(rehearsal.job, "purge_day", purge_day)
    args = ["purge", "--database-file", "db.toml", "--work-dir", str(tmp_path), "--apply"]
    assert rehearsal.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert [d["day"] for d in report["days"]] == ["2026-11-14"] and len(purged) == 1
    assert report["failed"] == "ArchiveError: 2026-11-15 changed since it was archived"
    assert list(tmp_path.iterdir()) == []
