"""NIFTY V6 PAPER-TRADING bot.  NO ORDERS ARE EVER PLACED - this file has no order code at all.

Rule (PREREG_STRADDLE.md V6, frozen):
  NIFTY expiry day only. 09:20: sell ATM CE + ATM PE (ATM from spot at 09:20).
  Each leg: stop if price reaches entry x 1.25. Anything open is closed at 15:15.
Also logged: A8 flag (09:20 straddle premium / spot >= 0.524%), traded only as a tag.

Each leg gets two fills:
  model : what the backtest assumes (entry = first trade >= 09:20 - 0.5,
          stop = max(trigger, minute's first trade) + 1.5, exit = first trade >= 15:15 + 0.5)
  real  : what you would actually have got (sell at BID, buy back at ASK at that instant)
The gap between them is the number paper trading exists to measure.

    python -m intraday_oi.paperbot live                 # run today (exits at once if not a NIFTY expiry)
    python -m intraday_oi.paperbot replay 2026-11-10    # same engine, fed from cached 1-min bars
    python -m intraday_oi.paperbot verify               # replay many expiries, compare with backtest
    python -m intraday_oi.paperbot reconcile 2026-12-08 # after close: Breeze history vs paper

Credentials (cloud-friendly): BREEZE_API_KEY, BREEZE_API_SECRET, BREEZE_SESSION env vars.
Locally it falls back to the project's Breeze credential files.
"""
import os, sys, json, math, time, queue, threading, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("PAPER_DIR", HERE / "paper"))
STEP, LOT = 50, 65
SL, SLIP, SLIP_SL = 0.25, 0.5, 1.5
A8_THRESH = 0.0052400462929415685          # from adapt_design.json (NIFTY design median)
EXCH = 0.0003503
T_ENTRY, T_EXIT = dt.time(9, 20), dt.time(15, 15)


def now():
    return dt.datetime.now(IST).replace(tzinfo=None)


def cost(s_px, b_px, lot=LOT):
    s, b = s_px * lot, b_px * lot
    ex, sebi = EXCH * (s + b), 1e-6 * (s + b)
    return 20.0 + 0.0015 * s + ex + sebi + 0.00003 * b + 0.18 * (20.0 + ex + sebi)


# ====================================================================== engine
class Engine:
    """Feed-agnostic. Call on_spot / on_opt with ticks in time order, and on_clock regularly."""

    def __init__(self, day, log=print):
        self.day = day
        self.log = log
        self.spot_last = None
        self.spot_entry = None
        self.atm = None
        self.legs = {}               # rt -> dict
        self.minute_open = {}        # (k, rt) -> (minute, ltp)
        self.done = False
        self.events = []

    def ev(self, t, kind, **kw):
        e = dict(t=str(t), kind=kind, **kw)
        self.events.append(e)
        self.log(f"{t:%H:%M:%S}  {kind}  " + "  ".join(f"{k}={v}" for k, v in kw.items()))

    def on_spot(self, t, px):
        self.spot_last = px
        if self.atm is None and t.time() >= T_ENTRY:
            if t.time() > dt.time(9, 22, 59):
                self.ev(t, "ABORT", why="no spot tick 09:20-09:22")
                self.done = True
                return
            self.spot_entry = px
            self.atm = round(px / STEP) * STEP
            for rt in ("CE", "PE"):
                self.legs[rt] = dict(k=self.atm, state="waiting")
            self.ev(t, "ATM_SET", spot=round(px, 2), atm=self.atm)

    def on_opt(self, t, k, rt, ltp, bid=None, ask=None):
        if ltp is None or not ltp > 0:
            return
        m = t.replace(second=0, microsecond=0)
        mo = self.minute_open.get((k, rt))
        if mo is None or mo[0] != m:
            self.minute_open[(k, rt)] = (m, ltp)
        L = self.legs.get(rt)
        if L is None or L["k"] != k or self.done:
            return
        bid = bid if bid and bid > 0 else ltp
        ask = ask if ask and ask > 0 else ltp
        if L["state"] == "waiting" and t.time() >= T_ENTRY:
            if t.time() > dt.time(9, 22, 59):
                L["state"] = "missed"
                self.ev(t, "MISSED_ENTRY", leg=rt)
                return
            L.update(state="open", t_in=t, e=ltp, trig=round(ltp * (1 + SL), 2), sell_model=ltp - SLIP, sell_real=bid)
            self.ev(t, "SELL", leg=rt, strike=k, ltp=ltp, bid=bid, ask=ask, stop_at=L["trig"])
            if all(x["state"] in ("open", "stopped", "closed") for x in self.legs.values()) and len(self.legs) == 2:
                prem = self.legs["CE"]["e"] + self.legs["PE"]["e"]
                self.a8 = prem / self.spot_entry >= A8_THRESH
                self.ev(t, "STRADDLE_ON", premium=round(prem, 2), prem_pct=round(100 * prem / self.spot_entry, 3), A8=self.a8)
            return
        if L["state"] == "open":
            if t.time() >= T_EXIT:
                self._close(t, rt, ltp, ask, "EXIT_1515")
            elif ltp >= L["trig"]:
                mo_px = self.minute_open[(k, rt)][1]
                L.update(state="stopped", t_out=t, buy_model=max(L["trig"], mo_px) + SLIP_SL, buy_real=ask,
                         ltp_at_stop=ltp)
                self.ev(t, "STOP", leg=rt, trig=L["trig"], ltp=ltp, ask=ask,
                        overshoot_real=round(ask - L["trig"], 2))

    def _close(self, t, rt, ltp, ask, why):
        L = self.legs[rt]
        L.update(state="closed", t_out=t, buy_model=ltp + SLIP, buy_real=ask)
        self.ev(t, why, leg=rt, ltp=ltp, ask=ask)

    def on_clock(self, t, last_quotes=None):
        """last_quotes: {(k, rt): (ltp, bid, ask)} - used to close at 15:15 if no tick arrives."""
        if self.done:
            return
        if t.time() >= dt.time(15, 16) and last_quotes:
            for rt, L in self.legs.items():
                if L["state"] == "open" and (L["k"], rt) in last_quotes:
                    q = last_quotes[(L["k"], rt)]
                    self._close(t, rt, q[0], q[2] or q[0], "EXIT_CLOCK")
        if self.legs and all(L["state"] in ("stopped", "closed", "missed") for L in self.legs.values()):
            self.done = True

    def dump(self):
        conv = lambda v: v.isoformat() if isinstance(v, dt.datetime) else v
        return dict(day=str(self.day), spot_entry=self.spot_entry, atm=self.atm, a8=getattr(self, "a8", None),
                    legs={rt: {k: conv(v) for k, v in L.items()} for rt, L in self.legs.items()}, events=self.events)

    @classmethod
    def load(cls, st, log=print):
        e = cls(dt.date.fromisoformat(st["day"]), log)
        e.spot_entry, e.atm, e.events = st["spot_entry"], st["atm"], st["events"]
        if st.get("a8") is not None:
            e.a8 = st["a8"]
        for rt, L in st["legs"].items():
            for k in ("t_in", "t_out"):
                if L.get(k):
                    L[k] = dt.datetime.fromisoformat(L[k])
            e.legs[rt] = L
        return e

    def result(self):
        legs = self.legs
        if len(legs) != 2 or any(L["state"] not in ("stopped", "closed") for L in legs.values()):
            return dict(day=str(self.day), traded=False, events=self.events)
        r = dict(day=str(self.day), traded=True, atm=self.atm, spot=self.spot_entry, A8=bool(getattr(self, "a8", False)))
        for kind in ("model", "real"):
            pts = sum(L[f"sell_{kind}"] - L[f"buy_{kind}"] for L in legs.values())
            r[f"pts_{kind}"] = round(pts, 2)
            r[f"net_{kind}"] = round(pts * LOT - sum(cost(L[f"sell_{kind}"], L[f"buy_{kind}"]) for L in legs.values()))
        for rt, L in legs.items():
            r[rt] = {k: (str(v) if isinstance(v, dt.datetime) else v) for k, v in L.items()}
        r["events"] = self.events
        return r


# ====================================================================== live feed (Breeze websocket)
def breeze_api():
    from breeze_connect import BreezeConnect
    k, s, tok = os.environ.get("BREEZE_API_KEY"), os.environ.get("BREEZE_API_SECRET"), os.environ.get("BREEZE_SESSION")
    if not (k and s and tok):
        sys.path.insert(0, str(HERE.parent))
        from quant_fresh.data.sources import Breeze      # local machine fallback
        return Breeze().api
    api = BreezeConnect(api_key=k)
    api.generate_session(api_secret=s, session_token=tok)
    return api


def call(fn, t=15, **kw):
    out = {}
    th = threading.Thread(target=lambda: out.update(r=fn(**kw)), daemon=True)
    th.start()
    th.join(t)
    return out.get("r")


def rest_spot(api):
    r = call(api.get_quotes, stock_code="NIFTY", exchange_code="NSE", product_type="cash", expiry_date="", right="", strike_price="")
    try:
        return float(r["Success"][0]["ltp"])
    except Exception:
        return None


def rest_opt(api, day, k, rt):
    r = call(api.get_quotes, stock_code="NIFTY", exchange_code="NFO", product_type="options",
             expiry_date=f"{day:%Y-%m-%d}T06:00:00.000Z", right="call" if rt == "CE" else "put", strike_price=str(int(k)))
    try:
        x = r["Success"][0]
        return float(x["ltp"]), float(x.get("best_bid_price") or 0), float(x.get("best_offer_price") or 0)
    except Exception:
        return None


def wait_until(tm, log):
    while now().time() < tm:
        left = (dt.datetime.combine(now().date(), tm) - now()).total_seconds()
        if left > 60:
            log(f"waiting for {tm:%H:%M} ({left/60:.0f} min)")
        time.sleep(min(60, max(1, left)))


def live(until=None, resume=False):
    """until: 'HH:MM' -> save state and stop then (for hosts with a job time limit).
    resume: continue from the saved state of today (second half of the day)."""
    OUT.mkdir(parents=True, exist_ok=True)
    until = dt.time.fromisoformat(until) if until else None
    day = now().date()
    logf = (OUT / f"{day}_log.txt").open("a", encoding="utf-8")

    def log(msg):
        line = f"[{now():%H:%M:%S}] {msg}"
        print(line, flush=True)
        logf.write(line + "\n")
        logf.flush()

    if now().weekday() >= 5:
        log("weekend - nothing to do")
        return
    state_p = OUT / f"{day}_state.json"
    if resume and not state_p.exists():
        log("no saved state for today (not an expiry day, or morning job did not trade) - exiting")
        return
    if not resume and now().time() > dt.time(9, 21):
        log("started after 09:21 - too late to take today's entry; exiting")
        return
    log("connecting to Breeze ...")
    try:
        api = breeze_api()
    except Exception as e:
        log(f"BREEZE LOGIN FAILED: {e}  -> refresh the session token, then re-run")
        return
    q = queue.Queue()
    last = {}
    tick_csv = (OUT / f"{day}_ticks.csv").open("a", encoding="utf-8")
    subscribed = set()

    def on_ticks(tk):
        q.put((now(), tk))

    def sub(k):
        for rt, right in (("CE", "call"), ("PE", "put")):
            if (k, rt) in subscribed:
                continue
            call(api.subscribe_feeds, exchange_code="NFO", stock_code="NIFTY", product_type="options",
                 expiry_date=f"{day:%d-%b-%Y}", strike_price=str(int(k)), right=right,
                 get_exchange_quotes=True, get_market_depth=False)
            subscribed.add((k, rt))

    if resume:
        eng = Engine.load(json.loads(state_p.read_text()), log)
        log(f"RESUMED: ATM {eng.atm}, legs " + ", ".join(f"{rt} {L['state']}" for rt, L in eng.legs.items()))
        api.on_ticks = on_ticks
        api.ws_connect()
        sub(eng.atm)
    else:
        eng = morning(api, day, log, sub, on_ticks)
        if eng is None:
            return
    loop(api, day, eng, q, last, tick_csv, log, until, state_p)


def morning(api, day, log, sub, on_ticks):
    wait_until(dt.time(9, 15, 30), log)
    spot = None
    for _ in range(10):
        spot = rest_spot(api)
        if spot:
            break
        time.sleep(3)
    if not spot:
        log("no NIFTY spot quote - aborting")
        return
    atm0 = round(spot / STEP) * STEP
    if rest_opt(api, day, atm0, "CE") is None:
        log(f"{day} is not a NIFTY expiry day (no contract expiring today) - exiting")
        return
    log(f"NIFTY EXPIRY DAY. spot {spot:.2f}, subscribing ATM {atm0} +/- 6 strikes")
    eng = Engine(day, log)
    api.on_ticks = on_ticks
    api.ws_connect()
    for j in range(-6, 7):
        sub(atm0 + j * STEP)
    # spot: REST around the entry minute (only spot use is ATM at 09:20 and the A8 ratio)
    wait_until(dt.time(9, 19, 58), log)
    while eng.atm is None and now().time() < dt.time(9, 23):
        s = rest_spot(api)
        if s:
            eng.on_spot(now(), s)
        else:
            time.sleep(1)
    if eng.atm is None:
        log("could not set ATM at 09:20 - no trade today")
        return None
    sub(eng.atm)
    return eng


def loop(api, day, eng, q, last, tick_csv, log, until, state_p):
    last_status, last_rx = time.time(), time.time()
    while not eng.done and now().time() < dt.time(15, 20):
        if until and now().time() >= until:
            state_p.write_text(json.dumps(eng.dump(), indent=1, default=str))
            log(f"saved state at {until:%H:%M} for the afternoon job")
            return
        try:
            t, tk = q.get(timeout=1)
            last_rx = time.time()
            try:
                k = float(tk.get("strike_price"))
                rt = "CE" if str(tk.get("right", "")).lower().startswith("c") else "PE"
                ltp = float(tk.get("last") or 0)
                bid, ask = float(tk.get("bPrice") or 0), float(tk.get("sPrice") or 0)
            except Exception:
                continue
            last[(k, rt)] = (ltp, bid, ask)
            tick_csv.write(f"{t:%H:%M:%S.%f},{k:.0f},{rt},{ltp},{bid},{ask}\n")
            eng.on_opt(t, k, rt, ltp, bid, ask)
        except queue.Empty:
            pass
        # websocket silent > 20s while a leg is open -> REST fallback (cheap: ~2 calls)
        if time.time() - last_rx > 20 and eng.legs:
            for rt, L in eng.legs.items():
                if L["state"] in ("waiting", "open"):
                    r = rest_opt(api, day, L["k"], rt)
                    if r:
                        last[(L["k"], rt)] = r
                        eng.on_opt(now(), L["k"], rt, *r)
            last_rx = time.time()
            log("websocket quiet 20s - used REST quotes")
        eng.on_clock(now(), last)
        if time.time() - last_status > 30:
            last_status = time.time()
            parts = []
            for rt, L in eng.legs.items():
                cur = last.get((L["k"], rt), (None,))[0]
                if L["state"] == "open" and cur:
                    parts.append(f"{rt} {L['k']:.0f} {cur:.2f} (sold {L['e']:.2f}, stop {L['trig']:.2f}, "
                                 f"{100*(L['trig']-cur)/L['trig']:.0f}% away)")
                else:
                    parts.append(f"{rt} {L['state']}")
            mtm = sum((L["sell_model"] - (last.get((L["k"], rt), (L["e"],))[0] + SLIP) if L["state"] == "open"
                       else (L.get("sell_model", 0) - L.get("buy_model", 0)) if L["state"] in ("stopped", "closed") else 0)
                      for rt, L in eng.legs.items()) * LOT
            log("STATUS  " + " | ".join(parts) + f" | paper P&L ~Rs {mtm:,.0f}")
    res = eng.result()
    (OUT / f"{day}_result.json").write_text(json.dumps(res, indent=1, default=str))
    ledger(res, log)


def ledger(res, log=print):
    p = OUT / "ledger.csv"
    new = not p.exists()
    with p.open("a", encoding="utf-8") as f:
        if new:
            f.write("day,traded,atm,A8,pts_model,net_model,pts_real,net_real,ce_state,pe_state\n")
        if res.get("traded"):
            f.write(f"{res['day']},1,{res['atm']},{int(res['A8'])},{res['pts_model']},{res['net_model']},"
                    f"{res['pts_real']},{res['net_real']},{res['CE']['state']},{res['PE']['state']}\n")
            log(f"DAY DONE  model Rs {res['net_model']:,}  real (bid/ask) Rs {res['net_real']:,}  A8={res['A8']}")
        else:
            f.write(f"{res['day']},0,,,,,,,,\n")
            log("DAY DONE  no trade")


# ====================================================================== replay (verification)
def replay(day, quiet=True):
    sys.path.insert(0, str(HERE.parent))
    import pandas as pd
    from intraday_oi import features as F
    d = pd.Timestamp(day)
    spot = F._load("cash", d)
    a = spot.open.loc[d + pd.Timedelta("9h20m"):d + pd.Timedelta("9h22m")]
    atm = round(float(a.iloc[0]) / STEP) * STEP
    ticks = []
    for t, r in spot.iterrows():
        ticks.append((t, 0, "spot", None, float(r.open)))
    for k in (atm - STEP, atm, atm + STEP):
        for rt in ("CE", "PE"):
            x = F.option_minutes(d, d, float(k), rt)
            if x is None:
                continue
            for t, r in x.iterrows():
                o, h, l, c = float(r.open), float(r.high), float(r.low), float(r.close)
                seq = (o, l, h, c) if c >= o else (o, h, l, c)
                for i, px in enumerate(seq):
                    ticks.append((t + pd.Timedelta(seconds=15 * i), 1, rt, k, px))
    ticks.sort(key=lambda z: (z[0], z[1]))
    eng = Engine(d.date(), log=(lambda m: None) if quiet else print)
    last = {}
    for t, _, kind, k, px in ticks:
        t = t.to_pydatetime()
        if kind == "spot":
            if eng.atm is None:
                eng.on_spot(t, px)
        else:
            last[(k, kind)] = (px, px - 0.25, px + 0.25)
            eng.on_opt(t, k, kind, px, px - 0.25, px + 0.25)
        eng.on_clock(t, last)
    eng.on_clock(d.to_pydatetime() + dt.timedelta(hours=15, minutes=20), last)
    return eng.result()


def verify(n=60):
    sys.path.insert(0, str(HERE.parent))
    import pandas as pd
    from intraday_oi import adapt as A
    t = pd.read_parquet(HERE / "data" / "straddle_trades_sealed.parquet")
    days = sorted(t[t.variant == "V6"].day.unique())
    pick = days[:: max(1, len(days) // n)]
    rows = []
    for i, d in enumerate(pick):
        d = pd.Timestamp(d)
        r = replay(d)
        bt = A.variant(A.Day("NIFTY", d), "A0", False)
        rows.append(dict(day=d.date(), bot=r.get("net_model"), backtest=None if bt is None else round(bt)))
        print(f"[{'#'*int(30*(i+1)/len(pick)):<30}] {i+1}/{len(pick)} {d.date()}  bot {rows[-1]['bot']}  backtest {rows[-1]['backtest']}", flush=True)
    x = pd.DataFrame(rows).dropna()
    x["diff"] = x.bot - x.backtest
    print(f"\nexact (|diff|<=1): {(x['diff'].abs() <= 1).sum()}/{len(x)}   mean bot {x.bot.mean():.0f}  mean backtest {x.backtest.mean():.0f}")
    print(x[x["diff"].abs() > 1].to_string())


def reconcile(day):
    """After close: pull Breeze 1-min for the paper day's legs and compare with the backtest engine."""
    sys.path.insert(0, str(HERE.parent))
    import pandas as pd
    from intraday_oi.pull import Puller
    from intraday_oi import adapt as A
    res = json.loads((OUT / f"{day}_result.json").read_text())
    d = pd.Timestamp(day)
    frm, to = d + pd.Timedelta("9h15m"), d + pd.Timedelta("15h30m")
    P = Puller()
    P.get("NIFTY", "cash", frm, to)
    for k in (res["atm"] - STEP, res["atm"], res["atm"] + STEP):
        for rt in ("CE", "PE"):
            P.get("NIFTY", "options", frm, to, expiry=d, strike=float(k), right=rt)
    bt = A.variant(A.Day("NIFTY", d), "A0", False)
    line = dict(day=day, backtest=round(bt) if bt is not None else None, paper_model=res.get("net_model"),
                paper_real=res.get("net_real"))
    print(json.dumps(line))
    with (OUT / "reconcile.csv").open("a") as f:
        f.write(",".join(str(line[k]) for k in ("day", "backtest", "paper_model", "paper_real")) + "\n")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "live"
    if cmd == "live":
        a = sys.argv[2:]
        live(until=a[a.index("--until") + 1] if "--until" in a else None, resume="--resume" in a)
    elif cmd == "replay":
        r = replay(sys.argv[2], quiet=False)
        print({k: v for k, v in r.items() if k != "events"})
    elif cmd == "verify":
        verify()
    elif cmd == "reconcile":
        reconcile(sys.argv[2])
