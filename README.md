# SHIFT 2/2

A Telegram-first shift calendar and earnings tracker built with FastAPI, aiogram, and a lightweight mobile web app.

**Project status:** active development. The repository contains the application source; deployment, database configuration, and production health must be verified separately.

## What it does

- Generates a repeating work schedule from a configurable cycle (day, night, recovery, and day off).
- Lets a user override individual dates and record extra day or night shifts.
- Tracks production presets, pallet counts, kilograms, and points.
- Saves a snapshot of the production preset with each production record, so later preset edits do not rewrite historical calculations. Existing records are backfilled during the schema migration when their preset definition is still available.
- Saves schedule and product settings together in one database transaction.
- Calculates estimated earnings from points and a configurable rate.
- Stores monthly earnings goals and shows progress.
- Provides monthly and yearly summaries.
- Exports a user-scoped JSON backup of schedule, production history, goals, and settings from the settings screen.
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

The settings screen includes a personal JSON backup download. It exports only the authenticated user's schedule, production history, goals, and settings; login codes and session tokens are excluded. Download copies regularly and store them somewhere private. This export is a recovery copy, not an automatic restore workflow.

When `DATABASE_URL` is configured, the application now fails closed if PostgreSQL cannot be reached: it does not silently switch to a separate SQLite file. This protects against successful writes landing in a temporary database, but it means the app can become unavailable until the PostgreSQL connection is restored. Keep independent database backups; this behavior is not a backup strategy.

Never paste database URLs, bot tokens, session tokens, or private user records into issues or public commits.

## Security notes

- Telegram Web App requests are authenticated by validating Telegram's signed `initData`.
- One-time login codes expire after 10 minutes and are consumed atomically; each resulting session expires after 90 days.
- Telegram Web App `initData` is rejected if its timestamp is stale or materially in the future.
- Login attempts are rate-limited per client IP in process memory. The in-memory limit resets when the process restarts.
- Use HTTPS in production and keep all credentials in the hosting provider's secret environment variables.

## Public testing

The project is preparing for an external beta. **There is currently no public demo URL or hosted test environment documented here.** Do not enter real personal or payroll information into an unverified deployment. To test locally, follow the setup steps above and use synthetic data.

See [TESTING.md](TESTING.md) for a focused test checklist, privacy rules, and the information to include in feedback.

## Development

Install development dependencies and run the test suite:

```bash
pip install -r requirements-dev.txt
pytest -q
```

GitHub Actions runs the test suite on pushes and pull requests, including a PostgreSQL 16 integration check against a disposable CI database for legacy-schema migrations. The project remains under active development; passing tests do not replace production database backups or a deployment smoke test.

Bug reports and focused pull requests are welcome. Please do not include private production data in reports.

## License

This project is licensed under the [MIT License](LICENSE). You may use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the software, subject to the license terms.
