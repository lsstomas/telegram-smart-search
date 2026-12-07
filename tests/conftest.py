from datetime import datetime, timezone
from pathlib import Path

import pytest

from tgsearch.models import Message

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture
def make_message():
    counter = iter(range(1, 10_000))

    def _make(text, chat="chan", message_id=None, date=None, urls=(), link=""):
        return Message(
            chat=chat,
            message_id=message_id if message_id is not None else next(counter),
            date=date or datetime(2026, 10, 1, tzinfo=timezone.utc),
            text=text,
            urls=tuple(urls),
            link=link,
        )

    return _make


@pytest.fixture(autouse=True)
def _no_real_telegram_env(monkeypatch, tmp_path):
    """Tests must never see real credentials, call a real AI command or touch a real home."""
    for var in (
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
        "TGSEARCH_SESSION",
        "TGSEARCH_CREDENTIALS",
        "TGSEARCH_PROMOBOT_TOKEN",
        "TGSEARCH_BOT_TOKEN",
        "TGSEARCH_BOT_CHAT_ID",
        "TGSEARCH_SOURCES",
        "TGSEARCH_SEED_DEFAULTS",
        "TGSEARCH_AI_CMD",
        "TGSEARCH_AI_MODEL",
        "TGSEARCH_AI_EFFORT",
        "TGSEARCH_AI_TIMEOUT",
        "TGSEARCH_DISABLE_AI",
        "NTFY_ENABLED",
        "NTFY_URL",
        "NTFY_TOPIC",
        "TGSEARCH_NTFY_TOPIC",
        "TGSEARCH_NTFY_PRIORITY",
    ):
        monkeypatch.delenv(var, raising=False)
    # A developer's agy (~/.local/bin or PATH) would otherwise be picked up as the AI
    # command. Tests of the AI step remove this switch and control HOME and PATH.
    monkeypatch.setenv("TGSEARCH_DISABLE_AI", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
