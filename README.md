# telegram-smart-search

[![CI](https://github.com/lsstomas/telegram-smart-search/actions/workflows/ci.yml/badge.svg)](https://github.com/lsstomas/telegram-smart-search/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)

A command-line tool and a personal Telegram alert bot for Brazilian deal channels. It reads
the channels you already follow, through **your own Telegram account**, and pulls structured
pricing data out of each post: current price, original ("de") price, Pix price,
installments, interest-free flag, payment methods, coupon code and product link. It merges
reposted offers conservatively, then either writes CSV and HTML reports, or messages you
through **your own bot** when an offer under your price ceiling shows up.

There is no shared server. Each person runs their own copy, on their PC or on their own
VPS, with their own Telegram account and their own bot.

## Contents

- [Features](#features)
- [Privacy model](#privacy-model)
- [Install](#install)
- [Quickstart: search from the command line](#quickstart-search-from-the-command-line)
- [PromoBot: your personal price-alert bot](#promobot-your-personal-price-alert-bot)
- [Deploy on a VPS](#deploy-on-a-vps)
- [Command-line reference](#command-line-reference)
- [Security](#security) · [Development](#development) · [Limitations](#limitations) · [License](#license)

## Features

- **Search offers** in Telegram Desktop exports (offline) or live in the chats your account
  belongs to, and export prices, payment terms and coupons to CSV.
- **Price studies** for any product (`scan` and `report`): find the chats that post it, split
  each price by payment method, flag duplicates, and see when prices drop (weekdays, time of
  month, promotion dates, coupons, stores) in a self-contained HTML page with CSV audit files.
- **PromoBot**, a personal alert bot:
  - New posts are matched against your alerts as they arrive, with 1–3 s of delay.
  - You manage alerts from a menu inside your private chat with the bot: product, price
    ceiling, blocked and required words, search variations, minimum price, pause and resume.
  - **Your rules, not the code's.** There are no built-in products: every alert is a rule
    you create in the bot, saved in your own state file, never in the repository.
  - Each offer arrives as one message, edited instead of re-sent when the same offer is
    reposted. A price drop, restock or new store sends a new message.
  - You can ask for the offers of the last 24 hours, 7 days, month or 6 months, and list the
    chats being watched.
  - Optional: AI-suggested filters and alert reviews through any AI command-line tool you
    choose, and push notifications through [ntfy](https://ntfy.sh).
- **Self-hostable**: two systemd user services, an env file template and a step-by-step VPS
  guide.

## Privacy model

**On your machine.** Message text is parsed by local rules only: regular expressions and
decimal arithmetic. Sessions, credentials, the PromoBot state, archives and reports are
`0600` files in `0700` directories under `~/.config` and `~/.local/share`, never inside the
project.

**The post archive.** `watch-live` keeps the text of every post from your watched chats
for the last 180 days in `posts-archive.sqlite3`, next to the state file, so history
searches and AI reviews read it locally instead of searching Telegram. It stores the text,
chat, date, link and the links hidden in the text; no media. Posts older than 180 days are
deleted once a day. You can delete the file at any time: alerts are not affected, and
`watch-live` builds it again.

**What Telegram sees.** Two connections, both to Telegram only:

- **Your account** (Telethon, MTProto) lists your chats, searches them and reads their
  history, and PromoBot keeps a connection open to receive new posts, the way any Telegram
  app does. Only chats you already belong to are read: it never joins, posts or forwards.
  Updates from chats outside your watch list, private conversations included, are discarded
  unread.
- **Your bot** (Bot API over HTTPS) carries the menu conversation and the alerts, which
  include the offer's title, store, price and links, to your private chat.

**Only if you turn it on:**

- **AI suggestions and reviews.** These run only when an AI command is configured
  (`TGSEARCH_AI_CMD`), or, for existing installs, when an `agy` executable is found (see
  [AI review](#ai-review-optional)). Whatever provider your command uses then receives:
  - for **Sugerir com IA**, a new alert's suggestion and **/revisar**: the alert's name,
    ceiling and filters, price statistics, and up to about 40 snippets of real posts from
    your watched chats in the last 6 months (up to 220 characters each, with the price the
    rule read). A second round, when needed, sends up to 16 more snippets.
- **ntfy.** Each new alert (title, store, seller, price, payment, coupon, freight and links)
  is also sent to the ntfy server at `NTFY_URL`.

**Nothing else.** No telemetry, and no network traffic except the connections above.
`TGSEARCH_DISABLE_AI=1` guarantees that no AI command runs, even if `agy` is installed.

## Install

Requires Python 3.10 or newer, on Linux or macOS. On Debian or Ubuntu, install the
`python3-venv` package first.

```bash
git clone https://github.com/lsstomas/telegram-smart-search.git
cd telegram-smart-search
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[live]'        # live search and PromoBot (adds Telethon)
pip install -e '.[live,dev]'    # also pytest and ruff, for development
```

Export mode alone needs no extra dependency: `pip install -e .`. You can also run the tool
without installing it: `PYTHONPATH=src python -m tgsearch ...`

## Quickstart: search from the command line

**Offline, from an export.** In Telegram Desktop open a channel → ⋮ → *Export chat history*
→ format **JSON**, then:

```bash
tgsearch export -f ~/Downloads/ChatExport/result.json notebook -o notebooks.csv
```

**Live, from your account.**

1. Create an API app at <https://my.telegram.org> → *API development tools*. You get an
   API ID and an API hash.
2. Log in once, in an interactive terminal: `tgsearch auth`. It asks for the API ID and hash,
   then for your phone number, the login code Telegram sends you, and your 2FA password if
   you have one.
3. Search chats you belong to:

   ```bash
   tgsearch chats                                   # list your channels
   tgsearch live -c @somechannel notebook --limit 300 -o out.csv
   ```

All options are in the [command-line reference](#command-line-reference).

## PromoBot: your personal price-alert bot

### How it works

Two long-running processes share one SQLite file (the *state*):

| Process | Role |
|---------|------|
| `tgsearch watch-live` | Keeps one connection open with **your account**. Every new post in the chats listed in your *sources* file is matched against your active alerts, and matches go out through your bot within 1–3 s. Every 10 minutes it also reads anything it missed (after a restart or a network drop). Every post is also saved in the post archive (see below). It runs the channel-list search the menu asks for, so only one process ever uses your Telegram session. |
| `tgsearch promo-menu` | Talks to **your bot**. It answers only your own user ID (`TGSEARCH_BOT_CHAT_ID`), in a private chat, and ignores everyone else. Alerts and menu state are saved in the state file. |

**History in seconds.** History searches and AI reviews read the post archive: any period,
in a second or two, with the alert matcher deciding exactly as it does live. The first time
`watch-live` runs it downloads the last 180 days of every watched chat in the background, a
page per second (a few hours for dozens of busy chats); a chat added later is downloaded
the same way. Until a download finishes, results say from which date they are complete.
Once a day posts older than 180 days are deleted and their disk space is given back, so the
archive stays the size of that window (a few GB at most for 75 busy channels). Every 5
minutes `watch-live` writes `posts-archive-status.json` beside it (post count, size,
coverage, last post), for health checks.

Without an archive (an install that never ran `watch-live`), the menu searches Telegram
directly, opening its own connection if `watch-live` is not running. A file lock keeps the
two from ever using the session at the same time.

`tgsearch watch` is the older polling alternative: one pass over the chats per run, meant
for a timer (for example every 2 minutes). It takes the same `--chat`, `--sources` and
`--state` options.

### What you need

1. **A Telegram account** that has joined the deal channels and groups you want to watch.
2. **An API ID and hash** from <https://my.telegram.org> → *API development tools*.
3. **A bot.** In Telegram, talk to [@BotFather](https://t.me/BotFather): send `/newbot`, pick a
   name and a username ending in `bot`, and copy the token it gives you. Then open your new
   bot's chat and tap **Start**: a bot cannot message you before you do.
4. **Your numeric user ID.** `tgsearch auth` prints it, and
   [@userinfobot](https://t.me/userinfobot) also tells you. It becomes
   `TGSEARCH_BOT_CHAT_ID`.

### Choosing the chats to watch

The chats live in a *sources* file, `~/.config/tgsearch-watch/sources` by default: one chat
per line, as a `@username` or a numeric ID.

- **Join each chat with your own account first**: the bot reads through it.
- `tgsearch chats --include-groups` lists every chat your account is in. The ID column is in
  the form the sources file expects (`-100…` for channels and supergroups).
- A line that starts with `#` is a comment. A comment after a chat on the same line is **not**
  supported: the whole line is read as the chat.
- A chat that cannot be opened (not joined, mistyped) is skipped with a warning in the log,
  and the others keep working.

To get started, copy the ready-to-copy block at the end of
[docs/CHANNELS.md](docs/CHANNELS.md), the curated list of Brazilian deal channels the
author's instance watches. Join each chat before you add it. The format is described in
[deploy/sources.example](deploy/sources.example).

### Try it on your PC

```bash
install -d -m 700 ~/.config/tgsearch-watch ~/.local/share/tgsearch-watch
export TGSEARCH_SESSION=~/.local/share/tgsearch-watch/account
tgsearch auth                                         # once; prints your user ID
install -m 600 deploy/promobot.env.example ~/.config/tgsearch-watch/promobot.env
install -m 600 deploy/sources.example ~/.config/tgsearch-watch/sources
# edit both files, then load the env file into this shell:
set -a; . ~/.config/tgsearch-watch/promobot.env; set +a
tgsearch watch-live --state ~/.local/share/tgsearch-watch/watch.sqlite3 \
    --sources ~/.config/tgsearch-watch/sources
```

In a second terminal, load the env file the same way and run
`tgsearch promo-menu --state ~/.local/share/tgsearch-watch/watch.sqlite3 --sources ~/.config/tgsearch-watch/sources`.
Then send `/menu` to your bot. For a machine that stays on, use the systemd services
described in [Deploy on a VPS](#deploy-on-a-vps).

### Bot commands

The bot speaks Portuguese, like the channels it reads.

| Command | What it does |
|---------|--------------|
| `/menu` (or `/start`) | Main menu: **Novo alerta**, **Meus alertas**, **Buscar histórico**, **Revisar / Otimizar**, **Canais monitorados** |
| `/alertas` | Your alerts. Open one to change its ceiling, pause or resume it, edit its filters, see its history or review it with AI |
| `/historico` | Offers already posted for one alert, or for all of them, in the last 24 hours, 7 days, month or 6 months, cheapest first, with a market summary for the longer periods |
| `/revisar` | AI review of an alert against 6 months of your chats (only when [AI review](#ai-review-optional) is on) |
| `/canais` | The chats being watched, with names and links (refreshed every 6 hours, or on demand) |
| `/cancelar` | Cancel what you were typing and go back to the menu |

**Creating an alert.** Tap **Novo alerta**, type the product (`Air fryer Mondial 4L`), then
the price ceiling (`450` or `1.650,00`). A post matches when it contains every word of the
product name (case and accents are ignored, and words match from their start: `note`
matches *Notebook*) and its lowest price plus any stated freight is at or under the ceiling.
Then refine it under **Filtros**:

- **Bloqueadas**: words that reject a post (`capa`, `usado`, `kit`).
- **Obrigatórias**: words a post must also contain.
- **Preço mínimo**: rejects posts below a price, which keeps accessories out.
- **Bloquear usados/vitrine** (on by default) and **Exigir link da loja**.
- **Variações de busca**: alternative spellings that also match (`tb21px`, `tb 21px`). Type
  them yourself, or accept them from the AI suggestions.

**Notifications.** One message per offer, with the product, store, seller when stated,
price, payment method, installments and interest, coupon, confirmed freight, an **Abrir
oferta** button and links to the source posts. Repeated posts don't spam you:

- The same product, store, price and coupon within **1 hour** edits the existing message
  to add the new source link, and restarts the hour.
- Reprocessing a post already seen never sends a second alert.
- A different store or coupon, a freight change, a restock, or a price drop of at least
  **R$ 10** sends a new message.

**Every rule is yours.** The code ships no product presets and no default alerts: a fresh
install starts with an empty list, and each person builds their own alerts in the bot. They
live only in the state file (`watch.sqlite3`), so they never end up in the repository and
survive updates. Back the file up to keep them (see [Deploy on a VPS](#deploy-on-a-vps)).

### AI review (optional)

The AI helps build an alert's rule when you create it, from **Sugerir com IA** in an
alert's filters, and from **/revisar**. All three work the same way:

1. The bot searches your watched chats for the last 6 months of posts about the product,
   including posts that write it differently.
2. The AI sees real examples: what the rule catches, what its filters remove, and similar
   posts it does not match. It is also told exactly how the bot compares words and numbers.
3. Its proposal is replayed over those posts with the monitor's own matcher. If it stops
   catching offers priced like the product, or still lets through prices far below the
   median, those posts go back to the AI for a second, final answer.
4. You see what the current rule and the proposal would have done with the same posts (how
   many alerts, prices, what the filters remove) and choose. Nothing is applied until you
   tap a button.

The AI step is **optional and off by default**. Without it, alerts are created directly and
the AI buttons explain how to turn it on. To use it, point `TGSEARCH_AI_CMD` at any
command-line tool that follows this contract:

- The value is a command line. It is split like a shell would split it, but never run
  through a shell.
- The prompt arrives on the command's **standard input**, in UTF-8.
- The command prints its answer on **standard output** and exits with status 0. The answer
  must contain one JSON object; a fenced `json` code block is fine.
- It runs in an empty temporary directory, without tgsearch's own secrets in its
  environment: the bot token, `TGSEARCH_BOT_CHAT_ID`, the Telegram API credentials and the
  ntfy settings are removed. Variables like `GEMINI_API_KEY` pass through.
- It must answer within 75 s per round, or within `TGSEARCH_AI_TIMEOUT` seconds (5 to 600)
  if you set it.

Set the variables in the env file (`~/.config/tgsearch-watch/promobot.env`):

**[Gemini CLI](https://github.com/google-gemini/gemini-cli)**: with input piped in, it
answers without opening its interactive interface. Install it with
`npm install -g @google/gemini-cli`, then:

```sh
TGSEARCH_AI_CMD="gemini --model flash"
GEMINI_API_KEY=your-key-from-google-ai-studio
```

`--model` also takes `pro`, `flash-lite` or a full model name. To check the setup, run
`echo 'Answer with {"ok": true}' | gemini --model flash` with the same key exported.

**agy**: name it alone and it runs the legacy way. The prompt goes in `--print=`, and the
model and effort come from two optional variables:

```sh
TGSEARCH_AI_CMD=agy
TGSEARCH_AI_MODEL=gemini-4-neon-medium   # the default
TGSEARCH_AI_EFFORT=medium                # the default
```

For compatibility with existing installs, when `TGSEARCH_AI_CMD` is **unset** an `agy`
executable at `~/.local/bin/agy` or on `PATH` is used exactly like this. Set
`TGSEARCH_DISABLE_AI=1` to turn the AI step off even then.

**Any other tool.** If it reads the prompt from standard input, put it in
`TGSEARCH_AI_CMD` directly. If it needs the prompt as an argument, or needs anything else a
plain command line can't express, write a small wrapper script and point
`TGSEARCH_AI_CMD` at it:

```sh
#!/bin/sh
# ~/.local/bin/my-ai: tgsearch writes the prompt to stdin; print the model's answer.
exec some-llm-cli --model some-model --prompt "$(cat)"
```

When the command fails, times out or prints no JSON, the menu says so and the log gets one
line, such as `promo_ai: gemini exited with status 1`. The prompt and the answer are never
logged.

**Before you turn it on**, two things to know:

- **Privacy.** The AI receives real post snippets to the AI provider; see the
  [privacy model](#privacy-model).
- **Trust.** The command runs as your user and can read your files, including the Telegram
  session. Those post snippets were written by strangers and could try to instruct the
  model. Use a plain text-in, text-out command, and never a mode that runs tools without
  asking (such as Gemini CLI's `--approval-mode=yolo` or agy's
  `--dangerously-skip-permissions`).

### Push notifications with ntfy (optional)

To also get each new alert as a push notification from an [ntfy](https://ntfy.sh) server,
add to the env file:

```sh
NTFY_ENABLED=1
NTFY_URL=https://ntfy.sh
TGSEARCH_NTFY_TOPIC=a-long-random-topic-name
TGSEARCH_NTFY_PRIORITY=urgent     # min, low, default, high, urgent (default) or 1-5
```

Anyone who knows a topic name on a public ntfy server can read it, so use a long random one
or your own server. ntfy is best effort: a failure is logged and never blocks the Telegram
alert.

### Configuration reference

Environment variables:

| Variable | Used by | Meaning |
|----------|---------|---------|
| `TGSEARCH_PROMOBOT_TOKEN` | `promo-menu`, `watch-live`, `watch` | Your bot's token. Required for PromoBot. |
| `TGSEARCH_BOT_CHAT_ID` | same | Your numeric user ID: the only chat the bot answers and alerts. Required. |
| `TGSEARCH_SESSION` | every live command | Telegram session path, without `.session`. Default `$XDG_DATA_HOME/tgsearch/tgsearch`; the systemd units use `~/.local/share/tgsearch-watch/account`. |
| `TGSEARCH_SOURCES` | `promo-menu`, `watch-live`, `watch` | Sources file used when `--sources` and `--chat` are not given. Default `~/.config/tgsearch-watch/sources`. |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | every live command | API credentials. They win over the file saved by `tgsearch auth`. |
| `TGSEARCH_CREDENTIALS` | every live command | Path of the saved credentials file. Default `$XDG_CONFIG_HOME/tgsearch/credentials.json`. |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME` | everything | Base directories. Default `~/.config` and `~/.local/share`. |
| `TGSEARCH_AI_CMD` | `promo-menu` | AI command for suggestions and reviews ([contract](#ai-review-optional)). Unset: `agy` if installed, otherwise off. |
| `TGSEARCH_AI_MODEL` | `promo-menu` | Model passed to `agy`. Default `gemini-4-neon-medium`. Other commands see it in their environment. |
| `TGSEARCH_AI_EFFORT` | `promo-menu` | Effort passed to `agy`. Default `medium`. |
| `TGSEARCH_AI_TIMEOUT` | `promo-menu` | Seconds to wait for the AI command (5–600). Default 75 per round. |
| `TGSEARCH_DISABLE_AI` | `promo-menu` | `1` turns the AI step off, whatever is installed. |
| `NTFY_ENABLED` | `watch-live`, `watch` | `1` also sends alerts to ntfy. |
| `NTFY_URL` | same | ntfy server base URL, such as `https://ntfy.sh`. |
| `TGSEARCH_NTFY_TOPIC` | same | ntfy topic. `NTFY_TOPIC` is read when this is unset. |
| `TGSEARCH_NTFY_PRIORITY` | same | `min`, `low`, `default`, `high`, `urgent` or `1`–`5`. Default `urgent`. |
| `TGSEARCH_HEALTH_NTFY_TOPIC` | `promo-health` | ntfy topic for the optional [health alerts](#health-alerts-optional). Default: `TGSEARCH_NTFY_TOPIC`. |
| `TGSEARCH_HEALTH_MAX_GB` | `promo-health` | Post archive size that triggers an alert. Default `6`. |

Files:

| Path | Contents |
|------|----------|
| `~/.config/tgsearch/credentials.json` | API ID and hash, written by `tgsearch auth` (`0600`) |
| `~/.local/share/tgsearch-watch/account.session` | The Telegram session the PromoBot units use (`TGSEARCH_SESSION`) |
| `~/.local/share/tgsearch-watch/watch.sqlite3` | State: alerts, filters, menu, delivered offers, job queue (plus `-wal`, `-shm` and `.lock` files) |
| `~/.config/tgsearch-watch/promobot.env` | Env file: bot token, your user ID, optional AI and ntfy settings (`0600`) |
| `~/.config/tgsearch-watch/sources` | The chats to watch |
| `~/.config/systemd/user/promobot-*.service` | The services, copied from `deploy/systemd/` |

## Deploy on a VPS

This guide runs PromoBot on an Ubuntu 22.04+ or Debian 12+ server as two `systemd --user`
services of a dedicated, non-root user. A small VPS is enough: two Python processes and one
SQLite file, no database server. Commands starting with `sudo` run on your admin account;
everything else runs as the new user.

**1. Create the user** and let its services run without an open login session:

```bash
sudo adduser tgsearch
sudo loginctl enable-linger tgsearch
sudo apt update && sudo apt install -y python3 python3-venv git
```

Log in **directly** as `tgsearch` over SSH, for example after copying your key with
`sudo install -d -m 700 -o tgsearch -g tgsearch /home/tgsearch/.ssh` and
`sudo install -m 600 -o tgsearch -g tgsearch ~/.ssh/authorized_keys /home/tgsearch/.ssh/`.
`systemctl --user` needs a real login session: with `sudo -iu tgsearch` it fails with
*Failed to connect to bus*, unless you first run
`export XDG_RUNTIME_DIR=/run/user/$(id -u)`.

**2. Install** (as `tgsearch`):

```bash
git clone https://github.com/lsstomas/telegram-smart-search.git ~/telegram-smart-search
cd ~/telegram-smart-search
python3 -m venv .venv
.venv/bin/pip install -e '.[live]'
mkdir -p ~/.local/bin
ln -sf ~/telegram-smart-search/.venv/bin/tgsearch ~/.local/bin/tgsearch
install -d -m 700 ~/.config/tgsearch-watch ~/.local/share/tgsearch-watch
```

The services start `~/.local/bin/tgsearch`, so the symlink is what they run. Log out and
back in so `~/.local/bin` is on your `PATH`, or call it by its full path.

**3. Log in to Telegram**, interactively over SSH, with the session the services will use:

```bash
export TGSEARCH_SESSION=~/.local/share/tgsearch-watch/account
tgsearch auth
```

Type the API ID and hash, your phone number, the login code (it arrives in your Telegram
app) and your 2FA password. The API ID and hash are saved to
`~/.config/tgsearch/credentials.json` (`0600`). The last line shows your numeric user ID:
note it for step 5. Keep `TGSEARCH_SESSION` exported for steps 4 and 6.

**4. Choose the chats.** Join them with your account (see
[Choosing the chats to watch](#choosing-the-chats-to-watch)), then:

```bash
tgsearch chats --include-groups      # ID, kind, @username, title
install -m 600 deploy/sources.example ~/.config/tgsearch-watch/sources
nano ~/.config/tgsearch-watch/sources
```

Bootstrap it from the ready-to-copy block in [docs/CHANNELS.md](docs/CHANNELS.md): you
must join each chat with your own account first.

**5. Configure the bot.** Create it with @BotFather and tap **Start** in its chat (see
[What you need](#what-you-need)), then:

```bash
install -m 600 deploy/promobot.env.example ~/.config/tgsearch-watch/promobot.env
nano ~/.config/tgsearch-watch/promobot.env
```

Set `TGSEARCH_PROMOBOT_TOKEN` to the bot token and `TGSEARCH_BOT_CHAT_ID` to your user ID.
The AI and ntfy sections are optional.

**6. Start the services:**

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/promobot-*.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now promobot-watch promobot-menu
systemctl --user status promobot-watch promobot-menu
```

Send `/menu` to your bot and create your first alert. Both services restart on failure and
start again on boot, thanks to `enable-linger`.

The units apply the hardening that works in user services without privileges:
`NoNewPrivileges`, `LockPersonality`, `RestrictRealtime`, `RestrictSUIDSGID`,
`SystemCallArchitectures=native` and `UMask=0077`. They also contain a commented-out
filesystem sandbox (`ProtectSystem=strict`, `ProtectHome=read-only`, `ReadWritePaths` for the
two data directories, `PrivateTmp`). In a user service those lines only take effect together
with `PrivateUsers=yes`, which needs unprivileged user namespaces. Read the note in
[promobot-menu.service](deploy/systemd/promobot-menu.service) before you enable it, and
check `systemctl --user status` afterwards: `status=226/NAMESPACE` means your host blocks it.

**7. Logs.** They never contain message text or secrets: startup, the number of chats
watched, one line per alert sent, skipped chats and errors.

```bash
journalctl --user -u promobot-watch -f
journalctl --user -u promobot-menu -n 100
```

If `journalctl --user` shows nothing, the journal isn't persistent for user services. From
the admin account, `sudo journalctl _SYSTEMD_USER_UNIT=promobot-watch.service -f` shows the
same lines.

**8. Update:**

```bash
cd ~/telegram-smart-search
git pull --ff-only
.venv/bin/pip install -e '.[live]'
systemctl --user restart promobot-watch promobot-menu
```

If `git log -p deploy/systemd` shows changes to the units, copy them again (check
`diff deploy/systemd/promobot-watch.service ~/.config/systemd/user/` first if you edited
yours) and run `systemctl --user daemon-reload` before restarting.

**9. Back up** the state (alerts and filters), the configuration and the session:

```bash
systemctl --user stop promobot-menu promobot-watch
(umask 077 && tar -C ~ -czf ~/tgsearch-backup-$(date +%F).tar.gz \
    --exclude='posts-archive*' \
    .config/tgsearch .config/tgsearch-watch .local/share/tgsearch-watch)
systemctl --user start promobot-watch promobot-menu
```

Stopping first leaves the SQLite file consistent. The post archive is left out: it can be
large, and `watch-live` downloads it again after a restore. The archive holds your session and bot
token: store it like a password, or leave `.local/share/tgsearch-watch/account.session` out
and log in again with `tgsearch auth` when you restore.

**Never run the same session on two machines.** Telegram revokes a session that is used
from two IP addresses at once (`AuthKeyDuplicatedError`), and you have to log in again. To
also use tgsearch on your PC, run `tgsearch auth` there to create a separate session. To
move the bot to a new server, stop the services on the old one before you start them on the
new one. On the VPS itself, stop the services before running other commands with the
services' session (`tgsearch chats` with `TGSEARCH_SESSION` set), or unset `TGSEARCH_SESSION`
to use a second session of your own.

**Troubleshooting:**

- *the session at … is not logged in; run `tgsearch auth`*: `auth` ran without
  `TGSEARCH_SESSION`. Export it as in step 3 and log in again.
- *The bot doesn't answer*: check that `TGSEARCH_BOT_CHAT_ID` is your own user ID and that
  you tapped **Start** in the bot's chat, then look for `promo_menu BotError` in the menu's
  log.
- *watch-live: skipping chat …*: the account hasn't joined that chat, or the line is
  mistyped. If a numeric ID fails for a chat you did join, stop the services and run
  `tgsearch chats --include-groups` once so the session learns it.

### Health alerts (optional)

If you already use [ntfy](#push-notifications-with-ntfy-optional), PromoBot can also tell
you when something is wrong with it, through `tgsearch promo-health` and two timers in
`deploy/systemd/optional/`. Every 5 minutes it checks:

| Alert | When |
|-------|------|
| PromoBot fora do ar | `promobot-watch` or `promobot-menu` stopped in two checks in a row (a restart takes seconds) |
| Arquivo do PromoBot parado | `watch-live` has not updated the archive status for 20 minutes |
| PromoBot sem posts novos | no new post from any watched chat for 6 hours: the Telegram session may have dropped |
| Arquivo do PromoBot grande | the post archive is above `TGSEARCH_HEALTH_MAX_GB` (default 6 GB) |
| Limpeza do PromoBot atrasada | the daily cleanup of old posts has not run for 26 hours |
| Arquivo do PromoBot pronto | once, when the first download of the last 180 days finishes |

A problem is sent when it starts, again every 6 hours while it lasts, and a short
*Normalizou* note follows when it is over; nothing is sent while all is well. At 09:00 a
daily summary shows whether the services are up and the archive's size and coverage. Only
service states and the archive's counters are read: no posts, no alerts.

Add to the env file a topic of its own, so these do not mix with the offers (or leave it
out to use `TGSEARCH_NTFY_TOPIC`):

```sh
NTFY_URL=https://ntfy.sh
TGSEARCH_HEALTH_NTFY_TOPIC=another-long-random-topic-name
```

Try it without sending anything, then install the timers:

```bash
~/.local/bin/tgsearch promo-health check --state ~/.local/share/tgsearch-watch/watch.sqlite3 --dry-run
~/.local/bin/tgsearch promo-health summary --state ~/.local/share/tgsearch-watch/watch.sqlite3 --dry-run
cp deploy/systemd/optional/promobot-health* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now promobot-health.timer promobot-health-summary.timer
```

If your server already has its own monitoring, you can call the same command from it, or
read `~/.local/share/tgsearch-watch/posts-archive-status.json`, which `watch-live` rewrites
every 5 minutes.

## Command-line reference

The live commands use your own account; `export` works offline:

| Mode | Source | Network | Extra deps |
|------|--------|---------|-----------|
| `export` | Telegram Desktop "Export chat history" JSON (`result.json`) | none | none |
| `live`, `chats`, `fetch`, `scan` | Your own account through Telethon (MTProto) | Telegram only | `telethon` |
| `promo-menu`, `watch-live`, `watch` | Your account and your bot | Telegram, plus the optional AI command and ntfy | `telethon` |
| `promo-health` | Service states and the post archive status file | ntfy only | none |

### Offline, from an export

In Telegram Desktop: open the channel → ⋮ → *Export chat history* → format **JSON**.
(Or *Settings → Advanced → Export Telegram data* for every chat at once; both layouts work.)

```bash
tgsearch export -f ~/Downloads/ChatExport/result.json notebook -o notebooks.csv
tgsearch export -f a/result.json -f b/result.json "air fryer" --max-price 400 --sort price
tgsearch export -f result.json ssd hd --any -x usado --since 2026-10-01 --delimiter ';'
```

### Live, from your account

1. Create an API app at <https://my.telegram.org> → *API development tools*.
2. Run `tgsearch auth` **in an interactive terminal**. It asks for the API ID and the API hash
   (hidden input), connects, and logs in if the session is new: Telethon asks for your phone
   number, the login code and the 2FA password in that terminal. It prints how many dialogs
   of each kind the account has, never their names, and your own numeric user ID. When the
   connection works, the ID and hash are saved to `$XDG_CONFIG_HOME/tgsearch/credentials.json`
   (default `~/.config`) with `0600` permissions, so later commands run without asking.
   `--reset-credentials` asks again. The environment variables `TELEGRAM_API_ID` and
   `TELEGRAM_API_HASH` still take precedence, if you prefer not to save anything.
3. Search one or more chats you already belong to:

   ```bash
   tgsearch live -c @somechannel -c https://t.me/otherchannel notebook --limit 300 -o out.csv
   ```

Only `auth` (and `live` in an interactive terminal) can start a phone login. Every other
command fails with a pointer to `tgsearch auth` when the session is not logged in, so scripts
and services never block on a prompt.

The session is stored at `$XDG_DATA_HOME/tgsearch/tgsearch.session` (default
`~/.local/share/tgsearch/`), **outside the project**, in a `0700` directory. Override it with
`--session PATH` or `TGSEARCH_SESSION`. A session file gives full access to your account, so
treat it like a password. Don't use the same session file on two machines at the same time:
Telegram may revoke it (`AuthKeyDuplicatedError`), and you'd have to log in again.

Telegram's server-side search takes a single string. For AND queries (the default), the tool
sends the longest term and checks the rest locally. With `--any`, it searches each term
separately and merges the results by message id. `--limit` applies per chat and per term.

### Finding and archiving channels

```bash
tgsearch chats                          # every broadcast channel you belong to
tgsearch chats --include-groups         # also supergroups and groups
tgsearch chats "air fryer" --days 30    # chats with hits, via Telegram's global search
tgsearch fetch "air fryer" --discover --days 30 --archive ~/airfryer.jsonl
```

`chats` prints one tab-separated line per chat: ID, kind, `@username` and title. IDs are
printed the way `--chat` and the PromoBot sources file accept them: `-100…` for channels and
supergroups, `-ID` for basic groups. `chats QUERY...` uses Telegram's global search over the
chats you are in and prints hits per chat and query. `fetch` searches each chat again on its
own, because global search results can be truncated. It writes the messages to a JSON Lines
archive with `0600` permissions, under `$XDG_DATA_HOME/tgsearch/archives/` by default, so
the analysis can be re-run offline. Private conversations are never read. Groups are left
out unless you pass `--include-groups`.

### Price studies for any product

```bash
tgsearch scan "air fryer" -x usada --days 90          # prints the archive path
tgsearch report "air fryer" -x usada -a ARCHIVE.jsonl --days 90 --min-price 150
```

`scan` turns the terms into Telegram searches (with AND, the longest term is sent and the
rest is checked locally; with `--any`, every term is sent), discovers the chats with hits,
and reads each one. `--query` overrides the strings sent to Telegram, for spellings the terms
don't cover. Every message goes through a **local filter before anything is stored**. To be
kept, a message must match the terms and carry an amount. Outside broadcast channels, where
ordinary members write, it must also link to a store. Everything else is dropped in memory and
only counted. Supergroups are included because many deal feeds are supergroups;
`--channels-only` skips them.

`report` reads one or more archives (`-a`, repeatable; overlapping archives are merged by
chat and message id). `--min-price` / `--max-price` set the plausible band, so accessories
and typos stay out of the statistics. It writes to
`$XDG_DATA_HOME/tgsearch/reports/terms-<time>/` (or `--out`), all files `0600`:

| File | Contents |
|------|----------|
| `report.html` | Self-contained page (no scripts, no network): key prices, daily-low chart, cheapest distinct deals, weekday / time-of-month / promotion-date / coupon / store tables |
| `summary.md` | Mean, median, min and max per target and payment method; per-store table; exclusion counts |
| `summary.json` | All of the above plus the trend data, machine-readable |
| `posts.csv` | One row per post: status (`included`, `duplicate`, `excluded`), reason, the original it duplicates and how many hours later, probable-repost group, store, the price used for each method, coupons |
| `price_points.csv` | Every amount found, with its message line, how it was read and whether it entered the statistics |

**When prices drop.** Trends use each counted post's lowest single-payment price, on Brazilian
calendar days (America/Sao_Paulo):

- **Daily low:** the cheapest post of each day.
- **Weekday and time of month** (1–7, 8–14, 15–21, 22–end): median daily low, best price,
  and how many days reached the *good price* line, the 25th percentile of distinct deals.
- **Promotion dates, ±1 day:** double dates (9.9, 10.10, 11.11), Consumer Day, Customer Day,
  Children's Day, Black Friday and Cyber Monday.
- **Price thresholds:** for each R$ 50 step, on how many days a post reached it and the
  longest stretch without one, which is how long you might wait.
- **Coupons:** price stated as needing the coupon, coupon code mentioned, or no coupon.
- **Stores.**

Deal channels post when a price looks good, so a quiet day means no post, not a high price.

### How amounts are read in a study

**Payment methods.** Each amount is labelled from its own line:

| Method | Example |
|--------|---------|
| `pix` | `R$ 1.599 no Pix`, `Pix: R$ 1.599` |
| `boleto` | `R$ 1.599 no boleto` |
| `card_1x` | `Cartão: R$ 1.699`, `💳 R$ 1.699` |
| `installments` | `R$ 1.799 em até 10x sem juros` (stated total), `10x de R$ 179,90` (computed total 1799.00) |
| `upfront` | `R$ 1.699 à vista` with no method named |
| `unspecified` | `💵 R$ 1.799`, with no payment cue at all |

Installments are reported as totals and split into interest-free, with interest (`com juros`,
`1,99% a.m.`, the rate is kept) and interest not stated. Two cross-line rules apply, and only
when the post has a single amount. If the only payment method the post names sits on a line
without an amount (`🎟 com cupom X e pagando no pix`), the amount gets that method
(`stated_cue_apart`). A lone `10x sem juros` line adds an interest-free installment option
at that amount (`price_with_terms`).

Amounts after `cupom de`, `off`, `desconto`, `cashback` or `frete` are discounts, not prices.
`com cupom: R$ X` is a price that needs the coupon and is flagged `coupon_applied`. A post with
two different amounts for the same method is left out for that method (`conflicting_amounts`),
and amounts outside the `--min-price` / `--max-price` band are left out
(`implausible_amount`). Nothing is guessed silently: every rule leaves its mark in the CSVs.

**Duplicates.** Two strengths, so that distinct offers are never merged:

- *Proven duplicates* are merged and counted once. They are the same message read twice,
  forwards of the same channel post, or the same normalised text or the same canonical URL
  **with the same price signature** (every method and amount, plus coupon codes). A price
  change, another coupon or another payment method keeps both posts.
- *Probable reposts* are grouped, never merged. They share the model, the store, every price
  and the coupons, and each was posted within 72 hours of the previous one in the group, with
  different wording or affiliate links. The report shows statistics per post and per deal
  (probable groups collapsed), so you can see how much reposting weighs on the numbers.

### Options (export and live)

| Option | Meaning |
|--------|---------|
| `TERM ...` | Words or quoted phrases. Matching ignores case and accents and matches from the start of a word (`note` matches *Notebook* but not *Keynote*). No terms = every message. |
| `--any` | Match messages with any term instead of all of them |
| `-x / --exclude TERM` | Drop messages containing TERM (repeatable) |
| `--min-price`, `--max-price` | Filter on `best_price`; accepts `1299`, `1.299,90`, `1,299.90` |
| `--since`, `--until` | Date range (`YYYY-MM-DD`; `--until` includes that whole day) |
| `--include-unpriced` | Keep matching messages where no price was found |
| `--no-dedupe` | Write every matching message |
| `--sort date\|price` | Newest first (default) or cheapest first |
| `-o FILE` | Write to FILE instead of stdout |
| `--delimiter ';'` | Use `;` for spreadsheets set to a pt-BR locale, or `tab` |
| `-q` | Don't print the summary line on stderr |

PromoBot commands: `promo-menu --state FILE [--sources FILE]`, and
`watch-live` / `watch --state FILE [--sources FILE] [--chat CHAT ...]`. With neither
`--chat` nor `--sources`, the watchers read `TGSEARCH_SOURCES` or the default sources file.
Every live command also takes `--session PATH`.

### CSV columns (export and live)

| Column | Description |
|--------|-------------|
| `date` | Message time (ISO 8601, UTC) |
| `chat`, `message_id`, `link` | Where the offer came from. Links use `t.me/<user>/<id>`, or `t.me/c/<id>/<msg>` for private channels (members only). |
| `title` | First line of text, with leading emoji and symbols removed |
| `price` | Headline price ("por R$ X", or the first plain price) |
| `original_price` | The "De R$ X" price, kept only when it is higher than `price` |
| `pix_price` | Price marked as Pix / "à vista no Pix" |
| `best_price` | The lower of `price` and `pix_price`, used for filters and sorting |
| `currency` | `BRL`, `USD`, `EUR`, `GBP` |
| `installments`, `installment_value` | e.g. `10` and `279.90` for "10x de R$ 279,90" |
| `interest_free` | `yes` if "sem juros" appears |
| `payment_methods` | `;`-separated: `pix`, `boleto`, `credit_card`, `debit_card`, `paypal`, `mercado_pago`, `picpay` |
| `coupon` | Code after "cupom", "código" or "code" (uppercased) |
| `url` | First product link: hidden text-link URLs first, then plain URLs, skipping `t.me` links |
| `duplicates`, `also_seen` | How many reposts were merged into this row, and where they appeared |
| `text` | Full message text on one line |

Amounts use a dot as the decimal separator (`2799.00`). Cells that begin with `= + - @` get a
leading `'` so spreadsheets won't run them as formulas, since message text comes from strangers.
The study CSVs follow the same rules.

### How prices are classified

Each amount is labelled from the words just before and after it, on the same line:

- `de` / `antes` / `era` → original price, unless the phrase is "a partir de", which is a
  "from" price.
- `por` / `apenas` / `só` / `sai` / `agora` → current price.
- `pix` nearby ("no Pix", "à vista no Pix", "Pix: R$") → Pix price.
- `desconto`, `off`, `cashback`, `frete`, `cupom`, `acima de`, `em compras` → ignored. These are
  discounts or thresholds, not prices.
- Amounts inside an installment ("10x de R$ 279,90") never become `price`.
- Text like "2x1" or "4x4" is not read as installments unless it has a value, "sem juros", or
  a lead-in like "em até".

### Deduplication in export and live (conservative)

Deal channels repost the same offer all the time, so rows are merged, but only when the
evidence is strong:

1. **Same message** (same chat and id, e.g. from overlapping exports): kept once, not counted.
2. **Same deal**: same `best_price`, currency **and** coupon, **plus** either
   - the same canonical URL (lowercase host, no `www.`, no `#fragment`, sorted query, http/https
     treated the same, tracking parameters like `utm_*`, `fbclid`, `gclid` removed), or
   - the same message text after normalisation (case, accents, punctuation and URLs ignored;
     at least 20 characters).

Things that are **not** merged on purpose:

- Same link at a different price: a price drop is new information.
- Different coupon codes.
- Different affiliate parameters (`tag=`, `ref=` and so on), which can point to different
  listings.
- Short links (`amzn.to`, `bit.ly`) are compared as-is, because resolving them would need
  network access.
- Messages that have a URL but no price.
- "Similar" text: there is no fuzzy matching.

The earliest message is kept. Later copies increase `duplicates` and are listed in
`also_seen`. Use `--no-dedupe` to see every row.

## Security

- **The session file is your account.** Anyone with `*.session` can read your chats and send
  messages as you. **The bot token is your bot.** Keep both out of repositories, issues and
  chats; see [SECURITY.md](SECURITY.md) for what to do if one leaks and how to report a
  vulnerability privately.
- Credentials are typed into your own terminal (the hash without echo), never passed as
  arguments, which would end up in shell history. They are saved only by `tgsearch auth`, to
  a `0600` file outside the project, and refused if anyone else can read that file. Their
  `repr` is masked, and tokens are never printed or logged.
- tgsearch itself loads no `.env` file. The PromoBot env file is read by systemd (or by your
  shell with `set -a; . file`), and must stay `0600`.
- Sessions, archives, reports and the PromoBot state live under `~/.local/share/` and
  `~/.config/`, never in the project. `.gitignore` also excludes `*.session`, `.env*`,
  `exports/`, `result.json`, `*.csv`, `*.jsonl`, `*.sqlite3*` and `out/` in case something is
  written there by hand.
- The bot answers only `TGSEARCH_BOT_CHAT_ID`, in a private chat; anyone else is ignored.
- Telethon waits out Telegram's flood limits instead of retrying aggressively.

## Development

```bash
pip install -e '.[live,dev]'
pytest                                   # synthetic fixtures and fake clients: no network
ruff check . && ruff format --check .
```

CI runs the same checks on Python 3.10 to 3.13, plus a secret scan on pull requests. See
[CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request, especially the rule about
never attaching sessions, tokens, exports or real messages.

Layout:

```
src/tgsearch/
  cli.py             entry point: export, live, auth, chats, fetch, scan, report, watch,
                     watch-live, promo-menu
  extract.py         price / installment / payment / coupon extraction
  dedupe.py          conservative merging
  search.py          query matching, filters, pipeline
  csv_out.py         CSV writer (formula-injection safe)
  textutil.py        normalisation, URL canonicalisation
  credentials.py     API ID / hash: environment, then the 0600 file written by `auth`
  archive.py         local JSON Lines archive of fetched messages (0600)
  profiles.py        study profiles from the user's terms and the pre-storage offer filter
  payment.py         prices per payment method, installments, interest, coupons
  analysis.py        studies: duplicates, probable reposts, statistics, best deals, report files
  trends.py          daily lows, weekdays, time of month, promotion dates, thresholds
  report_html.py     self-contained HTML report (inline SVG, no scripts)
  watch.py           offer matching for alerts; watch (polling) and watch-live (real time)
  promo_delivery.py  editable PromoBot alerts, 1h sliding dedup, outbox, ntfy
  promo_menu.py      private Telegram menu for managing alerts
  promo_history.py   history searches, channel list and review evidence; sources file
  promo_jobs.py      SQLite job queue between promo-menu and watch-live
  promo_archive.py   180-day local archive of watched posts: full-text search, daily cleanup
  promo_ai.py        optional AI rule tuning through TGSEARCH_AI_CMD
  promo_tuning.py    replays a rule over real posts and reports what it catches and misses
  promo_health.py    optional health alerts through ntfy (promo-health)
  sources/export.py  Telegram Desktop JSON reader
  sources/live.py    Telethon reader: dialogs, global search, per-chat search
tests/               pytest suite and JSON fixtures
deploy/              systemd user units, env file and sources templates
docs/CHANNELS.md     curated deal channels for a sources file
```

## Limitations

- Prices are read from what the post says. Coupon-dependent prices are flagged but not
  verified, and short links (`amzn.to`, `s.shopee.com.br`) are never resolved, so store
  detection falls back to store names in the text.
- Most deal posts quote one price with no payment method (`💵 R$ 1.799`). Those stay
  `unspecified` rather than being assumed to be Pix.
- Telegram's search is word-based: `RX7600` and `RX 7600` are different queries. Add the
  spellings you care about with `--query` (studies) or **Variações de busca** (alerts).
- Probable-repost grouping needs a store, so posts with unidentified stores are never grouped.
- How far back you can go depends on the chats: broadcast channels expose their full history,
  but some groups hide messages from before you joined. Posting volume also changes over time,
  so check how many days have posts before comparing periods.
- Weekday and promotion-date tables cover a few occurrences each (13 Mondays in 90 days), so
  read them as hints, not rules.
- Edits made after the fetch are not seen until you fetch again. Appending a newer fetch to an
  archive keeps the latest version of each post.
- PromoBot reads posts, not images: an offer whose price is only in a picture is missed.

## License

[MIT](LICENSE) © 2026 Luis Felipe
