# SHIFT 2/2

A Telegram-first shift calendar and earnings tracker built with FastAPI, aiogram, and a lightweight mobile web app.

**Project status:** active development. The repository contains the application source; deployment, database configuration, and production health must be verified separately.

## What it does

- Generates a repeating work schedule from a configurable cycle (day, night, recovery, and day off).
- Lets a user override individual dates and record extra day or night shifts.
- Tracks production presets, pallet counts, kilograms, and points.
- Calculates estimated earnings from points and a configurable rate.
- Stores monthly earnings goals and shows progress.
- Provides monthly and yearly summaries.
- Supports Telegram Web App authentication and one-time login codes for opening the web app outside Telegram.
- Uses PostgreSQL when `DATABASE_URL` is configured, with SQLite available for local development.

## Technology

- Python 3.12
- FastAPI + Uvicorn
- aiogram 3
- PostgreSQL via asyncpg
- SQLite via aiosqlite
- Plain HTML, CSS, and JavaScript for the mobile interface

## Run locally

1. Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

   On Windows, activate with `.venv\\Scripts\\activate`.

2. Copy `env.example` to `.env` and fill in your own values. Never commit real bot tokens or database credentials.

3. Start the server:

   ```bash
   uvicorn app:app --reload --host 127.0.0.1 --port 8000
   ```

4. Open `http://127.0.0.1:8000/health` to inspect the application and database status.

A Telegram bot requires a valid `BOT_TOKEN` and an HTTPS `APP_URL`. Local browser use without Telegram requires the one-time login flow from the bot.

## Configuration

| Variable | Required | Purpose |
| --- | --- | --- |
| `BOT_TOKEN` | For Telegram features | Token issued by BotFather |
| `APP_URL` | For Telegram Web App | Public HTTPS URL of the deployed app |
| `DATABASE_URL` | Recommended in production | PostgreSQL connection string |
| `DB_PATH` | SQLite only | Local SQLite file path |
| `RATE_PER_POINT` | No | Earnings rate per point; defaults to `1792` |

## Data and backups

User records are stored in the database, not in the Git repository. The repository does not contain production user data.

For production, configure PostgreSQL and take regular database backups. SQLite is suitable for local development or a deployment with a persistent disk. Do not assume an ephemeral container filesystem is durable.

**Important current limitation:** the current application code can fall back to local SQLite when PostgreSQL is unavailable. That fallback is not a substitute for a database backup and can cause writes to land outside the primary database. Production behavior around database outages is being reviewed before this project is considered production-hardened.

Never paste database URLs, bot tokens, session tokens, or private user records into issues or public commits.

## Security notes

- Telegram Web App requests are authenticated by validating Telegram's signed `initData`.
- One-time login codes expire and can be used once.
- Login attempts are rate-limited per client IP in process memory.
- Use HTTPS in production and keep all credentials in the hosting provider's secret environment variables.

## Development

The project is being prepared for stronger automated tests, safer database failure handling, and clearer contributor documentation. Until those checks are added and run, treat this repository as a work in progress.

Bug reports and focused pull requests are welcome. Please do not include private production data in reports.

## License

No license has been selected yet. Until a license is added, standard copyright restrictions apply and reuse is not automatically permitted.
