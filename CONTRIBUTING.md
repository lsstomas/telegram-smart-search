# Contributing

Thanks for helping. This project reads people's Telegram accounts, so the rules about data
below matter as much as the code.

## Never share real data

Do not attach, paste or commit any of these, in issues, pull requests, commits or logs:

- Telethon session files (`*.session`): each one is full access to a Telegram account.
- Bot tokens, `TELEGRAM_API_HASH`, `credentials.json`, env files, AI API keys.
- Telegram Desktop exports (`result.json`), archives (`*.jsonl`), CSVs, reports, the
  PromoBot SQLite state (`watch.sqlite3`).
- Real message dumps or screenshots that show private chats, phone numbers or user names.

If you need to show a parsing problem, rewrite the post by hand with made-up store links,
coupons and channel names. If you leaked a secret by accident, revoke it first (`/revoke` in
@BotFather for a bot token; *Settings → Devices* in Telegram for a session), then tell us.

## Setup

Python 3.10 or newer.

```bash
git clone https://github.com/lsstomas/telegram-smart-search.git
cd telegram-smart-search
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[live,dev]'
```

## Checks

CI runs these on Python 3.10 to 3.13; run them before you push:

```bash
ruff check .
ruff format --check .     # `ruff format .` fixes it
pytest
```

Tests must use synthetic fixtures and fake clients only: no network, no real credentials, no
real messages. `tests/conftest.py` clears every tgsearch environment variable, points `HOME`
at a temporary directory and turns the AI step off, so a test can never reach your account,
your bot or an AI provider. Keep it that way: a test that needs the AI step sets up its own
fake command (see `tests/test_selfhost.py`).

## Branches and pull requests

1. Fork, then create a branch from `main` (`fix/coupon-parsing`, `feat/ntfy-tags`).
2. Keep one change per pull request, with tests for new behaviour and for every bug fix.
3. Update `README.md` when you add a command, an option or an environment variable
   (`tests/test_selfhost.py` fails if an environment variable the code reads is missing
   from the README).
4. Open the pull request against `main` and fill in the template. CI and the secret scan
   must pass before review.

Code and identifiers are in English. Text the bot shows to its user is in Portuguese,
because the deal channels it reads are Brazilian.

## Reporting security problems

Not in public issues: see [SECURITY.md](SECURITY.md).
