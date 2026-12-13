"""Optional health alerts: only changes are sent, and nothing reads posts or alerts."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from tgsearch import cli, promo_archive, promo_health

NOW = time.time()


def _status(tmp_path, **over):
    state = tmp_path / "watch.sqlite3"
    status = {
        "updated_ts": int(NOW - 60),
        "posts": 1_234_567,
        "bytes": 2 * 1024**3,
        "newest_ts": int(NOW - 120),
        "complete_since": (datetime.now(timezone.utc) - timedelta(days=180)).isoformat(),
        "chats": 75,
        "chats_done": 40,
        "last_prune": datetime.now(timezone.utc).isoformat(),
    }
    status.update(over)
    promo_archive.status_path(state).write_text(json.dumps(status), encoding="utf-8")
    return state


class Inbox:
    def __init__(self):
        self.sent = []

    def __call__(self, title, message, priority, tags):
        self.sent.append((title, message, priority))


def test_a_stopped_service_alerts_after_two_checks_and_says_when_it_is_back(tmp_path):
    state = _status(tmp_path)
    inbox = Inbox()

    promo_health.check(state, inbox, now=NOW, down=["promobot-watch"])
    assert inbox.sent == []  # a restart takes seconds
    promo_health.check(state, inbox, now=NOW + 300, down=["promobot-watch"])
    promo_health.check(state, inbox, now=NOW + 600, down=["promobot-watch"])
    assert [t for t, _, _ in inbox.sent] == ["PromoBot fora do ar"]
    assert "promobot-watch" in inbox.sent[0][1]

    promo_health.check(state, inbox, now=NOW + 7 * 3600, down=["promobot-watch"])
    assert inbox.sent[-1][1].startswith("(ainda)")
    promo_health.check(state, inbox, now=NOW + 7 * 3600 + 300, down=[])
    assert inbox.sent[-1][0] == "Normalizou: PromoBot fora do ar"


def test_archive_problems(tmp_path):
    state = _status(
        tmp_path,
        updated_ts=int(NOW - 30 * 60),
        newest_ts=int(NOW - 8 * 3600),
        bytes=7 * 1024**3,
        last_prune=(datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(),
    )
    inbox = Inbox()
    promo_health.check(state, inbox, now=NOW, down=[])
    titles = {t for t, _, _ in inbox.sent}
    assert titles == {
        "Arquivo do PromoBot parado",
        "PromoBot sem posts novos",
        "Arquivo do PromoBot grande",
        "Limpeza do PromoBot atrasada",
    }
    # The same problems are not sent again five minutes later.
    promo_health.check(state, inbox, now=NOW + 300, down=[])
    assert len(inbox.sent) == 4


def test_the_end_of_the_download_is_announced_once(tmp_path):
    state = _status(tmp_path, chats_done=75)
    inbox = Inbox()
    promo_health.check(state, inbox, now=NOW, down=[])
    promo_health.check(state, inbox, now=NOW + 300, down=[])
    assert [t for t, _, _ in inbox.sent] == ["Arquivo do PromoBot pronto"]
    assert "1.234.567 posts, 2,0 GB, completo desde" in inbox.sent[0][1]


def test_nothing_is_sent_when_all_is_well_or_there_is_no_archive(tmp_path):
    inbox = Inbox()
    promo_health.check(_status(tmp_path), inbox, now=NOW, down=[])
    promo_health.check(tmp_path / "other" / "watch.sqlite3", inbox, now=NOW, down=[])
    assert inbox.sent == []


def test_summary_and_dry_run(tmp_path, capsys, monkeypatch):
    state = _status(tmp_path)
    text = promo_health.summary_text(state, down=[])
    assert text.startswith("PromoBot: no ar")
    assert "baixando o histórico (40 de 75 canais prontos)" in text

    monkeypatch.setattr(promo_health, "services_down", lambda units=promo_health.UNITS: [])
    assert cli.main(["promo-health", "summary", "--state", str(state), "--dry-run"]) == 0
    assert "Resumo diário do PromoBot" in capsys.readouterr().out


def test_ntfy_needs_a_server_and_a_topic(monkeypatch):
    assert promo_health.ntfy_sender() is None
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("TGSEARCH_HEALTH_NTFY_TOPIC", "saude-promobot")
    assert promo_health.ntfy_sender() is not None


def test_archive_works_on_sqlite_without_contentless_delete(tmp_path, monkeypatch):
    real = promo_archive._INDEX

    calls = []

    class OldSqlite:
        def __init__(self, db):
            self.db = db

        def execute(self, sql, *args):
            calls.append(sql)
            if "contentless_delete" in sql:
                raise sqlite3.OperationalError("unrecognized parameter: contentless_delete")
            return self.db.execute(sql, *args)

    db = sqlite3.connect(tmp_path / "a.sqlite3")
    promo_archive._create_index(OldSqlite(db))
    assert len(calls) == 2 and real
    db.execute("INSERT INTO posts_fts (rowid, norm) VALUES (1, 'rtx 5060')")
    db.execute("DELETE FROM posts_fts WHERE rowid = 1")
    assert db.execute("SELECT COUNT(*) FROM posts_fts").fetchone() == (0,)


def test_the_watcher_runs_without_an_archive_when_sqlite_has_no_fts5(tmp_path, monkeypatch):
    def no_fts5(path):
        raise sqlite3.OperationalError("no such module: fts5")

    monkeypatch.setattr(promo_archive, "connect", no_fts5)
    assert promo_archive.open_for_watcher(tmp_path / "posts-archive.sqlite3") is None
