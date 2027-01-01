# SHIFT 2/2 — beta testing guide

## Before you start

SHIFT 2/2 is in active development. This repository does not currently publish a verified public demo URL. Run a local copy using the README instructions, or wait for the maintainer to share a verified test environment.

Use synthetic test information only. Do not enter real shift records, salary details, Telegram login codes, session tokens, or other personal information into a test deployment unless the maintainer has explicitly confirmed that the environment is private and its data handling is appropriate.

## Suggested test checklist

Use a separate test account and fictional dates, shifts, products, and amounts.

1. **Calendar:** check that the configured repeating cycle displays the expected day, night, recovery, and day-off sequence.
2. **Date override:** change one date manually, reload the app, and confirm the override remains.
3. **Extra shifts:** add an extra day or night shift and confirm it is reflected in the calendar and statistics.
4. **Production:** add a test production record using a preset and check its kilograms and points.
5. **Historical values:** change or remove the test preset and verify that the earlier test record still shows the original preset snapshot and calculated values.
6. **Earnings:** change the test rate per point and check the displayed estimate and monthly/yearly summaries.
7. **Goals:** add a fictional monthly goal and verify its progress.
8. **Backup:** download the JSON backup from settings. Confirm it contains only the test account's records. Keep the file private; it may contain sensitive personal data when used outside a test account.
9. **Session:** verify that logging out or an expired test session prevents access to protected data.

Do not test database migrations, destructive operations, or failure scenarios against a production database.

## What to report

Open a [bug report](https://github.com/DanilVibe/shift-2-2/issues/new?template=bug_report.yml) for reproducible defects, or a [feature request](https://github.com/DanilVibe/shift-2-2/issues/new?template=feature_request.yml) for product ideas.

For a useful bug report, include:
- device and browser (for example, iPhone / Safari);
- the app version or commit, if known;
- the screen and action that triggered the problem;
- expected result and actual result;
- minimal reproduction steps;
- whether it happens every time or intermittently.

## Privacy and security

- Never attach a real database, backup JSON, screenshot containing personal records, bot token, database URL, password, login code, or session token to a public issue.
- Redact names, Telegram IDs, dates tied to real work schedules, salary amounts, and other identifying details.
- Do not share a test account with anyone else.
- Report suspected security issues privately to the repository maintainer instead of publishing exploit details in a public issue.
- A local test database is disposable. Back up anything you intentionally need before removing it.

## Beta status

Passing automated tests does not mean a hosted service is available or production-ready. Before inviting external users, the maintainer should verify the deployment URL, HTTPS, persistent PostgreSQL configuration, backup and restore procedure, authentication, and a smoke test using a dedicated test account.
