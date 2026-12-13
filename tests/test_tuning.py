"""Alert tuning against real posts: number matching, the simulator, and the AI loop."""

import json
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from tgsearch import (
    promo_ai,
    promo_delivery,
    promo_history,
    promo_jobs,
    promo_menu,
    promo_tuning,
    watch,
)
from tgsearch.search import Query


def post(text, n=1):
    return promo_tuning.CorpusPost(text, "Canal", f"https://t.me/c/{n}", "channel", "")


TWELVE = "Ar Condicionado Samsung WindFree AI 12.000 BTUs Quente e Frio\nR$ 1.799 no Pix"
TWELVE_K = "Split Samsung Windfree 12k BTU\nPOR 1.650 no Pix"
NINE = "Ar Condicionado Samsung WindFree AI 9.000 BTUs Frio\nR$ 1.885 no Pix\nem até 12x c/ juros"
EIGHTEEN = "Samsung WindFree 18.000 BTUs Quente e Frio\nR$ 2.999 no Pix"
REMOTE = "Controle remoto para Samsung WindFree 12000 BTUs\nR$ 89,90 no Pix"
CORPUS = [post(t, i) for i, t in enumerate([TWELVE, TWELVE_K, NINE, EIGHTEEN, REMOTE])]


@pytest.mark.parametrize(
    ("terms", "text", "matches"),
    [
        (["9000"], "Ar 9.000 BTUs", True),
        (["9.000"], "Ar 9000 BTUs", True),
        (["9000"], "Ar 9 000 BTUs", True),
        (["windfree", "12"], "WindFree 12.000 BTUs", True),
        (["windfree 12"], "windfree 12k", True),
        (["windfree", "12"], "WindFree 9.000 em 12x sem juros", False),  # installments
        (["windfree", "12"], "WindFree 9.000 em 12 x de R$ 150", False),
        (["ram", "16"], "Memória RAM 16GB", True),
    ],
)
def test_numbers_match_with_or_without_separators_but_not_installments(terms, text, matches):
    assert Query(terms=terms).matches(text) is matches


def test_evaluation_separates_what_filters_remove_from_other_models():
    rule = {"exclude": ["controle remoto"], "min_price": 50000}
    result = promo_tuning.evaluate("Windfree 12", 200000, rule, CORPUS)
    assert sorted(c.post for c in result.catches) == [0, 1]
    assert [c.price for c in sorted(result.catches, key=lambda c: c.post)] == [179900, 165000]
    # The accessory is something the name alone catches but the filter removes.
    assert [(m.post, m.code, m.detail) for m in result.filtered] == [
        (4, "exclude", "controle remoto")
    ]
    # 9.000 and 18.000 posts are related products the name does not match.
    assert sorted(m.post for m in result.unmatched) == [2, 3]
    lines = "\n".join(promo_tuning.summary_lines(result, 200000))
    assert "Avisaria <b>2</b>" in lines and "1 por palavra bloqueada" in lines


def test_ceiling_keeps_catches_but_counts_only_those_under_it():
    result = promo_tuning.evaluate("Windfree 12", 170000, {}, CORPUS)
    assert len(result.catches) == 3  # remote included: no filters
    assert len(result.under_ceiling) == 2  # R$ 1.799 is above R$ 1.700
    assert [c.price for c in result.suspicious()] == [8990]


def test_number_variants_are_added_for_k_forms():
    assert promo_tuning.expand_terms(["9000", "18.000", "windfree 12k", "capa"]) == [
        "9000",
        "9k",
        "18.000",
        "18k",
        "windfree 12k",
        "windfree 12000",
        "capa",
    ]


def test_corpus_queries_also_search_the_product_word_without_sizes():
    assert promo_history.corpus_queries("Windfree 12", ["wind free 12"]) == (
        "Windfree 12",
        "windfree",
        "wind free 12",
    )


def _answers(monkeypatch, *replies):
    prompts = []
    queue = list(replies)

    def fake_run(prompt, *, timeout):
        prompts.append(prompt)
        assert timeout == promo_ai.TUNE_TIMEOUT
        return queue.pop(0) if queue else None

    monkeypatch.setattr(promo_ai, "_run_ai", fake_run)
    return prompts


def test_ai_sees_real_posts_and_fixes_a_rule_that_lost_offers(monkeypatch):
    bad = {"exclude": ["controle remoto", "12k"], "min_price": 500, "summary": "v1"}
    good = {
        "status": "otimo",
        "exclude": ["controle remoto", "9.000", "18.000"],
        "min_price": 500,
        "summary": "Bloqueia outras potências e acessórios.",
    }
    prompts = _answers(monkeypatch, bad, good)

    result = promo_ai.tune_alert("Windfree 12", 200000, {}, CORPUS)

    first, second = prompts
    assert "5 posts REAIS" in first and "WindFree AI 9.000" in first  # real evidence sent
    assert "'12' não pega '12x'" in first  # the matcher's rules are explained
    assert "DEIXOU DE PEGAR" in second and "Windfree 12k" in second  # the lost offer is shown
    assert result.rounds == 2
    assert result.proposal.summary.startswith("Bloqueia")
    assert "9k" in result.filters["exclude"] and "18k" in result.filters["exclude"]
    assert sorted(c.post for c in result.after.catches) == [0, 1]
    assert result.after.filtered[0].detail == "controle remoto"


def test_one_round_when_the_first_rule_loses_nothing(monkeypatch):
    prompts = _answers(monkeypatch, {"exclude": ["controle remoto"], "min_price": 500})
    result = promo_ai.tune_alert("Windfree 12", 200000, {}, CORPUS)
    assert len(prompts) == 1 and result.rounds == 1
    assert result.after.suspicious() == []


def test_label_words_are_never_blocked(monkeypatch):
    _answers(monkeypatch, {"exclude": ["windfree", "kit instalacao"], "summary": "x"})
    result = promo_ai.tune_alert("Windfree 12", 200000, {}, [])
    assert result.proposal.exclude == ["kit instalacao"]


class FakeBot:
    chat_id = 123

    def __init__(self):
        self.messages = []

    def message(self, text, *, message_id=None, **options):
        self.messages.append((text, message_id, options.get("reply_markup")))
        return {"message_id": message_id or len(self.messages)}

    def call(self, method, **options):
        pass


def _say(db, bot, text, **paths):
    promo_menu.handle(
        db, bot, {"message": {"chat": {"type": "private", "id": 123}, "text": text}}, **paths
    )


def test_new_alert_shows_the_tested_numbers_and_saves_the_rule(monkeypatch, tmp_path):
    monkeypatch.setattr(promo_ai, "enabled", lambda: True)
    monkeypatch.setattr(
        promo_history,
        "collect_corpus",
        lambda state, label, aliases, **kw: [p.to_dict() for p in CORPUS],
    )
    _answers(
        monkeypatch,
        {
            "exclude": ["controle remoto", "9000", "18000"],
            "include": ["quente"],
            "min_price": 500,
            "suggested_ceiling": 1700,
            "summary": "Só o modelo de 12 mil.",
        },
    )
    db = sqlite3.connect(":memory:")
    db.executescript(promo_delivery.SCHEMA)
    promo_menu.init(db)
    bot = FakeBot()
    paths = {"state_path": tmp_path / "s.sqlite3"}

    promo_menu.handle_action(db, bot, "new", 1, **paths)
    _say(db, bot, "Windfree 12", **paths)
    _say(db, bot, "2000", **paths)

    text, _mid, markup = bot.messages[-1]
    assert "Testada em 5 posts reais" in text
    assert "Como está:" in text and "Com a sugestão:" in text
    assert any("Buscando como seus canais" in t for t, _, _ in bot.messages)
    buttons = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert buttons[:2] == ["confirm_ai", "confirm_ai_ceiling"]

    promo_menu.handle_action(db, bot, "confirm_ai_ceiling", 9, **paths)
    (alert,) = promo_menu.alerts(db)
    cfg = alert.filter_config()
    assert alert.ceiling == 170000
    assert cfg["include"] == ["quente"]
    assert cfg["exclude"] == ["controle remoto", "9000", "9k", "18000", "18k"]
    assert json.loads(alert.filters)["min_price"] == 50000


@pytest.mark.skipif(watch.fcntl is None, reason="POSIX file locks")
def test_menu_queues_jobs_for_a_watcher_that_is_still_starting(tmp_path):
    """Before its first heartbeat, watch-live already holds the session lock: queue, not block."""
    state = tmp_path / "watch.sqlite3"
    with sqlite3.connect(state) as db:
        promo_jobs.init(db)
    assert watch.scan_lock_held(state) is False

    def watcher():
        with closing(sqlite3.connect(state, timeout=30)) as db:
            for _ in range(200):
                job = promo_jobs.claim_next(db)
                if job:
                    promo_jobs.complete(db, job[0], {"posts": [{"text": "ok"}]})
                    return
                time.sleep(0.02)

    with watch._scan_lock(state):  # watch-live is up but has not beaten yet
        assert watch.scan_lock_held(state) is True
        thread = threading.Thread(target=watcher)
        thread.start()
        result = promo_jobs.submit_and_wait(state, "corpus", {"label": "x"}, timeout=5)
        thread.join()
    assert result == {"posts": [{"text": "ok"}]}
    # With no watcher at all the caller falls back to opening Telegram itself.
    assert promo_jobs.submit_and_wait(state, "corpus", {"label": "x"}, timeout=1) is None


def _menu(monkeypatch, tmp_path, reply):
    monkeypatch.setattr(promo_ai, "enabled", lambda: True)
    monkeypatch.setattr(
        promo_history,
        "collect_corpus",
        lambda state, label, aliases, **kw: [p.to_dict() for p in CORPUS],
    )
    _answers(monkeypatch, reply)
    db = sqlite3.connect(":memory:")
    db.executescript(promo_delivery.SCHEMA)
    promo_menu.init(db)
    return db, FakeBot(), {"state_path": tmp_path / "s.sqlite3"}


def _buttons(markup):
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


GOOD_RULE = {"exclude": ["controle remoto"], "min_price": 50000}


def test_review_says_the_alert_is_fine_when_nothing_would_change(monkeypatch, tmp_path):
    # Only a cosmetic rewrite of the word list: the same alerts under the ceiling.
    cosmetic = {"exclude": ["controle", "capa protetora"], "min_price": 50000, "summary": "x"}
    db, bot, paths = _menu(monkeypatch, tmp_path, cosmetic)
    db.execute(
        "INSERT INTO promo_alerts (product, label, ceiling, filters) VALUES (?, ?, ?, ?)",
        ("custom:windfree 12", "Windfree 12", 200000, json.dumps(GOOD_RULE)),
    )
    (alert,) = promo_menu.alerts(db)

    promo_menu.handle_action(db, bot, f"review_run:{alert.id}", 5, **paths)

    text, _mid, markup = bot.messages[-1]
    assert "Seu alerta já está bem ajustado" in text
    assert "Testei em 5 posts reais" in text and "Avisaria <b>2</b>" in text
    assert not any(b.startswith("review_apply") for b in _buttons(markup))
    assert promo_menu.get(db, f"review_proposal:{alert.id}") == ""


def test_review_offers_a_change_that_changes_the_alerts(monkeypatch, tmp_path):
    db, bot, paths = _menu(monkeypatch, tmp_path, dict(GOOD_RULE, summary="Corta acessório."))
    db.execute(
        "INSERT INTO promo_alerts (product, label, ceiling) VALUES (?, ?, ?)",
        ("custom:windfree 12", "Windfree 12", 200000),
    )
    (alert,) = promo_menu.alerts(db)

    promo_menu.handle_action(db, bot, f"review_run:{alert.id}", 5, **paths)

    text, _mid, markup = bot.messages[-1]
    assert "Regra sugerida" in text and "já está bem ajustado" not in text
    assert f"review_apply:{alert.id}:filters" in _buttons(markup)


def test_new_alert_needs_no_filters_when_the_name_alone_is_enough(monkeypatch, tmp_path):
    corpus = CORPUS[:2]  # only the right product in the chats
    db, bot, paths = _menu(monkeypatch, tmp_path, {"exclude": ["usado"], "summary": "ok"})
    monkeypatch.setattr(
        promo_history, "collect_corpus", lambda *a, **kw: [p.to_dict() for p in corpus]
    )
    promo_menu.handle_action(db, bot, "new", 1, **paths)
    _say(db, bot, "Windfree 12", **paths)
    _say(db, bot, "2000", **paths)

    text, _mid, markup = bot.messages[-1]
    assert "Só o nome já funciona bem" in text
    assert _buttons(markup) == ["confirm", "home"]
    promo_menu.handle_action(db, bot, "confirm", 9, **paths)
    (alert,) = promo_menu.alerts(db)
    assert alert.filter_config()["exclude"] == []


def test_links_and_channel_footers_do_not_match_product_words():
    from tgsearch.search import Query

    post = (
        "RTX 5060 Palit White OC 8GB\nR$ 2696\n✅ https://tidd.ly/4aofgol\n"
        "⚡ Se liga nos outros canais ⚡\n💻 Só notebooks: https://t.me/cacadordenotebook\n"
        "📱 Só smartphones: t.me/cacadordesmartphones"
    )
    # "ti" hid in the link ("4aofgol" has none, but "tidd" starts with ti).
    assert not Query(terms=["rtx", "5060", "ti"]).matches(post)
    # The footer advertises a notebook channel: the post is still a graphics card.
    assert Query(terms=["rtx", "5060"], exclude=["notebook"]).matches(post)
    assert not Query(terms=["rtx", "5060"], exclude=["notebook"]).matches(
        "Notebook Acer Nitro RTX 5060\nR$ 6899\nhttps://amzn.to/x"
    )


def test_short_words_match_whole_words_only():
    from tgsearch.search import Query

    assert Query(terms=["rtx", "5060", "ti"]).matches("Placa RTX 5060 Ti 16GB")
    assert not Query(terms=["ti"]).matches("Cabo tipo-C")
    assert Query(terms=["ssd"]).matches("SSDs em promoção")  # longer words keep prefixes


def test_reports_show_the_dates_the_posts_cover():
    posts = [
        promo_tuning.CorpusPost("a", "c", "l", "channel", "2026-06-15T10:00:00+00:00"),
        promo_tuning.CorpusPost("b", "c", "l", "channel", "2026-12-12T08:00:00+00:00"),
    ]
    assert promo_tuning.period_text(posts) == "de 15/06 a 12/12"
    assert promo_tuning.period_text([]) == ""
