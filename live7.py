"""Live feed for the seven-strategy PAPER engine (engine7.py). NO ORDERS ARE EVER PLACED.
The only Breeze calls here are read-only: quotes, websocket prices, historical candles, margin calculator.

    python live7.py                    # whole day (hosts without a job time limit)
    python live7.py --until 12:30      # morning job: stop and save state at 12:30
    python live7.py --resume           # afternoon job: continue from the saved state
"""
import os, sys, json, math, time, queue, threading, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import engine7 as E7

IST = ZoneInfo("Asia/Kolkata")
HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("PAPER_DIR", HERE / "paper"))
STATE = OUT / "state7.json"
TRADES = OUT / "trades7.csv"
REST_CAP = 6000                      # Breeze allows ~10k calls a day; keep well clear


def now():
    return dt.datetime.now(IST).replace(tzinfo=None)


def bar_of(ts):                      # bar index of a wall-clock time (bar t = minute 09:15+t)
    return int((ts - ts.replace(hour=9, minute=15, second=0, microsecond=0)).total_seconds() // 60)


# ====================================================================== calendar
def holidays():
    p = HERE / "holidays.json"
    h = set(json.loads(p.read_text())) if p.exists() else set()
    try:                                                    # refresh from NSE when reachable (often 403 abroad)
        import requests
        s = requests.Session()
        H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json", "Referer": "https://www.nseindia.com/"}
        s.get("https://www.nseindia.com/", headers=H, timeout=10)
        r = s.get("https://www.nseindia.com/api/holiday-master?type=trading", headers=H, timeout=10)
        new = {dt.datetime.strptime(x["tradingDate"], "%d-%b-%Y").date().isoformat() for x in r.json()["FO"]}
        if new - h:
            h |= new
            p.write_text(json.dumps(sorted(h), indent=0))
    except Exception:
        pass
    return h


class Cal:
    def __init__(self, hol):
        self.hol = hol

    def trading(self, d):
        return d.weekday() < 5 and d.isoformat() not in self.hol

    def next_days(self, d, n):
        o, x = [], d
        while len(o) < n:
            x += dt.timedelta(days=1)
            if self.trading(x):
                o.append(x)
        return o

    def prev_days(self, d, n):
        o, x = [], d
        while len(o) < n:
            x -= dt.timedelta(days=1)
            if self.trading(x):
                o.append(x)
        return o[::-1]

    def expiry(self, d):
        """nearest weekly NIFTY expiry on/after d: the Tuesday, or the trading day before it if a holiday."""
        e = d + dt.timedelta(days=(1 - d.weekday()) % 7)
        while not self.trading(e) and e > d:
            e -= dt.timedelta(days=1)
        if e < d or not self.trading(e):
            return self.expiry(d + dt.timedelta(days=7 - d.weekday()))
        return e

    def left(self, d, e):
        return sum(1 for x in self.next_days(d, 8) if x <= e)


# ====================================================================== Breeze (read-only)
def call(fn, t=15, **kw):
    out = {}
    th = threading.Thread(target=lambda: out.update(r=fn(**kw)), daemon=True)
    th.start()
    th.join(t)
    return out.get("r")


class Feed:
    def __init__(self, api, log):
        self.api, self.log, self.n = api, log, 0

    def _q(self, **kw):
        if self.n >= REST_CAP:
            return None
        self.n += 1
        time.sleep(0.15)
        return call(self.api.get_quotes, **kw)

    def spot(self):
        r = self._q(stock_code="NIFTY", exchange_code="NSE", product_type="cash", expiry_date="", right="", strike_price="")
        try:
            x = r["Success"][0]
            return float(x["ltp"]), float(x.get("open") or 0), str(x.get("ltt") or "")
        except Exception:
            return None

    def opt(self, exp, k, r):
        q = self._q(stock_code="NIFTY", exchange_code="NFO", product_type="options",
                    expiry_date=f"{exp:%Y-%m-%d}T06:00:00.000Z", right="call" if r == 0 else "put",
                    strike_price=str(int(k)))
        try:
            x = q["Success"][0]
            return float(x["ltp"]), float(x.get("best_bid_price") or 0), float(x.get("best_offer_price") or 0)
        except Exception:
            return None

    def hist(self, day, exp=None, k=None, r=None):
        """375 one-minute closes (nan where no trade). bar 0 = 09:15."""
        f = "%Y-%m-%dT%H:%M:%S.000Z"
        kw = dict(interval="1minute", from_date=dt.datetime.combine(day, dt.time(9, 15)).strftime(f),
                  to_date=dt.datetime.combine(day, dt.time(15, 30)).strftime(f), stock_code="NIFTY",
                  exchange_code="NSE" if k is None else "NFO", product_type="cash" if k is None else "options")
        if k is not None:
            kw.update(expiry_date=f"{exp:%Y-%m-%d}T07:00:00.000Z", strike_price=str(int(k)),
                      right="call" if r == 0 else "put")
        a = np.full(375, np.nan)
        for attempt in range(2):
            self.n += 1
            time.sleep(0.3)
            res = call(self.api.get_historical_data_v2, t=20, **kw)
            rows = (res or {}).get("Success") or []
            if rows:
                break
            time.sleep(2)
        for x in rows:
            try:
                ts = dt.datetime.fromisoformat(str(x["datetime"])[:19])
                t = bar_of(ts)
                if 0 <= t < 375 and float(x["close"]) > 0:
                    a[t] = float(x["close"])
            except Exception:
                pass
        return a

    def margin(self, exp, legs):
        try:
            pl = [{"strike_price": str(int(L["k"])), "quantity": str(E7.LOT), "right": "call" if L["r"] == 0 else "put",
                   "product": "options", "action": "sell" if L["q"] < 0 else "buy",
                   "price": str(round(float(L.get("entry") or 0), 2)), "expiry_date": f"{exp:%Y-%m-%d}T07:00:00.000Z",
                   "stock_code": "NIFTY", "cover_order_flow": "N", "fresh_order_type": "N", "cover_limit_rate": "0",
                   "cover_sltp_price": "0", "fresh_limit_rate": "0", "open_quantity": "0"} for L in legs]
            self.n += 1
            r = call(self.api.margin_calculator, t=10, payload=pl, exchange_code="NFO")
            s = (r or {}).get("Success") or {}
            return round(float(s.get("span_margin_required") or 0) + float(s.get("non_span_margin_required") or 0))
        except Exception:
            return None


def breeze_api():
    from breeze_connect import BreezeConnect
    k, s, tok = os.environ.get("BREEZE_API_KEY"), os.environ.get("BREEZE_API_SECRET"), os.environ.get("BREEZE_SESSION")
    if not (k and s and tok):
        sys.path.insert(0, str(HERE.parent))
        from quant_fresh.data.sources import Breeze       # local machine fallback
        return Breeze().api
    api = BreezeConnect(api_key=k)
    api.generate_session(api_secret=s, session_token=tok)
    return api


# ====================================================================== stores
class HistStore(E7.Store):
    """a day rebuilt from Breeze 1-minute history (used for gaps and the skew history)."""

    def __init__(self, feed, day, exp, upto=374):
        self.feed, self.exp, self.upto = feed, exp, upto
        sp = feed.hist(day)
        ok = np.where(sp > 0)[0]
        K = round(float(sp[ok[0]]) / E7.STEP) * E7.STEP if len(ok) else 0.0
        super().__init__(day, K)
        self.spot_raw = sp
        self.spot_raw[upto + 1:] = np.nan

    def load(self, key):
        a = self.feed.hist(self.day, self.exp, *key)
        a[self.upto + 1:] = np.nan
        return a


class LiveStore(E7.Store):
    """live minute bars. A price the feed has not seen yet is first filled from today's 1-minute history."""

    def __init__(self, day, K, feed, exp):
        super().__init__(day, K)
        self.feed, self.exp = feed, exp

    def load(self, key):
        a = self.feed.hist(self.day, self.exp, *key)
        a[max(0, bar_of(now())):] = np.nan               # only completed bars
        return a


# ====================================================================== output
def write_trade(p, log):
    new = not TRADES.exists()
    legs = " ".join(f"{'S' if L['q'] < 0 else 'B'}{int(L['k'])}{'CE' if L['r'] == 0 else 'PE'}"
                    f"@{L.get('entry')}/{L.get('exit')}" for L in p["legs"])
    with TRADES.open("a", encoding="utf-8") as f:
        if new:
            f.write("strategy,day_in,entered,exit_day,status,net_model,net_real,net_model_ref,margin_est,gap_filled,legs\n")
        f.write(f"{p['sid']},{p['day0']},{p.get('entered', '')},{p['exit_day']},{p['status']},{p.get('net_model')},"
                f"{p.get('net_real')},{p.get('net_model_ref')},{p.get('margin')},{int(bool(p.get('gap')))},{legs}\n")
    log(f"[{p['sid']}] RESULT {p['status']}  model Rs {p.get('net_model')}  real Rs {p.get('net_real')}")


def summary():
    import pandas as pd
    if not TRADES.exists():
        return
    t = pd.read_csv(TRADES)
    t = t[t.status == "closed"]
    L = ["# Paper results: seven strategies (no real orders)", "",
         f"Updated {now():%Y-%m-%d %H:%M} IST. Rupees for 1 lot (65) at the actual index level.", "",
         "**Pass** = average real P&L per trade above zero after the minimum number of trades.  ",
         "**Fail** = cumulative real P&L falls below the strategy's worst backtest drawdown (fixed in advance).", "",
         "| | Strategy | Trades | Wins | Model Rs | Real Rs | Avg real | Max drawdown | Fail line | Min trades | Status |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    MIN = {"A": 12, "B": 12, "C": 12, "D": 20, "E": 12, "F": 12, "G": 12}
    for sid, c in E7.STRATS.items():
        g = t[t.strategy == sid]
        real = g.net_real.fillna(g.net_model)          # gap-filled trades fall back to the model fill
        eq = real.cumsum()
        dd = float((eq - eq.cummax().clip(lower=0)).min()) if len(g) else 0.0
        status = "waiting"
        if len(g):
            status = "running"
            if eq.min() <= E7.FAIL_DD[sid]:
                status = "**FAIL**"
            elif len(g) >= MIN[sid]:
                status = "**PASS**" if real.mean() > 0 else "**FAIL** (avg <= 0)"
        L.append(f"| {sid} | {c['name']} | {len(g)} | {int((real > 0).sum())} | {g.net_model.sum():,.0f} | "
                 f"{real.sum():,.0f} | {real.mean() if len(g) else 0:,.0f} | {dd:,.0f} | {E7.FAIL_DD[sid]:,} | "
                 f"{MIN[sid]} | {status} |")
    L += ["", "A and C trade almost the same thing at almost the same time: their results are not independent.",
          "Real = sell at bid, buy at ask, at that moment. Model = the backtest's own fill rule (incl. assumed slippage).",
          "gap_filled = 1 in trades7.csv means part of that trade was rebuilt from 1-minute history "
          "(the cloud job started late or restarted), so its real fill is the model fill."]
    (OUT / "SUMMARY.md").write_text("\n".join(L) + "\n", encoding="utf-8")


# ====================================================================== main
def active_today():
    """(bool, reason): is there anything for A-G to do today? Checked before logging in."""
    day = now().date()
    cal = Cal(holidays())
    if not cal.trading(day):
        return False, "not a trading day"
    exp = cal.expiry(day)
    left = cal.left(day, exp)
    state = json.loads(STATE.read_text()) if STATE.exists() else {"pos": []}
    if left > 2 and not state["pos"]:
        return False, f"expiry {exp} is {left} sessions away and nothing is open: A-G have nothing to do today"
    return True, f"expiry {exp}, {left} session(s) away"


def run(until=None, resume=False):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "logs").mkdir(exist_ok=True)
    day = now().date()
    logf = (OUT / "logs" / f"{day}.txt").open("a", encoding="utf-8")

    def log(m):
        line = f"[{now():%H:%M:%S}] {m}"
        print(line, flush=True)
        logf.write(line + "\n")
        logf.flush()

    cal = Cal(holidays())
    if not cal.trading(day):
        return log("not a trading day - nothing to do")
    exp = cal.expiry(day)
    left = cal.left(day, exp)
    state = json.loads(STATE.read_text()) if STATE.exists() else {"pos": [], "skew_hist": []}
    if left > 2 and not state["pos"]:
        return log(f"expiry {exp}, {left} sessions away: no strategy trades today (A-G need 0-2) - exiting")
    if until and now().time() >= dt.time.fromisoformat(until):
        return log("already past the stop time - exiting")
    log(f"trading day. expiry {exp} ({left} sessions away). open positions: "
        + (", ".join(f"{p['sid']} from {p['day0']}" for p in state["pos"]) or "none"))
    try:
        api = breeze_api()
    except Exception as e:
        return log(f"BREEZE LOGIN FAILED: {e}")
    feed = Feed(api, log)
    eng = E7.Engine(state, log)

    def booked(fin):
        for p in fin:
            if p["status"] == "closed":
                write_trade(p, log)
            else:
                log(f"[{p['sid']}] skipped: {p['events'][-1].get('why')}")

    def margins():
        for p in eng.s["pos"]:
            if p["status"] == "open" and "margin" not in p:
                m = feed.margin(exp, p["legs"])
                held_on_expiry = p["exit_day"] == str(exp)
                elm = round(0.02 * (p.get("xs") or p.get("x")) * E7.LOT * sum(1 for L in p["legs"] if L["q"] < 0)) \
                    if held_on_expiry else 0
                p["margin"] = (m or 0) + elm if m else None
                log(f"[{p['sid']}] margin: Breeze calculator Rs {m}  + expiry-day 2% ELM estimate Rs {elm:,}")

    # ---------- 1. skew history (strategy D) for past sessions, from 1-minute history
    have = {d for d, _ in eng.s["skew_hist"]}
    miss = [d for d in cal.prev_days(day, 22) if d.isoformat() not in have]
    if miss:
        log(f"skew history: rebuilding {len(miss)} past day(s) from 1-minute history: {', '.join(map(str, miss))}")
        for d in miss:
            st = HistStore(feed, d, cal.expiry(d))
            md = E7.day_median(st) if st.K else math.nan
            eng.s["skew_hist"] = sorted([x for x in eng.s["skew_hist"] if x[0] != d.isoformat()] + [[d.isoformat(), md]])[-40:]
            log(f"  {d}: median skew {md:.4f}" if md == md else f"  {d}: no data")

    # ---------- 2. open positions from earlier days whose bars were never seen (a job died / started late)
    last = state.get("last")
    if eng.s["pos"] and last and last[0] < day.isoformat():
        ld, lb = dt.date.fromisoformat(last[0]), last[1]
        for d in [ld] + [x for x in cal.next_days(ld, 8) if x < day]:
            first = lb + 1 if d == ld else 0
            if first > 374 or not eng.s["pos"]:
                continue
            log(f"catching up {d} bars {first}-374 from history (missed by the cloud job)")
            st = HistStore(feed, d, cal.expiry(d))
            eng.start_day(st, cal.left(d, cal.expiry(d)), cal.expiry(d))
            for p in eng.s["pos"]:
                p["gap"] = True
            for t in range(first, 375):
                fin = eng.bar(t)
                for p in fin:
                    p["gap"] = True
                booked(fin)

    # ---------- 3. today
    while now().time() < dt.time(9, 16, 5):
        time.sleep(5)
    sp = None
    for _ in range(10):
        sp = feed.spot()
        if sp:
            break
        time.sleep(3)
    if not sp:
        return log("no NIFTY quote - aborting today")
    if sp[2] and day.strftime("%d-%b-%Y") not in sp[2]:
        log(f"market not open today (last trade time {sp[2]}) - treating as a holiday")
        h = sorted(cal.hol | {day.isoformat()})
        (HERE / "holidays.json").write_text(json.dumps(h, indent=0))
        return
    K = round((sp[1] or sp[0]) / E7.STEP) * E7.STEP
    if resume and state.get("K") and state.get("last", [None])[0] == day.isoformat():
        K = state["K"]
    st = LiveStore(day, float(K), feed, exp)
    eng.start_day(st, left, exp)
    state["K"] = K
    tnow = bar_of(now()) - 1                         # last completed bar
    lastbar = state["last"][1] if state.get("last") and state["last"][0] == day.isoformat() else -1
    if tnow > lastbar:                               # bars missed today (late start or noon handover)
        log(f"rebuilding today's bars {lastbar + 1}-{tnow} from history (started at {now():%H:%M})")
        hs = HistStore(feed, day, exp, upto=tnow)
        st.spot_raw[: tnow + 1] = hs.spot_raw[: tnow + 1]
        keys = {(st.K + E7.STEP * j, r) for j in range(-10, 11) for r in (0, 1)}
        keys |= {(L["k"], L["r"]) for p in eng.s["pos"] for L in p["legs"]}
        for key in keys:
            st.P[(float(key[0]), key[1])] = hs.arr(*key).copy()
        before = {id(p): len(p["events"]) for p in eng.s["pos"]}
        for t in range(max(0, lastbar + 1), tnow + 1):
            fin = eng.bar(t)
            for p in eng.s["pos"] + fin:                 # anything that happened inside the gap is model-only
                if len(p["events"]) != before.get(id(p), -1):
                    p["gap"] = True
            booked(fin)
        lastbar = tnow
    margins()

    # websocket
    q = queue.Queue()
    api.on_ticks = lambda tk: q.put((now(), tk))
    call(api.ws_connect, t=20)
    subs = set()

    def sub(k, r):
        if (k, r) in subs:
            return
        call(api.subscribe_feeds, exchange_code="NFO", stock_code="NIFTY", product_type="options",
             expiry_date=f"{exp:%d-%b-%Y}", strike_price=str(int(k)), right="call" if r == 0 else "put",
             get_exchange_quotes=True, get_market_depth=False)
        subs.add((k, r))

    for j in range(-10, 11):
        for r in (0, 1):
            sub(float(K + E7.STEP * j), r)
    log(f"live: subscribed {len(subs)} option prices around {K:.0f}")
    lastq = {}                                        # (k, r) -> (ltp, bid, ask, wall time)
    last_rx = time.time()
    status_t = time.time()

    def drain():
        nonlocal last_rx
        while True:
            try:
                ts, tk = q.get_nowait()
            except queue.Empty:
                return
            try:
                k = float(tk.get("strike_price"))
                r = 0 if str(tk.get("right", "")).lower().startswith("c") else 1
                ltp = float(tk.get("last") or 0)
                bid, ask = float(tk.get("bPrice") or 0), float(tk.get("sPrice") or 0)
            except Exception:
                continue
            last_rx = time.time()
            t = bar_of(ts)
            if 0 <= t < 375 and ltp > 0:
                prev = lastq.get((k, r))
                if prev is None or prev[0] != ltp or t != bar_of(prev[3]):
                    st.arr(k, r)[t] = ltp
            lastq[(k, r)] = (ltp, bid, ask, ts)

    def fill_due(t):
        """legs that fill at bar t: they get a fresh REST quote (price + bid/ask) at that moment."""
        due = set()
        for p in eng.s["pos"]:
            c = E7.STRATS[p["sid"]]
            if p["status"] == "entering" and t == p["t_sig"] + 1:
                due |= {(L["k"], L["r"]) for L in p["legs"]}
            elif p["status"] == "filling":
                due |= {(L["k"], L["r"]) for L in p["legs"] if "entry" not in L}
            elif p["status"] == "exiting":
                due |= {(L["k"], L["r"]) for L in p["legs"] if "exit" not in L}
            elif p["status"] == "open" and p["style"] == "one":
                if p["exit_day"] == str(day) and t == c["t1"]:
                    due |= {(L["k"], L["r"]) for L in p["legs"] if L.get("open")}
                for r, tb in p.get("closing", {}).items():
                    if tb == f"{day}|{t}":
                        due |= {(L["k"], L["r"]) for L in p["legs"] if L["r"] == int(r) and L.get("open")}
        return due

    def save(t):
        state.update(pos=eng.s["pos"], skew_hist=eng.s["skew_hist"], d_day=eng.s.get("d_day"),
                     last=[day.isoformat(), t])
        STATE.write_text(json.dumps(state, indent=1, default=str))

    t = lastbar
    pending_trade_wants = set()
    while t < 374:
        nxt = dt.datetime.combine(day, dt.time(9, 16)) + dt.timedelta(minutes=t + 1, seconds=1.5)
        if until and nxt.time() >= dt.time.fromisoformat(until):
            save(t)
            log(f"saved state after bar {t} ({E7.hhmm(t + 1)}) for the afternoon job")
            return
        while now() < nxt:
            drain()
            time.sleep(0.2)
        drain()
        t += 1
        s = feed.spot()
        if s:
            st.spot_raw[t] = s[0]
        due = fill_due(t)
        for p in eng.s["pos"]:                       # B/D: legs are set at this bar from this bar's spot
            if p["status"] == "filling" and not p["legs"] and t == p["t_sig"] + 1 and st.spot(t) == st.spot(t):
                due |= {(L["k"], L["r"]) for L in E7.trade_legs(p["sid"], p["d"], st.spot(t))}
        # strategies B/D: entry legs are only known after the signal bar; quote them too
        for p in eng.s["pos"]:
            for L in p["legs"]:
                sub(L["k"], L["r"])
        for (k, r) in due | pending_trade_wants:
            qq = feed.opt(exp, k, r)
            if qq and qq[0] > 0:
                st.arr(k, r)[t] = qq[0]
                st.BA.setdefault((float(k), r), {})[t] = (qq[1], qq[2])
        for (k, r), v in lastq.items():               # latest bid/ask for every watched price
            if (k, r) not in due and v[1] > 0:
                st.BA.setdefault((float(k), r), {})[t] = (v[1], v[2])
        if time.time() - last_rx > 30:
            log("websocket quiet 30s - reconnecting; REST quotes for open short legs")
            call(api.ws_connect, t=20)
            for key in list(subs):
                subs.discard(key)
                sub(*key)
            for p in eng.s["pos"]:
                for L in p["legs"]:
                    if L["q"] < 0 and L.get("open", True):
                        qq = feed.opt(exp, L["k"], L["r"])
                        if qq and qq[0] > 0:
                            st.arr(L["k"], L["r"])[t] = qq[0]
            last_rx = time.time()
        booked(eng.bar(t))
        # B/D legs whose strikes were set at this bar fill from the next bar: quote them then
        pending_trade_wants = {(L["k"], L["r"]) for p in eng.s["pos"] if p["status"] == "filling" for L in p["legs"]}
        margins()
        save(t)
        if time.time() - status_t > 300:
            status_t = time.time()
            parts = [f"{p['sid']}:{p['status']}" for p in eng.s["pos"]]
            log(f"STATUS bar {t} spot {st.spot(t):.2f}  positions {' '.join(parts) or 'none'}  REST calls {feed.n}")
    save(374)
    summary()
    log(f"DAY DONE. open overnight: {', '.join(p['sid'] for p in eng.s['pos']) or 'none'}. REST calls used: {feed.n}")


if __name__ == "__main__":
    a = sys.argv[1:]
    run(until=a[a.index("--until") + 1] if "--until" in a else None, resume="--resume" in a)
