"""Offline tests: fake searcher, no network."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import flight_watch as fw  # noqa: E402

CFG = fw.load_config()
CFG["scraping"] = {"max_consecutive_errors": 3}


def make_searcher(factor=1.0, cheap_dest=None, cheap_factor=1.0):
    def s(cfg, frm, to, day):
        dest = to if frm == "TLV" else frm
        base = 300 + (hash(dest) % 100) + day.day * 3
        f = factor * (cheap_factor if dest == cheap_dest else 1)
        return int(base * f), "El Al", 0, "08:30"
    return s


def test_flow(tmp_path):
    con = fw.db_connect(tmp_path / "t.db")
    sent = []
    notify = lambda text, dry=False: sent.append(text)  # noqa: E731

    CFG["alert"]["absolute_max_price"] = 0
    # 6 normal days -> only the first-run summary
    for i in range(6):
        fw.run(CFG, con, searcher=make_searcher(), run_date=f"2026-12-{10+i:02d}",
               notify=notify)
    assert len(sent) == 1 and "התחיל" in sent[0]

    # Prague drops 35% -> exactly one alert, mentioning Prague with a link
    fw.run(CFG, con, searcher=make_searcher(cheap_dest="PRG", cheap_factor=0.65),
           run_date="2026-12-16", notify=notify)
    assert len(sent) == 2 and "פראג" in sent[1] and "google.com/travel/flights" in sent[1]
    assert "בודפשט" not in sent[1]

    # same price next day -> no repeated alert
    fw.run(CFG, con, searcher=make_searcher(cheap_dest="PRG", cheap_factor=0.65),
           run_date="2026-12-17", notify=notify)
    assert len(sent) == 2

    # trips respect nights + window
    best = fw.best_trips(CFG, fw.collect_quotes(CFG, make_searcher())[0])
    for t in best.values():
        assert 3 <= t.nights <= 7
        assert t.out.day >= date(2027, 2, 8) and t.ret.day <= date(2027, 2, 28)


def test_blocked(tmp_path):
    con = fw.db_connect(tmp_path / "b.db")
    sent = []

    def broken(cfg, frm, to, day):
        raise fw.BlockedError("captcha page")

    fw.time.sleep = lambda s: None
    fw.run(CFG, con, searcher=broken, run_date="2026-12-10",
           notify=lambda t, d=False: sent.append(t))
    assert len(sent) == 1 and "לא הצליח" in sent[0]


def test_isolated_errors_do_not_back_off(monkeypatch):
    """One failed search now and then must not cost a long sleep."""
    slept = []
    monkeypatch.setattr(fw.time, "sleep", lambda s: slept.append(s))
    n = [0]

    def flaky(cfg, frm, to, day):
        n[0] += 1
        if n[0] % 5 == 0:  # every 5th search fails, never twice in a row
            raise TypeError("odd page")
        return 400, "El Al", 0, "08:30"

    quotes, errors = fw.collect_quotes(CFG, flaky)
    assert len(errors) > 50 and len(quotes) > 300
    # no back-off for isolated errors, only the one pause before the retry pass
    assert slept == [CFG["scraping"].get("cooldown_sec", 240)]


def test_repeated_errors_back_off_capped(monkeypatch):
    slept = []
    monkeypatch.setattr(fw.time, "sleep", lambda s: slept.append(s))
    cfg = dict(CFG, scraping={"max_consecutive_errors": 10})

    def broken(cfg, frm, to, day):
        raise fw.BlockedError("captcha page")

    quotes, errors = fw.collect_quotes(cfg, broken)
    assert quotes == [] and "probably blocked" in errors[-1]
    # short capped back-offs plus exactly one longer cool-down, then give up
    assert slept.count(240) == 1
    assert max(s for s in slept if s != 240) <= 90


def test_time_budget_saves_partial_results(tmp_path, monkeypatch):
    """When time runs out the run stops early but still saves what it found."""
    clock = [0.0]
    monkeypatch.setattr(fw.time, "monotonic", lambda: clock[0])
    base = make_searcher()

    def slow(cfg, frm, to, day):
        clock[0] += 60  # each search "takes" a minute
        return base(cfg, frm, to, day)

    cfg = dict(CFG, scraping={"max_minutes": 100})
    con = fw.db_connect(tmp_path / "p.db")
    fw.run(cfg, con, searcher=slow, run_date="2026-12-10",
           notify=lambda t, d=False: None)
    n = con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
    assert 90 <= n <= 110  # stopped near 100 of 504 searches, and saved them


def test_failed_searches_are_retried(monkeypatch):
    monkeypatch.setattr(fw.time, "sleep", lambda s: None)
    seen = set()

    def first_time_fails(cfg, frm, to, day):
        if (frm, to, day) not in seen:
            seen.add((frm, to, day))
            if day.day % 4 == 0:
                raise fw.BlockedError("rate limited")
        return 400, "El Al", 0, "08:30"

    cfg = dict(CFG, scraping={"max_consecutive_errors": 1000})
    ok, _ = fw.collect_quotes(cfg, make_searcher())
    quotes, errors = fw.collect_quotes(cfg, first_time_fails)
    assert len(errors) > 0 and len(quotes) == len(ok)  # all recovered


def test_second_run_same_day_keeps_earlier_prices(tmp_path, monkeypatch):
    """The 13.12 bug: an evening run blocked after 46 searches replaced the
    afternoon's 184 prices with 14."""
    monkeypatch.setattr(fw.time, "sleep", lambda s: None)
    con = fw.db_connect(tmp_path / "s.db")
    quiet = lambda t, d=False: None  # noqa: E731
    fw.run(CFG, con, searcher=make_searcher(), run_date="2026-12-10", notify=quiet)
    full = con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
    best1 = dict(con.execute("SELECT dest, total FROM best").fetchall())

    def blocked(cfg, frm, to, day):
        raise fw.BlockedError("captcha page")

    fw.run(CFG, con, searcher=blocked, run_date="2026-12-10", notify=quiet)
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == full
    assert dict(con.execute("SELECT dest, total FROM best").fetchall()) == best1


# ------------------------------------------------ real-browser engine (offline)
def _browser_with_fake_google(pages):
    """BrowserFetcher whose google.com requests are answered locally."""
    import pytest
    try:
        b = fw.BrowserFetcher(headless=True)
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no browser here: {e}")
    calls = []

    def handle(route):
        calls.append(route.request.url)
        route.fulfill(status=200, content_type="text/html",
                      body=pages[min(len(calls), len(pages)) - 1])
    b._page.route("https://www.google.com/**", handle)
    return b, calls


VERIFY_THEN_OK = """<html><head><title>Verifying...</title></head><body>
<script>setTimeout(() => location.reload(), 300)</script></body></html>"""
RESULTS = """<html><head><title>Tel Aviv to Prague | Google Flights</title></head>
<body>RESULTS-PAGE</body></html>"""


def test_browser_waits_out_the_bot_check():
    b, calls = _browser_with_fake_google([VERIFY_THEN_OK, RESULTS])
    try:
        html = b.fetch({"tfs": "x", "hl": "en", "curr": "ILS"}, verify_wait_sec=10)
        assert "RESULTS-PAGE" in html and len(calls) == 2
        assert calls[0].startswith(fw.GFLIGHTS_URL + "?tfs=x")
    finally:
        b.close()


def test_browser_stuck_on_bot_check_is_reported_as_blocked(monkeypatch):
    stuck = "<html><head><title>Verifying...</title></head><body></body></html>"
    b, _ = _browser_with_fake_google([stuck])
    monkeypatch.setattr(fw, "_browser", b)
    monkeypatch.setattr(b, "fetch", lambda p, verify_wait_sec=25:
                        fw.BrowserFetcher.fetch(b, p, verify_wait_sec=1))
    import pytest
    try:
        with pytest.raises(fw.BlockedError, match="Verifying"):
            fw.search_one_way(dict(CFG, scraping={"engine": "browser"}),
                              "TLV", "PRG", date(2027, 2, 10))
    finally:
        fw.close_browser()
