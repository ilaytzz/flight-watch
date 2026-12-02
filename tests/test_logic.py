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
