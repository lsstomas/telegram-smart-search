"""Test an alert's rule against real channel posts before the user relies on it.

The AI that suggests filters only guesses unless it sees how the user's channels
actually write the product and what a rule would do with those posts. This module
replays a rule over a sample of past posts with the bot's own matcher and reports
what it would have caught, what related posts it would have missed (and why), and
which catches look like a different product. The numbers go to the user and back
to the AI, so a suggestion is checked before it is offered.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from . import promo_delivery, promo_menu, watch
from .models import Message
from .search import Query
from .textutil import normalize

SUSPICIOUS_RATIO = 0.6  # a catch far below the rule's median price is probably something else
_NUMBER = re.compile(r"^\d{1,3}(?:[.\s]?\d{3})+$|^\d{4,}$")
_THOUSAND_MULTIPLE = re.compile(r"^(\d{1,3})[.\s]?000$")

REASONS = {
    "ended": "oferta encerrada/esgotada",
    "used": "usado/seminovo",
    "include": "faltou palavra obrigatória",
    "exclude": "palavra bloqueada",
    "name": "nome não bate",
    "no_price": "sem preço legível",
    "no_url": "sem link",
    "min_price": "abaixo do preço mínimo",
    "ceiling": "acima do teto",
}


@dataclass(frozen=True)
class CorpusPost:
    text: str
    chat: str
    link: str
    kind: str
    date: str  # ISO 8601

    def message(self) -> Message:
        when = datetime.fromisoformat(self.date) if self.date else None
        return Message(self.chat, 0, when, self.text, link=self.link)

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "chat": self.chat,
            "link": self.link,
            "kind": self.kind,
            "date": self.date,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> CorpusPost:
        return cls(
            str(raw.get("text") or ""),
            str(raw.get("chat") or ""),
            str(raw.get("link") or ""),
            str(raw.get("kind") or "channel"),
            str(raw.get("date") or ""),
        )


@dataclass(frozen=True)
class Catch:
    post: int  # index into the corpus
    price: int  # centavos, freight included
    under_ceiling: bool


@dataclass(frozen=True)
class Miss:
    post: int
    code: str
    detail: str = ""
    price: int = 0


@dataclass
class Evaluation:
    catches: list[Catch] = field(default_factory=list)
    # Offers the product name alone would catch but the filters drop (right or wrong).
    filtered: list[Miss] = field(default_factory=list)
    # Posts about something similar that the name and variations do not match.
    unmatched: list[Miss] = field(default_factory=list)
    related: int = 0  # posts that look like the product (catches + misses)
    total: int = 0

    @property
    def under_ceiling(self) -> list[Catch]:
        return [c for c in self.catches if c.under_ceiling]

    def prices(self) -> list[int]:
        return sorted(c.price for c in self.catches)

    def median(self) -> int:
        prices = self.prices()
        return int(statistics.median(prices)) if prices else 0

    def quartile(self) -> int:
        prices = self.prices()
        if len(prices) < 4:
            return prices[0] if prices else 0
        return int(statistics.quantiles(prices, n=4)[0])

    def suspicious(self) -> list[Catch]:
        median = self.median()
        if not median:
            return []
        return [c for c in self.catches if c.price < median * SUSPICIOUS_RATIO]

    def filter_reasons(self) -> Counter:
        return Counter(m.code for m in self.filtered)


def period_text(corpus: list[CorpusPost]) -> str:
    """The dates the posts actually cover, e.g. "de 15/06 a 12/12"."""
    days = sorted(p.date[:10] for p in corpus if len(p.date) >= 10)
    if not days:
        return ""

    def br(day: str) -> str:
        return f"{day[8:10]}/{day[5:7]}"

    return f"de {br(days[0])} a {br(days[-1])}"


def core_terms(label: str) -> list[str]:
    """The words that say what the product is, without sizes and numbers."""
    words = [w for w in normalize(label).split() if len(w) >= 3 and not any(c.isdigit() for c in w)]
    return words or normalize(label).split()


def is_related(text: str, label: str, aliases: list[str]) -> bool:
    if Query(terms=core_terms(label)).matches(text):
        return True
    return any(Query(terms=core_terms(a)).matches(text) for a in aliases if a.strip())


def evaluate(label: str, ceiling: int, filters: dict, corpus: list[CorpusPost]) -> Evaluation:
    """Replay a rule over the corpus with the bot's own matcher."""
    alert = promo_menu.Alert(
        0, "custom:" + normalize(label), label, ceiling, 0, json.dumps(filters, ensure_ascii=False)
    )
    profile = watch.profile_for_alert(alert)
    aliases = list(alert.filter_config().get("aliases") or [])
    bare = promo_menu.Alert(
        0,
        alert.product,
        label,
        10**12,
        0,
        json.dumps({"block_used": False, "aliases": aliases}, ensure_ascii=False),
    )
    result = Evaluation(total=len(corpus))
    for index, post in enumerate(corpus):
        message = post.message()
        outcome = watch.evaluate_alert(message, post.kind, alert, profile)
        if isinstance(outcome, promo_delivery.Offer):
            total = outcome.price + (outcome.shipping or 0)
            result.catches.append(Catch(index, total, True))
            result.related += 1
            continue
        if outcome.code == "ceiling":
            result.catches.append(Catch(index, outcome.price, False))
            result.related += 1
            continue
        if outcome.code in {"ended", "no_price"}:
            continue
        if outcome.code != "name":
            name_only = watch.evaluate_alert(message, post.kind, bare, profile)
            if isinstance(name_only, promo_delivery.Offer):
                result.related += 1
                result.filtered.append(Miss(index, outcome.code, outcome.detail, name_only.price))
                continue
        if is_related(post.text, label, aliases):
            result.related += 1
            result.unmatched.append(
                Miss(index, "name", outcome.detail if outcome.code == "name" else "")
            )
    return result


def expand_terms(terms: list[str]) -> list[str]:
    """Add the other ways channels write the same number: 9000 -> 9k, 12k -> 12000.

    The matcher already treats "9000", "9.000" and "9 000" alike; "k" needs its own term.
    """
    out: list[str] = []
    for term in terms:
        if term not in out:
            out.append(term)
        words = term.split()
        for i, word in enumerate(words):
            variant = None
            m = _THOUSAND_MULTIPLE.match(word)
            if m and _NUMBER.match(word):
                variant = f"{m.group(1)}k"
            elif re.fullmatch(r"\d{1,3}k", word):
                variant = f"{word[:-1]}000"
            if variant:
                expanded = " ".join(words[:i] + [variant] + words[i + 1 :])
                if expanded not in out:
                    out.append(expanded)
    return out


def snippet(post: CorpusPost, limit: int = 220) -> str:
    text = " | ".join(line.strip() for line in post.text.splitlines() if line.strip())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def describe_miss(miss: Miss) -> str:
    reason = REASONS.get(miss.code, miss.code)
    if miss.detail:
        reason += f" ({miss.detail})"
    if miss.price:
        reason += f" · {promo_delivery.money(miss.price)}"
    return reason


def compare(before: Evaluation, after: Evaluation) -> tuple[list[int], list[int]]:
    """Posts the new rule gains and loses against the old one."""
    old = {c.post for c in before.catches}
    new = {c.post for c in after.catches}
    return sorted(new - old), sorted(old - new)


def changes_alerts(before: Evaluation, after: Evaluation) -> bool:
    """Whether a new rule would change any alert the user gets (offers under the ceiling).

    Cleaning up word lists, or catching more offers above the ceiling, changes nothing the
    user receives, so it is not worth asking them to apply anything.
    """
    return {c.post for c in before.under_ceiling} != {c.post for c in after.under_ceiling}


def summary_lines(evaluation: Evaluation, ceiling: int) -> list[str]:
    """Short lines for the bot message: what this rule would have done in the sample."""
    if not evaluation.total:
        return ["Nenhum post encontrado nos seus canais para testar a regra."]
    under = len(evaluation.under_ceiling)
    lines = [
        f"• Avisaria <b>{under}</b> vez(es) abaixo de {promo_delivery.money(ceiling)} "
        f"({len(evaluation.catches)} ofertas no total)"
    ]
    if evaluation.catches:
        lines.append(
            f"• Preços: menor {promo_delivery.money(evaluation.prices()[0])} · "
            f"25% até {promo_delivery.money(evaluation.quartile())} · "
            f"mediana {promo_delivery.money(evaluation.median())}"
        )
    if evaluation.filtered:
        reasons = evaluation.filter_reasons()
        parts = ", ".join(f"{n} por {REASONS.get(c, c)}" for c, n in reasons.most_common(3))
        lines.append(
            f"• Os filtros tiram {len(evaluation.filtered)} oferta(s) que o nome pegaria: {parts}"
        )
    else:
        lines.append("• Os filtros não tiram nenhuma oferta que o nome pegaria")
    odd = evaluation.suspicious()
    if odd:
        lines.append(f"• {len(odd)} aviso(s) com preço muito abaixo da mediana (conferir)")
    return lines
