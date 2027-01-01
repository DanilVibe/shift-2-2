# Contributing

Thanks for helping improve SHIFT 2/2.

## Before opening an issue
- Search existing issues to avoid duplicates.
- Include the app version or commit when relevant.
- Never include bot tokens, database URLs, session cookies, or personal shift/pay data.

## Reporting a bug
Describe what you expected, what happened, and the steps to reproduce it. Remove personal information from screenshots and logs.

## Proposing a change
For larger changes, open an issue first so the scope can be discussed. Keep pull requests focused and include tests for changed behavior.

## Local checks
Install dependencies with `pip install -r requirements.txt -r requirements-dev.txt`, then run `pytest -q`. If you change the web interface, check the inline JavaScript syntax with Node.js.

## Data safety
Use a disposable local database for development and tests. Do not test migrations against a real user's database. Back up any local data before experimenting.
