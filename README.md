# Luna Telegram Cloud Bot

Standalone Telegram bot for **Geotab API + HOS only**.

It does not depend on the desktop Luna app, Excel, or downloaded Trips files.
It can run on a cloud worker, VPS, Docker host, Render, Railway, Fly.io, or any
always-on Python environment.

## What It Does

- Pulls live Geotab device data.
- Pulls latest Geotab `DutyStatusLog`.
- Attempts to pull HOS availability objects:
  - `DutyStatusAvailability`
  - `HosAvailability`
  - `UserHosAvailability`
  - `Availability`
- Shows raw Geotab duty status.
- Translates HOS status to dispatcher labels:
  - `Driving`
  - `On Duty`
  - `Off Duty`
  - `Break`
- Shows Rest / Driving / Workday / Cycle availability when Geotab returns it.
- Sends HOS warnings under the configured threshold.
- Sends stepped HOS notifications:
  - Rest available: `01:00`, `00:30`, `00:15`, `00:05`
  - Driving available: `02:00`, `01:00`, `00:30`, `00:05`
  - Workday available: `02:00`, `01:00`, `00:30`, `00:05`
  - Cycle available: under `15:00` only while the driver is `Driving` or `On Duty`
- HOS alert buttons:
  - Rest: `Driver took break`, `Ignore 30m`
  - Driving: `Driver used Adverse`, `Ignore 30m`
  - Workday: `Driver used 16h Exemption`, `Ignore 30m`
  - Cycle: `Ignore 10h`
- Stores snoozes and acknowledgments in SQLite.

## Telegram Commands

```text
/start
/whoami
/geotab
/hos
/warnings
/health
/driver name_or_unit
/refresh
```

## Required Environment Variables

```text
TELEGRAM_BOT_TOKEN
MYGEOTAB_USERNAME
MYGEOTAB_PASSWORD
MYGEOTAB_DATABASE
```

Optional alert thresholds:

```text
REST_ALERT_MINUTES=60,30,15,5
DRIVING_ALERT_MINUTES=120,60,30,5
WORKDAY_ALERT_MINUTES=120,60,30,5
CYCLE_ALERT_MINUTES=900
```

Recommended after testing:

```text
ALLOWED_CHAT_IDS=123456789
```

Use `/whoami` in Telegram to get your chat ID.

## Local Test

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python luna_cloud_bot.py
```

On Linux/macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python luna_cloud_bot.py
```

## Docker

```bash
docker build -t luna-telegram-cloud-bot .
docker run --env-file .env luna-telegram-cloud-bot
```

## Important Security Notes

- Do not paste the Telegram token into screenshots or logs.
- If the token was exposed, revoke it in BotFather and create a new one.
- Do not commit `.env`.
- Use `ALLOWED_CHAT_IDS` after testing so only your Telegram account or group can use the bot.

## Cloud Notes

This bot uses Telegram long polling through `getUpdates`. It does not require a
public HTTPS webhook URL. That makes it simpler for worker-style hosting.

Use an always-on worker. Serverless functions are not a good fit because this
bot keeps a polling loop running.
