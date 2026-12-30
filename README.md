# Currency bot

[English](README.md) · [Русский](README.ru.md) · [Español](README.es.md)

A Telegram bot that sends the official **USD, EUR, GBP, CHF and CNY** exchange rates
against the ruble every day at **5:00 AM in each user's local timezone**.
Rates come from the **Bank of Russia** (via the free
[cbr-xml-daily.ru](https://www.cbr-xml-daily.ru/) JSON feed), are fetched once
a day and cached. Subscribers are stored in SQLite, so restarts don't lose
anyone.

## Features

- Daily USD/RUB, EUR/RUB, GBP/RUB, CHF/RUB and CNY/RUB rates at 5:00 AM in each user's own timezone
- Official Bank of Russia rates - one request per day (05:00 MSK), cached
- Inline timezone picker: all UTC offsets currently present in the IANA
  database, sorted ascending, with pagination; typing an IANA zone name
  (e.g. `Asia/Yekaterinburg`) also works
- Reply keyboard with «Изменить часовой пояс» (change timezone)
- One scheduled job per timezone - scales cleanly across many users
- At most one digest per user per local day: switching timezone mid-day
  never triggers a second message
- SQLite storage (async via `aiosqlite`) - subscribers survive restarts
- Automatic daily database backups at 03:00 MSK, with retention
- Respects Telegram rate limits via a configurable delay between messages
- Handles blocked users, retries, and Telegram `RetryAfter` automatically
- Rotating file logs (`bot.log`, 5 MB × 3) and stdout for `journald`
- Graceful shutdown: waits for in-flight broadcasts before closing the DB

Bot UI messages are in Russian.

## How it works

1. Once a day at **05:00 MSK**, the bot fetches the official USD, EUR, GBP, CHF and CNY
   rates from the [Bank of Russia feed](https://www.cbr-xml-daily.ru/daily_json.js)
   and caches them for the rest of the day.
2. A user picks a UTC offset with inline buttons (or sends an IANA timezone
   name like `Europe/Moscow`). The bot maps the offset to a representative
   zone and saves the subscription to SQLite.
3. One cron job is scheduled per **timezone** (not per user). At 05:00 local
   time, that job broadcasts the cached rates to everyone in that timezone.
4. At 03:00 MSK, the bot snapshots the SQLite database into `backups/`.

## Scale

This bot is designed for **small to medium audiences** - roughly up to a few
thousand users.

- **CBR feed**: 1 request per day, free and keyless.
- **Telegram**: ~30 messages/second. The `SEND_DELAY` constant spreads sends
  out, so even thousands of users in one timezone are served safely.
- **In-memory timezone map + SQLite**: fine for thousands of users. The
  subscriber list is loaded once at startup and mirrored in memory for fast
  broadcasts; SQLite is used only for durable storage.
- **Single-process only**: the bot keeps scheduled jobs in memory, so running
  multiple instances would double-schedule broadcasts. If you ever need to
  scale beyond one process, move the scheduler state to a shared store (e.g.
  Redis + `apscheduler` job store).

## Requirements

- Python 3.10+
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

## Installation

```bash
git clone https://github.com/wnselin/currencyBot.git
cd currencyBot

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Configuration

Create a `.env` file in the project root:

```env
BOT_TOKEN=123456789:AAExampleTokenReplaceMe
```

Get the token from [@BotFather](https://t.me/BotFather) with `/newbot`.

Optional variables (defaults are fine for most setups):

| Variable | Default | Description |
|---|---|---|
| `DB_PATH` | `<project>/bot.db` | Path to the SQLite database |
| `BACKUP_DIR` | `<project>/backups` | Directory for DB snapshots |
| `BACKUP_KEEP` | `7` | Number of recent backups to keep |
| `LOG_PATH` | `<project>/bot.log` | Path to the log file |

## Running

```bash
python main.py
```

## Running as a systemd service

Create `/etc/systemd/system/tgbot.service`:

```ini
[Unit]
Description=tgbot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/currencybot
ExecStart=/opt/currencybot/venv/bin/python /opt/currencybot/main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
systemctl daemon-reload
systemctl enable --now tgbot
systemctl status tgbot
```

Logs:

```bash
journalctl -u tgbot -f
```

## Bot commands and buttons

| Command / button | Description |
|---|---|
| `/start` | Greeting, reply keyboard and timezone prompt |
| 🕒 Изменить часовой пояс | Inline keyboard with UTC offsets and pagination |

Any plain text message is interpreted as an IANA timezone name
(`Europe/Moscow`, `Asia/Yekaterinburg`, etc.).

## Data & backups

- `bot.db` - SQLite database with the subscriber list
- `backups/` - timestamped snapshots (`bot_YYYYMMDD_HHMMSS.db.bak`),
  created via SQLite's online backup API for consistency
- `bot.log`, `bot.log.1`, … - rotating application logs

None of these should be committed to Git - see `.gitignore`.

## Notes on rate limits

- **CBR feed**: 1 request per day → completely free, no API key.
- **Telegram**: ~30 messages/second. `SEND_DELAY` keeps broadcasts under the
  limit even for large timezones.

## License

MIT