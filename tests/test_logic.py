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
    assert slept == []  # no back-off at all for isolated errors


def test_repeated_errors_back_off_capped(monkeypatch):
    slept = []
    monkeypatch.setattr(fw.time, "sleep", lambda s: slept.append(s))
    cfg = dict(CFG, scraping={"max_consecutive_errors": 10})

    def broken(cfg, frm, to, day):
        raise fw.BlockedError("captcha page")

    quotes, errors = fw.collect_quotes(cfg, broken)
    assert quotes == [] and "probably blocked" in errors[-1]
    assert slept and max(slept) <= 90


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
