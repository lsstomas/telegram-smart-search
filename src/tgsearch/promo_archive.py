"""Local archive of the monitored chats' posts, so history searches never wait on Telegram.

watch-live stores every post it sees (live, after a restart, and a one-time download of
the last ARCHIVE_DAYS) in `posts-archive.sqlite3`, next to the bot's own database. The menu
searches it directly: any period, in a second or two. Once a day posts older than
ARCHIVE_DAYS are deleted and their space is given back to the disk, so the file stays
the size of that window.

The full-text index holds the post text normalized the same way the alert matcher reads
it, and a search asks it for a superset of what the matcher can accept: every word of a
search term must be in the post. The matcher then decides, exactly as it does live.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Message
from .textutil import normalize, strip_invisible

ARCHIVE_DAYS = 180
# Telegram caps a message at 4096 characters (captions at 2048), so posts are stored whole;
# this only guards against a malformed one.
MAX_TEXT = 16384
BACKFILL_PAGE = 100
PRUNE_BATCH = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    date INTEGER NOT NULL,
    kind TEXT NOT NULL,
    chat TEXT NOT NULL,
    link TEXT NOT NULL,
    text TEXT NOT NULL,
    urls TEXT NOT NULL DEFAULT '',
    forward_ref TEXT NOT NULL DEFAULT '',
    UNIQUE (chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS posts_date ON posts (date);
CREATE TABLE IF NOT EXISTS monitored (chat_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS backfill (
    chat_id INTEGER PRIMARY KEY,
    oldest_id INTEGER NOT NULL DEFAULT 0,
    oldest_date INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_THOUSANDS = re.compile(r"\d{1,3}(?:[.\s]\d{3})+|\d{4,}")
_RUN = re.compile(r"[^\W_]+")


def archive_path(state: Path) -> Path:
    return state.with_name("posts-archive.sqlite3")


def status_path(state: Path) -> Path:
    return state.with_name("posts-archive-status.json")


def connect(path: Path) -> sqlite3.Connection:
    fresh = not path.exists() or path.stat().st_size == 0
    db = sqlite3.connect(path, timeout=30)
    if fresh:
        # Must be set before the first table: lets the daily cleanup give space back.
        db.execute("PRAGMA auto_vacuum = INCREMENTAL")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")
    db.executescript(SCHEMA)
    _create_index(db)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return db


_INDEX = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts "
    "USING fts5(norm, {opts}tokenize='unicode61 remove_diacritics 0')"
)


def _create_index(db: sqlite3.Connection) -> None:
    """Full-text index of the normalized text. SQLite 3.43+ keeps only the index
    (contentless, deletable); older versions keep a copy of the normalized text."""
    try:
        db.execute(_INDEX.format(opts="content='', contentless_delete=1, "))
    except sqlite3.OperationalError as exc:
        if "contentless_delete" not in str(exc):
            raise
        db.execute(_INDEX.format(opts=""))


def open_for_watcher(path: Path) -> sqlite3.Connection | None:
    """The archive for watch-live, or None when this SQLite has no full-text search: the
    watcher then runs without an archive and history searches use Telegram."""
    try:
        return connect(path)
    except sqlite3.Error as exc:
        print(f"watch-live: post archive disabled ({exc})", file=sys.stderr, flush=True)
        return None


def _ts(when: datetime | None) -> int:
    return int((when or datetime.now(timezone.utc)).timestamp())


def _dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


def horizon(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)) - timedelta(days=ARCHIVE_DAYS)


# --- writing (watch-live only) ------------------------------------------------------------


def add(db: sqlite3.Connection, message: Message, kind: str) -> bool:
    """Store one post; False when it was already there or is older than the window."""
    if message.chat_id is None or not message.text.strip():
        return False
    date = _ts(message.date)
    if date < _ts(horizon()):
        return False
    text = strip_invisible(message.text)[:MAX_TEXT]
    with db:
        cur = db.execute(
            "INSERT OR IGNORE INTO posts "
            "(chat_id, msg_id, date, kind, chat, link, text, urls, forward_ref) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message.chat_id,
                message.message_id,
                date,
                kind,
                message.chat,
                message.link,
                text,
                "\n".join(message.urls),
                message.forward_ref,
            ),
        )
        if cur.rowcount != 1:
            return False
        db.execute(
            "INSERT INTO posts_fts (rowid, norm) VALUES (?, ?)", (cur.lastrowid, normalize(text))
        )
    return True


def set_monitored(db: sqlite3.Connection, chat_ids: Iterable[int]) -> None:
    with db:
        db.execute("DELETE FROM monitored")
        db.executemany("INSERT INTO monitored VALUES (?)", [(int(c),) for c in chat_ids])


def next_backfill(db: sqlite3.Connection) -> tuple[int, int] | None:
    """(chat_id, offset_id) of a monitored chat still missing older posts, or None."""
    row = db.execute(
        "SELECT m.chat_id, COALESCE(b.oldest_id, 0) FROM monitored m "
        "LEFT JOIN backfill b ON b.chat_id = m.chat_id "
        "WHERE COALESCE(b.done, 0) = 0 ORDER BY m.chat_id LIMIT 1"
    ).fetchone()
    return (int(row[0]), int(row[1])) if row else None


def record_backfill(
    db: sqlite3.Connection, chat_id: int, oldest_id: int, oldest_date: datetime | None, done: bool
) -> None:
    with db:
        db.execute(
            "INSERT INTO backfill (chat_id, oldest_id, oldest_date, done) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (chat_id) DO UPDATE SET oldest_id = excluded.oldest_id, "
            "oldest_date = excluded.oldest_date, done = excluded.done",
            (chat_id, oldest_id, _ts(oldest_date) if oldest_date else 0, int(done)),
        )


def prune(db: sqlite3.Connection, now: datetime | None = None) -> int:
    """Delete posts older than the window and give their space back. Returns posts deleted."""
    cutoff = _ts(horizon(now))
    removed = 0
    while True:
        ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM posts WHERE date < ? LIMIT ?", (cutoff, PRUNE_BATCH)
            ).fetchall()
        ]
        if not ids:
            break
        marks = ",".join("?" * len(ids))
        with db:
            db.execute(f"DELETE FROM posts_fts WHERE rowid IN ({marks})", ids)
            db.execute(f"DELETE FROM posts WHERE id IN ({marks})", ids)
        removed += len(ids)
    db.execute("PRAGMA incremental_vacuum")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with db:
        db.execute(
            "INSERT OR REPLACE INTO meta VALUES ('last_prune', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
    return removed


# --- reading (menu and watch-live) --------------------------------------------------------


def _word_clause(word: str) -> str:
    if _THOUSANDS.fullmatch(word):
        # The matcher reads "9000", "9.000" and "9 000" as the same number.
        digits = re.sub(r"\D", "", word)
        head, rest = digits[: len(digits) % 3 or 3], digits[len(digits) % 3 or 3 :]
        groups = [head] + [rest[i : i + 3] for i in range(0, len(rest), 3)]
        return f'("{digits}"* OR "{" ".join(groups)}"*)'
    runs = _RUN.findall(word)
    if not runs:
        return ""
    return " AND ".join(f'"{r}"*' for r in runs)


def term_query(term: str) -> str:
    """FTS query for posts that may match `term`: each of its words, as a word prefix."""
    words = normalize(term).split()
    clauses = [c for c in (_word_clause(w) for w in words) if c]
    # One-letter pieces ("m" of "m.2") narrow nothing and make the index scan wide.
    long = [c for c in clauses if not re.fullmatch(r'"[^\W_]"\*', c)]
    clauses = long or clauses
    return "(" + " AND ".join(clauses) + ")" if clauses else ""


@dataclass(frozen=True)
class ArchivedPost:
    message: Message
    kind: str


def _row_post(row: tuple) -> ArchivedPost:
    chat_id, msg_id, date, kind, chat, link, text, urls, forward_ref = row
    return ArchivedPost(
        Message(
            chat=chat,
            message_id=int(msg_id),
            date=_dt(int(date)),
            text=text,
            urls=tuple(u for u in urls.split("\n") if u),
            link=link,
            chat_id=int(chat_id),
            forward_ref=forward_ref,
        ),
        kind,
    )


_COLUMNS = "p.chat_id, p.msg_id, p.date, p.kind, p.chat, p.link, p.text, p.urls, p.forward_ref"


def search(
    db: sqlite3.Connection,
    terms: Sequence[str],
    since: datetime,
    *,
    limit_per_term: int | None = None,
) -> Iterator[ArchivedPost]:
    """Posts from the monitored chats since `since` that may match any term, newest first,
    each post once. `limit_per_term` keeps only the newest posts of each term."""
    seen: set[int] = set()
    for term in terms:
        query = term_query(term)
        if not query:
            continue
        sql = (
            f"SELECT p.id, {_COLUMNS} FROM posts_fts f JOIN posts p ON p.id = f.rowid "
            "WHERE posts_fts MATCH ? AND p.date >= ? "
            "AND p.chat_id IN (SELECT chat_id FROM monitored) ORDER BY p.date DESC"
        )
        params: list = [query, _ts(since)]
        if limit_per_term:
            sql += " LIMIT ?"
            params.append(limit_per_term)
        for row in db.execute(sql, params):
            if row[0] in seen:
                continue
            seen.add(row[0])
            yield _row_post(row[1:])


def complete_since(db: sqlite3.Connection, now: datetime | None = None) -> datetime | None:
    """The date from which every monitored chat is fully archived (None: nothing yet)."""
    rows = db.execute(
        "SELECT COALESCE(b.done, 0), COALESCE(b.oldest_date, 0) FROM monitored m "
        "LEFT JOIN backfill b ON b.chat_id = m.chat_id"
    ).fetchall()
    if not rows:
        return None
    edge = horizon(now)
    points = []
    for done, oldest in rows:
        if done:
            points.append(edge)
        elif oldest:
            points.append(max(edge, _dt(int(oldest))))
        else:
            return None
    return max(points)


def usable(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            return bool(db.execute("SELECT 1 FROM monitored LIMIT 1").fetchone())
        finally:
            db.close()
    except sqlite3.Error:
        return False


def coverage_note(db: sqlite3.Connection, since: datetime) -> str:
    """A line for results when the archive does not reach `since` yet (empty when it does)."""
    start = complete_since(db)
    if start is not None and start <= since + timedelta(hours=1):
        return ""
    if start is None:
        chats, done = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(COALESCE(b.done, 0)), 0) FROM monitored m "
            "LEFT JOIN backfill b ON b.chat_id = m.chat_id"
        ).fetchone()
        return (
            f"📦 Arquivo de posts sendo montado ({done} de {chats} canais com os 6 meses "
            "completos): o resultado ainda é parcial."
        )
    local = start.astimezone(timezone(timedelta(hours=-3)))
    return (
        f"📦 Arquivo completo desde {local:%d/%m}: os dias anteriores ainda estão sendo "
        "baixados, então este resultado ainda é parcial."
    )


# --- status for the VPS health checks -----------------------------------------------------


def write_status(db: sqlite3.Connection, path: Path, db_path: Path) -> dict:
    total, oldest, newest = db.execute(
        "SELECT COUNT(*), MIN(date), MAX(date) FROM posts"
    ).fetchone()
    chats, done = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(COALESCE(b.done, 0)), 0) FROM monitored m "
        "LEFT JOIN backfill b ON b.chat_id = m.chat_id"
    ).fetchone()
    size = sum(
        p.stat().st_size for p in (db_path, db_path.with_name(db_path.name + "-wal")) if p.exists()
    )
    start = complete_since(db)
    last_prune = db.execute("SELECT value FROM meta WHERE key = 'last_prune'").fetchone()
    status = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "updated_ts": int(time.time()),
        "posts": int(total),
        "bytes": int(size),
        "oldest": _dt(oldest).isoformat() if oldest else None,
        "newest": _dt(newest).isoformat() if newest else None,
        "newest_ts": int(newest) if newest else 0,
        "complete_since": start.isoformat() if start else None,
        "chats": int(chats),
        "chats_done": int(done),
        "last_prune": last_prune[0] if last_prune else None,
        "days": ARCHIVE_DAYS,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status), encoding="utf-8")
    os.replace(tmp, path)
    return status
