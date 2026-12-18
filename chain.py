"""Self-scheduling runner for GitHub Actions. NO ORDERS: it only starts the paper bot (live7.py).

GitHub's own timer started runs hours late, so the bot keeps itself awake: each run works or waits for up to
~5 h 40 min (GitHub's job limit is 6 h), and the workflow then starts the next run itself.
Runs end at 08:40 IST before a trading day, so a fresh run is in place well before the market opens,
and at 12:30 during a trading day (the noon hand-over; the gap is rebuilt from 1-minute history).

    python chain.py            # one link of the chain
    python chain.py --plan     # print what it would do now, without waiting or logging in
"""
import os, sys, json, time, datetime as dt
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())
import live7

LIFE = dt.timedelta(minutes=int(os.environ.get("CHAIN_MINUTES", "340")))
WAKE, HANDOVER, CLOSE = dt.time(8, 40), dt.time(12, 30), dt.time(15, 31)


def log(m):
    print(f"[{live7.now():%Y-%m-%d %H:%M:%S}] {m}", flush=True)


def done_today(day):
    p = live7.STATE
    if not p.exists():
        return False
    last = json.loads(p.read_text()).get("last")
    return bool(last and last[0] == day.isoformat() and last[1] >= 374)


def next_wake(t):
    """the next trading day's 08:40 strictly after t."""
    cal = live7.Cal(live7.holidays())
    d = t.date()
    if t.time() >= WAKE or not cal.trading(d):
        d = cal.next_days(d, 1)[0]
    return dt.datetime.combine(d, WAKE)


def plan(t, start):
    """('work', until) or ('sleep', wake_time)."""
    end = start + LIFE
    active, why = live7.active_today()
    if active and WAKE <= t.time() < CLOSE and not done_today(t.date()):
        until = HANDOVER if t.time() < HANDOVER else None
        if until is None and end.time() < CLOSE and end.date() == t.date():
            until = (end - dt.timedelta(minutes=2)).time().replace(second=0, microsecond=0)
        return "work", until, why
    w = next_wake(t)
    return "sleep", min(w, end), why


logged_in = False
FAILS = live7.OUT / "login_fails.json"          # at most 2 login attempts a day: never risk an ICICI lock-out


def login():
    """True if logged in. Failed attempts are counted per day across runs."""
    global logged_in
    if logged_in:
        return True
    day = live7.now().date().isoformat()
    f = json.loads(FAILS.read_text()) if FAILS.exists() else {}
    if f.get(day, 0) >= 2:
        return False
    try:
        import breeze_login_auto as bla
        log("logging in to Breeze (headless) ...")
        tok = bla.get_session_token(force_refresh=True)
    except Exception as e:
        f = {day: f.get(day, 0) + 1}
        live7.OUT.mkdir(parents=True, exist_ok=True)
        FAILS.write_text(json.dumps(f))
        log(f"BREEZE LOGIN FAILED (attempt {f[day]} of 2 today): {str(e)[:300]}")
        return False
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{tok}", flush=True)
    os.environ["BREEZE_SESSION"] = tok
    logged_in = True
    log("login OK")
    return True


def main():
    start = live7.now()
    if "--plan" in sys.argv:
        print(plan(start, start))
        return
    log(f"chain link started; it hands over by {start + LIFE:%Y-%m-%d %H:%M}")
    while live7.now() < start + LIFE - dt.timedelta(minutes=1):
        t = live7.now()
        kind, x, why = plan(t, start)
        if kind == "work":
            log(f"trading work today ({why}); stop at {x or '15:30'}")
            if not login():
                w = min(next_wake(t), start + LIFE)
                log(f"no Breeze login today - nothing traded. Waiting until {w:%a %d %b %H:%M}")
                while live7.now() < w:
                    time.sleep(min(300, max(1, (w - live7.now()).total_seconds())))
                if w.time() == WAKE:
                    return
                continue
            live7.run(until=x.strftime("%H:%M") if x else None, resume=True)
            if x and live7.now().time() >= x:
                log("hand-over time reached - ending this link")
                return
            if not done_today(t.date()) and live7.now().time() < CLOSE:
                time.sleep(60)                     # bot returned early (e.g. login trouble): retry shortly
            continue
        if x <= t:
            break
        log(f"{why}. sleeping until {x:%a %d %b %H:%M}")
        while live7.now() < x:
            time.sleep(min(300, max(1, (x - live7.now()).total_seconds())))
        if x.time() == WAKE:
            log("08:40 - ending this link so a fresh one covers the trading day")
            return
    log("link lifetime used up - handing over")


if __name__ == "__main__":
    main()
