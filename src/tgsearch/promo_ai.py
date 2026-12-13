"""Optional AI filter suggestions and alert reviews through a user-chosen command.

The AI step is off unless a command is available. Contract for ``TGSEARCH_AI_CMD``:

* The value is a command line (split like a shell would, but never run through a shell).
* The prompt is written to the command's standard input as UTF-8.
* The command prints its answer on standard output and exits with status 0. The answer
  must contain one JSON object (a ```json fence around it is fine).
* It runs in an empty temporary directory, with tgsearch's own secrets (bot token,
  Telegram API credentials, ntfy settings) removed from its environment.

Legacy behaviour is kept byte for byte: when ``TGSEARCH_AI_CMD`` is unset, an ``agy``
executable at ``~/.local/bin/agy`` or on ``PATH`` is used, and a value that names only an
``agy`` executable is also run the legacy way (prompt in ``--print=``, model and effort
from ``TGSEARCH_AI_MODEL`` and ``TGSEARCH_AI_EFFORT``). ``TGSEARCH_DISABLE_AI=1`` turns the
whole feature off.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import promo_tuning
from .report_html import brl
from .textutil import normalize

DEFAULT_MODEL = "gemini-4-neon-medium"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT = 45
TUNE_TIMEOUT = 75  # per AI round; prompts now carry real posts
MIN_TIMEOUT, MAX_TIMEOUT = 5, 600
# Never hand tgsearch's own secrets to a third-party command.
SCRUBBED_ENV = (
    "TGSEARCH_PROMOBOT_TOKEN",
    "TGSEARCH_BOT_TOKEN",
    "TGSEARCH_BOT_CHAT_ID",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "NTFY_URL",
    "NTFY_TOPIC",
    "TGSEARCH_NTFY_TOPIC",
)


@dataclass(frozen=True)
class Proposal:
    """A rule the AI proposes, already cleaned (full lists, not changes)."""

    aliases: list[str]
    exclude: list[str]
    include: list[str]
    min_price: int  # centavos (0 = disabled)
    suggested_ceiling: int  # centavos (0 = keep current)
    status: str  # "otimo" | "pode_melhorar" | "atencao"
    summary: str
    market_note: str

    def filters(self, base: dict) -> dict:
        cfg = dict(base)
        cfg["aliases"] = list(self.aliases)
        cfg["exclude"] = list(self.exclude)
        cfg["include"] = list(self.include)
        cfg["min_price"] = self.min_price
        return cfg


@dataclass
class TuneResult:
    """The AI's final rule and what it does with the user's real posts, before and after."""

    proposal: Proposal
    filters: dict
    before: promo_tuning.Evaluation
    after: promo_tuning.Evaluation
    rounds: int
    corpus_size: int
    period: str = ""


@dataclass(frozen=True)
class AICommand:
    argv: tuple[str, ...]
    legacy_agy: bool  # agy CLI: prompt goes in --print=, model/effort flags are added


def _is_agy(executable: str) -> bool:
    return Path(executable).name == "agy"


def resolve_command() -> AICommand | None:
    """The AI command to run, or None when the feature is off or nothing is installed."""
    if os.getenv("TGSEARCH_DISABLE_AI", "").strip() == "1":
        return None
    configured = os.getenv("TGSEARCH_AI_CMD", "").strip()
    if not configured:
        local_bin = Path.home() / ".local/bin/agy"
        found = str(local_bin) if local_bin.is_file() else shutil.which("agy")
        return AICommand((found,), legacy_agy=True) if found else None
    if Path(configured).is_file():  # a bare path, possibly with spaces
        parts = [configured]
    else:
        try:
            parts = shlex.split(configured)
        except ValueError:
            return None
        if not parts:
            return None
        found = parts[0] if Path(parts[0]).is_file() else shutil.which(parts[0])
        if not found:
            return None
        parts[0] = found
    return AICommand(tuple(parts), legacy_agy=len(parts) == 1 and _is_agy(parts[0]))


def enabled() -> bool:
    """Whether AI suggestions and reviews can run (a command is configured and found)."""
    return resolve_command() is not None


def _timeout(default: int) -> int:
    raw = os.getenv("TGSEARCH_AI_TIMEOUT", "").strip()
    if not raw.isdigit():
        return default
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, int(raw)))


def _child_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in SCRUBBED_ENV}


def _warn(message: str) -> None:
    # Never print the prompt or the command's output: both can hold message text.
    print(f"promo_ai: {message}", file=sys.stderr, flush=True)


def _extract_json(raw: str) -> dict | None:
    text = raw.strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _agy_argv(agy: str, prompt: str, timeout: int) -> list[str]:
    model = os.getenv("TGSEARCH_AI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    effort = os.getenv("TGSEARCH_AI_EFFORT", DEFAULT_EFFORT).strip() or DEFAULT_EFFORT
    print_timeout = f"{max(20, timeout - 5)}s"
    return [
        agy,
        "--model",
        model,
        "--effort",
        effort,
        "--disable-slash-commands",
        "--print-timeout",
        print_timeout,
        f"--print={prompt}",
    ]


def _run_ai(prompt: str, *, timeout: int = DEFAULT_TIMEOUT) -> dict | None:
    command = resolve_command()
    if command is None:
        return None
    timeout = _timeout(timeout)
    name = Path(command.argv[0]).name
    try:
        if command.legacy_agy:
            proc = subprocess.run(
                _agy_argv(command.argv[0], prompt, timeout),
                cwd="/tmp",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=_child_env(),
            )
        else:
            with tempfile.TemporaryDirectory(prefix="tgsearch-ai-") as workdir:
                proc = subprocess.run(
                    list(command.argv),
                    cwd=workdir,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                    env=_child_env(),
                )
    except subprocess.TimeoutExpired:
        _warn(f"{name} did not answer within {timeout}s")
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        _warn(f"could not run {name}: {type(exc).__name__}")
        return None
    if proc.returncode != 0:
        _warn(f"{name} exited with status {proc.returncode}")
        return None
    data = _extract_json(proc.stdout)
    if data is None:
        _warn(f"{name} printed no JSON object")
    return data


def _clean_terms(raw: object, *, forbidden: set[str] | None = None, limit: int = 12) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = normalize(item).strip()[:45]
        if not cleaned or (forbidden and cleaned in forbidden):
            continue
        if cleaned not in out:
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out


MATCHING_RULES = (
    "Como o monitor compara textos (siga à risca):\n"
    "- Um post casa com o alerta se tiver TODAS as palavras do nome, ou TODAS as palavras de "
    "uma das variações (aliases). Sem acento e sem diferença de maiúsculas.\n"
    "- Cada palavra casa pelo COMEÇO da palavra do post: 'capa' também pega 'capacidade', "
    "'note' pega 'notebook'. Para bloquear, prefira expressões ('capa protetora').\n"
    "- Números: '9000', '9.000' e '9 000' são iguais; '9k' é diferente (o monitor acrescenta "
    "as formas com k sozinho). Um número solto não casa com parcelas ('12' não pega '12x').\n"
    "- include: TODAS as palavras obrigatórias precisam aparecer. Use pouco: anúncios omitem "
    "detalhes.\n"
    "- exclude: QUALQUER palavra bloqueada derruba o post. Em posts com vários produtos, só o "
    "bloco do produto do alerta é avaliado.\n"
    "- min_price e teto comparam o menor preço do post (frete incluído no teto).\n"
)

ANSWER_FORMAT = (
    "Responda APENAS com um objeto JSON válido (sem markdown, sem texto extra):\n"
    "{\n"
    '  "status": "otimo|pode_melhorar|atencao",\n'
    '  "summary": "2 a 3 frases curtas em português: o que a regra pega, o que você mudou e '
    'por quê, citando números dos posts",\n'
    '  "market_note": "1 frase sobre o teto frente aos preços vistos",\n'
    '  "aliases": ["listas COMPLETAS como devem ficar, não só o que mudar"],\n'
    '  "exclude": [],\n'
    '  "include": [],\n'
    '  "min_price": 0,\n'
    '  "suggested_ceiling": 0\n'
    "}\n"
    "min_price e suggested_ceiling em reais inteiros; suggested_ceiling = 0 mantém o teto. "
    "Só sugira outro teto se o atual estiver claramente fora dos preços vistos.\n"
)


def _clip_text(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return f"{cut}…"


def _money(cents: int) -> str:
    return brl(Decimal(cents) / 100)


def _rule_block(label: str, ceiling: int, cfg: dict) -> str:
    min_p = int(cfg.get("min_price") or 0)
    return (
        f'Nome do alerta: "{label}"\n'
        f"Teto: {_money(ceiling)}\n"
        f"Variações (aliases): {cfg.get('aliases') or []}\n"
        f"Obrigatórias (include): {cfg.get('include') or []}\n"
        f"Bloqueadas (exclude): {cfg.get('exclude') or []}\n"
        f"Preço mínimo: {_money(min_p) if min_p else 'desativado'}\n"
        f"Bloquear usados: {cfg.get('block_used', True)}\n"
    )


def _distinct(indexes: Sequence[int], corpus: Sequence[promo_tuning.CorpusPost], limit: int):
    seen: set[str] = set()
    for index in indexes:
        key = normalize(corpus[index].text)[:70]
        if key in seen:
            continue
        seen.add(key)
        yield index
        if len(seen) >= limit:
            return


def _stats_block(ev: promo_tuning.Evaluation, ceiling: int) -> str:
    if not ev.catches:
        return "A regra não pegou nenhuma oferta nos posts.\n"
    return (
        f"Ofertas pegas: {len(ev.catches)} ({len(ev.under_ceiling)} abaixo do teto de "
        f"{_money(ceiling)}). Preços: menor {_money(ev.prices()[0])}, 25% até "
        f"{_money(ev.quartile())}, mediana {_money(ev.median())}, "
        f"maior {_money(ev.prices()[-1])}.\n"
    )


def _evidence(
    ev: promo_tuning.Evaluation, corpus: Sequence[promo_tuning.CorpusPost], ceiling: int
) -> str:
    by_price = sorted(ev.catches, key=lambda c: c.price)
    caught_idx = [c.post for c in by_price[:8]] + [c.post for c in by_price[-3:]]
    price_of = {c.post: c.price for c in ev.catches}
    caught = "\n".join(
        f"  - [{_money(price_of[i])}] {promo_tuning.snippet(corpus[i])}"
        for i in _distinct(caught_idx, corpus, 10)
    )
    filtered = {m.post: m for m in ev.filtered}
    removed = "\n".join(
        f"  - [{promo_tuning.describe_miss(filtered[i])}] {promo_tuning.snippet(corpus[i])}"
        for i in _distinct(list(filtered), corpus, 8)
    )
    unmatched = "\n".join(
        f"  - {promo_tuning.snippet(corpus[i])}"
        for i in _distinct([m.post for m in ev.unmatched], corpus, 10)
    )
    return (
        _stats_block(ev, ceiling)
        + "Ofertas que a regra PEGA (as mais baratas e as mais caras):\n"
        + f"{caught or '  (nenhuma)'}\n"
        + "Ofertas que o nome pegaria mas os FILTROS tiram (motivo entre colchetes):\n"
        + f"{removed or '  (nenhuma)'}\n"
        + "Posts parecidos que o nome/variações NÃO pegam (outro modelo? outra grafia?):\n"
        + f"{unmatched or '  (nenhum)'}\n"
    )


def build_tune_prompt(
    label: str,
    ceiling: int,
    cfg: dict,
    corpus: Sequence[promo_tuning.CorpusPost],
    ev: promo_tuning.Evaluation,
) -> str:
    intro = (
        "Você ajusta a regra de um alerta de ofertas para canais brasileiros do Telegram. "
        "O objetivo: avisar de TODAS as ofertas do produto que o usuário quer e de nada mais "
        "(acessórios, peças, outros modelos ou tamanhos, usados).\n\n"
    )
    if corpus:
        data = (
            f"Testei a regra atual em {len(corpus)} posts REAIS dos canais do usuário "
            f"({promo_tuning.period_text(corpus)}), com o mesmo código do monitor:\n"
            + _evidence(ev, corpus, ceiling)
        )
    else:
        data = (
            "Não há posts dos canais do usuário sobre esse produto para testar; use seu "
            "conhecimento de como canais brasileiros anunciam esse produto.\n"
        )
    return (
        intro
        + "Regra atual:\n"
        + _rule_block(label, ceiling, cfg)
        + "\n"
        + MATCHING_RULES
        + "\n"
        + data
        + "\nO que fazer:\n"
        "- Variações: inclua grafias reais vistas nos posts que o nome não pega, se forem o "
        "mesmo produto. Nunca uma variação que pegue outro modelo.\n"
        "- Bloqueios: cubra os outros modelos/tamanhos e acessórios vistos; nunca bloqueie "
        "palavra que aparece nas ofertas certas.\n"
        "- Preço mínimo: abaixo dele é acessório ou erro; use os preços vistos.\n"
        "- Não mude o nome do alerta.\n"
        "- Se a regra atual já pega as ofertas certas e nada de lixo, devolva-a EXATAMENTE "
        "igual, com status 'otimo'. Não faça mudanças só de estilo (trocar sinônimos, "
        "reordenar, tirar duplicatas): elas não mudam nenhum aviso.\n\n" + ANSWER_FORMAT
    )


def build_check_prompt(
    label: str,
    ceiling: int,
    first: Proposal,
    corpus: Sequence[promo_tuning.CorpusPost],
    before: promo_tuning.Evaluation,
    after: promo_tuning.Evaluation,
) -> str:
    gained, lost = promo_tuning.compare(before, after)
    price_before = {c.post: c.price for c in before.catches}
    floor = before.median() * promo_tuning.SUSPICIOUS_RATIO
    lost = [i for i in lost if price_before.get(i, 0) >= floor]
    lost_lines = "\n".join(
        f"  - [{_money(price_before[i])}] {promo_tuning.snippet(corpus[i])}"
        for i in _distinct(lost, corpus, 10)
    )
    odd_lines = "\n".join(
        f"  - [{_money(c.price)}] {promo_tuning.snippet(corpus[c.post])}"
        for c in after.suspicious()[:6]
    )
    cfg = first.filters({})
    return (
        "Você propôs uma regra para um alerta de ofertas. Eu a testei nos posts reais com o "
        "código do monitor. Confira o resultado e devolva a regra FINAL.\n\n"
        + "Sua regra:\n"
        + _rule_block(label, ceiling, cfg)
        + "\n"
        + MATCHING_RULES
        + "\nResultado: antes pegava "
        + f"{len(before.catches)} ofertas, agora pega {len(after.catches)} "
        + f"({len(gained)} novas, {len(lost)} deixaram de ser pegas).\n"
        + _stats_block(after, ceiling)
        + "Ofertas que sua regra DEIXOU DE PEGAR (se forem o produto certo, corrija):\n"
        + f"{lost_lines or '  (nenhuma)'}\n"
        + "Ofertas que ainda passam com preço muito abaixo da mediana (acessório? outro "
        + "modelo? erro de preço real?):\n"
        + f"{odd_lines or '  (nenhuma)'}\n\n"
        + "Se tudo que deixou de pegar é de fato outro produto e nada suspeito é lixo, repita "
        + "a mesma regra com status 'otimo'.\n\n"
        + ANSWER_FORMAT
    )


def _parse_proposal(data: dict, label: str, ceiling: int) -> Proposal | None:
    status = str(data.get("status") or "pode_melhorar").strip().casefold()
    if status not in {"otimo", "pode_melhorar", "atencao"}:
        status = "pode_melhorar"
    label_words = set(normalize(label).split())
    aliases = promo_tuning.expand_terms(_clean_terms(data.get("aliases"), limit=8))
    exclude = promo_tuning.expand_terms(
        _clean_terms(data.get("exclude"), forbidden=label_words, limit=20)
    )
    include = _clean_terms(data.get("include"), limit=4)

    min_price = 0
    raw_min = data.get("min_price")
    if isinstance(raw_min, (int, float)) and raw_min > 0:
        candidate = int(round(raw_min)) * 100
        if candidate <= int(ceiling * 0.85):
            min_price = candidate

    suggested = 0
    raw_ceil = data.get("suggested_ceiling")
    if isinstance(raw_ceil, (int, float)) and raw_ceil > 0:
        candidate = int(round(raw_ceil)) * 100
        if candidate != ceiling and 1000 <= candidate <= 100_000_000:
            suggested = candidate

    summary = _clip_text(str(data.get("summary") or data.get("tip") or ""), 700)
    if not summary and not (aliases or exclude or include or min_price):
        return None
    return Proposal(
        aliases=aliases,
        exclude=exclude,
        include=include,
        min_price=min_price,
        suggested_ceiling=suggested,
        status=status,
        summary=summary,
        market_note=_clip_text(str(data.get("market_note") or ""), 350),
    )


def tune_alert(
    label: str,
    ceiling: int,
    cfg: dict,
    corpus: Sequence[promo_tuning.CorpusPost],
) -> TuneResult | None:
    """Ask the AI for a rule, test it on the real posts, and let it fix what the test shows.

    Round 1 sends real posts and what the current rule does with them. The proposal is
    replayed with the monitor's own matcher; when it stops catching offers the current
    rule caught, or still lets very cheap outliers through, round 2 shows the AI exactly
    those posts and takes its final answer. The user then sees the measured numbers.
    """
    corpus = list(corpus)
    before = promo_tuning.evaluate(label, ceiling, cfg, corpus)
    data = _run_ai(build_tune_prompt(label, ceiling, cfg, corpus, before), timeout=TUNE_TIMEOUT)
    first = _parse_proposal(data, label, ceiling) if data else None
    if first is None:
        return None
    filters = first.filters(cfg)
    after = promo_tuning.evaluate(label, ceiling, filters, corpus)
    period = promo_tuning.period_text(corpus)
    result = TuneResult(first, filters, before, after, 1, len(corpus), period)

    _gained, lost = promo_tuning.compare(before, after)
    # Dropping a far-too-cheap catch is the point of a filter; dropping one priced like the
    # product is what needs a second look.
    floor = before.median() * promo_tuning.SUSPICIOUS_RATIO
    price_before = {c.post: c.price for c in before.catches}
    lost_real = [i for i in lost if price_before.get(i, 0) >= floor]
    if not corpus or not (lost_real or after.suspicious()):
        return result
    data = _run_ai(
        build_check_prompt(label, ceiling, first, corpus, before, after), timeout=TUNE_TIMEOUT
    )
    final = _parse_proposal(data, label, ceiling) if data else None
    if final is None:
        return result
    final_filters = final.filters(cfg)
    return TuneResult(
        final,
        final_filters,
        before,
        promo_tuning.evaluate(label, ceiling, final_filters, corpus),
        2,
        len(corpus),
        period,
    )
