"""Search profiles: what to look for, how to recognise it, and which prices are plausible.

A profile turns any search into a study: the Telegram queries to send, a local
classifier that decides whether a post is about the target (and why not), and
an optional plausible price band. ``terms_profile`` covers any product
("air fryer", "ssd 1tb"). There are no built-in product presets: what to look for always
comes from the user's own terms.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .models import Message
from .search import Query
from .textutil import extract_urls, is_telegram_url

_AMOUNT = re.compile(r"(?:R\$|US\$|\$)\s?\d|\bpor\s*:?\s*\d[\d.,]*", re.IGNORECASE)


@dataclass(frozen=True)
class Classification:
    model: str | None  # key of the matched target, or None
    category: str
    other_models: tuple[str, ...]
    reason: str  # why the post is not usable for statistics, or ""

    @property
    def usable(self) -> bool:
        return not self.reason


@dataclass(frozen=True)
class Profile:
    name: str
    targets: tuple[str, ...]
    labels: dict[str, str]
    queries: tuple[str, ...]  # Telegram search strings (each one is searched)
    classify: Callable[[str], Classification]
    plausible: tuple[Decimal, Decimal] | None = None

    def label(self, key: str | None) -> str:
        return self.labels.get(key or "", key or "")


def terms_profile(
    terms: Sequence[str],
    *,
    exclude: Sequence[str] = (),
    any_term: bool = False,
    plausible: tuple[Decimal, Decimal] | None = None,
) -> Profile:
    """Any product: a post matches when the terms match (accent- and case-insensitive)."""
    terms = [t for t in terms if t.strip()]
    if not terms:
        raise ValueError("a search needs at least one term or a profile")
    query = Query(terms=terms, exclude=exclude, any_term=any_term)
    label = (" | " if any_term else " ").join(terms)

    def classify(text: str) -> Classification:
        if query.matches(text):
            return Classification("query", "any", (), "")
        return Classification(None, "any", (), "no_target_model")

    # Telegram matches one string per search: AND sends the longest term, OR sends each.
    queries = tuple(terms) if any_term else (max(terms, key=len),)
    return Profile("terms", ("query",), {"query": label}, queries, classify, plausible)


def offer_filter(profile: Profile) -> Callable[[Message, str], bool]:
    """Local filter run before anything is stored.

    The post must be about the target and carry an amount. Outside broadcast
    channels, where ordinary members write, it must also link to a store, so
    questions and chatter are dropped.
    """

    def accept(message: Message, kind: str) -> bool:
        if not _AMOUNT.search(message.text):
            return False
        if profile.classify(message.text).reason == "no_target_model":
            return False
        if kind == "channel":
            return True
        urls = list(message.urls) + extract_urls(message.text)
        return any(not is_telegram_url(u) for u in urls)

    return accept


def mentions(profile: Profile) -> Callable[[str], bool]:
    return lambda text: profile.classify(text).reason != "no_target_model"
