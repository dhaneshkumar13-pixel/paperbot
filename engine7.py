"""Seven-strategy PAPER engine (A-G). NO ORDERS: this file has no order code.

Minute-bar engine. Bar t = the minute starting 09:15+t (t = 0..374); its close is known at 09:16+t.
It copies the backtest rules exactly (option_selling/kiru_published.py `one()` and option_selling/ledger.py
`trade()`), so the same code can be fed live snapshots (cloud) or stored history (replay check).

Every position keeps two sets of fills:
  model : the backtest's price (last trade) plus the backtest's assumed slippage
  real  : bid when selling, ask when buying, at that moment (live only), no assumed slippage
"""
import math
import numpy as np

REF, LOT, BR = 25850, 65, 11.8          # backtest restates to NIFTY 25,850, lot 65, Rs 10 + 18% GST per order
STEP = 50

STRATS = {
    "A": dict(style="one", left=0, t0=5, t1=370, legsl=.25, wing=800,
              name="Expiry day 09:20 straddle, 25% stop per leg, 800-pt hedge"),
    "B": dict(style="trade", left=0, t=269, d=2, wing=300, stop=.75,
              name="Expiry day 13:45 iron fly, 300-pt wings, stop at 1.75x credit"),
    "C": dict(style="one", left=0, t0=1, t1=370, comb=.35, wing=800,
              name="Expiry day 09:16 straddle, 35% combined stop, 800-pt hedge"),
    "D": dict(style="trade", left=(0, 1, 2), signal="skew", th=1.5, wing=300, stop=.75,
              name="Skew spread (put vs call 200 pts away, z>1.5), 300-pt wings"),
    "E": dict(style="one", left=2, t0=15, t1=355, off=.01, wing=800,
              name="1% OTM strangle, 2 days before expiry 09:30 to expiry 15:10, 800-pt hedge"),
    "F": dict(style="one", left=2, t0=15, t1=355, comb=1.0, wing=800,
              name="Straddle 2 days before expiry 09:30 to expiry 15:10, 100% stop, 800-pt hedge"),
    "G": dict(style="one", left=1, t0=370, t1=5, wing=800,
              name="1DTE overnight straddle 15:25 to expiry 09:20, 800-pt hedge"),
}
# fixed in advance (backtest, 800-pt hedge versions; B/D as tested). FAIL if cumulative real P&L falls below it.
FAIL_DD = {"A": -23808, "B": -26885, "C": -64074, "D": -63643, "E": -118313, "F": -190513, "G": -96056}
# backtest average Rs per trade (restated), for comparison only
BT_AVG = {"A": None, "B": 700, "C": None, "D": 402, "E": None, "F": None, "G": None}


def hhmm(t):
    return f"{9 + (15 + t) // 60:02d}:{(15 + t) % 60:02d}"


def ocost(v, x, sell, slm=1.0):
    """points per order: assumed slippage + STT on sells / stamp on buys + exchange+SEBI with GST."""
    return slm * max(.25 * x / REF, .004 * v) + (.0015 * v if sell else .00003 * v) + .000356 * 1.18 * v


def nanf(v):
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v)


# ====================================================================== data store interface
class Store:
    """One day's minute data. Subclasses fill these arrays (live snapshots or history).
    spot[t]: index close; P[(k,r)][t]: close of a bar in which the option traded (nan if no trade);
    BA[(k,r)][t]: (bid, ask) at the bar close (live only). r = 0 call, 1 put."""

    def __init__(self, day, K):
        self.day, self.K = day, K
        self.spot_raw = np.full(375, np.nan)
        self.P, self.BA = {}, {}

    def arr(self, k, r):
        key = (float(k), r)
        if key not in self.P:
            self.P[key] = self.load(key)
        return self.P[key]

    def load(self, key):                 # subclasses may fetch on demand
        return np.full(375, np.nan)

    def spot(self, t):                   # ffill limit 5, as the backtest
        for u in range(t, max(-1, t - 6), -1):
            if nanf(self.spot_raw[u]):
                return float(self.spot_raw[u])
        return math.nan

    def p(self, k, r, t):
        v = self.arr(k, r)[t]
        return float(v) if v > 0 else math.nan

    def pf(self, k, r, t):              # last known price (ffill whole day), used for stop checks
        a = self.arr(k, r)[: t + 1]
        ok = np.where(a > 0)[0]
        return float(a[ok[-1]]) if len(ok) else math.nan

    def pp5(self, k, r, t):             # ffill limit 5, used by the skew signal
        a = self.arr(k, r)
        for u in range(t, max(-1, t - 6), -1):
            if a[u] > 0:
                return float(a[u])
        return math.nan

    def ba(self, k, r, t):
        return self.BA.get((float(k), r), {}).get(t)


# ====================================================================== skew signal (strategy D)
def sk_bar(st, t):
    x = st.spot(t)
    x = 0.0 if not nanf(x) else x
    j = min(max(int(round((x - st.K) / STEP)) + 10, 0), 20)
    if not (0 <= j - 4 <= 20 and 0 <= j + 4 <= 20):
        return math.nan
    kp, kc = st.K + STEP * (j - 4 - 10), st.K + STEP * (j + 4 - 10)
    a, b = st.pp5(kp, 1, t), st.pp5(kc, 0, t)
    return math.log(a / b) if a > 0 and b > 0 else math.nan


def day_median(st):
    v = [sk_bar(st, t) for t in range(30, 375)]
    v = [x for x in v if nanf(x)]
    return float(np.median(v)) if v else math.nan


def z_stats(hist):
    """hist: daily medians of the previous trading days, oldest first (nan allowed). Same as
    md.rolling(20, min_periods=10).mean/std().shift() in the backtest."""
    w = [x for x in hist[-20:] if nanf(x)]
    if len(w) < 10:
        return None
    return float(np.mean(w)), float(np.std(w, ddof=1))


def trade_legs(sid, d, x):
    """B/D legs: short ATM (of the spot one bar after the signal), long `wing` points further out."""
    a = round(x / STEP) * STEP
    w = max(1, round(x / REF * STRATS[sid]["wing"] / STEP)) * STEP
    L = []
    for r, g in ((1, -1), (0, 1)):
        if d == 2 or d == -g:
            L += [dict(k=float(a), r=r, q=-1), dict(k=float(a + g * w), r=r, q=1)]
    return L


# ====================================================================== engine
class Engine:
    """state is a plain dict (JSON-safe): {'pos': [...open/working positions...], 'skew_hist': [[day, md], ...]}"""

    def __init__(self, state=None, log=print, slm=1.0):
        self.s = state or {"pos": [], "skew_hist": []}
        self.log, self.slm = log, slm
        self.done = []                   # finished positions this session
        self.wants = set()               # (k, r) the feed should quote reliably at the next bar

    # ---------------------------------------------------------------- per day
    def start_day(self, st, left, expiry):
        self.st, self.left, self.expiry, self.day = st, left, expiry, st.day
        self.d_fired = self.s.get("d_day") == str(self.day)
        self.zs = z_stats([m for d, m in self.s["skew_hist"] if d < str(self.day)])

    def end_day(self):
        md = day_median(self.st)
        self.s["skew_hist"] = [x for x in self.s["skew_hist"] if x[0] != str(self.day)] + [[str(self.day), md]]
        self.s["skew_hist"] = sorted(self.s["skew_hist"])[-40:]
        return md

    def bar(self, t):
        """call once per bar t after the store holds bar t."""
        st, left = self.st, self.left
        self.wants = set()
        # new entries (signals known at the close of bar t)
        for sid, c in STRATS.items():
            lefts = c["left"] if isinstance(c["left"], tuple) else (c["left"],)
            if left not in lefts:
                continue
            if c["style"] == "one" and t == c["t0"]:
                self._open_one(sid, c, t)
            elif c["style"] == "trade" and sid == "B" and t == c["t"]:
                self._open_trade(sid, c, t, 2)
            elif sid == "D" and not self.d_fired and 45 <= t < 330 and self.zs:
                z = sk_bar(st, t)
                if nanf(z):
                    z = (z - self.zs[0]) / self.zs[1] if self.zs[1] > 0 else 0.0
                    if abs(z) > c["th"]:
                        self.d_fired = True
                        self.s["d_day"] = str(self.day)
                        self._open_trade(sid, c, t, 1 if z > 0 else -1, z=round(z, 2))
        # manage everything (a position opened at bar t starts acting at t+1)
        for p in list(self.s["pos"]):
            if p.get("t_sig") == t and p["day0"] == str(self.day):
                continue
            (self._one if p["style"] == "one" else self._trade)(p, t)
        for p in self.s["pos"]:
            if p["status"] in ("entering", "open", "exiting", "filling"):
                for L in p["legs"]:
                    self.wants.add((L["k"], L["r"]))
        fin = [p for p in self.s["pos"] if p["status"] in ("closed", "skipped")]
        for p in fin:
            self.s["pos"].remove(p)
            self.done.append(p)
        return fin

    # ---------------------------------------------------------------- helpers
    def _px(self, L, t, side):
        """model price (ffilled last trade) and real price (bid if selling, ask if buying) at bar t."""
        m = self.st.pf(L["k"], L["r"], t)
        q = self.st.ba(L["k"], L["r"], t)
        real = None
        if q:
            real = q[0] if side == "sell" else q[1]
            real = real if real and real > 0 else None
        return m, real

    def _ev(self, p, t, what, **kw):
        e = dict(day=str(self.day), bar=t, at=hhmm(t + 1), what=what, **kw)
        p["events"].append(e)
        self.log(f"[{p['sid']}] {hhmm(t + 1)} {what} " + " ".join(f"{k}={v}" for k, v in kw.items()))

    # ---------------------------------------------------------------- style "one" (A C E F G)
    def _open_one(self, sid, c, t):
        x = self.st.spot(t)
        if not nanf(x):
            self.log(f"[{sid}] no spot at {hhmm(t + 1)} - no trade")
            return
        a = round(x / STEP) * STEP
        o = round(x * c.get("off", 0) / STEP) * STEP
        w = max(1, round(x / REF * c["wing"] / STEP)) * STEP
        legs = []
        for r in (0, 1):
            g = 1 if r == 0 else -1
            legs.append(dict(k=float(a + g * o), r=r, q=-1))
            legs.append(dict(k=float(a + g * (o + w)), r=r, q=1))
        p = dict(sid=sid, style="one", status="entering", day0=str(self.day), t_sig=t, xs=x, legs=legs,
                 cash=0.0, cash_real=0.0, real_ok=True, no=0, events=[], expiry=str(self.expiry),
                 exit_day=str(self.day) if c["left"] == 0 else str(self.expiry))
        self.s["pos"].append(p)
        self._ev(p, t, "SIGNAL", spot=round(x, 2), atm=a, legs=" ".join(
            f"{'S' if L['q'] < 0 else 'B'}{int(L['k'])}{'CE' if L['r'] == 0 else 'PE'}" for L in legs))

    def _fill_one(self, p, L, t, side):
        m, real = self._px(L, t, side)
        return m, real

    def _close_side_one(self, p, r, t, why):
        for L in [L for L in p["legs"] if L["r"] == r and L.get("open")]:
            sell = L["q"] > 0                             # closing a long = selling
            v, real = self._px(L, t, "sell" if sell else "buy")
            if not (v >= 0):
                if L["q"] < 0:
                    p["bad"] = True
                v = 0.0
            c = ocost(v, p["xs"], sell, self.slm)
            p["cash"] += L["q"] * v - (min(c, v) if sell else c)
            if real is None and L["q"] > 0 and self.st.ba(L["k"], L["r"], t):
                real = 0.0                                # hedge quoted but no bid: it sells for nothing
            if real is None:
                p["real_ok"] = False
            else:
                cr_ = ocost(real, p["xs"], sell, 0.0)
                p["cash_real"] += L["q"] * real - (min(cr_, real) if sell else cr_)
            p["no"] += 1
            L.update(open=False, exit=v, exit_real=real, exit_at=f"{self.day} {hhmm(t + 1)}")
        p["live"].remove(r)
        self._ev(p, t, why, side="CE" if r == 0 else "PE")

    def _one(self, p, t):
        c = STRATS[p["sid"]]
        today = str(self.day)
        if p["status"] == "entering":
            if not (today == p["day0"] and t == p["t_sig"] + 1):
                return
            px = [self._px(L, t, "buy" if L["q"] > 0 else "sell") for L in p["legs"]]
            if not all(m > 0 for m, _ in px):
                p["status"] = "skipped"
                self._ev(p, t, "SKIPPED", why="a leg had no price")
                return
            for L, (m, real) in zip(p["legs"], px):
                sell = L["q"] < 0
                p["cash"] += -L["q"] * m - ocost(m, p["xs"], sell, self.slm)
                if real is None:
                    p["real_ok"] = False
                else:
                    p["cash_real"] += -L["q"] * real - ocost(real, p["xs"], sell, 0.0)
                p["no"] += 1
                L.update(open=True, entry=m, entry_real=real)
            p["sp0"] = sum(L["entry"] for L in p["legs"] if L["q"] < 0)
            p.update(status="open", live=[0, 1], closing={}, entered=f"{today} {hhmm(t + 1)}")
            self._ev(p, t, "ENTRY", credit_pts=round(sum(-L["q"] * L["entry"] for L in p["legs"]), 2),
                     real="n/a" if not p["real_ok"] else round(sum(-L["q"] * L["entry_real"] for L in p["legs"]), 2))
            return
        if p["status"] != "open":
            return
        # scheduled stop exits fill at this bar
        for r, tb in list(p["closing"].items()):
            if tb == f"{today}|{t}":
                self._close_side_one(p, int(r), t, "STOP_EXIT")
                del p["closing"][r]
        last_day = today == p["exit_day"]
        if last_day and t == c["t1"]:
            for r in list(p["live"]):
                self._close_side_one(p, r, t, "TIME_EXIT")
            return self._finish_one(p, t)
        if not p["live"]:
            return self._finish_one(p, t)
        first_check = p["t_sig"] + 2 if today == p["day0"] else 0
        last_check = c["t1"] - 1 if last_day else 373
        if not (first_check <= t <= last_check):
            return
        live = [r for r in p["live"] if str(r) not in p["closing"]]
        if c.get("legsl"):
            for r in live:
                S = next(L for L in p["legs"] if L["r"] == r and L["q"] < 0)
                v = self.st.pf(S["k"], r, t)
                if v >= S["entry"] * (1 + c["legsl"]):
                    p["closing"][str(r)] = f"{today}|{t + 1}"
                    self._ev(p, t, "STOP_HIT", side="CE" if r == 0 else "PE", ltp=v,
                             trigger=round(S["entry"] * (1 + c["legsl"]), 2))
                    return
        if c.get("comb") and len(live) == 2:
            v = sum(self.st.pf(L["k"], L["r"], t) for L in p["legs"] if L["q"] < 0)
            if v >= p["sp0"] * (1 + c["comb"]):
                for r in live:
                    p["closing"][str(r)] = f"{today}|{t + 1}"
                self._ev(p, t, "STOP_HIT", combined=round(v, 2), trigger=round(p["sp0"] * (1 + c["comb"]), 2))

    def _finish_one(self, p, t):
        p["status"] = "closed"
        xs = p["xs"]
        p["net_model_ref"] = None if p.get("bad") else round(p["cash"] / xs * REF * LOT - BR * p["no"], 1)
        p["net_model"] = None if p.get("bad") else round(p["cash"] * LOT - BR * p["no"], 1)
        p["net_real"] = round(p["cash_real"] * LOT - BR * p["no"], 1) if p["real_ok"] else None
        self._ev(p, t, "CLOSED", net_model=p["net_model"], net_real=p["net_real"])

    # ---------------------------------------------------------------- style "trade" (B D)
    def _open_trade(self, sid, c, t, d, **kw):
        p = dict(sid=sid, style="trade", status="filling", day0=str(self.day), t_sig=t, d=d, legs=[],
                 events=[], expiry=str(self.expiry), exit_day=str(self.day), **kw)
        self.s["pos"].append(p)
        self._ev(p, t, "SIGNAL", d={2: "both", 1: "put spread", -1: "call spread"}[d], **kw)

    def _trade(self, p, t):
        c, st = STRATS[p["sid"]], self.st
        if p["status"] == "filling":
            if t == p["t_sig"] + 1 and not p["legs"]:
                x = st.spot(t)
                if not nanf(x):
                    p["status"] = "skipped"
                    return self._ev(p, t, "SKIPPED", why="no spot")
                p["x"] = x
                p["legs"] = trade_legs(p["sid"], p["d"], x)
            for L in p["legs"]:
                if "entry" not in L:
                    v = st.p(L["k"], L["r"], t)
                    if v > 0:
                        q = st.ba(L["k"], L["r"], t)
                        rv = (q[0] if L["q"] < 0 else q[1]) if q else None
                        L.update(entry=v, entry_real=rv if rv and rv > 0 else None, entry_bar=t)
            if all("entry" in L for L in p["legs"]):
                cr = sum(-L["q"] * L["entry"] for L in p["legs"])
                if cr <= 0:
                    p["status"] = "skipped"
                    return self._ev(p, t, "SKIPPED", why="no credit")
                p.update(status="open", cr=cr, t1=max(L["entry_bar"] for L in p["legs"]),
                         entered=f"{self.day} {hhmm(t + 1)}")
                self._ev(p, t, "ENTRY", legs=" ".join(f"{'S' if L['q'] < 0 else 'B'}{int(L['k'])}"
                                                      f"{'CE' if L['r'] == 0 else 'PE'}@{L['entry']}" for L in p["legs"]),
                         credit_pts=round(cr, 2))
            elif t >= p["t_sig"] + 4:
                p["status"] = "skipped"
                self._ev(p, t, "SKIPPED", why="a leg did not trade within 4 minutes")
            return
        if p["status"] == "open":
            if p["t1"] + 1 <= t <= 367:
                val = sum(-L["q"] * st.pf(L["k"], L["r"], t) for L in p["legs"])
                if val >= (1 + c["stop"]) * p["cr"]:
                    p.update(status="exiting", te=t, why="stop")
                    return self._ev(p, t, "STOP_HIT", value=round(val, 2), trigger=round((1 + c["stop"]) * p["cr"], 2))
            if self.left == 0 and t == 374:
                return self._settle(p, t)
            if self.left != 0 and t == 369:
                p.update(status="exiting", te=369, why="time")
            return
        if p["status"] == "exiting":
            for L in p["legs"]:
                if "exit" in L:
                    continue
                v = st.p(L["k"], L["r"], t)
                if v > 0 and t <= p["te"] + 5:
                    q = st.ba(L["k"], L["r"], t)
                    rv = (q[1] if L["q"] < 0 else q[0]) if q else None
                    rv = rv if rv and rv > 0 else (0.0 if q and L["q"] > 0 else None)   # hedge with no bid sells for 0
                    L.update(exit=v, exit_real=rv, exit_at=f"{self.day} {hhmm(t + 1)}")
            if t >= p["te"] + 5 or t == 374:
                for L in p["legs"]:
                    if "exit" not in L:          # no trade in 5 min: short at last known price, hedge worthless
                        v = st.pf(L["k"], L["r"], t) if L["q"] < 0 else 0.0
                        L.update(exit=v if v == v else 0.0, exit_real=None if L["q"] < 0 else 0.0,
                                 exit_at=f"{self.day} {hhmm(t + 1)}*")
            if all("exit" in L for L in p["legs"]):
                self._book_trade(p, t, settle=False)

    def _settle(self, p, t):
        ST = np.nanmean([self.st.spot(u) for u in range(345, 375)])
        for L in p["legs"]:
            g = 1 if L["r"] == 0 else -1
            L.update(exit=max(0.0, g * (ST - L["k"])), exit_real=max(0.0, g * (ST - L["k"])), exit_at="settlement")
        p["why"] = "settle"
        p["settle_spot"] = round(float(ST), 2)
        self._book_trade(p, t, settle=True)

    def _book_trade(self, p, t, settle):
        x = p["x"]

        def money(kind, m):
            ent = "entry" if kind == "model" else "entry_real"
            ext = "exit" if kind == "model" else "exit_real"
            if any(L.get(ent) is None or L.get(ext) is None for L in p["legs"]):
                return None
            slm = self.slm if kind == "model" else 0.0
            sl = lambda v: slm * max(.25 * x / REF, .004 * v)
            sell = buy = stt = slip = cr = v = 0.0
            nord = 0
            for L in p["legs"]:
                e, z = L[ent], L[ext]
                if L["q"] < 0:
                    sell += e; cr += e; stt += .0015 * e; slip += sl(e)
                    v += z
                    if not settle:
                        buy += z; slip += sl(z)
                else:
                    buy += e; cr -= e; slip += sl(e)
                    v -= z; stt += .0015 * z
                    if not settle:
                        sell += z; slip += min(sl(z), z)
                nord += 1 if settle else 2
            tn = sell + buy
            ex = .0003553 * tn + .000001 * tn
            br = 10 * nord
            gst = .18 * (ex * m + br)
            return round((cr - v) * m - (br + stt * m + ex * m + .00003 * buy * m + gst + slip * m), 1)

        p["net_model_ref"] = money("model", REF * LOT / x)
        p["net_model"] = money("model", LOT)
        p["net_real"] = money("real", LOT)
        p["status"] = "closed"
        self._ev(p, t, "CLOSED", why=p.get("why"), net_model=p["net_model"], net_real=p["net_real"])
