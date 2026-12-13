"""The local archive answers history searches exactly as the live matcher would."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from tgsearch import promo_archive, promo_delivery, promo_history, promo_menu, watch
from tgsearch.models import Message

NOW = datetime.now(timezone.utc)


def _msg(mid: int, text: str, *, days_ago: float = 1, chat_id: int = 10) -> Message:
    return Message(
        chat="Ofertas",
        message_id=mid,
        date=NOW - timedelta(days=days_ago),
        text=text,
        urls=("https://loja.example/escondido",),
        link=f"https://t.me/ofertas/{mid}",
        chat_id=chat_id,
        forward_ref="",
    )


def _archive(tmp_path, chats=(10,)):
    db = promo_archive.connect(promo_archive.archive_path(tmp_path / "watch.sqlite3"))
    promo_archive.set_monitored(db, chats)
    return db


def _alert(label, aliases=(), exclude=(), ceiling=10**9):
    filters = dict(promo_menu.DEFAULT_FILTERS, aliases=list(aliases), exclude=list(exclude))
    return promo_menu.Alert(1, "custom:" + label.lower(), label, ceiling, 0, json.dumps(filters))


TRICKY = [
    "Ar Condicionado Samsung WindFree 9.000 BTUs\nR$ 1.899 no Pix\nhttps://a.example/1",
    "Ar Condicionado Samsung Wind Free 9 000 BTUs\nR$ 1.799\nhttps://a.example/2",
    "Samsung WindFree 9000BTUs Inverter\nR$ 1.850\nhttps://a.example/3",
    "Placa RTX5060-8GD4 Peladn\nR$ 2.399\nhttps://a.example/4",
    "CLIMATIZAÇÃO: Wind​Free 9.000 btus\nR$ 1.700\nhttps://a.example/5",
    "Samsung WindFree 12.000 BTUs em 9x sem juros\nR$ 2.499\nhttps://a.example/6",
    "SSD NVMe M.2 512GB Gen4\nR$ 299\nhttps://a.example/7",
]


def test_search_returns_what_the_matcher_accepts_and_nothing_is_lost(tmp_path):
    db = _archive(tmp_path)
    messages = [_msg(i, text) for i, text in enumerate(TRICKY)]
    for m in messages:
        assert promo_archive.add(db, m, "channel")
    for alert in (
        _alert("Windfree 9000", aliases=["wind free 9000"]),
        _alert("RTX5060"),
        _alert("SSD NVMe 512", aliases=["ssd m.2 512"]),
    ):
        targets = [(alert, watch.profile_for_alert(alert))]
        direct = {
            m.message_id for m in messages if list(watch.promo_matches(m, "channel", targets))
        }
        terms = [alert.label, *alert.filter_config()["aliases"]]
        found = {
            p.message.message_id
            for p in promo_archive.search(db, terms, NOW - timedelta(days=30))
            if list(watch.promo_matches(p.message, p.kind, targets))
        }
        assert direct and found == direct, alert.label
    # Hidden links survive the round trip (they give the store of the offer).
    (post,) = promo_archive.search(db, ["rtx5060"], NOW - timedelta(days=30))
    assert post.message.urls == ("https://loja.example/escondido",)


def test_only_monitored_chats_and_the_asked_period_are_searched(tmp_path):
    db = _archive(tmp_path, chats=(10,))
    promo_archive.add(db, _msg(1, "RTX 5070 R$ 4.000", days_ago=2), "channel")
    promo_archive.add(db, _msg(2, "RTX 5070 R$ 4.100", days_ago=20), "channel")
    promo_archive.add(db, _msg(3, "RTX 5070 R$ 3.900", days_ago=2, chat_id=99), "channel")
    week = [
        p.message.message_id
        for p in promo_archive.search(db, ["RTX 5070"], NOW - timedelta(days=7))
    ]
    month = [
        p.message.message_id
        for p in promo_archive.search(db, ["RTX 5070"], NOW - timedelta(days=30))
    ]
    assert week == [1]
    assert month == [1, 2]  # newest first
    assert not promo_archive.add(db, _msg(1, "RTX 5070 R$ 4.000", days_ago=2), "channel")
    assert not promo_archive.add(db, _msg(4, "RTX 5070 velho", days_ago=200), "channel")


def test_daily_cleanup_deletes_what_left_the_window(tmp_path):
    db = _archive(tmp_path)
    promo_archive.add(db, _msg(1, "RTX 5070 recente", days_ago=10), "channel")
    promo_archive.add(db, _msg(2, "RTX 5070 antigo", days_ago=170), "channel")

    removed = promo_archive.prune(db, now=NOW + timedelta(days=15))

    assert removed == 1
    ids = [
        p.message.message_id for p in promo_archive.search(db, ["rtx"], NOW - timedelta(days=400))
    ]
    assert ids == [1]
    assert db.execute("SELECT COUNT(*) FROM posts").fetchone() == (1,)
    assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)  # incremental: space goes back
    assert db.execute("SELECT value FROM meta WHERE key = 'last_prune'").fetchone()


class _HistoryClient:
    """Telethon's iter_messages for one chat: newest first, below offset_id, `limit` items."""

    def __init__(self, items):
        self.items = items
        self.calls = 0

    def iter_messages(self, entity, offset_id=0, limit=None):
        self.calls += 1

        async def gen():
            sent = 0
            for item in self.items:
                if offset_id and item.id >= offset_id:
                    continue
                if limit is not None and sent >= limit:
                    return
                sent += 1
                yield item

        return gen()


def _item(mid, days_ago, text="RTX 5060 R$ 2.000"):
    return SimpleNamespace(
        id=mid,
        date=NOW - timedelta(days=days_ago),
        message=text,
        entities=None,
        fwd_from=None,
    )


def test_backfill_downloads_each_chat_back_to_the_window_start(tmp_path, monkeypatch):
    monkeypatch.setattr(promo_archive, "BACKFILL_PAGE", 10)
    entity = SimpleNamespace(id=10, broadcast=True, username="ofertas", title="Ofertas")
    # 300 posts over 200 days, newest first: only those within 180 days belong.
    items = [_item(1000 - i, days_ago=i * 200 / 300) for i in range(300)]
    client = _HistoryClient(items)
    db = _archive(tmp_path)
    monitored = {10: (entity, "channel", "channel:10")}

    steps = 0
    while asyncio.run(watch._backfill_step(client, db, monitored)):
        steps += 1
        assert steps < 100
    within = sum(1 for i in items if i.date >= promo_archive.horizon())
    assert db.execute("SELECT COUNT(*) FROM posts").fetchone() == (within,)
    assert db.execute("SELECT done FROM backfill WHERE chat_id = 10").fetchone() == (1,)
    assert promo_archive.complete_since(db) <= promo_archive.horizon() + timedelta(seconds=5)


def test_a_new_post_is_archived_as_it_arrives(tmp_path):
    db = sqlite3.connect(tmp_path / "watch.sqlite3")
    db.executescript(watch.SCHEMA)
    db.executescript(promo_delivery.SCHEMA)
    promo_menu.init(db)
    archive = _archive(tmp_path, chats=(555,))
    entity = SimpleNamespace(id=555, broadcast=True, username="ofertas", title="Ofertas")
    item = SimpleNamespace(
        id=7, date=NOW, message="RTX 5060 R$ 2.000\nhttps://a.example", entities=None, fwd_from=None
    )
    bot = SimpleNamespace(message=lambda *a, **k: {"message_id": 1})

    watch._process_realtime_item(db, bot, entity, "channel", "channel:555", item, archive)

    (post,) = promo_archive.search(archive, ["rtx 5060"], NOW - timedelta(days=1))
    assert post.message.link == "https://t.me/ofertas/7"


def test_history_reads_the_archive_and_says_when_it_is_still_partial(tmp_path):
    state = tmp_path / "watch.sqlite3"
    db = _archive(tmp_path)
    for i, days in enumerate((1, 20, 60)):
        promo_archive.add(
            db,
            _msg(i, f"RTX 5070 Dual\nR$ {4000 + i}\nhttps://a.example/{i}", days_ago=days),
            "channel",
        )
    # The download of older posts reached 45 days ago so far.
    promo_archive.record_backfill(db, 10, 5, NOW - timedelta(days=45), False)
    db.close()

    entries = promo_history.history_from_archive(
        state, [_alert("RTX 5070", ceiling=500000)], 24 * 180
    )

    assert sorted(e.offer.price for e in entries) == [400000, 400100, 400200]
    assert promo_history.archive_note(state, 24 * 7) == ""
    note = promo_history.archive_note(state, 24 * 180)
    assert "Arquivo completo desde" in note and "parcial" in note
    # A chat that has not started downloading yet: the note says how far along it is.
    db = promo_archive.connect(promo_archive.archive_path(state))
    promo_archive.set_monitored(db, (10, 11))
    db.close()
    assert "0 de 2 canais" in promo_history.archive_note(state, 24 * 180)


def test_without_an_archive_the_old_telegram_search_is_used(tmp_path):
    state = tmp_path / "watch.sqlite3"
    assert promo_history.history_from_archive(state, [_alert("RTX 5070")], 24) is None
    assert promo_history.corpus_from_archive(state, "RTX 5070", []) is None
    assert not promo_history.archive_ready(state)


def test_status_file_for_the_vps_health_checks(tmp_path):
    db = _archive(tmp_path)
    promo_archive.add(db, _msg(1, "RTX 5070 R$ 4.000"), "channel")
    path = promo_archive.status_path(tmp_path / "watch.sqlite3")

    status = promo_archive.write_status(
        db, path, promo_archive.archive_path(tmp_path / "watch.sqlite3")
    )

    assert json.loads(path.read_text(encoding="utf-8")) == status
    assert status["posts"] == 1 and status["chats"] == 1 and status["chats_done"] == 0
    assert status["bytes"] > 0 and status["complete_since"] is None
