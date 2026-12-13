"""Self-hosting: AI command contract, AI-off menus, sources files, chat resolution."""

import asyncio
import json
import re
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tgsearch import cli, promo_ai, promo_delivery, promo_history, promo_menu, promo_tuning, watch
from tgsearch.credentials import LiveConfigError
from tgsearch.sources import live

ROOT = Path(__file__).resolve().parent.parent
REPLY = {
    "aliases": ["tb 21px"],
    "exclude": ["bateria avulsa", "capa para"],
    "min_price": 40,
    "tip": "Evita acessórios.",
}


@pytest.fixture
def ai_env(monkeypatch, tmp_path):
    """AI switched on, nothing configured, an empty PATH and a fresh HOME."""
    monkeypatch.delenv("TGSEARCH_DISABLE_AI", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# --- which command runs ---------------------------------------------------------------------


def test_ai_is_off_when_nothing_is_configured_or_installed(ai_env):
    assert promo_ai.resolve_command() is None
    assert promo_ai.enabled() is False
    assert promo_ai.tune_alert("Air fryer", 50000, {}, []) is None


def test_disable_switch_wins_over_an_installed_agy(ai_env, monkeypatch):
    _script(ai_env / "agy", "")
    assert promo_ai.enabled() is True
    monkeypatch.setenv("TGSEARCH_DISABLE_AI", "1")
    assert promo_ai.enabled() is False


def test_unset_command_keeps_the_legacy_agy_invocation_byte_for_byte(ai_env, monkeypatch):
    agy = Path.home() / ".local/bin/agy"
    agy.parent.mkdir(parents=True)
    _script(agy, "")
    monkeypatch.setenv("TGSEARCH_PROMOBOT_TOKEN", "123:secret")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(REPLY))

    monkeypatch.setattr(promo_ai.subprocess, "run", fake_run)
    result = promo_ai.tune_alert("Parafusadeira TB-21PX", 12000, {}, [])
    assert result is not None and result.proposal.min_price == 4000

    argv, kwargs = calls[0]
    empty = promo_tuning.evaluate("Parafusadeira TB-21PX", 12000, {}, [])
    prompt = promo_ai.build_tune_prompt("Parafusadeira TB-21PX", 12000, {}, [], empty)
    assert argv == [
        str(agy),
        "--model",
        "gemini-4-neon-medium",
        "--effort",
        "medium",
        "--disable-slash-commands",
        "--print-timeout",
        "70s",
        f"--print={prompt}",
    ]
    assert kwargs["cwd"] == "/tmp"
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["timeout"] == 75
    assert kwargs["capture_output"] is True and kwargs["text"] is True
    assert "TGSEARCH_PROMOBOT_TOKEN" not in kwargs["env"]

    assert len(calls) == 1  # no real posts to test, so no second round


def test_agy_named_in_the_variable_honours_model_effort_and_timeout(ai_env, monkeypatch):
    _script(ai_env / "agy", "")
    monkeypatch.setenv("TGSEARCH_AI_CMD", "agy")
    monkeypatch.setenv("TGSEARCH_AI_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("TGSEARCH_AI_EFFORT", "low")
    monkeypatch.setenv("TGSEARCH_AI_TIMEOUT", "90")
    calls = []
    monkeypatch.setattr(
        promo_ai.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(returncode=1, stdout=""),
    )
    assert promo_ai.tune_alert("SSD 1TB", 50000, {}, []) is None
    argv, kwargs = calls[0]
    assert argv[:5] == [str(ai_env / "agy"), "--model", "gemini-4-hydrogen", "--effort", "low"]
    assert argv[6:8] == ["--print-timeout", "85s"]
    assert kwargs["timeout"] == 90


def test_a_bare_path_with_spaces_is_one_executable(tmp_path, ai_env, monkeypatch):
    agy = tmp_path / "my tools" / "agy"
    agy.parent.mkdir()
    _script(agy, "")
    monkeypatch.setenv("TGSEARCH_AI_CMD", str(agy))
    assert promo_ai.resolve_command() == promo_ai.AICommand((str(agy),), legacy_agy=True)


def test_generic_command_is_split_and_resolved_on_path(ai_env, monkeypatch):
    _script(ai_env / "gemini", "")
    monkeypatch.setenv("TGSEARCH_AI_CMD", "gemini --model flash")
    command = promo_ai.resolve_command()
    assert command == promo_ai.AICommand(
        (str(ai_env / "gemini"), "--model", "flash"), legacy_agy=False
    )
    monkeypatch.setenv("TGSEARCH_AI_CMD", "not-installed --x")
    assert promo_ai.resolve_command() is None
    monkeypatch.setenv("TGSEARCH_AI_CMD", 'broken "quote')
    assert promo_ai.resolve_command() is None


@pytest.mark.parametrize(
    ("raw", "expected"), [("", 40), ("abc", 40), ("1", 5), ("90", 90), ("9999", 600)]
)
def test_timeout_override_is_bounded(monkeypatch, raw, expected):
    monkeypatch.setenv("TGSEARCH_AI_TIMEOUT", raw)
    assert promo_ai._timeout(40) == expected


# --- the contract, end to end with real processes -------------------------------------------


def test_generic_command_gets_the_prompt_on_stdin_in_a_clean_place(ai_env, monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    _script(
        ai_env / "fake-ai",
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "json.dump({'args': sys.argv[1:], 'cwd_empty': os.listdir('.') == [],\n"
        "           'cwd': os.getcwd(), 'prompt_ok': 'Regra atual' in prompt,\n"
        "           'token': os.environ.get('TGSEARCH_PROMOBOT_TOKEN'),\n"
        "           'api_hash': os.environ.get('TELEGRAM_API_HASH'),\n"
        "           'model': os.environ.get('TGSEARCH_AI_MODEL')},\n"
        "          open(os.environ['FAKE_AI_REPORT'], 'w'))\n"
        f"print('```json')\nprint(json.dumps({REPLY!r}))\nprint('```')\n",
    )
    monkeypatch.setenv("TGSEARCH_AI_CMD", "fake-ai --model flash")
    monkeypatch.setenv("FAKE_AI_REPORT", str(report))
    monkeypatch.setenv("TGSEARCH_AI_MODEL", "visible-to-wrappers")
    monkeypatch.setenv("TGSEARCH_PROMOBOT_TOKEN", "123:secret")
    monkeypatch.setenv("TELEGRAM_API_HASH", "0" * 32)

    result = promo_ai.tune_alert("Parafusadeira TB-21PX", 12000, {}, [])

    assert result is not None
    proposal = result.proposal
    assert proposal.exclude == ["bateria avulsa", "capa para"]
    assert proposal.min_price == 4000
    assert proposal.aliases == ["tb 21px"]
    assert proposal.summary == "Evita acessórios."
    seen = json.loads(report.read_text())
    assert seen["args"] == ["--model", "flash"]
    assert seen["prompt_ok"] and seen["cwd_empty"] and seen["cwd"] != "/tmp"
    assert seen["token"] is None and seen["api_hash"] is None
    assert seen["model"] == "visible-to-wrappers"
    assert not Path(seen["cwd"]).exists()  # the temporary directory is removed


def test_legacy_agy_receives_the_prompt_in_print(ai_env, monkeypatch, tmp_path):
    report = tmp_path / "argv.json"
    _script(
        ai_env / "agy",
        "import json, os, sys\n"
        f"json.dump(sys.argv[1:], open({str(report)!r}, 'w'))\n"
        f"print(json.dumps({REPLY!r}))\n",
    )
    assert promo_ai.tune_alert("Parafusadeira TB-21PX", 12000, {}, []) is not None
    argv = json.loads(report.read_text())
    assert argv[:6] == ["--model", "gemini-4-neon-medium", "--effort", "medium",
                        "--disable-slash-commands", "--print-timeout"]  # fmt: skip
    assert argv[-1].startswith("--print=") and "Regra atual" in argv[-1]


def test_failures_are_logged_without_prompt_or_output(ai_env, monkeypatch, capsys):
    _script(
        ai_env / "fail-ai",
        "import sys\nsys.stdin.read()\nprint('Parafusadeira leaked')\nsys.exit(3)\n",
    )
    monkeypatch.setenv("TGSEARCH_AI_CMD", "fail-ai")
    assert promo_ai.tune_alert("Parafusadeira TB-21PX", 12000, {}, []) is None
    err = capsys.readouterr().err
    assert "promo_ai: fail-ai exited with status 3" in err
    assert "Parafusadeira" not in err

    _script(ai_env / "chatty-ai", "import sys\nsys.stdin.read()\nprint('no json here')\n")
    monkeypatch.setenv("TGSEARCH_AI_CMD", "chatty-ai")
    assert promo_ai.tune_alert("SSD", 50000, {}, []) is None
    assert "printed no JSON object" in capsys.readouterr().err


# --- the menu degrades cleanly without AI ---------------------------------------------------


class FakeBot:
    chat_id = 123

    def __init__(self):
        self.messages = []

    def message(self, text, *, message_id=None, **options):
        self.messages.append((text, message_id))
        return {"message_id": message_id or len(self.messages)}

    def call(self, method, **options):
        pass


def _say(db, bot, text):
    promo_menu.handle(db, bot, {"message": {"chat": {"type": "private", "id": 123}, "text": text}})


@pytest.fixture
def menu_db():
    db = sqlite3.connect(":memory:")
    db.executescript(promo_delivery.SCHEMA)
    promo_menu.init(db)
    yield db
    db.close()


def test_new_alert_without_ai_goes_straight_to_confirmation(menu_db, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the AI must not be called")

    monkeypatch.setattr(promo_ai, "tune_alert", boom)
    bot = FakeBot()
    promo_menu.handle_action(menu_db, bot, "new", 1)
    _say(menu_db, bot, "Air fryer")
    _say(menu_db, bot, "450")
    assert all("Analisando" not in text for text, _ in bot.messages)
    assert "CONFIRMAR NOVO ALERTA" in bot.messages[-1][0]
    promo_menu.handle_action(menu_db, bot, "confirm", 2)
    (alert,) = promo_menu.alerts(menu_db)
    assert (alert.label, alert.ceiling) == ("Air fryer", 45000)


def test_ai_buttons_and_review_explain_how_to_turn_ai_on(menu_db, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("no AI and no six-month audit without an AI command")

    monkeypatch.setattr(promo_ai, "tune_alert", boom)
    monkeypatch.setattr(promo_history, "collect_corpus", boom)
    menu_db.execute(
        "INSERT INTO promo_alerts (product, label, ceiling) VALUES ('custom:ssd', 'SSD', 30000)"
    )
    (alert,) = promo_menu.alerts(menu_db)
    bot = FakeBot()

    promo_menu.handle_action(menu_db, bot, f"flt_ai:{alert.id}", 5)
    assert "TGSEARCH_AI_CMD" in bot.messages[-1][0]
    _say(menu_db, bot, "/revisar")
    assert "IA está desligada" in bot.messages[-1][0]
    promo_menu.handle_action(menu_db, bot, f"review_run:{alert.id}", 6)
    assert "TGSEARCH_AI_CMD" in bot.messages[-1][0]


# --- sources files: same parsing as before, now also for watch and watch-live --------------


def _watch_args(*argv):
    return cli.build_parser().parse_args(["watch-live", "--state", "s.sqlite3", *argv])


def _default_sources(text):
    path = Path.home() / ".config/tgsearch-watch/sources"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_sources_file_keeps_full_line_comment_semantics(tmp_path):
    sources = tmp_path / "sources"
    sources.write_text(
        "# Deals\n@deals_one\n\n  -1001234567890  \n@deals_one\n@two # not a comment\n",
        encoding="utf-8",
    )
    assert cli._watch_chats(_watch_args("--sources", str(sources))) == [
        "@deals_one",
        "-1001234567890",
        "@two # not a comment",  # end-of-line comments were never supported
    ]
    both = _watch_args("--chat", "@extra", "--chat=-1009", "--sources", str(sources))
    assert cli._watch_chats(both)[:3] == ["@extra", "-1009", "@deals_one"]


def test_explicit_chats_do_not_read_the_default_file(monkeypatch, tmp_path):
    _default_sources("@from_default\n")
    assert cli._watch_chats(_watch_args("--chat", "@only")) == ["@only"]
    assert cli._watch_chats(_watch_args()) == ["@from_default"]
    env_file = tmp_path / "env-sources"
    env_file.write_text("@from_env\n", encoding="utf-8")
    monkeypatch.setenv("TGSEARCH_SOURCES", str(env_file))
    assert cli._watch_chats(_watch_args()) == ["@from_env"]


def test_watch_live_without_any_chat_fails_cleanly(tmp_path, capsys):
    state = str(tmp_path / "s.sqlite3")
    assert cli.main(["watch-live", "--state", state]) == 2
    assert "no chats to watch" in capsys.readouterr().err
    missing = str(tmp_path / "missing")
    assert cli.main(["watch", "--state", state, "--sources", missing]) == 2
    assert "sources file not found" in capsys.readouterr().err


class ResolvingClient:
    def __init__(self, peers):
        self.peers = peers

    async def get_input_entity(self, peer):
        found = self.peers.get(peer)
        if found is None:
            raise ValueError(f"Could not find the input entity for {peer}")
        return found


def test_history_resolves_usernames_in_the_sources_file(tmp_path, capsys):
    sources = tmp_path / "sources"
    sources.write_text(
        "-1001234567890\n@deals\nhttps://t.me/grupo\n@not_joined\n-555\n", encoding="utf-8"
    )
    client = ResolvingClient(
        {
            "@deals": SimpleNamespace(channel_id=111),
            "https://t.me/grupo": SimpleNamespace(chat_id=77),
        }
    )
    ids = asyncio.run(promo_history.resolve_source_ids(client, sources))
    assert ids == {1234567890, 111, 77, 555}
    assert "skipping source '@not_joined': ValueError" in capsys.readouterr().err


def _channel(cid, username):
    return SimpleNamespace(id=cid, username=username, title=f"Canal {cid}", broadcast=True)


class HistoryClient(ResolvingClient):
    def __init__(self, peers, items):
        super().__init__(peers)
        self.items = items

    def iter_messages(self, entity, search=None, limit=None):
        async def gen():
            for item in self.items:
                yield item

        return gen()


def _post(mid, chat, text):
    async def get_chat():
        return chat

    return SimpleNamespace(
        id=mid,
        date=datetime.now(timezone.utc),
        message=text,
        entities=None,
        fwd_from=None,
        is_private=False,
        get_chat=get_chat,
    )


def test_history_only_reads_watched_chats_listed_by_username(tmp_path):
    sources = tmp_path / "sources"
    sources.write_text("@watched\n", encoding="utf-8")
    text = "Air fryer Mondial 4L\nR$ 299 no Pix\nhttps://loja.example/air"
    client = HistoryClient(
        {"@watched": SimpleNamespace(channel_id=111)},
        [_post(1, _channel(111, "watched"), text), _post(2, _channel(222, "other"), text)],
    )
    alert = promo_menu.Alert(
        1, "custom:air fryer", "Air fryer", 50000, 0, json.dumps(promo_menu.PURE_TEXT_FILTERS)
    )
    entries = asyncio.run(promo_history.fetch_history_with_client(client, [alert], 24, sources))
    assert [list(e.offer.posts) for e in entries] == [["https://t.me/watched/1"]]


# --- watch-live keeps running when one chat cannot be opened --------------------------------


class EntityClient:
    async def get_entity(self, chat):
        from telethon import errors

        if chat == "@ok":
            return _channel(10, "ok")
        if chat == "@person":
            return SimpleNamespace(id=5, first_name="Ana")
        if chat == "@flood":
            raise errors.FloodWaitError(request=None, capture=30)
        if chat == -1009:
            raise errors.ChannelPrivateError(request=None)
        raise ValueError(f"Could not find the input entity for {chat}")


def test_unreachable_chats_are_skipped_with_a_warning(capsys):
    monitored = asyncio.run(watch._resolve_monitored(EntityClient(), ["@ok", "@gone", "-1009"]))
    assert list(monitored) == [10] and monitored[10][2] == "channel:10"
    err = capsys.readouterr().err
    assert "skipping chat '@gone': ValueError" in err
    assert "skipping chat '-1009': ChannelPrivateError" in err


def test_no_reachable_chat_user_chats_and_flood_waits_still_stop(capsys):
    from telethon import errors

    with pytest.raises(LiveConfigError, match="none of the chats"):
        asyncio.run(watch._resolve_monitored(EntityClient(), ["@gone"]))
    with pytest.raises(LiveConfigError, match="group or channel"):
        asyncio.run(watch._resolve_monitored(EntityClient(), ["@person"]))
    with pytest.raises(errors.FloodWaitError):
        asyncio.run(watch._resolve_monitored(EntityClient(), ["@flood", "@ok"]))


# --- IDs printed ready to paste, and delivery time on old SQLite ----------------------------


def test_chats_prints_ids_ready_for_sources(monkeypatch, capsys):
    chats = [
        live.ChatInfo(1234567890, "Deals", "deals", "channel"),
        live.ChatInfo(77, "Super", "", "supergroup"),
        live.ChatInfo(42, "Small group", "", "group"),
    ]
    monkeypatch.setattr(live, "list_chats", lambda session, include_groups: chats)
    assert cli.main(["chats", "--include-groups"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "-1001234567890\tchannel\t@deals\tDeals",
        "-1000000000077\tsupergroup\t\tSuper",
        "-42\tgroup\t\tSmall group",
    ]
    assert live.coerce_chat(lines[0].split("\t")[0]) == -1001234567890


def test_delivery_stamps_integer_unix_time(menu_db):
    offer = promo_delivery.Offer(
        "k", "SSD", "kabum", 29900, ["R$ 299,00 no Pix"], [], None, "", {"https://t.me/c/1/2": "C"}
    )
    with menu_db:
        promo_delivery.enqueue(menu_db, offer)
    bot = FakeBot()
    before = int(time.time())
    promo_delivery.deliver(menu_db, bot)
    (touched,) = menu_db.execute("SELECT touched_at FROM promo_notice").fetchone()
    assert isinstance(touched, int) and before - 2 <= touched <= int(time.time()) + 2
    assert len(bot.messages) == 1


# --- deploy files and docs stay in step with the code ---------------------------------------


def _exec_starts(unit: Path) -> list[list[str]]:
    return [
        line.split("=", 1)[1].replace("%h", "/home/u").split()
        for line in unit.read_text(encoding="utf-8").splitlines()
        if line.startswith("ExecStart=")
    ]


def test_systemd_units_use_real_cli_flags():
    units = sorted((ROOT / "deploy" / "systemd").glob("*.service"))
    assert units, "deploy/systemd/*.service missing"
    for unit in units:
        for argv in _exec_starts(unit):
            assert argv[0].endswith("/tgsearch")
            cli.build_parser().parse_args(argv[1:])  # exits on an unknown flag


def test_examples_hold_placeholders_only():
    token = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
    marked = re.compile(r"-100\d{10}")
    for name in ("promobot.env.example", "sources.example"):
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        assert not token.search(text), name
        assert set(marked.findall(text)) <= {"-1001234567890"}, name


def test_readme_documents_every_environment_variable():
    names = set()
    for path in (ROOT / "src").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        names.update(re.findall(r"getenv\(\s*\"([A-Z][A-Z0-9_]+)\"", source))
        names.update(re.findall(r"environ\.get\(\s*\"([A-Z][A-Z0-9_]+)\"", source))
        names.update(re.findall(r"env\.get\(\s*\"([A-Z][A-Z0-9_]+)\"", source))
        names.update(re.findall(r"ENV_[A-Z_]+ = \"([A-Z][A-Z0-9_]+)\"", source))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert names, "no environment variables found"
    assert {name for name in names if f"`{name}`" not in readme} == set()


class PagedClient(HistoryClient):
    """Mimics Telegram's global search: newest first, honouring `limit` like Telethon."""

    def iter_messages(self, entity, search=None, limit=None):
        async def gen():
            for n, item in enumerate(self.items):
                if limit is not None and n >= limit:
                    return
                yield item

        return gen()


def _dated(mid, chat, text, days_ago):
    post = _post(mid, chat, text)
    post.date = datetime.now(timezone.utc) - timedelta(days=days_ago, minutes=mid)
    return post


def test_searches_cover_the_whole_period_asked_not_a_fixed_number_of_posts(tmp_path):
    sources = tmp_path / "sources"
    sources.write_text("@watched\n", encoding="utf-8")
    watched, other = _channel(111, "watched"), _channel(222, "other")
    text = "Air fryer Mondial 4L\nR$ 299 no Pix\nhttps://loja.example/air"
    # 900 posts in 6 months (a busy product), half from a chat that is not monitored,
    # then older posts that must not be read.
    items = [
        _dated(i, watched if i % 2 else other, text, days_ago=i * 179 // 900) for i in range(900)
    ] + [_dated(1000 + i, watched, text, days_ago=200) for i in range(5)]
    client = PagedClient({"@watched": SimpleNamespace(channel_id=111)}, items)
    alert = promo_menu.Alert(
        1, "custom:air fryer", "Air fryer", 50000, 0, json.dumps(promo_menu.PURE_TEXT_FILTERS)
    )

    entries = asyncio.run(
        promo_history.fetch_history_with_client(client, [alert], 180 * 24, sources)
    )
    corpus = asyncio.run(promo_history.collect_corpus_with_client(client, "Air fryer", [], sources))

    assert len(entries) == 450
    assert len(corpus) == 450
    oldest = min(datetime.fromisoformat(p["date"]) for p in corpus)
    assert datetime.now(timezone.utc) - oldest > timedelta(days=178)


def test_the_ai_sample_keeps_the_newest_posts_of_each_search(tmp_path, monkeypatch):
    sources = tmp_path / "sources"
    sources.write_text("@watched\n", encoding="utf-8")
    watched = _channel(111, "watched")
    text = "Air fryer Mondial 4L\nR$ 299 no Pix\nhttps://loja.example/air"
    items = [_dated(i, watched, text, days_ago=i // 10) for i in range(300)]
    client = PagedClient({"@watched": SimpleNamespace(channel_id=111)}, items)
    monkeypatch.setattr(promo_history, "CORPUS_PER_QUERY", 50)

    corpus = asyncio.run(promo_history.collect_corpus_with_client(client, "Air fryer", [], sources))

    assert len(corpus) == 50
    assert {p["link"] for p in corpus} == {f"https://t.me/watched/{i}" for i in range(50)}
