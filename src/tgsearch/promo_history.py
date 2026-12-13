"""On-demand Telegram history search (24h / 7d) and monitored channel listing for PromoBot."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from . import promo_archive, promo_delivery, promo_menu, watch
from .credentials import resolve
from .sources.live import (
    chat_kind,
    chat_name,
    coerce_chat,
    default_session_path,
    open_client,
    to_message,
)

log = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")
MAX_HTML_CHARS = 3700
MAX_UNDER_CEILING = 12
ABOVE_PAGE_SIZE = 5
MAX_POSTS_PER_CARD = 15


@dataclass
class HistoryEntry:
    offer: promo_delivery.Offer
    seen_at: datetime
    within_ceiling: bool
    alert_ceiling: int

    def to_dict(self) -> dict:
        return {
            "offer": asdict(self.offer),
            "seen_at": self.seen_at.isoformat(),
            "within_ceiling": self.within_ceiling,
            "alert_ceiling": self.alert_ceiling,
        }

    @classmethod
    def from_dict(cls, data: dict) -> HistoryEntry:
        return cls(
            offer=promo_delivery.Offer(**data["offer"]),
            seen_at=datetime.fromisoformat(data["seen_at"]),
            within_ceiling=bool(data["within_ceiling"]),
            alert_ceiling=int(data["alert_ceiling"]),
        )


@dataclass(frozen=True)
class ChannelEntry:
    raw: str
    title: str
    username: str
    kind: str


def clean_channel_label(title: str) -> str:
    """Strip noisy decorative emojis and repeated dashes from channel titles."""
    cleaned = "".join(
        c
        for c in title
        if unicodedata.category(c) not in {"So", "Cf"} and c not in {"\ufe0f", "\u200d"}
    )
    cleaned = re.sub(r"--+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|/:·•[]")
    return (cleaned or title.strip())[:45]


def resolve_sources_file(sources_file: Path | None) -> Path | None:
    if sources_file is not None:
        return sources_file
    env_sources = os.getenv("TGSEARCH_SOURCES", "").strip()
    if env_sources:
        return Path(env_sources).expanduser()
    default_sources = Path.home() / ".config/tgsearch-watch/sources"
    return default_sources if default_sources.is_file() else None


def read_sources(sources_file: Path | None) -> list[str]:
    path = resolve_sources_file(sources_file)
    if path is None or not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def search_queries(alert: promo_menu.Alert) -> tuple[str, ...]:
    queries = [alert.label]
    cfg = alert.filter_config()
    for alias in cfg.get("aliases") or []:
        if isinstance(alias, str) and alias.strip() and alias.strip() not in queries:
            queries.append(alias.strip())
    return tuple(queries[:5])


def load_source_ids(sources_file: Path | None) -> set[int]:
    ids: set[int] = set()
    for raw in read_sources(sources_file):
        if raw.lstrip("-").isdigit():
            if raw.startswith("-100"):
                ids.add(int(raw[4:]))
            else:
                ids.add(abs(int(raw)))
    return ids


async def resolve_source_ids(client, sources_file: Path | None) -> set[int]:
    """Bare chat IDs of every source line: numeric IDs as-is, @usernames and links resolved.

    Usernames go through ``get_input_entity``, which reads the session cache before asking
    Telegram. A source that cannot be resolved is skipped with a warning.
    """
    ids = load_source_ids(sources_file)
    for raw in read_sources(sources_file):
        if raw.lstrip("-").isdigit():
            continue
        try:
            peer = await client.get_input_entity(coerce_chat(raw))
        except Exception as exc:  # unknown username, chat not joined, flood wait
            print(
                f"promo_history: skipping source {raw!r}: {type(exc).__name__}",
                file=sys.stderr,
                flush=True,
            )
            continue
        peer_id = getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
        if peer_id is not None:
            ids.add(int(peer_id))
    return ids


def group_history_entries(entries: Sequence[HistoryEntry]) -> list[HistoryEntry]:
    """Merge duplicate reposts of the same (offer_key, rounded_price) keeping all source links."""
    grouped: dict[tuple[str, int], HistoryEntry] = {}
    for entry in entries:
        price_bucket = (
            entry.offer.price if entry.within_ceiling else (entry.offer.price // 100) * 100
        )
        gkey = (entry.offer.key, price_bucket)
        existing = grouped.get(gkey)
        if existing is None:
            grouped[gkey] = HistoryEntry(
                offer=promo_delivery.Offer(
                    key=entry.offer.key,
                    title=entry.offer.title,
                    store=entry.offer.store,
                    price=entry.offer.price,
                    payments=list(entry.offer.payments),
                    coupons=list(entry.offer.coupons),
                    shipping=entry.offer.shipping,
                    buy_url=entry.offer.buy_url,
                    posts=dict(entry.offer.posts),
                    seller=entry.offer.seller,
                    restocked=entry.offer.restocked,
                    payment_method=entry.offer.payment_method,
                    installments=entry.offer.installments,
                    other_payments=list(entry.offer.other_payments),
                    item_name=entry.offer.item_name,
                ),
                seen_at=entry.seen_at,
                within_ceiling=entry.within_ceiling,
                alert_ceiling=entry.alert_ceiling,
            )
            continue
        existing.offer.posts.update(entry.offer.posts)
        existing.offer.buy_url = existing.offer.buy_url or entry.offer.buy_url
        existing.offer.seller = existing.offer.seller or entry.offer.seller
        existing.offer.installments = existing.offer.installments or entry.offer.installments
        if len(entry.offer.item_name) > len(existing.offer.item_name):
            existing.offer.item_name = entry.offer.item_name
        if not existing.offer.payment_method or existing.offer.payment_method == "Não informada":
            existing.offer.payment_method = entry.offer.payment_method
        if existing.offer.shipping is None and entry.offer.shipping is not None:
            existing.offer.shipping = entry.offer.shipping
        if entry.offer.price < existing.offer.price:
            existing.offer.price = entry.offer.price
        if entry.seen_at > existing.seen_at:
            existing.seen_at = entry.seen_at
        existing.within_ceiling = existing.within_ceiling or entry.within_ceiling
    return sorted(
        grouped.values(),
        key=lambda e: (not e.within_ceiling, e.offer.price, -e.seen_at.timestamp()),
    )


def format_offer_card(entry: HistoryEntry, *, best: bool, show_title: bool) -> str:
    """Render one clean, airy blockquote card with balanced emojis and full post list."""
    offer = entry.offer
    local_dt = entry.seen_at.astimezone(BRT)
    date_str = local_dt.strftime("%d/%m")
    time_str = local_dt.strftime("%H:%M")
    store = promo_delivery.store_display(offer.store) or "Loja não identificada"
    badge = "🏆 " if best else "💰 "
    if show_title:
        head = (
            f"{badge}<b>{escape(offer.title)}</b>\n"
            f"<b>{promo_delivery.money(offer.price)}</b> — {escape(store)}"
        )
    else:
        head = f"{badge}<b>{promo_delivery.money(offer.price)}</b> — {escape(store)}"
    if offer.item_name and offer.item_name.casefold() != offer.title.casefold():
        head += f"\n📦 {escape(offer.item_name[:100])}"

    details: list[str] = []
    if offer.payment_method and offer.payment_method != "Não informada":
        details.append(f"💳 Pagamento: {escape(offer.payment_method)}")
    if offer.installments:
        details.append(f"🧾 Parcelas: {escape(offer.installments)}")
    if offer.coupons:
        codes = ", ".join(f"<code>{escape(c)}</code>" for c in offer.coupons)
        details.append(f"🎟️ Cupom: {codes}")
    if offer.shipping is not None:
        freight = (
            f"🚚 Frete: {promo_delivery.money(offer.shipping)}"
            if offer.shipping
            else "🚚 Frete grátis"
        )
        details.append(freight)
    if offer.seller:
        details.append(f"🏷️ Vendedor: {escape(offer.seller[:60])}")
    details.append(f"📅 {date_str} · 🕒 {time_str}")

    sections = [head, "\n".join(details)]

    if offer.buy_url and promo_delivery.valid_url(offer.buy_url):
        sections.append(f"🛒 {promo_delivery.link(offer.buy_url, 'Abrir oferta')}")

    valid_posts = [
        (url, clean_channel_label(title))
        for url, title in offer.posts.items()
        if promo_delivery.valid_url(url)
    ]
    if valid_posts:
        visible = valid_posts[:MAX_POSTS_PER_CARD]
        post_lines = [f"<b>Posts ({len(valid_posts)}):</b>"]
        for url, label in visible:
            post_lines.append(f"• {promo_delivery.link(url, label)}")
        extra = len(valid_posts) - len(visible)
        if extra:
            post_lines.append(f"• <i>+{extra} posts</i>")
        sections.append("\n".join(post_lines))

    return "<blockquote>" + "\n\n".join(sections) + "</blockquote>"


def _paginate_blocks(blocks: Sequence[str]) -> list[str]:
    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > MAX_HTML_CHARS and current:
            messages.append(current)
            current = block
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


def _market_summary_block(grouped: Sequence[HistoryEntry]) -> str:
    prices = [e.offer.price for e in grouped]
    best_e = min(grouped, key=lambda e: e.offer.price)
    worst_p = max(prices)
    med_p = int(round(statistics.median(prices)))
    avg_p = int(round(sum(prices) / len(prices)))
    best_store = promo_delivery.store_display(best_e.offer.store) or "Loja"
    best_date = best_e.seen_at.astimezone(BRT).strftime("%d/%m")
    under_n = sum(1 for e in grouped if e.within_ceiling)
    above_n = len(grouped) - under_n
    return (
        "<b>RESUMO DE MERCADO</b>\n"
        "<blockquote>"
        f"🏆 <b>Menor preço:</b> {promo_delivery.money(best_e.offer.price)} "
        f"({escape(best_store)} · {best_date})\n"
        f"📉 <b>Mediana:</b> {promo_delivery.money(med_p)} · "
        f"<b>Média:</b> {promo_delivery.money(avg_p)}\n"
        f"📈 <b>Maior preço:</b> {promo_delivery.money(worst_p)}\n"
        f"📦 <b>Ofertas únicas:</b> {len(grouped)} ({under_n} no teto · {above_n} fora)"
        "</blockquote>"
    )


def render_digest(
    title: str,
    period_label: str,
    entries: Sequence[HistoryEntry],
    *,
    ceiling: int | None = None,
    multi_product: bool = False,
    compact_summary: bool = False,
    note: str = "",
) -> tuple[list[str], list[HistoryEntry]]:
    """Return (main_messages, above_ceiling_entries) for clean Option A layout."""
    grouped = group_history_entries(entries)
    under = [e for e in grouped if e.within_ceiling]
    above = [e for e in grouped if not e.within_ceiling]

    header_lines = [
        "<b>HISTÓRICO DE OFERTAS</b>",
        "",
        f"📦 <b>Produto:</b> {escape(title)}",
        f"🗓️ <b>Período:</b> {escape(period_label.capitalize())}",
    ]
    if ceiling is not None and not multi_product:
        header_lines.append(f"🎯 <b>Teto:</b> {promo_delivery.money(ceiling)}")
    if note:
        header_lines += ["", f"<i>{escape(note)}</i>"]
    header = "\n".join(header_lines)

    if not grouped:
        msg = (
            f"{header}\n\n"
            "<blockquote>Nenhuma promoção encontrada nos canais monitorados "
            "nesse período.</blockquote>"
        )
        return [msg], []

    blocks: list[str] = [header]

    under_count = len(under)
    under_word = "oferta" if under_count == 1 else "ofertas"
    above_count = len(above)
    above_word = "oferta" if above_count == 1 else "ofertas"

    summary_lines = [f"✅ <b>DENTRO DO TETO</b> · {under_count} {under_word}"]
    if above:
        lowest = promo_delivery.money(above[0].offer.price)
        summary_lines.append(
            f"❌ <b>FORA DO TETO</b> · {above_count} {above_word} (menor: <b>{lowest}</b>)"
        )
    else:
        summary_lines.append("❌ <b>FORA DO TETO</b> · 0 ofertas")
    if compact_summary:
        blocks.append(_market_summary_block(grouped))

    blocks.append("\n".join(summary_lines))

    max_cards = 5 if compact_summary else MAX_UNDER_CEILING
    if under:
        for idx, entry in enumerate(under[:max_cards]):
            blocks.append(format_offer_card(entry, best=(idx == 0), show_title=multi_product))
        if under_count > max_cards:
            extra = under_count - max_cards
            blocks.append(f"<i>… mostrando as {max_cards} menores (+{extra} dentro do teto).</i>")
    else:
        blocks.append(
            "<blockquote>Nenhuma oferta ficou dentro do seu teto nesse período.</blockquote>"
        )

    return _paginate_blocks(blocks), above


def render_above_page(
    title: str,
    period_label: str,
    above: Sequence[HistoryEntry],
    *,
    offset: int = 0,
    ceiling: int | None = None,
    multi_product: bool = False,
) -> tuple[list[str], int]:
    """Render a clean, dedicated page of above-ceiling offers as full cards."""
    page = above[offset : offset + ABOVE_PAGE_SIZE]
    remaining = max(0, len(above) - (offset + len(page)))
    start_num = offset + 1
    end_num = offset + len(page)

    header_lines = [
        "❌ <b>OFERTAS FORA DO TETO</b>",
        "",
        f"📦 <b>Produto:</b> {escape(title)}",
        f"🗓️ <b>Período:</b> {escape(period_label.capitalize())}",
    ]
    if ceiling is not None and not multi_product:
        header_lines.append(f"🎯 <b>Teto:</b> {promo_delivery.money(ceiling)}")
    header_lines.append(f"📄 <b>Mostrando:</b> {start_num} a {end_num} de {len(above)}")

    blocks = ["\n".join(header_lines)]
    for idx, entry in enumerate(page):
        blocks.append(
            format_offer_card(entry, best=(offset == 0 and idx == 0), show_title=multi_product)
        )
    return _paginate_blocks(blocks), remaining


def render_channels(channels: Sequence[ChannelEntry]) -> list[str]:
    header = (
        f"📡 <b>CANAIS MONITORADOS ({len(channels)})</b>\n\n"
        "Estes são os canais e grupos consultados nas buscas:"
    )
    if not channels:
        return [f"{header}\n\n<blockquote>Nenhum canal configurado no momento.</blockquote>"]

    lines: list[str] = []
    for idx, ch in enumerate(channels, start=1):
        label = escape(clean_channel_label(ch.title))
        if ch.username:
            href = f"https://t.me/{escape(ch.username, quote=True)}"
            item = f'{idx}. <a href="{href}">{label}</a> · @{escape(ch.username)}'
        else:
            item = f"{idx}. <b>{label}</b> <i>(privado)</i>"
        lines.append(item)

    messages: list[str] = []
    chunk: list[str] = []
    prefix = f"{header}\n\n"
    for line in lines:
        candidate = prefix + "\n".join(chunk + [line])
        if len(candidate) > MAX_HTML_CHARS and chunk:
            messages.append(prefix + "\n".join(chunk))
            prefix = "<b>CANAIS MONITORADOS (continuação)</b>\n\n"
            chunk = [line]
        else:
            chunk.append(line)
    if chunk:
        messages.append(prefix + "\n".join(chunk))
    return messages


# Safety net per search term, far above what a product gets in 6 months of promo channels.
# Searches stop at the start of the requested period, never at a message count.
SEARCH_CAP = 20000


async def search_period(
    client, query: str, since: datetime, source_ids: set[int], *, limit: int | None = None
):
    """Yield (entity, kind, item) for every post matching `query` since `since`, newest first.

    Only monitored chats (when known) and no private chats or users. Telegram's global
    search is paged until the first message older than `since`. `limit` stops after that
    many posts from monitored chats, for samples that do not need the whole period.
    """
    seen = 0
    kept = 0
    async for item in client.iter_messages(None, search=query, limit=SEARCH_CAP):
        if item.date and item.date < since:
            return
        seen += 1
        if getattr(item, "is_private", False):
            continue
        entity = await item.get_chat()
        if entity is None:
            continue
        kind = chat_kind(entity)
        if kind == "user" or (source_ids and entity.id not in source_ids):
            continue
        yield entity, kind, item
        kept += 1
        if limit is not None and kept >= limit:
            return
    if seen >= SEARCH_CAP:
        log.warning("search %r stopped at %d messages before reaching %s", query, seen, since)


async def fetch_history_with_client(
    client,
    alerts: Sequence[promo_menu.Alert],
    hours: int,
    sources_file: Path | None,
) -> list[HistoryEntry]:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    source_ids = await resolve_source_ids(client, sources_file)
    builder = _EntryBuilder(alerts)
    seen_msgs: set[tuple[int, int]] = set()
    for query in builder.queries(limit=5):
        async for entity, kind, item in search_period(client, query, since, source_ids):
            uid = (entity.id, item.id)
            if uid in seen_msgs:
                continue
            seen_msgs.add(uid)
            message = to_message(entity, item)
            if message:
                builder.add(message, kind)
    return builder.entries


class _EntryBuilder:
    """Turns posts into history entries: every offer an alert would send, at any price,
    marked as within its real ceiling or not."""

    def __init__(self, alerts: Sequence[promo_menu.Alert]) -> None:
        self.alerts = list(alerts)
        self.targets: list[tuple[promo_menu.Alert, watch.Profile]] = []
        self.ceilings: dict[str, int] = {}
        for alert in alerts:
            self.ceilings[alert.product] = alert.ceiling
            high = promo_menu.Alert(
                alert.id, alert.product, alert.label, 10**9, alert.paused, alert.filters
            )
            self.targets.append((high, watch.profile_for_alert(alert)))
        self.entries: list[HistoryEntry] = []

    def queries(self, *, limit: int | None = None) -> list[str]:
        out: list[str] = []
        for alert in self.alerts:
            terms = [alert.label] + [
                a.strip()
                for a in alert.filter_config().get("aliases") or []
                if isinstance(a, str) and a.strip()
            ]
            for q in terms[:limit] if limit else terms:
                if q not in out:
                    out.append(q)
        return out

    def add(self, message, kind: str) -> None:
        seen_at = message.date or datetime.now(timezone.utc)
        for offer in watch.promo_matches(message, kind, self.targets):
            product = json.loads(offer.key)[0]
            ceiling = self.ceilings.get(product, 0)
            total = offer.price + (offer.shipping or 0)
            self.entries.append(
                HistoryEntry(
                    offer=offer,
                    seen_at=seen_at,
                    within_ceiling=total <= ceiling,
                    alert_ceiling=ceiling,
                )
            )


def _open_archive(state: Path):
    path = promo_archive.archive_path(state)
    if not promo_archive.usable(path):
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)


def history_from_archive(
    state: Path, alerts: Sequence[promo_menu.Alert], hours: int
) -> list[HistoryEntry] | None:
    """The history search, read from the local archive (None when there is none yet)."""
    db = _open_archive(state)
    if db is None:
        return None
    try:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        builder = _EntryBuilder(alerts)
        for post in promo_archive.search(db, builder.queries(), since):
            builder.add(post.message, post.kind)
        return builder.entries
    finally:
        db.close()


def archive_note(state: Path | None, hours: int) -> str:
    """Says when the archive does not cover the whole period yet (empty when it does)."""
    if state is None:
        return ""
    db = _open_archive(state)
    if db is None:
        return ""
    try:
        return promo_archive.coverage_note(db, datetime.now(timezone.utc) - timedelta(hours=hours))
    finally:
        db.close()


def archive_ready(state: Path | None) -> bool:
    return state is not None and promo_archive.usable(promo_archive.archive_path(state))


async def fetch_channels_with_client(
    client,
    sources_file: Path | None,
) -> list[ChannelEntry]:
    raw_sources = read_sources(sources_file)
    if not raw_sources:
        return []
    result: list[ChannelEntry] = []
    for raw in raw_sources:
        try:
            entity = await client.get_entity(coerce_chat(raw))
            title = chat_name(entity)
            username = getattr(entity, "username", None) or ""
            kind = chat_kind(entity)
        except Exception:
            title = raw
            username = ""
            kind = "channel"
        result.append(ChannelEntry(raw=raw, title=title, username=username, kind=kind))
    return sorted(result, key=lambda c: clean_channel_label(c.title).casefold())


async def _fetch_history(
    alerts: Sequence[promo_menu.Alert],
    hours: int,
    sources_file: Path | None,
    session: Path | None,
) -> list[HistoryEntry]:
    async with open_client(resolve(), session or default_session_path()) as client:
        return await fetch_history_with_client(client, alerts, hours, sources_file)


async def _fetch_channels(
    sources_file: Path | None,
    session: Path | None,
) -> list[ChannelEntry]:
    async with open_client(resolve(), session or default_session_path()) as client:
        return await fetch_channels_with_client(client, sources_file)


def search_history(
    state: Path,
    alerts: Sequence[promo_menu.Alert],
    hours: int,
    *,
    sources_file: Path | None = None,
    session: Path | None = None,
) -> list[HistoryEntry]:
    """Run an on-demand Telegram history search (via watch-live if running, else direct)."""
    from . import promo_jobs

    local = history_from_archive(state, alerts, hours)
    if local is not None:
        return local
    resolved = resolve_sources_file(sources_file)
    # The whole period is searched: 6 months of a popular product takes about 2 minutes.
    timeout = 300.0 if hours > 720 else (120.0 if hours > 168 else 60.0)
    delegated = promo_jobs.submit_and_wait(
        state,
        "history",
        {
            "alert_ids": [a.id for a in alerts],
            "hours": hours,
            "sources_file": str(resolved) if resolved else "",
        },
        timeout=timeout,
    )
    if delegated is not None:
        return [HistoryEntry.from_dict(item) for item in delegated.get("entries", [])]
    with watch._scan_lock(state):
        return asyncio.run(_fetch_history(alerts, hours, resolved, session))


def list_monitored_channels(
    state: Path,
    *,
    sources_file: Path | None = None,
    session: Path | None = None,
) -> list[ChannelEntry]:
    """Resolve names and links for all monitored channels (via watch-live if running)."""
    from . import promo_jobs

    resolved = resolve_sources_file(sources_file)
    delegated = promo_jobs.submit_and_wait(
        state,
        "channels",
        {"sources_file": str(resolved) if resolved else ""},
    )
    if delegated is not None:
        return [ChannelEntry(**item) for item in delegated.get("channels", [])]
    with watch._scan_lock(state):
        return asyncio.run(_fetch_channels(resolved, session))


CORPUS_DAYS = 180
CORPUS_TEXT_LIMIT = promo_archive.MAX_TEXT
# From the archive: the newest posts of every search, capped so testing a rule (about
# 1 ms per post) stays a few seconds.
CORPUS_MAX = 3000
# The AI's sample: the newest posts of each search, up to 6 months back. Plenty to build
# and test a rule, and quick enough to wait for in the chat.
CORPUS_PER_QUERY = 1500


def corpus_queries(label: str, aliases: Sequence[str]) -> tuple[str, ...]:
    """Telegram searches that find how the channels write this product.

    The full name, each variation, and the product's own words without sizes and
    numbers ("windfree" for "Windfree 12"), so posts that write the model differently
    are also tested: those are the ones a rule may be missing.
    """
    from .promo_tuning import core_terms

    queries: list[str] = []

    def add(query: str) -> None:
        query = " ".join(query.split())
        if query and query.casefold() not in {q.casefold() for q in queries}:
            queries.append(query)

    add(label)
    core = core_terms(label)
    add(" ".join(core))
    for alias in aliases:
        add(alias)
    for token in sorted(core, key=len, reverse=True)[:1]:
        if len(token) >= 5:
            add(token)
    return tuple(queries[:6])


async def collect_corpus_with_client(
    client,
    label: str,
    aliases: Sequence[str],
    sources_file: Path | None,
    *,
    days: int = CORPUS_DAYS,
) -> list[dict]:
    """Posts from the monitored chats in the last months that mention the product."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    source_ids = await resolve_source_ids(client, sources_file)
    seen: set[tuple[int, int]] = set()
    posts: list[dict] = []
    for query in corpus_queries(label, aliases):
        async for entity, kind, item in search_period(
            client, query, since, source_ids, limit=CORPUS_PER_QUERY
        ):
            uid = (entity.id, item.id)
            if uid in seen:
                continue
            seen.add(uid)
            message = to_message(entity, item)
            if not message or not message.text.strip():
                continue
            posts.append(
                {
                    "text": message.text[:CORPUS_TEXT_LIMIT],
                    "chat": message.chat,
                    "link": message.link,
                    "kind": kind,
                    "date": (item.date or datetime.now(timezone.utc)).isoformat(),
                }
            )
    return posts


def corpus_from_archive(state: Path, label: str, aliases: Sequence[str]) -> list[dict] | None:
    db = _open_archive(state)
    if db is None:
        return None
    try:
        since = datetime.now(timezone.utc) - timedelta(days=CORPUS_DAYS)
        posts = [
            {
                "text": post.message.text[:CORPUS_TEXT_LIMIT],
                "chat": post.message.chat,
                "link": post.message.link,
                "kind": post.kind,
                "date": (post.message.date or datetime.now(timezone.utc)).isoformat(),
            }
            for post in promo_archive.search(
                db, corpus_queries(label, aliases), since, limit_per_term=CORPUS_PER_QUERY
            )
        ]
    finally:
        db.close()
    posts.sort(key=lambda p: p["date"], reverse=True)
    return posts[:CORPUS_MAX]


def collect_corpus(
    state: Path,
    label: str,
    aliases: Sequence[str],
    *,
    sources_file: Path | None = None,
    session: Path | None = None,
) -> list[dict]:
    """Gather real posts about a product (via watch-live if active, else directly)."""
    from . import promo_jobs

    local = corpus_from_archive(state, label, aliases)
    if local is not None:
        return local
    resolved = resolve_sources_file(sources_file)
    delegated = promo_jobs.submit_and_wait(
        state,
        "corpus",
        {
            "label": label,
            "aliases": list(aliases),
            "sources_file": str(resolved) if resolved else "",
        },
        timeout=180.0,
    )
    if delegated is not None:
        return list(delegated.get("posts") or [])

    async def _direct() -> list[dict]:
        async with open_client(resolve(), session or default_session_path()) as client:
            return await collect_corpus_with_client(client, label, aliases, resolved)

    with watch._scan_lock(state):
        return asyncio.run(_direct())
