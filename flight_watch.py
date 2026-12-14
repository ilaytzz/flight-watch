"""Daily flight price watcher: TLV -> Europe.

Searches one-way prices (outbound + return) on Google Flights for every
date in the window, builds the cheapest round-trip combination per
destination, stores history in SQLite and sends a Telegram alert only
when a price is significantly lower than usual.

Usage:
    python flight_watch.py            # normal daily run
    python flight_watch.py --dry-run  # search + print, no Telegram, no alert state
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import statistics
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "prices.db"


# ---------------------------------------------------------------- config
def load_config(path: Path = ROOT / "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# ---------------------------------------------------------------- search
@dataclass
class Quote:
    direction: str  # "out" | "ret"
    dest: str
    day: date
    price: int
    airlines: str
    stops: int
    dep_time: str


class BlockedError(Exception):
    pass


GFLIGHTS_URL = "https://www.google.com/travel/flights"


class BrowserFetcher:
    """Loads Google Flights in a real Chromium, one tab reused for all searches.

    Google answers plain HTTP clients from GitHub's servers with a
    "Verifying..." bot check. A real browser runs that check's JavaScript and
    keeps the resulting cookies, so later searches go straight through.
    """

    def __init__(self, headless: bool | None = None):
        from playwright.sync_api import sync_playwright
        if headless is None:  # visible browser under xvfb-run, headless otherwise
            headless = not os.environ.get("DISPLAY")
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=headless, args=["--disable-blink-features=AutomationControlled"])
        self._ctx = self._browser.new_context(
            locale="en-US", timezone_id="Asia/Jerusalem",
            viewport={"width": 1366, "height": 900})
        self._page = self._ctx.new_page()

    def fetch(self, params: dict, verify_wait_sec: int = 25) -> str:
        url = GFLIGHTS_URL + "?" + urllib.parse.urlencode(params)
        page = self._page
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        if page.title().startswith("Verifying"):
            # let the bot check finish and reload into the real results page
            try:
                page.wait_for_function(
                    "!document.title.startsWith('Verifying')",
                    timeout=verify_wait_sec * 1000)
                page.wait_for_load_state("domcontentloaded", timeout=30_000)
            except Exception:  # noqa: BLE001  still verifying -> caller sees a block
                pass
        return page.content()

    def close(self):
        for f in (self._ctx.close, self._browser.close, self._pw.stop):
            try:
                f()
            except Exception:  # noqa: BLE001
                pass


_browser: BrowserFetcher | None = None


def fetch_html(cfg: dict, q) -> str:
    """Page HTML for a query, through a real browser or plain HTTP (config)."""
    global _browser
    if cfg.get("scraping", {}).get("engine", "browser") == "browser":
        if _browser is None:
            _browser = BrowserFetcher()
        return _browser.fetch(q.params())
    from fast_flights.fetcher import fetch_flights_html
    return fetch_flights_html(q)


def close_browser():
    global _browser
    if _browser is not None:
        _browser.close()
        _browser = None


def search_one_way(cfg: dict, frm: str, to: str, day: date):
    """Returns the cheapest flight for one date, or None if no flights."""
    from fast_flights import FlightQuery, FlightsNotFound, Passengers, create_query
    from fast_flights.parser import parse

    q = create_query(
        flights=[FlightQuery(date=day.isoformat(), from_airport=frm, to_airport=to)],
        trip="one-way",
        passengers=Passengers(adults=cfg.get("adults", 1)),
        currency=cfg.get("currency", "ILS"),
        language="en",
        max_stops=cfg.get("max_stops"),
    )
    html = fetch_html(cfg, q)
    try:
        res = parse(html)
    except FlightsNotFound:
        return None
    except (AttributeError, IndexError, TypeError, json.JSONDecodeError) as e:
        # Page did not contain flight data -> captcha / consent / block page.
        # Keep the page title so the log shows what Google actually sent.
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        title = (m.group(1).strip()[:80] if m else "no title")
        if "Google Flights" in title and isinstance(e, (TypeError, IndexError)):
            return None  # real results page with no usable flight (e.g. no direct)
        raise BlockedError(f"unexpected page for {frm}->{to} {day}: "
                           f"title={title!r} size={len(html)} ({type(e).__name__})")

    if not res:
        return None
    best = min(res, key=lambda f: f.price)
    names = {a.code: a.name for a in getattr(res, "metadata", None).airlines} \
        if getattr(res, "metadata", None) else {}
    first = best.flights[0]
    h, m = first.departure.time
    return best.price, ", ".join(names.get(a, a) for a in best.airlines), \
        len(best.flights) - 1, f"{h:02d}:{m:02d}"


def collect_quotes(cfg: dict, searcher=search_one_way) -> tuple[list[Quote], list[str]]:
    if searcher is search_one_way:
        import fast_flights  # noqa: F401  fail fast on a broken install, not as "blocked"
    start = date.fromisoformat(cfg["window_start"])
    end = date.fromisoformat(cfg["window_end"])
    origin = cfg["origin"]
    sc = cfg.get("scraping", {})
    dmin, dmax = sc.get("delay_min_sec", 3), sc.get("delay_max_sec", 7)
    max_err = sc.get("max_consecutive_errors", 6)
    # stop early and keep what we have, before the GitHub job timeout kills
    # the run and every price collected so far is lost
    deadline = time.monotonic() + sc.get("max_minutes", 95) * 60

    # outbound can't be on the last days, return can't be on the first days
    min_n = cfg.get("min_nights", 1)
    out_days = list(daterange(start, end - timedelta(days=min_n)))
    ret_days = list(daterange(start + timedelta(days=min_n), end))

    tasks = []
    for d in cfg["destinations"]:
        tasks += [("out", d["code"], origin, d["code"], day) for day in out_days]
        tasks += [("ret", d["code"], d["code"], origin, day) for day in ret_days]
    random.shuffle(tasks)  # looks less like a bot than a strict sequence

    cooldown = sc.get("cooldown_sec", 240)
    quotes, errors = [], []
    failed: list = []
    stopped = False

    def one_pass(todo, label):
        nonlocal stopped
        consecutive = 0
        for i, task in enumerate(todo, 1):
            direction, dest, frm, to, day = task
            try:
                r = searcher(cfg, frm, to, day)
                consecutive = 0
                if r:
                    price, airlines, stops, dep = r
                    quotes.append(Quote(direction, dest, day, price, airlines, stops, dep))
            except ImportError:
                raise
            except Exception as e:  # noqa: BLE001
                consecutive += 1
                failed.append(task)
                errors.append(f"{type(e).__name__}: {str(e)[:200]}")
                if consecutive >= max_err:
                    errors.append(f"stopped after {consecutive} consecutive errors "
                                  f"({i}/{len(todo)} {label} done) - probably blocked")
                    stopped = True
                    return
                if consecutive == max(2, max_err // 2):
                    # errors in a row look like rate limiting: pause for a few
                    # minutes and let Google cool down instead of giving up
                    print(f"  {consecutive} errors in a row - cooling down "
                          f"{cooldown}s", flush=True)
                    time.sleep(cooldown)
                elif consecutive >= 2:
                    time.sleep(min(20 * consecutive, 90))
            if searcher is search_one_way:
                time.sleep(random.uniform(dmin, dmax))
            if i % 50 == 0:
                print(f"  {i}/{len(todo)} {label}, {len(quotes)} prices", flush=True)
            if time.monotonic() > deadline:
                errors.append(f"time budget reached after {i}/{len(todo)} {label} "
                              "- saving partial results")
                print(errors[-1], flush=True)
                stopped = True
                return

    one_pass(tasks, "searches")
    # one more try for the searches that failed, after a pause
    retry, failed = failed, []
    if retry and not stopped and time.monotonic() + cooldown < deadline:
        print(f"retrying {len(retry)} failed searches after {cooldown}s", flush=True)
        time.sleep(cooldown)
        before = len(quotes)
        one_pass(retry, "retries")
        print(f"retry recovered {len(quotes) - before} prices", flush=True)
    kinds = Counter(e.split(":", 1)[0] for e in errors)
    if kinds:
        print("error types:", dict(kinds.most_common()), flush=True)
        for e in errors[:5]:
            print("  e.g.", e, flush=True)
    return quotes, errors


# ---------------------------------------------------------------- combine
@dataclass
class Trip:
    dest: str
    total: int
    out: Quote
    ret: Quote

    @property
    def nights(self) -> int:
        return (self.ret.day - self.out.day).days


def best_trips(cfg: dict, quotes: list[Quote]) -> dict[str, Trip]:
    min_n, max_n = cfg.get("min_nights", 1), cfg.get("max_nights", 30)
    by = {}
    for q in quotes:
        by.setdefault((q.dest, q.direction), []).append(q)
    best: dict[str, Trip] = {}
    for d in cfg["destinations"]:
        code = d["code"]
        for o in by.get((code, "out"), []):
            for r in by.get((code, "ret"), []):
                n = (r.day - o.day).days
                if min_n <= n <= max_n:
                    t = Trip(code, o.price + r.price, o, r)
                    if code not in best or t.total < best[code].total:
                        best[code] = t
    return best


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
  run_date TEXT, direction TEXT, dest TEXT, day TEXT,
  price INTEGER, airlines TEXT, stops INTEGER, dep_time TEXT);
CREATE TABLE IF NOT EXISTS best (
  run_date TEXT, dest TEXT, total INTEGER, out_day TEXT, ret_day TEXT,
  PRIMARY KEY (run_date, dest));
CREATE TABLE IF NOT EXISTS alerts (
  sent_at TEXT, dest TEXT, total INTEGER, out_day TEXT, ret_day TEXT);
"""


def db_connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def save_run(con, run_date: str, quotes: list[Quote], best: dict[str, Trip]):
    con.execute("DELETE FROM quotes WHERE run_date=?", (run_date,))
    con.execute("DELETE FROM best WHERE run_date=?", (run_date,))
    con.executemany(
        "INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?)",
        [(run_date, q.direction, q.dest, q.day.isoformat(), q.price, q.airlines,
          q.stops, q.dep_time) for q in quotes])
    con.executemany(
        "INSERT OR REPLACE INTO best VALUES (?,?,?,?,?)",
        [(run_date, t.dest, t.total, t.out.day.isoformat(), t.ret.day.isoformat())
         for t in best.values()])
    con.commit()


def load_quotes(con, run_date: str) -> list[Quote]:
    rows = con.execute(
        "SELECT direction, dest, day, price, airlines, stops, dep_time "
        "FROM quotes WHERE run_date=?", (run_date,)).fetchall()
    return [Quote(d, dest, date.fromisoformat(day), p, a, s, t)
            for d, dest, day, p, a, s, t in rows]


def history(con, dest: str, before: str, limit: int = 30) -> list[int]:
    rows = con.execute(
        "SELECT total FROM best WHERE dest=? AND run_date<? "
        "ORDER BY run_date DESC LIMIT ?", (dest, before, limit)).fetchall()
    return [r[0] for r in rows]


def last_alert(con, dest: str):
    return con.execute(
        "SELECT total, out_day, ret_day FROM alerts WHERE dest=? "
        "ORDER BY sent_at DESC LIMIT 1", (dest,)).fetchone()


# ---------------------------------------------------------------- decide
def find_deals(cfg: dict, con, run_date: str, best: dict[str, Trip]):
    a = cfg.get("alert", {})
    drop = a.get("drop_pct", 20) / 100
    min_hist = a.get("min_history", 5)
    abs_max = a.get("absolute_max_price", 0) or 0
    realert = a.get("realert_drop_pct", 5) / 100

    deals = []
    for code, t in best.items():
        hist = history(con, code, run_date)
        median = statistics.median(hist) if len(hist) >= min_hist else None
        reasons = []
        if median and t.total <= median * (1 - drop):
            reasons.append(f"{round((1 - t.total / median) * 100)}% מתחת לרגיל "
                           f"(חציון {int(median)})")
        if abs_max and t.total <= abs_max:
            reasons.append(f"מתחת לסף {abs_max}")
        if not reasons:
            continue
        prev = last_alert(con, code)
        if prev and t.total > prev[0] * (1 - realert):
            continue  # already alerted about a similar price
        deals.append((t, reasons, median))
    return deals


def record_alerts(con, deals):
    now = datetime.now().isoformat(timespec="seconds")
    con.executemany("INSERT INTO alerts VALUES (?,?,?,?,?)",
                    [(now, t.dest, t.total, t.out.day.isoformat(),
                      t.ret.day.isoformat()) for t, _, _ in deals])
    con.commit()


# ---------------------------------------------------------------- messages
def gflights_link(cfg: dict, t: Trip) -> str:
    try:
        from fast_flights import FlightQuery, Passengers, create_query
        q = create_query(
            flights=[FlightQuery(date=t.out.day.isoformat(), from_airport=cfg["origin"],
                                 to_airport=t.dest),
                     FlightQuery(date=t.ret.day.isoformat(), from_airport=t.dest,
                                 to_airport=cfg["origin"])],
            trip="round-trip", passengers=Passengers(adults=cfg.get("adults", 1)),
            currency=cfg.get("currency", "ILS"), language="he",
            max_stops=cfg.get("max_stops"))
        return q.url()
    except Exception:  # noqa: BLE001
        text = (f"Flights from {cfg['origin']} to {t.dest} on {t.out.day} "
                f"returning {t.ret.day}")
        return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(text)


def fmt_day(d: date) -> str:
    days = ["ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "ש׳", "א׳"]
    return f"{d.day}.{d.month} ({days[d.weekday()]})"


def deal_message(cfg: dict, deals) -> str:
    names = {d["code"]: d["name"] for d in cfg["destinations"]}
    cur = cfg.get("currency", "ILS")
    lines = ["✈️ <b>נמצאו מחירים זולים!</b>", ""]
    for t, reasons, _ in sorted(deals, key=lambda x: x[0].total):
        lines += [
            f"<b>{names.get(t.dest, t.dest)}</b>: {t.total} {cur} הלוך-חזור ({t.nights} לילות)",
            f"הלוך {fmt_day(t.out.day)} {t.out.dep_time}: {t.out.price} {cur}, {t.out.airlines}",
            f"חזור {fmt_day(t.ret.day)} {t.ret.dep_time}: {t.ret.price} {cur}, {t.ret.airlines}",
            "למה: " + ", ".join(reasons),
            gflights_link(cfg, t),
            "",
        ]
    return "\n".join(lines)


def summary_message(cfg: dict, best: dict[str, Trip], title: str) -> str:
    names = {d["code"]: d["name"] for d in cfg["destinations"]}
    cur = cfg.get("currency", "ILS")
    lines = [f"📊 <b>{title}</b>", ""]
    for t in sorted(best.values(), key=lambda t: t.total):
        lines.append(f"{names.get(t.dest, t.dest)}: {t.total} {cur} "
                     f"({fmt_day(t.out.day)} עד {fmt_day(t.ret.day)})")
    return "\n".join(lines)


def send_telegram(text: str, dry_run: bool = False):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    print("\n" + text + "\n")
    if dry_run or not token or not chat:
        if not dry_run:
            print("(TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set - printed only)")
        return
    for i in range(0, len(text), 3900):  # Telegram limit 4096 chars
        data = urllib.parse.urlencode({
            "chat_id": chat, "text": text[i:i + 3900], "parse_mode": "HTML",
            "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30)


# ---------------------------------------------------------------- main
def run(cfg: dict, con, dry_run: bool = False, searcher=search_one_way,
        run_date: str | None = None, notify=send_telegram):
    run_date = run_date or date.today().isoformat()
    if date.today() > date.fromisoformat(cfg["window_start"]):
        print("Travel window already started - nothing to check.")
        return

    first_run = con.execute("SELECT COUNT(*) FROM best").fetchone()[0] == 0
    quotes, errors = collect_quotes(cfg, searcher)
    fresh = len(quotes)
    # a second run on the same day must not wipe out the first one's prices:
    # keep earlier quotes for any flight this run could not get
    got = {(q.direction, q.dest, q.day) for q in quotes}
    earlier = [q for q in load_quotes(con, run_date)
               if (q.direction, q.dest, q.day) not in got]
    if earlier:
        print(f"kept {len(earlier)} prices from an earlier run today", flush=True)
    quotes += earlier
    best = best_trips(cfg, quotes)
    print(f"{len(quotes)} prices, {len(best)} destinations with a trip, {len(errors)} errors")

    if not quotes:
        notify("⚠️ מעקב הטיסות לא הצליח לקבל מחירים היום.\n"
               + "\n".join(errors[-3:]), dry_run)
        return

    deals = find_deals(cfg, con, run_date, best)
    if not dry_run:
        save_run(con, run_date, quotes, best)

    if first_run:
        notify(summary_message(cfg, best, "מעקב הטיסות התחיל. המחירים הנוכחיים "
                                          "(הלוך-חזור לאדם):"), dry_run)
    if deals:
        notify(deal_message(cfg, deals), dry_run)
        if not dry_run:
            record_alerts(con, deals)
    if any("probably blocked" in e for e in errors):
        notify("⚠️ מעקב הטיסות נעצר באמצע כי Google כנראה חוסם. "
               f"הריצה הביאה {fresh} מחירים (סה״כ להיום: {len(quotes)}).", dry_run)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    args = ap.parse_args()
    cfg = load_config(Path(args.config))
    con = db_connect()
    try:
        run(cfg, con, dry_run=args.dry_run)
    except Exception as e:  # noqa: BLE001
        send_telegram(f"⚠️ מעקב הטיסות נכשל: {e!r}"[:500], args.dry_run)
        raise
    finally:
        close_browser()
        con.close()


if __name__ == "__main__":
    sys.exit(main())
