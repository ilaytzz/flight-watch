# ✈️ Flight Watch

A daily flight-price tracker that searches flights from Tel Aviv to 14 European cities, works out the cheapest round trip for each destination, keeps a price history, and sends a Telegram alert **only when a price is unusually low**.

It runs by itself every day on GitHub Actions, with a second daily run as a backup in case GitHub delays or skips a scheduled run. You don't need to keep a computer on, and nobody has to check prices by hand.

> 🇮🇱 Hebrew setup guide (Telegram bot, GitHub Secrets, running on Windows): [docs/SETUP.he.md](docs/SETUP.he.md)

---

## What it does

- **Searches** one-way prices for every outbound and return date in a travel window, for each destination in `config.yaml`.
- **Builds round trips** by pairing outbound and return flights that fit the allowed trip length (3–7 nights by default), and keeps the cheapest pair per destination.
- **Stores history** of every run in SQLite: all quotes, the best trip per destination per day, and the alerts that were sent.
- **Detects deals** with two rules:
  - the best price is at least 20% below the **median of the last 30 runs** for that destination, or
  - the price is under a fixed threshold (600 ILS per person by default).
- **Avoids alert spam**: it won't send the same deal twice. A destination is only re-alerted if the price drops at least another 5%.
- **Reports problems**: if searches fail or get blocked, it sends a warning instead of failing silently.

## How it works

```
GitHub Actions (cron: 06:17 Israel time + an 18:17 backup run)
        │
        ▼
flight_watch.py
  1. collect_quotes()   one-way searches, randomized order, delays, retries
  2. best_trips()       cheapest valid out+return pair per destination
  3. find_deals()       compare with the 30-run median + fixed threshold
  4. send_telegram()    deal alert / first-run summary / warnings
        │
        ▼
data/prices.db (SQLite)  committed back to the repo after every run
```

## Engineering details

- **Reliability**
  - Failed searches go through a retry pass.
  - Repeated errors trigger a capped back-off, and several consecutive errors stop the run with a warning.
  - A **time budget** (`max_minutes`) saves partial results before the GitHub job timeout would discard them.
  - A second run on the same day keeps the earlier run's prices for any flight it couldn't fetch again.
- **Configurable**: all settings live in `config.yaml`, including destinations, travel window, trip length, passengers, direct flights only or with stops, alert thresholds and request pacing.
- **Tested offline**: `tests/` runs the full flow against a fake searcher, with no network. The tests cover deal detection, re-alert rules, blocking, back-off, the time budget, retries and same-day merging.
- **Safe to try**: `--dry-run` searches and prints the results without sending messages or changing alert state.
- **No secrets in code**: the Telegram token and chat ID come from environment variables, which are GitHub Secrets in CI.

## Tech stack

Python 3.12 · Playwright (Chromium) · [fast-flights](https://pypi.org/project/fast-flights/) (Google Flights query and parsing) · SQLite · PyYAML · Telegram Bot API · GitHub Actions · pytest

## Run it locally

```bash
pip install -r requirements.txt
python -m playwright install chromium
python flight_watch.py --dry-run          # search and print, no Telegram
python -m pytest tests                    # offline tests
```

To get alerts, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. See the [setup guide](docs/SETUP.he.md).

## Project structure

```
flight_watch.py              main script (search, trip building, storage, alerts)
config.yaml                  destinations, dates and alert rules
tests/test_logic.py          offline tests with a fake searcher
.github/workflows/daily.yml  daily scheduled run + saving price history
data/prices.db               price history (SQLite)
```

## Notes

Built as a personal tool, with AI-assisted development (Claude). This is a personal, low-volume project: searches are paced with delays and a capped number of requests per run.
