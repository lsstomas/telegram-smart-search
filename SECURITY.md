# Security policy

## Reporting a vulnerability

Report it privately through GitHub: on the repository page open **Security → Report a
vulnerability** (private vulnerability reporting). Do not open a public issue, and do not
include real tokens, session files or message dumps in the report: describe the problem
and, if needed, a reproduction with made-up data.

This is a personal project maintained in spare time: reports are read and answered as soon
as possible, and fixed issues are disclosed in a GitHub security advisory.

## What is sensitive

Every instance belongs to one person and runs on their machine. These are the secrets that
instance holds:

| Item | Where | What it gives |
|------|-------|---------------|
| Telethon session (`*.session`) | `~/.local/share/tgsearch/` or `TGSEARCH_SESSION` | **Full access to the Telegram account**: every chat, contact and message, and the power to send as that user. Treat it like a password. |
| Bot token (`TGSEARCH_PROMOBOT_TOKEN`) | the env file (`~/.config/tgsearch-watch/promobot.env`) | Control of the bot: read what is sent to it, message as the bot. |
| API ID and hash | `~/.config/tgsearch/credentials.json` or the environment | Identify the app to Telegram. Not a login by themselves, but keep them private. |
| AI provider key (for example `GEMINI_API_KEY`) | the env file | Spend on your AI account. |
| PromoBot state (`watch.sqlite3`), archives, reports | `~/.local/share/` | Your alerts and copies of posts from your chats. |

If one of them leaks: revoke the session in Telegram (*Settings → Devices → Terminate*),
revoke the bot token in @BotFather (`/revoke`), and create a new API hash or AI key.

## Design notes

- The bot answers one Telegram user only (`TGSEARCH_BOT_CHAT_ID`) and ignores everyone
  else.
- Secrets are read from the environment or from `0600` files outside the repository, and
  are never printed, logged or passed on a command line.
- The optional AI command runs without tgsearch's own secrets in its environment, but it
  runs as the same user and can read the same files, including the session. Only configure
  a command you trust, and never one that auto-approves tool calls: the review prompt
  contains text from posts that strangers wrote.
