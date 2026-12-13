"""Poll selected chats once and deliver qualifying offers to a private bot chat."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sqlite3
import sys
import time
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from . import promo_delivery, promo_menu
from .analysis import Post, _assign_method_prices, build_post
from .credentials import LiveConfigError, resolve
from .extract import parse_amount
from .models import Message
from .payment import PricePoint, parse_terms
from .profiles import Classification, Profile, offer_filter, terms_profile
from .report_html import brl
from .search import Query
from .sources.live import chat_kind, coerce_chat, default_session_path, open_client, to_message
from .textutil import normalize, strip_invisible

USED_CONDITION = re.compile(
    r"\b(?:usad[oa]s?|semi[ -]?nov[oa]s?|recondicionad[oa]s?|open[ -]?box|vitrine"
    r"|deslacrad[oa]s?|caixa aberta|recertificad[oa]s?|refurbished|sem lacre"
    r"|nao lacrad[oa]s?)\b"
)
ENDED_OFFER = re.compile(r"\b(?:esgotad[oa]s?|encerrad[oa]s?)\b")
FREIGHT = re.compile(r"\bfrete\s*(?:(?:de|fixo)\s*)?:?\s*(?:r\$\s*([\d.,]+)|(gratis)\b)")
FREIGHT_CONDITIONAL = re.compile(
    r"\b(?:cep|ceps|regiao|regioes|selecionad\w*|acima|a partir|checkout|calcular|consulte"
    r"|depend\w*|prime|meli\+|assinante\w*)\b"
)
RESTOCK = re.compile(
    r"\b(?:voltou(?:\s+(?:ao\s+estoque|a\s+funcionar|o\s+estoque|o\s+cupom|a\s+oferta))?"
    r"|estoque\s+reposto|reposicao\s+de\s+estoque|disponivel\s+novamente"
    r"|oferta\s+(?:voltou|retornou|reativada)|cupom\s+(?:voltou|reativado))\b"
)
SELLER = re.compile(
    r"(?im)^\W*(?:vendido(?:\s+e\s+(?:entregue|enviado))?\s+por|vendedor)\s*:?\s*([^\r\n]{2,80})"
)
EXTRA_STORE_HOSTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("amazon", ("link.amazon",)),
    ("kabum", ("kb1.me",)),
    ("mercadolivre", ("meli.la",)),
    ("fastshop", ("fastshop.com.br",)),
    ("carrefour", ("carrefour.com.br",)),
    ("extra", ("extra.com.br",)),
    ("pontofrio", ("pontofrio.com.br",)),
    ("samsung", ("samsung.com",)),
    ("apple", ("apple.com",)),
    ("dell", ("dell.com",)),
    ("asus", ("asus.com",)),
)


PROMO_METHOD_LABELS = {
    "pix": "Pix",
    "boleto": "Boleto",
    "card_1x": "Cartão à vista",
    "upfront": "À vista",
    "installments": "Cartão parcelado",
    "unspecified": "Não informada",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (chat TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
"""


def promo_shipping(text: str) -> int | None:
    shipping = set()
    for line in normalize(text).splitlines():
        if FREIGHT_CONDITIONAL.search(line):
            continue
        for amount, free in FREIGHT.findall(line):
            price = Decimal(0) if free else parse_amount(amount.rstrip(".,"))
            if price is not None:
                shipping.add(promo_delivery.cents(price))
    return shipping.pop() if len(shipping) == 1 else None


def promo_installment_text(point: PricePoint) -> str:
    interest = {"free": " sem juros", "charged": " com juros"}.get(point.interest, "")
    amount = brl(point.amount)
    if point.installments and point.installment_value:
        return f"{point.installments}× de {brl(point.installment_value)}{interest} · {amount}"
    if point.installments:
        return f"{point.installments}×{interest} · {amount}"
    return f"Parcelado{interest} · {amount}"


def promo_payment(point: PricePoint) -> str:
    amount = brl(point.amount)
    if point.method == "installments":
        return f"💳 {promo_installment_text(point)}"
    method = {
        "pix": "no Pix",
        "boleto": "no boleto",
        "card_1x": "no cartão à vista",
        "upfront": "à vista",
    }.get(point.method, "")
    return f"{amount} {method}".strip()


def promo_store(post: Post) -> str:
    if post.url:
        parts = urlsplit(post.url)
        host = (parts.hostname or "").lower().removeprefix("www.")
        for name, hosts in EXTRA_STORE_HOSTS:
            if any(host == h or host.endswith("." + h) for h in hosts):
                return name
        path = parts.path.lower()
        for prefix, name in (
            ("/amz/", "amazon"),
            ("/ml/", "mercadolivre"),
            ("/kabum/", "kabum"),
            ("/kbm/", "kabum"),
            ("/magalu/", "magalu"),
            ("/shopee/", "shopee"),
            ("/ali/", "aliexpress"),
        ):
            if path.startswith(prefix):
                return name
        for suffix, name in (
            ("-amazon", "amazon"),
            ("-mercadolivre", "mercadolivre"),
            ("-terabyte", "terabyte"),
            ("-kabum", "kabum"),
            ("-pichau", "pichau"),
        ):
            if path.endswith(suffix):
                return name
        if post.store:
            return post.store
        return host
    return post.store or ""


def _terms_or_alias_profile(label: str, raw_aliases: list[str] | None = None) -> Profile:
    aliases = [a for a in (raw_aliases or []) if isinstance(a, str) and a.strip()]
    if not aliases:
        return terms_profile(label.split())
    base_q = Query(terms=label.split())
    alias_qs = [Query(terms=al.split()) for al in aliases if al.split()]

    def classify_with_aliases(text: str) -> Classification:
        if base_q.matches(text) or any(q.matches(text) for q in alias_qs):
            return Classification("query", "any", (), "")
        return Classification(None, "any", (), "no_target_model")

    return Profile("terms", ("query",), {"query": label}, (label,), classify_with_aliases)


def profile_for_alert(alert: promo_menu.Alert) -> Profile:
    """Every alert is a user rule: its words (and aliases) plus the stored filters."""
    return _terms_or_alias_profile(alert.label, alert.filter_config().get("aliases"))


def _extract_promo_payments(
    post: Post, plausible: tuple[Decimal, Decimal] | None
) -> list[PricePoint]:
    _assign_method_prices(post, plausible)
    payments = [point for method, point in post.method_prices.items() if method != "lowest_upfront"]
    if not payments and post.method_notes.get("unspecified") == "conflicting_amounts":
        # Common pattern: line 1 quotes the title with regular price ("R$ 1.989") and line 2
        # quotes the deal price ("💵 R$ 1.751") without "De ... por ...". Keep the lower one.
        lo, hi = plausible or (Decimal("0.01"), Decimal("1e12"))
        unspec = [
            p
            for p in post.terms.points
            if p.currency == "BRL" and p.method == "unspecified" and lo <= p.amount <= hi
        ]
        if len({p.line for p in unspec}) >= 2:
            payments = [min(unspec, key=lambda p: p.amount)]
    payments.sort(key=lambda point: (point.amount, point.method != "pix"))
    return payments


_HYPE_LINE = re.compile(
    r"\b(?:corree+|precao|precinh|urgente|imperdivel|so\s+hoje|comecou\s+a"
    r"|liberou+|vai\s+aumentar|vem\s+aqui|e\s+pra\s+compr|queima\s+de\s+estoque"
    r"|oferta\s+relampago|oportunidade|campeao\s+de\s+vendas|condicao\s+especial"
    r"|menor\s+preco|descontao|esquenta|black\s+friday|tem\s+que\s+ta)\b"
)
_SKIP_LINE = re.compile(
    r"^(?:https?://|compre\s+aqui|link|cupo[mn]s?|use\s+o|usem\s+o|resgate|frete"
    r"|vendido\s+por|vendedor|grupos?\s+de|entre\s+nos|convide|anuncio|oferta\s+por"
    r"|promocao\s+sujeita|alerta\s+de\s+promo|bot\s+de\s+alertas|clique\s+aqui"
    r"|selecione|vai\s+abrir|apenas\s+no\s+app|de\s+r\$|por\s*:?\s*r\$|r\$|\d+\s*[x×]\s+de)"
)
_TRAILING_STORE = re.compile(
    r"\s*[|–—-]\s*(?:mercado\s+livre|amazon|kabum|terabyte|pichau|magalu|shopee|aliexpress)\s*$",
    re.IGNORECASE,
)
_INLINE_PRICE_TAIL = re.compile(
    r"\s+(?:por|de|a\s+partir\s+de|com\s+cupom)?\s*:?\s*r\$.*$",
    re.IGNORECASE,
)


def _strip_line_decor(line: str) -> str:
    cleaned = "".join(
        c
        for c in line
        if unicodedata.category(c) not in {"So", "Cf"} and c not in {"\ufe0f", "\u200d"}
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" *~_•·-:|/>[]")
    cleaned = _INLINE_PRICE_TAIL.sub("", cleaned).strip(" ,.-|")
    cleaned = _TRAILING_STORE.sub("", cleaned).strip(" ,.-|")
    return cleaned


def extract_item_name(text: str, alert_label: str) -> str:
    """Extract the cleanest product model/brand/specs line from a deal post."""
    label_tokens = {tok for tok in normalize(alert_label).split() if len(tok) >= 2}
    best_line = ""
    best_score = -999

    for idx, raw in enumerate(text.splitlines()[:8]):
        line = _strip_line_decor(raw)
        if len(line) < 8:
            continue
        norm = normalize(line)
        if not re.search(r"[a-z]{3,}", norm) or _SKIP_LINE.search(norm):
            continue
        if "http://" in norm or "https://" in norm or "t.me/" in norm:
            continue

        score = 0
        overlap = sum(1 for tok in label_tokens if tok in norm)
        score += overlap * 3
        if 14 <= len(line) <= 105:
            score += 2
        if line != line.upper():
            score += 2
        else:
            score -= 2
        if _HYPE_LINE.search(norm):
            score -= 5
        if idx <= 2:
            score += 1

        if score > best_score:
            best_score = score
            best_line = line

    if best_score < 1 or not best_line:
        return ""
    if len(best_line) > 95:
        cut = best_line[:94].rsplit(" ", 1)[0]
        best_line = (cut or best_line[:94]).rstrip(" ,.-|") + "…"
    return best_line


_BLOCK_BREAK = re.compile(r"\n[ \t\u00a0]*\n")
# A line made only of "_____", "-----", "➖➖➖" and the like separates products.
_SEPARATOR_LINE = re.compile(r"^[ \t]*[-_=~*.•·—–➖━─]{4,}[ \t]*$", re.MULTILINE)


def _product_blocks(text: str) -> list[str]:
    if len(_SEPARATOR_LINE.findall(text)) >= 1:
        parts = [p for p in _SEPARATOR_LINE.split(text) if p.strip()]
        if len(parts) >= 2:
            return parts
    return _BLOCK_BREAK.split(text)


def alert_segment(message: Message, profile: Profile) -> Message:
    """The part of a post that is about the alert's product.

    Some posts list several products, each in its own block with its own price
    ("Hisense ... R$ 1369" then "Samsung ... R$ 1699"). Pricing the whole post would
    take the cheapest product, not the one the alert is about, so when more than one
    block quotes a price and only some of them match the alert, keep those blocks plus
    the blocks without a price (headers with the coupon, store, and so on).
    """
    text = message.text
    blocks = _product_blocks(text)
    priced = {i for i, block in enumerate(blocks) if parse_terms(block).points}
    if len(priced) < 2:
        return message
    hits = {i for i in priced if profile.classify(blocks[i]).reason != "no_target_model"}
    if not hits or hits == priced:
        return message
    segment = "\n\n".join(b for i, b in enumerate(blocks) if i not in priced or i in hits)
    urls = message.urls
    if any(url in text for url in urls):  # links written in the text: keep this block's own
        urls = tuple(url for url in urls if url in segment)
    return replace(message, text=segment, urls=urls)


@dataclass(frozen=True)
class Rejection:
    """Why a post did not become an offer for an alert (shown to the user and to the AI)."""

    code: str  # ended, used, include, exclude, name, no_price, no_url, min_price, ceiling
    detail: str = ""
    price: int = 0  # centavos, when the post had a readable price


def _first_missing(words: Sequence[str], text: str) -> str:
    return next((w for w in words if not Query(terms=[w]).matches(text)), "")


def _first_hit(words: Sequence[str], text: str) -> str:
    return next((w for w in words if not Query(exclude=[w]).matches(text)), "")


def _missing_name_words(alert: promo_menu.Alert, text: str) -> str:
    return " ".join(w for w in alert.label.split() if not Query(terms=[w]).matches(text))


def evaluate_alert(
    message: Message,
    kind: str,
    alert: promo_menu.Alert,
    profile: Profile,
) -> promo_delivery.Offer | Rejection:
    """The offer this post makes for this alert, or the reason it makes none."""
    full_plain = normalize(message.text)  # normalize already ignores invisible characters
    restocked = bool(RESTOCK.search(full_plain))
    if not restocked and ENDED_OFFER.search(full_plain):
        return Rejection("ended")
    whole = replace(message, text=strip_invisible(message.text))
    message = alert_segment(whole, profile)
    shipping = promo_shipping(message.text)
    plain = normalize(message.text)
    cfg = alert.filter_config()
    if cfg["block_used"] and USED_CONDITION.search(plain):
        return Rejection("used")
    if cfg["include"] and not Query(terms=cfg["include"]).matches(message.text):
        return Rejection("include", _first_missing(cfg["include"], message.text))
    if cfg["exclude"] and not Query(exclude=cfg["exclude"]).matches(message.text):
        return Rejection("exclude", _first_hit(cfg["exclude"], message.text))
    if profile.classify(message.text).reason == "no_target_model":
        return Rejection("name", _missing_name_words(alert, message.text))
    if not offer_filter(profile)(message, kind):
        return Rejection("no_price")
    post = build_post(message, profile)
    if not post.cls.usable or post.cls.model not in {alert.product, "query"}:
        return Rejection("name", _missing_name_words(alert, message.text))
    if cfg["require_url"] and not post.url:
        return Rejection("no_url")
    payments = _extract_promo_payments(post, profile.plausible)
    if not payments:
        return Rejection("no_price")
    best = payments[0]
    price = promo_delivery.cents(best.amount)
    min_price = int(cfg.get("min_price") or 0)
    if min_price and price < min_price:
        return Rejection("min_price", price=price)
    if price + (shipping or 0) > alert.ceiling:
        return Rejection("ceiling", price=price + (shipping or 0))
    store_name = promo_store(post)
    store_key = normalize(store_name) or post.url or message.link
    coupons = list(dict.fromkeys(coupon.upper() for coupon in post.terms.coupons))
    key = json.dumps([alert.product, store_key, sorted(coupons)], ensure_ascii=False)
    posts = {message.link: message.chat} if message.link else {}
    seller_match = SELLER.search(message.text)
    seller = seller_match.group(1).strip(" .:-") if seller_match else ""

    payment_method = PROMO_METHOD_LABELS.get(best.method, "")
    installment_points = [p for p in payments if p.method == "installments"]
    installments = promo_installment_text(installment_points[0]) if installment_points else ""
    other_payments = [promo_payment(p) for p in payments[1:] if p.method != "installments"]

    return promo_delivery.Offer(
        key,
        alert.label,
        store_name,
        price,
        [promo_payment(p) for p in payments],
        coupons,
        shipping,
        post.url,
        posts,
        seller,
        restocked,
        payment_method,
        installments,
        other_payments,
        extract_item_name(message.text, alert.label),
    )


def promo_matches(
    message: Message,
    kind: str,
    targets: Sequence[tuple[promo_menu.Alert, Profile]],
) -> Iterator[promo_delivery.Offer]:
    for alert, profile in targets:
        result = evaluate_alert(message, kind, alert, profile)
        if isinstance(result, promo_delivery.Offer):
            yield result


async def scan(client: Any, db: sqlite3.Connection, chats: Sequence[str]) -> None:
    """Read new posts in each chat once and queue the offers that match the user's alerts."""
    processed = set()
    targets = [(a, profile_for_alert(a)) for a in promo_menu.alerts(db, active_only=True)]
    for chat in chats:
        entity = await client.get_entity(coerce_chat(chat))
        kind = chat_kind(entity)
        if kind == "user":
            raise LiveConfigError("--chat must identify a Telegram group or channel")
        chat_key = f"{'group' if kind == 'group' else 'channel'}:{entity.id}"
        if chat_key in processed:
            continue
        processed.add(chat_key)
        row = db.execute("SELECT last_id FROM cursors WHERE chat = ?", (chat_key,)).fetchone()
        chat_offers: list[promo_delivery.Offer] = []
        if row is None:
            latest = await client.get_messages(entity, limit=1)
            last_id = latest[0].id if latest else 0
        else:
            last_id = row[0]
            async for item in client.iter_messages(entity, min_id=last_id, reverse=True):
                last_id = max(last_id, item.id)
                message = to_message(entity, item)
                if message:
                    chat_offers.extend(promo_matches(message, kind, targets))
        with db:
            for offer in chat_offers:
                promo_delivery.enqueue(db, offer)
            db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (chat_key, last_id))


def scan_lock_held(state: Path) -> bool:
    """Whether another process (a running watch-live) holds the Telegram session lock."""
    if fcntl is None:
        return False
    lock_path = state.with_suffix(state.suffix + ".lock")
    if not lock_path.exists():
        return False
    with open(lock_path, "a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False


@contextmanager
def _scan_lock(state: Path) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    lock_path = state.with_suffix(state.suffix + ".lock")
    with open(lock_path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _bot_from_env() -> promo_delivery.Bot:
    token = os.environ.get("TGSEARCH_PROMOBOT_TOKEN", "")
    chat_id = os.environ.get("TGSEARCH_BOT_CHAT_ID", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(
        r"[1-9][0-9]*", chat_id
    ):
        raise LiveConfigError("set TGSEARCH_PROMOBOT_TOKEN and TGSEARCH_BOT_CHAT_ID")
    return promo_delivery.Bot(token, int(chat_id))


async def run(chats: Sequence[str], state: Path, session: Path | None) -> None:
    bot = _bot_from_env()
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _scan_lock(state), closing(sqlite3.connect(state, timeout=30)) as db:
        promo_delivery.configure_db(db)
        db.executescript(SCHEMA)
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        promo_delivery.deliver(db, bot)
        async with open_client(resolve(), session or default_session_path()) as client:
            await scan(client, db, chats)
        promo_delivery.deliver(db, bot)


RECONCILE_SECONDS = 600
HEARTBEAT_INTERVAL = 15
# Archive: one page of older posts per second while downloading the window, a status file
# every 5 minutes for the VPS health checks, and the daily cleanup.
ARCHIVE_PAGE_PAUSE = 1.0
ARCHIVE_IDLE_SECONDS = 60.0
ARCHIVE_STATUS_SECONDS = 300
ARCHIVE_PRUNE_SECONDS = 24 * 3600


def _event_chat_id(message_obj: Any) -> int | None:
    peer = getattr(message_obj, "peer_id", None)
    if peer is None:
        return None
    for attr in ("channel_id", "chat_id"):
        val = getattr(peer, attr, None)
        if val is not None:
            return int(val)
    return None


@contextmanager
def _maybe_closing(conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection | None]:
    try:
        yield conn
    finally:
        if conn is not None:
            conn.close()


def _archive_post(archive: sqlite3.Connection | None, message: Message | None, kind: str) -> None:
    if archive is None or message is None:
        return
    from . import promo_archive

    try:
        promo_archive.add(archive, message, kind)
    except sqlite3.Error as exc:
        print(f"watch-live archive error: {exc}", file=sys.stderr, flush=True)


def _process_realtime_item(
    db: sqlite3.Connection,
    bot: promo_delivery.Bot,
    entity: Any,
    kind: str,
    chat_key: str,
    item: Any,
    archive: sqlite3.Connection | None = None,
) -> int:
    """Process one incoming Telethon message against active alerts and deliver immediately."""
    item_id = int(item.id)
    message = to_message(entity, item)
    _archive_post(archive, message, kind)
    row = db.execute("SELECT last_id FROM cursors WHERE chat = ?", (chat_key,)).fetchone()
    last_id = row[0] if row else 0
    if item_id <= last_id:
        return 0
    targets = [(a, profile_for_alert(a)) for a in promo_menu.alerts(db, active_only=True)]
    offers = list(promo_matches(message, kind, targets)) if message else []
    with db:
        for offer in offers:
            promo_delivery.enqueue(db, offer)
        db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (chat_key, item_id))
    if offers:
        promo_delivery.deliver(db, bot)
        for offer in offers:
            print(
                f"watch-live delivered: {offer.title} ({promo_delivery.money(offer.price)}) "
                f"from {message.chat if message else chat_key}",
                flush=True,
            )
    return len(offers)


async def _catchup_monitored(
    client: Any,
    db: sqlite3.Connection,
    monitored: dict[int, tuple[Any, str, str]],
    bot: promo_delivery.Bot,
    archive: sqlite3.Connection | None = None,
) -> None:
    targets = [(a, profile_for_alert(a)) for a in promo_menu.alerts(db, active_only=True)]
    enqueued = 0
    for entity, kind, chat_key in monitored.values():
        row = db.execute("SELECT last_id FROM cursors WHERE chat = ?", (chat_key,)).fetchone()
        chat_offers: list[promo_delivery.Offer] = []
        if row is None:
            latest = await client.get_messages(entity, limit=1)
            last_id = latest[0].id if latest else 0
        else:
            last_id = row[0]
            async for item in client.iter_messages(entity, min_id=last_id, reverse=True):
                last_id = max(last_id, item.id)
                message = to_message(entity, item)
                _archive_post(archive, message, kind)
                if message:
                    chat_offers.extend(promo_matches(message, kind, targets))
        with db:
            for offer in chat_offers:
                promo_delivery.enqueue(db, offer)
            db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (chat_key, last_id))
        enqueued += len(chat_offers)
    if enqueued or db.execute("SELECT 1 FROM promo_outbox LIMIT 1").fetchone():
        promo_delivery.deliver(db, bot)


async def _handle_job(
    client: Any,
    db: sqlite3.Connection,
    job_id: int,
    kind: str,
    payload: dict,
) -> None:
    from . import promo_history, promo_jobs

    try:
        raw_src = payload.get("sources_file") or ""
        sources_file = Path(raw_src) if raw_src else None
        if kind == "history":
            wanted_ids = set(payload.get("alert_ids") or [])
            selected = [a for a in promo_menu.alerts(db) if a.id in wanted_ids]
            hours = int(payload.get("hours") or 24)
            entries = await promo_history.fetch_history_with_client(
                client, selected, hours, sources_file
            )
            promo_jobs.complete(db, job_id, {"entries": [e.to_dict() for e in entries]})
        elif kind == "channels":
            chans = await promo_history.fetch_channels_with_client(client, sources_file)
            promo_jobs.complete(db, job_id, {"channels": [asdict(c) for c in chans]})
        elif kind == "corpus":
            posts = await promo_history.collect_corpus_with_client(
                client,
                str(payload.get("label") or ""),
                [a for a in payload.get("aliases") or [] if isinstance(a, str)],
                sources_file,
            )
            promo_jobs.complete(db, job_id, {"posts": posts})
        else:
            promo_jobs.fail(db, job_id, f"Tipo de job desconhecido: {kind}")
    except Exception as exc:
        print(f"watch-live job {job_id} ({kind}) error: {exc}", file=sys.stderr, flush=True)
        promo_jobs.fail(db, job_id, str(exc))


async def _backfill_step(
    client: Any, archive: sqlite3.Connection, monitored: dict[int, tuple[Any, str, str]]
) -> bool:
    """Download one page of older posts for a chat not yet archived back to the window's
    start. False when every monitored chat is complete."""
    from . import promo_archive

    nxt = promo_archive.next_backfill(archive)
    if nxt is None:
        return False
    chat_id, offset_id = nxt
    if chat_id not in monitored:
        promo_archive.record_backfill(archive, chat_id, offset_id, None, True)
        return True
    entity, kind, _key = monitored[chat_id]
    edge = promo_archive.horizon()
    oldest_id, oldest_date, count, done = offset_id, None, 0, False
    async for item in client.iter_messages(
        entity, offset_id=offset_id, limit=promo_archive.BACKFILL_PAGE
    ):
        count += 1
        if item.date and item.date < edge:
            done = True
            break
        oldest_id, oldest_date = int(item.id), item.date
        _archive_post(archive, to_message(entity, item), kind)
    if count < promo_archive.BACKFILL_PAGE:
        done = True  # reached the chat's first post
    promo_archive.record_backfill(archive, chat_id, oldest_id, oldest_date, done)
    return True


async def _resolve_monitored(client: Any, chats: Sequence[str]) -> dict[int, tuple[Any, str, str]]:
    """Open every chat to watch, skipping (with a warning) the ones this account cannot see.

    A chat the account has not joined, or a mistyped username, must not stop the others
    from being watched, nor make the service restart in a loop.
    """
    from telethon import errors

    monitored: dict[int, tuple[Any, str, str]] = {}
    for chat in chats:
        try:
            entity = await client.get_entity(coerce_chat(chat))
        except errors.FloodWaitError:
            raise
        except (ValueError, errors.RPCError) as exc:
            print(f"watch-live: skipping chat {chat!r}: {type(exc).__name__}", file=sys.stderr)
            continue
        kind = chat_kind(entity)
        if kind == "user":
            raise LiveConfigError("--chat must identify a Telegram group or channel")
        chat_key = f"{'group' if kind == 'group' else 'channel'}:{entity.id}"
        monitored[int(entity.id)] = (entity, kind, chat_key)
    if not monitored:
        raise LiveConfigError(
            "none of the chats to watch could be opened: check the chat list and that "
            "this account has joined them"
        )
    return monitored


async def run_live(chats: Sequence[str], state: Path, session: Path | None) -> None:
    """Keep one Telethon connection open and deliver qualifying offers in real time (1-3s)."""
    from telethon import events

    from . import promo_jobs

    bot = _bot_from_env()
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    from . import promo_archive

    archive_file = promo_archive.archive_path(state)
    with (
        _scan_lock(state),
        closing(sqlite3.connect(state, timeout=30)) as db,
        _maybe_closing(promo_archive.open_for_watcher(archive_file)) as archive,
    ):
        promo_delivery.configure_db(db)
        db.executescript(SCHEMA)
        db.executescript(promo_delivery.SCHEMA)
        promo_jobs.init(db)
        promo_delivery.deliver(db, bot)

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        async with open_client(resolve(), session or default_session_path()) as client:
            monitored = await _resolve_monitored(client, chats)
            if archive is not None:
                promo_archive.set_monitored(archive, monitored)

            print(
                f"watch-live online: monitoring {len(monitored)} chats in real time",
                flush=True,
            )
            # Answer the menu's jobs right away; catching up runs beside them (it can take
            # minutes after a restart with many chats).
            promo_jobs.touch_heartbeat(db)

            delivery_lock = asyncio.Lock()

            @client.on(events.NewMessage())
            async def _on_new_message(event: Any) -> None:
                cid = _event_chat_id(event.message)
                if cid is None or cid not in monitored:
                    return
                entity, kind, chat_key = monitored[cid]
                async with delivery_lock:
                    try:
                        _process_realtime_item(
                            db, bot, entity, kind, chat_key, event.message, archive
                        )
                    except Exception as exc:
                        print(f"watch-live event error: {exc}", file=sys.stderr, flush=True)

            async def _reconcile_loop() -> None:
                while not stop_event.is_set():
                    async with delivery_lock:
                        try:
                            await _catchup_monitored(client, db, monitored, bot, archive)
                        except Exception as exc:
                            print(f"watch-live reconcile error: {exc}", file=sys.stderr, flush=True)
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=RECONCILE_SECONDS)
                    except asyncio.TimeoutError:
                        pass

            async def _background_loop() -> None:
                last_beat = time.monotonic()
                while not stop_event.is_set():
                    now_mono = time.monotonic()
                    if now_mono - last_beat >= HEARTBEAT_INTERVAL:
                        try:
                            promo_jobs.touch_heartbeat(db)
                        except sqlite3.OperationalError as exc:
                            print(f"watch-live heartbeat error: {exc}", file=sys.stderr, flush=True)
                        last_beat = now_mono

                    try:
                        job = promo_jobs.claim_next(db)
                    except sqlite3.OperationalError as exc:
                        print(f"watch-live job poll error: {exc}", file=sys.stderr, flush=True)
                        job = None
                    if job is not None:
                        job_id, job_kind, payload = job
                        await _handle_job(client, db, job_id, job_kind, payload)
                        continue

                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=0.2)
                    except asyncio.TimeoutError:
                        pass

            async def _archive_loop() -> None:
                """Download the window's older posts a page at a time, delete what falls out
                of it once a day, and keep the status file for the VPS health checks."""
                from telethon import errors

                last_prune = last_status = float("-inf")
                status_file = promo_archive.status_path(state)
                while not stop_event.is_set():
                    now_mono = time.monotonic()
                    wait = ARCHIVE_IDLE_SECONDS
                    try:
                        if now_mono - last_prune >= ARCHIVE_PRUNE_SECONDS:
                            removed = promo_archive.prune(archive)
                            print(f"watch-live archive: pruned {removed} old posts", flush=True)
                            last_prune = now_mono
                        if now_mono - last_status >= ARCHIVE_STATUS_SECONDS:
                            promo_archive.write_status(archive, status_file, archive_file)
                            last_status = now_mono
                        if await _backfill_step(client, archive, monitored):
                            wait = ARCHIVE_PAGE_PAUSE
                    except errors.FloodWaitError as exc:
                        wait = float(exc.seconds) + 5
                        print(f"watch-live archive: flood wait {exc.seconds}s", flush=True)
                    except Exception as exc:
                        print(f"watch-live archive error: {exc}", file=sys.stderr, flush=True)
                        wait = 60.0
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass

            archive_task = asyncio.create_task(
                _archive_loop() if archive is not None else stop_event.wait()
            )
            bg_task = asyncio.create_task(_background_loop())
            reconcile_task = asyncio.create_task(_reconcile_loop())
            disconnect_task = asyncio.create_task(client.run_until_disconnected())
            stop_task = asyncio.create_task(stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {bg_task, reconcile_task, archive_task, disconnect_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                stop_event.set()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            raise exc
            finally:
                promo_jobs.clear_heartbeat(db)
