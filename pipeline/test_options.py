"""Offline tests for pipeline/fetch_options.py (z114). Run: python tests/test_options.py
No network: yfinance is stubbed; chains are synthesized with Black-76.
z208: section 9 - no quotes, no volatility (Yahoo's placeholders, the write guard, the broad window, the surface repair,
IV rank in IV points, the breadth without quote-less chains). z209: section 10 - the 30-day hole in the full ladder,
dealer gamma (signs, one contract by hand, the flip between the walls, 0DTE after the close, the OI change).
z213: section 11 - NYSE sessions only (the calendar, session_of, the closed-day guard in main, the closed-day sweep of
history / dealerHistory / surfaces, rows dated by their chain's session). z347: section 14 - the skew from contracts with
a real market, the expiry that is over, the Treasury's rate, the time left. The suite runs any day: OPTIONS_CLOSED_ANYWAY=1
below keeps the guard out of sections 1-10, and section 10's dealer rows use fixed dates."""
import sys, os, json, math, types, tempfile, shutil
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pipeline"))
sys.modules.setdefault("yfinance", types.ModuleType("yfinance"))
import fetch_options as fo
os.environ["OPTIONS_CLOSED_ANYWAY"] = "1"     # z213: sections 1-10 run on any day (section 11 tests the guard itself)
read_universe = fo._read_universe             # z380: the real one, for section 15 (the sections before it put their own in)

ok = fail = 0
def T(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond); fail += not cond

def synth_chain(S=100.0, r=0.04, q=0.02, sig=0.25, dte=182, skew=0.0, ticker="SYN"):
    """Two-sided quotes priced with Black-76 on F = S e^{(r-q)T}; optional linear skew."""
    T_ = dte / 365.0
    F = S * math.exp((r - q) * T_)
    calls, puts = [], []
    for K in range(80, 121, 5):
        v = sig + skew * (1 - K / S)
        for typ, arr in (("call", calls), ("put", puts)):
            p = fo._b76(typ, F, K, T_, r, v)
            sd = 1 if typ == "call" else -1
            d1 = (math.log(F / K) + 0.5 * v * v * T_) / (v * math.sqrt(T_))
            delta = math.exp(-q * T_) * (fo._norm_cdf(d1) if typ == "call" else fo._norm_cdf(d1) - 1)
            arr.append({"strike": float(K), "bid": round(p * 0.99, 4), "ask": round(p * 1.01, 4), "mid": round(p, 4),
                        "iv": v + (0.1 if typ == "call" else -0.05), "delta": round(delta, 4), "volume": 10, "openInterest": 100})
    return {"ticker": ticker, "spot": S, "asOf": "2026-10-14T20:00:00Z", "riskFreeRate": r,
            "expiries": [{"expiry": "2027-04-14", "dte": dte, "calls": calls, "puts": puts}]}, F

# 1. parity IV recovers the true vol and the dividend carry
d, F = synth_chain()
fo.parity_iv(d)
e = d["expiries"][0]
ivs = [o["ivMid"] for side in ("calls", "puts") for o in e[side] if o.get("ivMid")]
T(f"forward from parity {e['forward']:.3f} ≈ true {F:.3f}", abs(e["forward"] - F) / F < 0.002)
T(f"implied carry {e['impliedCarry']:.4f} ≈ q 0.02", abs(e["impliedCarry"] - 0.02) < 0.004)
T(f"mid IVs recover 25% (range {min(ivs):.4f}–{max(ivs):.4f}) despite Yahoo-style iv errors", all(abs(v - 0.25) < 0.006 for v in ivs))
gap = max(abs(c["ivMid"] - p["ivMid"]) for c, p in zip(e["calls"], e["puts"]) if c.get("ivMid") and p.get("ivMid"))
T(f"put/call IV agree at every strike (max gap {gap*100:.2f} pts)", gap < 0.006)

# 2. summary analytics: skew sign, 30d fields, quote quality, unusual activity
d2, _ = synth_chain(dte=30, skew=0.5)
fo.parity_iv(d2)
d2["expiries"][0]["calls"][4].update(volume=5000, openInterest=300)
sm = fo.summarize_chain(d2)
T(f"25-delta skew positive when puts are richer (skew25={sm.get('skew25')})", (sm.get("skew25") or 0) > 0)
T(f"30-day ATM IV and expected move present ({sm.get('atmIv30')}, {sm.get('expectedMove30Pct')}%)", sm.get("atmIv30") and sm.get("expectedMove30Pct"))
T(f"quote quality counts only clean two-sided quotes ({sm.get('quoteQualityPct')}%: far-OTM strikes priced ~0 have no bid)", 85 <= (sm.get("quoteQualityPct") or 0) < 100)
T(f"unusual activity finds the 5,000-lot (vol/OI {sm['unusual'][0]['volOi'] if sm.get('unusual') else None})", sm.get("unusual") and sm["unusual"][0]["volume"] == 5000)

# 3. retries: transient errors retried then raised; no options -> None
fo.time.sleep = lambda s: None
_real_fetch_ticker = fo.fetch_ticker                      # z347: section 14 uses the real one
calls_n = {"n": 0}
def flaky(t, r):
    calls_n["n"] += 1
    if calls_n["n"] < 3: raise fo.FetchError("rate limited")
    return {"ok": True}
fo.fetch_ticker = flaky
T("transient error retried until it succeeds (3 tries)", fo.fetch_with_retry("X", 0.04) == {"ok": True} and calls_n["n"] == 3)
fo.fetch_ticker = lambda t, r: (_ for _ in ()).throw(fo.FetchError("down"))
try:
    fo.fetch_with_retry("X", 0.04); T("persistent error raises FetchError", False)
except fo.FetchError:
    T("persistent error raises FetchError", True)

# 4. main(): errors KEEP the previous chain, no-options removes it, oldest first, report written
tmp = tempfile.mkdtemp()
fo.DATA_DIR, fo.OPTIONS_DIR, fo.SURF_DIR = tmp, os.path.join(tmp, "options"), os.path.join(tmp, "surfaces")
os.makedirs(fo.OPTIONS_DIR)
for t, asof in (("OLD", "2026-10-01T00:00:00Z"), ("ERR", "2026-10-10T00:00:00Z"), ("GONE", "2026-10-12T00:00:00Z")):
    json.dump({"ticker": t, "asOf": asof, "spot": 1, "expiries": []}, open(os.path.join(fo.OPTIONS_DIR, f"{t}.json"), "w"))
order = []
def fake(t, r, tries=3):
    order.append(t)
    if t == "ERR": raise fo.FetchError("HTTP 429")
    if t == "GONE": return None
    dd, _ = synth_chain(ticker=t); return fo.parity_iv(dd)
fo.fetch_with_retry = fake
fo._read_universe = lambda: ["GONE", "ERR", "NEW", "OLD"]
fo._risk_free_rate = lambda: 0.04
os.environ.pop("OPTIONS_TICKERS", None)
fo.main()
rep = json.load(open(os.path.join(fo.OPTIONS_DIR, "run_report.json")))
T(f"never-fetched and oldest first: {order}", order[:2] == ["NEW", "OLD"])
T("error keeps the previous chain file (ERR still on file)", os.path.exists(os.path.join(fo.OPTIONS_DIR, "ERR.json")) and rep["keptStale"][0]["ticker"] == "ERR")
T("no listed options removes the file (GONE)", not os.path.exists(os.path.join(fo.OPTIONS_DIR, "GONE.json")) and rep["noOptions"] == ["GONE"])
summ = json.load(open(os.path.join(fo.OPTIONS_DIR, "summary.json")))["tickers"]
T("summary has the new fields for written chains", "skew25" in (summ.get("NEW") or {}) and "ivRank" in summ["NEW"])
shutil.rmtree(tmp)

# 5. IV rank from surface history
tmp = tempfile.mkdtemp(); fo.SURF_DIR = tmp
snaps = [{"date": f"2026-0{1 + i // 28}-{1 + i % 28:02d}", "iv": [[None] * 9 for _ in fo.SURF_TENORS]} for i in range(30)]
for i, sn in enumerate(snaps): sn["iv"][fo.SURF_TENORS.index(30)][fo.SURF_M.index(1.0)] = 20 + i * 0.5      # 20 .. 34.5
json.dump({"tenorsDays": fo.SURF_TENORS, "moneyness": fo.SURF_M, "snapshots": snaps}, open(os.path.join(tmp, "Z.json"), "w"))
rk = fo.iv_rank("Z", 30.0)
T(f"IV rank of 30 in a 20–34.5 history = {rk.get('rank')} (expect 69.0), percentile {rk.get('percentile')}", rk.get("rank") == 69.0)
T("fewer than 20 days → no rank", "rank" not in fo.iv_rank("missing", 30.0) if fo.iv_rank("missing", 30.0) else True)
shutil.rmtree(tmp)

# 6. z196 - lite ladder for the long tail; full ladder unchanged
import datetime as _dt
today = _dt.date(2026, 11, 19)
exps = [(today + _dt.timedelta(days=d)).isoformat() for d in (1, 8, 15, 22, 29, 36, 43, 50)]
d0 = _dt.date(2026, 12, 1)
for k in range(26):                                   # third Fridays for two years
    m = (d0.month - 1 + k) % 12 + 1; y = d0.year + (d0.month - 1 + k) // 12
    f = _dt.date(y, m, 15); f += _dt.timedelta(days=(4 - f.weekday()) % 7)
    exps.append(f.isoformat())
exps = sorted(set(exps))
lite = fo._select_expiries(exps, today, lite=True)
dtes = [(_dt.date.fromisoformat(e) - today).days for e in lite]
T(f"lite ladder: <= {fo.TAIL_MAX_EXPIRIES} expiries {dtes}", 0 < len(lite) <= fo.TAIL_MAX_EXPIRIES)
T("lite ladder keeps the nearest expiry and one near 30 days", dtes[0] == 1 and any(14 <= x <= 45 and abs(x - 30) <= 7 for x in dtes))
T("lite ladder has a ~1-year LEAP", any(300 <= x <= 430 for x in dtes))
T("lite ladder: at most two monthlies in 45-120 days", sum(1 for x in dtes if 45 < x <= 120) <= 2)
full = fo._select_expiries(exps, today)
fd = [(_dt.date.fromisoformat(e) - today).days for e in full]
T(f"full ladder unchanged: <= {fo.MAX_EXPIRIES}, furthest kept ({fd[-1]} d)", len(full) <= fo.MAX_EXPIRIES and full[-1] == exps[-1])

# 7. z196 - app signal = the app's extractOptionsSignal arithmetic
_q = {"bid": 4.0, "ask": 4.2}                                     # Yahoo rows carry their quote (z208: no quote, no IV)
ch = {"ticker": "Q", "spot": 100.0, "expiries": [
    {"expiry": "2026-12-19", "dte": 30, "calls": [dict(_q, strike=100.0, iv=0.50), dict(_q, strike=110.0, iv=0.45)],
     "puts": [dict(_q, strike=100.0, iv=0.58), dict(_q, strike=90.0, iv=0.65)]},
    {"expiry": "2027-03-19", "dte": 120, "calls": [dict(_q, strike=100.0, iv=0.40)], "puts": [dict(_q, strike=100.0, iv=0.42)]}]}
a = fo.app_signal(ch)
T(f"app signal iv 0.54 / skew 0.08 / term 0.14 / ivSignal -0.51: {a}", a and a["iv"] == 0.54 and a["skew"] == 0.08 and a["termSlope"] == 0.14 and a["ivSignal"] == -0.51)
mr = fo.market_read([{"ticker": "SPY", "iv": 0.30, "skew": 0.02, "termSlope": 0.0, "ivSignal": 0, "isIndex": True},
                     {"ticker": "AAA", "iv": 0.40, "skew": 0.02, "termSlope": 0.0, "ivSignal": 0, "isIndex": False}])
T(f"market read: index IV 30% = stressed, trend -0.375 ({mr['volRegime']}, {mr['marketTrend']})", mr["volRegime"] == "stressed" and mr["marketTrend"] == -0.375 and mr["indexIV"] == 0.3)

# 8. z196 - main(): meta files never listed as tickers; no-options cache; broad skips fresh chains; state file
tmp = tempfile.mkdtemp()
fo.DATA_DIR, fo.OPTIONS_DIR, fo.SURF_DIR = tmp, os.path.join(tmp, "options"), os.path.join(tmp, "surfaces")
os.makedirs(fo.OPTIONS_DIR)
nowz = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"ticker": "FRESH", "asOf": nowz, "spot": 100, "expiries": []}, open(os.path.join(fo.OPTIONS_DIR, "FRESH.json"), "w"))
json.dump({"ticker": "DEADX", "asOf": "2026-01-01T00:00:00Z", "spot": 1, "expiries": []}, open(os.path.join(fo.OPTIONS_DIR, "DEADX.json"), "w"))
recentz = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"ticker": "HICCUP", "asOf": recentz, "spot": 1, "expiries": []}, open(os.path.join(fo.OPTIONS_DIR, "HICCUP.json"), "w"))
json.dump({"ticker": "ORPHAN", "asOf": "2026-09-01T00:00:00Z", "spot": 1, "expiries": []}, open(os.path.join(fo.OPTIONS_DIR, "ORPHAN.json"), "w"))
for meta in ("run_report.json", "_state.json", "_sectors.json"):
    json.dump({}, open(os.path.join(fo.OPTIONS_DIR, meta), "w"))
calls2 = []
def fake2(t, r, tries=3, lite=False):
    calls2.append((t, lite))
    if t.startswith("PAD"): return None
    if t == "NOOPT": return None
    if t in ("NOPX", "DEADX", "HICCUP"): raise fo.FetchError("no spot price")
    dd, _ = synth_chain(ticker=t, dte=30); dd["ladder"] = "lite" if lite else "full"
    dd["asOf"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"); return fo.parity_iv(dd)
fo.fetch_with_retry = fake2
fo._read_universe = lambda: ["FRESH", "TAIL", "NOOPT", "NOPX", "DEADX", "HICCUP", "SPY"] + [f"PAD{i}" for i in range(200)]
_pad_skip = {f"PAD{i}" for i in range(200)}
fo.TIER_OF.clear(); fo.TIER_OF.update({"TAIL": "lite"})
os.environ["OPTIONS_TIER"] = "broad"
os.environ["OPTIONS_BROAD_ANYTIME"] = "1"                         # z208: these broad passes run at any test time
fo.main()
man = json.load(open(os.path.join(fo.OPTIONS_DIR, "manifest.json")))
T(f"manifest lists tickers only: {man['tickers']}", set(man["tickers"]) == {"FRESH", "TAIL", "SPY", "HICCUP"})
T("an orphan chain (in no list, weeks old) is pruned", not os.path.exists(os.path.join(fo.OPTIONS_DIR, "ORPHAN.json")))
T("broad pass skips a chain fetched this evening (FRESH not fetched)", "FRESH" not in [c[0] for c in calls2])
T("tail name fetched with the lite ladder", ("TAIL", True) in calls2 and ("SPY", False) in calls2)
nocache = json.load(open(os.path.join(fo.OPTIONS_DIR, "_nooptions.json")))["tickers"]
T(f"no-options cache: NOOPT (no listed options), NOPX (never had a chain, no price), DEADX (weeks-old chain, no price): {sorted(set(nocache) - _pad_skip)}",
  set(nocache) - _pad_skip == {"NOOPT", "NOPX", "DEADX"} and not os.path.exists(os.path.join(fo.OPTIONS_DIR, "DEADX.json")))
rep2 = json.load(open(os.path.join(fo.OPTIONS_DIR, "run_report.json")))
T("a recent chain and a price hiccup keeps the chain (HICCUP kept, not cached)", os.path.exists(os.path.join(fo.OPTIONS_DIR, "HICCUP.json")) and any(k["ticker"] == "HICCUP" for k in rep2["keptStale"]))
st = json.load(open(os.path.join(fo.OPTIONS_DIR, "_state.json")))["broad"]
T(f"_state.json: tonight's broad pass complete ({st})", st["complete"] is True and st["date"] == _dt.datetime.now(fo.ET).date().isoformat())
mk = json.load(open(os.path.join(fo.OPTIONS_DIR, "market.json")))
T("market.json: app read (index-led), breadth, one history row for today", mk.get("appSignal") and mk["appSignal"]["indexes"] == ["SPY"] and mk.get("breadth") and len(mk["history"]) == 1)
sg = json.load(open(os.path.join(fo.OPTIONS_DIR, "signals.json")))
T("signals.json: compact per-ticker app signal", sg["fields"][:4] == ["iv", "skew", "termSlope", "ivSignal"] and len(sg["tickers"]["TAIL"]) == 6)
calls2.clear()
fo.main()
rep3 = json.load(open(os.path.join(fo.OPTIONS_DIR, "run_report.json")))
T(f"second pass: cached names skipped ({rep3['skippedNoOptions']}), fresh names skipped ({rep3['skippedFresh']})",
  rep3["skippedNoOptions"] == 203 and "NOOPT" not in [c[0] for c in calls2] and rep3["skippedFresh"] >= 3)
T("market.json history stays one row per day", len(json.load(open(os.path.join(fo.OPTIONS_DIR, "market.json")))["history"]) == 1)
fo.TIME_BUDGET_SEC = -1
os.remove(os.path.join(fo.OPTIONS_DIR, "_nooptions.json"))
fo.main()
st2 = json.load(open(os.path.join(fo.OPTIONS_DIR, "_state.json")))["broad"]
T("time budget hit -> tonight's broad pass marked incomplete (the loop runs another)", st2["complete"] is False and st2["notReached"] > 0)
fo.TIME_BUDGET_SEC = 2400
# Yahoo refusing most requests -> stop early, incomplete
fo.fetch_with_retry = lambda t, r, tries=3, lite=False: (_ for _ in ()).throw(fo.FetchError("HTTP 429"))
fo._read_universe = lambda: [f"BLK{i}" for i in range(150)]
os.remove(os.path.join(fo.OPTIONS_DIR, "_state.json"))
fo.main()
rep4 = json.load(open(os.path.join(fo.OPTIONS_DIR, "run_report.json")))
st3 = json.load(open(os.path.join(fo.OPTIONS_DIR, "_state.json")))["broad"]
T(f"error storm: stopped after {rep4['attempted']} attempts ({rep4.get('aborted')}), pass incomplete", rep4["attempted"] == 60 and rep4.get("aborted") and st3["complete"] is False)
# lite names keep fewer surface snapshots
fo.SURF_KEEP_TAIL = 3
snaps = [{"date": f"2026-10-0{i}", "spot": 1, "iv": [[None] * 9 for _ in fo.SURF_TENORS]} for i in range(1, 6)]
os.makedirs(fo.SURF_DIR, exist_ok=True)
json.dump({"ticker": "TAIL", "snapshots": snaps}, open(os.path.join(fo.SURF_DIR, "TAIL.json"), "w"))
dd, _ = synth_chain(ticker="TAIL", dte=30); dd["ladder"] = "lite"; dd["expiries"].append(dict(synth_chain(dte=90)[0]["expiries"][0], dte=90))
fo.parity_iv(dd); fo.update_surface_history("TAIL", dd)
T("lite-ladder surface history capped at SURF_KEEP_TAIL", len(json.load(open(os.path.join(fo.SURF_DIR, "TAIL.json")))["snapshots"]) == 3)
os.environ.pop("OPTIONS_TIER", None)
os.environ.pop("OPTIONS_BROAD_ANYTIME", None)
shutil.rmtree(tmp)

# 9. z208 - no quotes, no volatility
yiv = fo.yahoo_iv
T("Yahoo IV kept with a quote (0.25, bid/ask)", yiv({"iv": 0.25, "bid": 1.0, "ask": 1.1}) == 0.25)
T("... and with a one-sided quote (ask only)", yiv({"iv": 0.31, "bid": 0, "ask": 0.05}) == 0.31)
T("no quote at all -> no IV (0.25, bid = ask = 0)", yiv({"iv": 0.25, "bid": 0, "ask": 0}) is None)
T("placeholders -> no IV: 1/64 raw, 0.0156 stored, 1e-05, 0.0625", all(yiv({"iv": v, "bid": 1, "ask": 1.1}) is None for v in (0.015625, 0.0156, 1e-05, 0.0625, 0.03125)))
T("a real low IV survives (HYG-like 0.0576)", yiv({"iv": 0.0576, "bid": 0.1, "ask": 0.12}) == 0.0576)
row = fo._row("call", {"strike": 100, "lastPrice": 2.5, "bid": 0, "ask": 0, "impliedVolatility": 0.015625, "volume": 0, "openInterest": 500}, 100.0, 30 / 365, 0.04)
T(f"_row: a no-quote contract stores no IV and no Greeks ({row['iv']}, {row['delta']})", row["iv"] is None and row["delta"] is None)
row2 = fo._row("call", {"strike": 100, "lastPrice": 2.5, "bid": 2.4, "ask": 2.6, "impliedVolatility": 0.2471, "volume": 5, "openInterest": 500}, 100.0, 30 / 365, 0.04)
T(f"_row: a quoted contract keeps its IV and delta ({row2['iv']}, {row2['delta']})", row2["iv"] == 0.2471 and row2["delta"] is not None)

def dead_chain(ticker="DEAD", asof="2026-11-24T08:05:48Z"):
    """The 0327 ET 11-24 shape: open interest and last prices, bid = ask = 0, Yahoo's placeholder IVs, no ivMid."""
    dd, _ = synth_chain(ticker=ticker, dte=30)
    for o in dd["expiries"][0]["calls"] + dd["expiries"][0]["puts"]:
        o.update(bid=0.0, ask=0.0, iv=0.0156, ivMid=None)
    dd["asOf"] = asof
    return dd
dc = dead_chain()
sm = fo.summarize_chain(dc)
T(f"a quote-less chain: noQuotes, no ATM IV, no skew ({sm.get('noQuotes')}, {sm.get('atmIv30')}, {sm.get('skew25')})", sm.get("noQuotes") and sm.get("atmIv30") is None and sm.get("skew25") is None)
T("... and no app signal (it was +0.5 'calm IV' for 1,435 names)", fo.app_signal(dc) is None)
T("... and no surface grid", fo.constant_maturity_surface(dc) is None)

tmp = tempfile.mkdtemp()
fo.DATA_DIR, fo.OPTIONS_DIR, fo.SURF_DIR = tmp, os.path.join(tmp, "options"), os.path.join(tmp, "surfaces")
os.makedirs(fo.OPTIONS_DIR); os.makedirs(fo.SURF_DIR)
# IV rank in IV points: a fraction is converted; summarize passes the constant-maturity 30-day ATM
snaps = [{"date": f"2026-0{1 + i // 28}-{1 + i % 28:02d}", "iv": [[None] * 9 for _ in fo.SURF_TENORS]} for i in range(30)]
for i, sn in enumerate(snaps): sn["iv"][fo.SURF_TENORS.index(30)][fo.SURF_M.index(1.0)] = 20 + i * 0.5      # 20 .. 34.5
json.dump({"tenorsDays": fo.SURF_TENORS, "moneyness": fo.SURF_M, "snapshots": snaps}, open(os.path.join(fo.SURF_DIR, "Z.json"), "w"))
T("IV rank: a fraction (0.30) is read as 30 IV points -> 69.0 (it was -6,734)", fo.iv_rank("Z", 0.30).get("rank") == 69.0 and fo.iv_rank("Z", 30.0).get("rank") == 69.0)
good, _ = synth_chain(ticker="Z", dte=30, sig=0.27)
good["expiries"].append(dict(synth_chain(dte=90, sig=0.27)[0]["expiries"][0], dte=90))
fo.parity_iv(good)
cm = fo.constant_maturity_surface(good)[fo.SURF_TENORS.index(30)][fo.SURF_M.index(1.0)]
rk = fo.summarize_chain(good)["ivRank"]
T(f"summary ranks today's constant-maturity 30-day ATM ({cm} pts) -> rank {rk.get('rank')}", rk.get("rank") == round((cm - 20) / 14.5 * 100, 1))

# the write guard: a good chain on file is not replaced by a quote-less one
nowu = _dt.datetime(2026, 11, 24, 8, 27, tzinfo=_dt.timezone.utc)
g2, _ = synth_chain(ticker="KEEP", dte=30); g2["asOf"] = "2026-11-23T21:10:00Z"; fo.parity_iv(g2)
json.dump(g2, open(os.path.join(fo.OPTIONS_DIR, "KEEP.json"), "w"))
why = fo.keep_previous("KEEP", dead_chain("KEEP"), nowu)
T(f"keep_previous: {why}", why and why.startswith("no live quotes (0% two-sided at 03:27 ET)") and "kept" in why)
T("keep_previous: a live chain is always written", fo.keep_previous("KEEP", g2, nowu) is None)
g3 = dict(g2, asOf="2026-11-10T21:10:00Z"); json.dump(g3, open(os.path.join(fo.OPTIONS_DIR, "OLDG.json"), "w"))
T("keep_previous: a chain on file older than 5 days is not kept", fo.keep_previous("OLDG", dead_chain("OLDG"), nowu) is None)
json.dump(dead_chain("BAD"), open(os.path.join(fo.OPTIONS_DIR, "BAD.json"), "w"))
T("keep_previous: nothing better on file -> written", fo.keep_previous("BAD", dead_chain("BAD"), nowu) is None)
calls9 = []
def fake9(t, r, tries=3, lite=False):
    calls9.append(t); return dead_chain(t, asof=_dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
fo.fetch_with_retry = fake9
fo._read_universe = lambda: ["KEEP", "NEWD"]
g2["asOf"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"); json.dump(g2, open(os.path.join(fo.OPTIONS_DIR, "KEEP.json"), "w"))
before = open(os.path.join(fo.OPTIONS_DIR, "KEEP.json")).read()
fo.main()
rep9 = json.load(open(os.path.join(fo.OPTIONS_DIR, "run_report.json")))
T("main: KEEP's live chain stays on file; reported", open(os.path.join(fo.OPTIONS_DIR, "KEEP.json")).read() == before and any(k["ticker"] == "KEEP" and "no live quotes" in k["error"] for k in rep9["keptStale"]))
nd = json.load(open(os.path.join(fo.OPTIONS_DIR, "NEWD.json")))
T("main: NEWD (nothing on file) written, flagged noQuotes, no surface snapshot", nd.get("noQuotes") is True and not os.path.exists(os.path.join(fo.SURF_DIR, "NEWD.json")) and rep9.get("noQuotes") == 2)
mk9 = json.load(open(os.path.join(fo.OPTIONS_DIR, "market.json")))
T(f"market.json: quote-less chains counted and kept out of the breadth (noQuotes {mk9.get('noQuotes')}, breadth n {(mk9.get('breadth') or {}).get('n')})",
  mk9.get("noQuotes") >= 1 and (mk9.get("breadth") or {}).get("n") == 1)

# the broad window: weekdays 1600-2000 ET; refused outside it without the override
T("broad window: Tue 17:00 ET yes, Tue 03:27 ET no, Sat 17:00 ET no",
  fo.broad_window_ok(_dt.datetime(2026, 11, 24, 22, 0, tzinfo=_dt.timezone.utc)) and not fo.broad_window_ok(nowu)
  and not fo.broad_window_ok(_dt.datetime(2026, 11, 28, 22, 0, tzinfo=_dt.timezone.utc)))
real_win = fo.broad_window_ok
fo.broad_window_ok = lambda now: False
os.environ["OPTIONS_TIER"] = "broad"
calls9.clear()
st_path = os.path.join(fo.OPTIONS_DIR, "_state.json")
if os.path.exists(st_path): os.remove(st_path)
fo.main()
T("a broad pass outside the window fetches nothing and leaves tonight's state alone", calls9 == [] and not os.path.exists(st_path))
fo.broad_window_ok = real_win
os.environ.pop("OPTIONS_TIER", None)

# the surface repair
def sn(d, lvl):
    g = [[None] * 9 for _ in fo.SURF_TENORS]
    for k in range(len(fo.SURF_TENORS)): g[k][fo.SURF_M.index(1.0)] = lvl
    return {"date": d, "spot": 1, "iv": g}
hist = [sn("2026-11-19", 49.7), sn("2026-11-20", 55.0), sn("2026-11-23", 50.2), sn("2026-11-24", 1.87), sn("2026-11-25", 56.0)]
kept, dropped = fo.clean_snapshots(hist)
T(f"clean: AA's 11-24 snapshot (1.87 vs ~50) dropped: {dropped}", [d for d, _ in dropped] == ["2026-11-24"] and len(kept) == 4)
kept, dropped = fo.clean_snapshots([sn("2026-11-10", 30.0), sn("2026-11-11", 6.0), sn("2026-11-12", 31.0)])
T("clean: a one-day collapse that reverses is dropped (any date)", [d for d, _ in dropped] == ["2026-11-11"])
takeover = [sn("2026-11-10", 40.0), sn("2026-11-11", 41.0), sn("2026-11-12", 4.0), sn("2026-11-13", 3.8), sn("2026-11-14", 3.9)]
T("clean: a collapse that persists (a cash takeover) is kept", fo.clean_snapshots(takeover)[1] == [])
T("clean: the latest snapshot is never dropped as a dip", fo.clean_snapshots([sn("2026-11-20", 40.0), sn("2026-11-23", 41.0), sn("2026-11-25", 3.0)])[1] == [])
T("clean: a real low-vol name on the bad day stays (HYG 6.1 vs ~6.5)", fo.clean_snapshots([sn("2026-11-20", 7.2), sn("2026-11-23", 6.97), sn("2026-11-24", 6.09)])[1] == [])
json.dump({"ticker": "AA", "snapshots": hist}, open(os.path.join(fo.SURF_DIR, "AA.json"), "w"))
fixed = fo.sweep_surfaces()
T(f"sweep: the file repaired once ({fixed})", fixed == {"2026-11-24": 1} and len(json.load(open(os.path.join(fo.SURF_DIR, "AA.json")))["snapshots"]) == 4 and fo.sweep_surfaces() == {})
# market.json history: a row from a quote-less pass is dropped
json.dump({"history": [{"d": "2026-11-23", "br": 0.5147, "ivr": 0.0, "n": 1976}, {"d": "2026-11-24", "br": 0.0156, "n": 1971}]}, open(os.path.join(fo.OPTIONS_DIR, "market.json"), "w"))
_, _, mk10 = fo.build_outputs(fo.chain_files())
T(f"market.json history: the 11-24 row (median 30-day IV 1.6 %) dropped: {[h['d'] for h in mk10['history']]}", "2026-11-24" not in [h["d"] for h in mk10["history"]] and "2026-11-23" in [h["d"] for h in mk10["history"]])
T("market.json history: an old row's IV-rank share (computed in the wrong units) blanked; today's row marked v3 (z347: the skew's new measure)",
  all(h.get("ivr") is None for h in mk10["history"] if h["d"] == "2026-11-23") and mk10["history"][-1].get("v") == 3)
sg10 = json.load(open(os.path.join(fo.OPTIONS_DIR, "signals.json"))) if os.path.exists(os.path.join(fo.OPTIONS_DIR, "signals.json")) else {"tickers": {}}
_, sig10, _ = fo.build_outputs(fo.chain_files())
T(f"signals.json: no row for a quote-less chain (NEWD), the live one kept (KEEP): {sorted(sig10['tickers'])}", "NEWD" not in sig10["tickers"] and "KEEP" in sig10["tickers"])
shutil.rmtree(tmp)

# 10. z209 - the 30-day hole; dealer gamma
today = _dt.date(2026, 11, 25)
spy_exps, dd_ = [], today
while dd_ <= _dt.date(2026, 12, 31):                                  # daily expiries to year end (SPY-like)
    if dd_.weekday() < 5 and dd_ not in (_dt.date(2026, 11, 26), _dt.date(2026, 12, 25)):
        spy_exps.append(dd_.isoformat())
    dd_ += _dt.timedelta(days=1)
for m in range(1, 13):
    f = _dt.date(2027, m, 15); f += _dt.timedelta(days=(4 - f.weekday()) % 7); spy_exps.append(f.isoformat())
spy_exps += ["2027-12-17", "2028-01-21", "2028-12-15", "2029-01-19"]
lad = fo._select_expiries(sorted(set(spy_exps)), today)
ld = [(_dt.date.fromisoformat(e) - today).days for e in lad]
T(f"full ladder for daily expiries: December's monthly (23 d) and one near 30 days in ({ld})", "2026-12-18" in lad and any(26 <= x <= 34 for x in ld))
T(f"... within the cap ({len(lad)} <= {fo.MAX_EXPIRIES}), furthest kept, chronological", len(lad) <= fo.MAX_EXPIRIES and lad[-1] == "2029-01-19" and lad == sorted(lad))
small = ["2026-11-27", "2026-12-18", "2027-01-15", "2027-06-18"]
T("a name with few expiries keeps them all", fo._select_expiries(small, today) == small)

def oi_chain(call_oi, put_oi, S=100.0, dte=21, asof="2026-11-25T18:00:00Z", sig=0.25, r=0.04):
    """One expiry, strikes 80-120 every 1, two-sided Black-76 quotes (so parity gives every contract an ivMid)."""
    T_ = max(dte, 0.5) / 365.0
    F = S * math.exp(r * T_)
    calls, puts = [], []
    for K in range(80, 121):
        for typ, arr, oi in (("call", calls, call_oi(K)), ("put", puts, put_oi(K))):
            p = fo._b76(typ, F, K, T_, r, sig)
            arr.append({"strike": float(K), "bid": round(p * 0.995, 4), "ask": round(p * 1.005, 4) + 0.01, "mid": round(p, 4),
                        "iv": sig, "volume": 10, "openInterest": oi})
    dd = {"ticker": "SYN", "spot": S, "asOf": asof, "riskFreeRate": r,
          "expiries": [{"expiry": "2026-12-16", "dte": dte, "calls": calls, "puts": puts}]}
    return fo.parity_iv(dd)
g_call = fo.dealer_gamma(oi_chain(lambda k: 1000, lambda k: 0))
g_put = fo.dealer_gamma(oi_chain(lambda k: 0, lambda k: 1000))
T(f"dealer gamma: calls only positive ({g_call['gex']:,}), puts only negative ({g_put['gex']:,}), same size", g_call["gex"] > 0 > g_put["gex"] and abs(g_call["gex"] + g_put["gex"]) / g_call["gex"] < 0.05)
# by hand: Black-Scholes spot gamma, and the total = sum of OI x gamma x 100 x S^2 x 1 % over the contracts
Tn, Fn = 21 / 365, 100 * math.exp(0.04 * 21 / 365)
d1n = (math.log(Fn / 100) + 0.5 * 0.25 ** 2 * Tn) / (0.25 * math.sqrt(Tn))
want = math.exp(-0.04 * Tn) * (Fn / 100) * fo._norm_pdf(d1n) / (100 * 0.25 * math.sqrt(Tn))
T(f"spot gamma by hand: {fo._bs_gamma(100, 100, Tn, 0.25, Fn, 0.04):.6f} vs {want:.6f}", abs(fo._bs_gamma(100, 100, Tn, 0.25, Fn, 0.04) - want) < 1e-12)
cc = oi_chain(lambda k: 1000, lambda k: 0)
tot = sum(1000 * fo._bs_gamma(100, o["strike"], Tn, fo._iv_of(o), cc["expiries"][0]["forward"], 0.04) * 100 * 100 ** 2 * 0.01 for o in cc["expiries"][0]["calls"])
T(f"dealer gamma = the sum over contracts ({g_call['gex']:,} vs {round(tot):,})", abs(g_call["gex"] - tot) < 2)
mixed = fo.dealer_gamma(oi_chain(lambda k: 3000 - (k - 105) * 100 if k >= 105 else 50, lambda k: 3000 - (95 - k) * 100 if k <= 95 else 50))
T(f"dealer gamma: puts below / calls above (OI fading away from the money) -> a flip between the walls ({mixed['flip']}, walls {mixed['putWall']} / {mixed['callWall']})",
  mixed["flip"] and 90 < mixed["flip"] < 110 and mixed["callWall"] == 105 and mixed["putWall"] == 95)
z0 = oi_chain(lambda k: 1000, lambda k: 0, dte=0, asof="2026-11-25T21:30:00Z"); z0["expiries"][0]["expiry"] = "2026-11-25"
T("dealer gamma: an expiring chain read after the close counts nothing (None)", fo.dealer_gamma(z0) is None)
z1 = oi_chain(lambda k: 1000, lambda k: 0, dte=0, asof="2026-11-25T17:00:00Z"); z1["expiries"][0]["expiry"] = "2026-11-25"
g1 = fo.dealer_gamma(z1)
T(f"dealer gamma: in the session 0DTE counts, in its own bucket ({g1['byTenor']['0dte']:,})", g1 and g1["byTenor"]["0dte"] == g1["gex"] > 0)
ch = fo.dealer_change({"byExpiry": {"2026-12-18": [100, 200], "2027-01-15": [50, 100], "2026-11-27": [999, 999]}},
                      {"d": "2026-11-24", "byExpiry": {"2026-12-18": [90, 220], "2027-01-15": [50, 100], "2026-11-25": [500, 500]}})
T(f"dealer change on the common expiries only ({ch})", ch == {"callChgPct": round((150 / 140 - 1) * 100, 2), "putChgPct": round((300 / 320 - 1) * 100, 2), "common": 2, "prior": "2026-11-24"})
tmp = tempfile.mkdtemp()
fo.DATA_DIR, fo.OPTIONS_DIR, fo.SURF_DIR = tmp, os.path.join(tmp, "options"), os.path.join(tmp, "surfaces")
os.makedirs(fo.OPTIONS_DIR)
now10 = _dt.datetime(2026, 12, 9, 18, 0, tzinfo=_dt.timezone.utc)                  # z213: fixed - Wed 13:00 ET
nowiso = now10.strftime("%Y-%m-%dT%H:%M:%SZ")
spyc = oi_chain(lambda k: 3000 if k >= 105 else 50, lambda k: 3000 if k <= 95 else 50, asof=nowiso); spyc["ticker"] = "SPY"
json.dump(spyc, open(os.path.join(fo.OPTIONS_DIR, "SPY.json"), "w"))
prior_day = "2026-12-08"
json.dump({"history": [], "dealerHistory": [{"d": prior_day, "sym": "SPY", "gex": 1, "flip": 100, "spot": 100, "callOI": 1, "putOI": 1,
                                             "byExpiry": {"2026-12-16": [40000, 50000]}}]}, open(os.path.join(fo.OPTIONS_DIR, "market.json"), "w"))
_, _, mk11 = fo.build_outputs(fo.chain_files(), now=now10)
dl = (mk11.get("dealer") or {}).get("SPY") or {}
T(f"market.json dealer: SPY's gamma, flip, walls and the change vs the prior row ({dl.get('change')})",
  dl.get("gex") is not None and dl.get("flip") and (dl.get("change") or {}).get("prior") == prior_day and "byExpiry" not in dl)
T("market.json dealerHistory: today's row added beside the prior one; the method said", len(mk11["dealerHistory"]) == 2 and "assumes dealers" in mk11["dealerMethod"])
tie = fo.dealer_gamma(oi_chain(lambda k: 3000 if k >= 105 else 50, lambda k: 3000 if k <= 95 else 50))
T(f"walls: a tie goes to the strike nearest the price ({tie['putWall']} / {tie['callWall']})", tie["putWall"] == 95 and tie["callWall"] == 105)
shutil.rmtree(tmp)

# 11. z213 - NYSE sessions only
H = lambda y: sorted(d.isoformat() for d in fo.nyse_holidays(y))
T(f"calendar 2026 = the NYSE's published list ({H(2026)})", H(2026) == ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
  "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"])
T(f"calendar 2027: Good Friday 03-26, Juneteenth 06-18 (Sat -> Fri), July 4 -> 07-05, Christmas 12-24 ({H(2027)})",
  H(2027) == ["2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
              "2027-11-25", "2027-12-24"])
T("calendar 2024 / 2025 / 2028 = the published lists (2028: a Saturday New Year is not observed)",
  H(2024) == ["2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25"]
  and H(2025) == ["2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25"]
  and H(2028) == ["2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25"])
T("calendar: no Juneteenth before 2022; 2021-12-31 open (New Year 2022 fell on a Saturday)",
  not any(d.month == 6 and d.day in (18, 19, 20) for d in fo.nyse_holidays(2021)) and fo.trading_day(_dt.date(2021, 12, 31)))
T("closed_reason: Christmas Day / weekend / Christmas Eve (a half day) trades / Thanksgiving",
  fo.closed_reason(_dt.date(2026, 12, 25)) == "Christmas Day" and fo.closed_reason(_dt.date(2026, 12, 26)) == "weekend"
  and fo.closed_reason(_dt.date(2026, 12, 24)) is None and fo.closed_reason(_dt.date(2026, 11, 26)) == "Thanksgiving Day")
fo.CLOSED_EXTRA.add("2025-01-09")
T("OPTIONS_CLOSED_DATES: a one-off closure (2025-01-09, a national day of mourning)", not fo.trading_day(_dt.date(2025, 1, 9))
  and "OPTIONS_CLOSED_DATES" in fo.closed_reason(_dt.date(2025, 1, 9)))
fo.CLOSED_EXTRA.discard("2025-01-09")
T("prev_trading_day: Mon 11-30 -> Fri 11-27; Mon 2027-01-18 (MLK) -> Fri 01-15; Sat 12-26 -> Thu 12-24",
  fo.prev_trading_day(_dt.date(2026, 11, 30)) == _dt.date(2026, 11, 27) and fo.prev_trading_day(_dt.date(2027, 1, 19)) == _dt.date(2027, 1, 15)
  and fo.prev_trading_day(_dt.date(2026, 12, 26)) == _dt.date(2026, 12, 24))
SO = lambda x: (fo.session_of(x) or "").__str__()
T("session_of: Fri 19:30 EST (00:30 UTC Sat) -> Friday; Fri 20:30 EDT -> Friday",
  SO("2026-11-28T00:30:00Z") == "2026-11-27" and SO("2026-10-17T00:30:00Z") == "2026-10-16")
T("session_of: Thanksgiving 13:00 ET -> 11-25; Mon 08:00 ET (pre-open) -> Fri 11-27; 09:30 ET sharp -> that day",
  SO("2026-11-26T18:00:00Z") == "2026-11-25" and SO("2026-11-30T13:00:00Z") == "2026-11-27" and SO("2026-12-10T14:30:00Z") == "2026-12-10")
T("session_of: Sat 12-26 -> Thu 12-24 (Christmas between); 2026-07-03 (July 4 observed) -> 07-02; microseconds + Z parse",
  SO("2026-12-26T15:00:00Z") == "2026-12-24" and SO("2026-07-03T15:00:00Z") == "2026-07-02" and SO("2026-12-10T16:36:45.123456Z") == "2026-12-10")
T("session_of: a bare date / junk / None -> None", fo.session_of("2026-12-10") is None and fo.session_of("soon") is None and fo.session_of(None) is None)

# the closed-day surface fix - the live SPY shape (Saturday reads dated by UTC, Thanksgiving's)
def snd(d, lvl=20.0):
    g = [[None] * 9 for _ in fo.SURF_TENORS]
    g[fo.SURF_TENORS.index(30)][fo.SURF_M.index(1.0)] = lvl
    return {"date": d, "spot": 1, "iv": g}
live = [snd(d, lv) for d, lv in (("2026-10-15", 14.62), ("2026-10-17", 15.16), ("2026-10-19", 14.68), ("2026-10-30", 16.72),
                                  ("2026-10-31", 16.42), ("2026-11-25", 22.17), ("2026-11-26", 23.6), ("2026-11-27", 19.91))]
fx, ch = fo.closed_day_fix(live)
lv30 = lambda x: x["iv"][fo.SURF_TENORS.index(30)][fo.SURF_M.index(1.0)]
T(f"closed-day fix (SPY's live dates): Sat 10-17 -> Fri 10-16 (its only read), Sat 10-31 = Friday's evening read -> replaces 10-30, "
  f"Thanksgiving dropped ({ch})",
  [(x["date"], lv30(x)) for x in fx] == [("2026-10-15", 14.62), ("2026-10-16", 15.16), ("2026-10-19", 14.68), ("2026-10-30", 16.42),
                                         ("2026-11-25", 22.17), ("2026-11-27", 19.91)]
  and dict(ch) == {"2026-10-17": "moved to 2026-10-16 - its evening read, dated by UTC",
                   "2026-10-31": "replaced 2026-10-30 - its evening read, dated by UTC",
                   "2026-11-26": "dropped - Thanksgiving Day; 2026-11-25 has its own"})
fx2, ch2 = fo.closed_day_fix([snd("2027-01-14"), snd("2027-01-16"), snd("2027-01-17"), snd("2027-01-18"), snd("2027-01-19")])
T(f"closed-day fix: Sat + Sun + MLK Monday with no Friday read -> the first moves to Friday, the rest go ({ch2})",
  [x["date"] for x in fx2] == ["2027-01-14", "2027-01-15", "2027-01-19"] and len(ch2) == 3)
T("closed-day fix: a clean series is untouched (same objects, no changes)", fo.closed_day_fix(fx)[1] == [] and fo.closed_day_fix(fx)[0] == fx)
fx3, ch3 = fo.closed_day_fix([snd("2026-12-24", 20.0), snd("2026-12-26", 30.0)])
T(f"closed-day fix: the Saturday after Christmas (a Friday holiday) is a closed-day read, not an evening one -> dropped ({ch3})",
  [(x["date"], lv30(x)) for x in fx3] == [("2026-12-24", 20.0)] and ch3 == [("2026-12-26", "dropped - weekend; 2026-12-24 has its own")])

tmp = tempfile.mkdtemp()
fo.DATA_DIR, fo.OPTIONS_DIR, fo.SURF_DIR = tmp, os.path.join(tmp, "options"), os.path.join(tmp, "surfaces")
os.makedirs(fo.OPTIONS_DIR); os.makedirs(fo.SURF_DIR)
json.dump({"ticker": "SPY", "snapshots": live}, open(os.path.join(fo.SURF_DIR, "SPY.json"), "w"))
fixed11 = fo.sweep_surfaces()
T(f"surface sweep: the closed-day snapshots fixed once ({fixed11})", fixed11 == {"2026-10-17": 1, "2026-10-31": 1, "2026-11-26": 1}
  and [x["date"] for x in json.load(open(os.path.join(fo.SURF_DIR, "SPY.json")))["snapshots"]][:2] == ["2026-10-15", "2026-10-16"]
  and fo.sweep_surfaces() == {})
# a new snapshot takes its chain's session, not its UTC date
real_cms, real_qq = fo.constant_maturity_surface, fo.quote_quality
fo.constant_maturity_surface = lambda d: snd("x", 21.0)["iv"]
fo.quote_quality = lambda d: 90.0
fo.update_surface_history("EVE", {"ticker": "EVE", "spot": 50.0, "asOf": "2026-11-28T00:30:00.5Z"})        # Fri 19:30 EST
fo.update_surface_history("EVE", {"ticker": "EVE", "spot": 51.0, "asOf": "2026-11-26T21:00:00Z"})          # Thanksgiving 16:00 ET
ev = json.load(open(os.path.join(fo.SURF_DIR, "EVE.json")))["snapshots"]
T(f"surface: a Friday 19:30 EST read is Friday's (was Saturday's by UTC); a holiday read fills Wednesday ({[(x['date'], x['spot']) for x in ev]})",
  [(x["date"], x["spot"]) for x in ev] == [("2026-11-25", 51.0), ("2026-11-27", 50.0)])
r2 = fo.update_surface_history("EVE", {"ticker": "EVE", "spot": 52.0, "asOf": "2026-11-26T22:00:00Z"})        # another holiday read
fo.update_surface_history("EVE", {"ticker": "EVE", "spot": 53.0, "asOf": "2026-11-27T22:30:00Z"})               # Fri 17:30 ET, same day
ev = json.load(open(os.path.join(fo.SURF_DIR, "EVE.json")))["snapshots"]
T(f"surface: a late read never replaces a session's own; a same-day evening read does (latest wins) ({[(x['date'], x['spot']) for x in ev]})",
  r2 is False and [(x["date"], x["spot"]) for x in ev] == [("2026-11-25", 51.0), ("2026-11-27", 53.0)])
fo.constant_maturity_surface, fo.quote_quality = real_cms, real_qq

# market.json: closed-day history / dealer rows out; a dealer row takes its chain's session
spy = oi_chain(lambda k: 3000 if k >= 105 else 50, lambda k: 3000 if k <= 95 else 50, asof="2026-12-08T23:30:00Z")   # Tue 18:30 ET
spy["ticker"] = "SPY"; json.dump(spy, open(os.path.join(fo.OPTIONS_DIR, "SPY.json"), "w"))
row = lambda d, sym="SPY": {"d": d, "sym": sym, "gex": 1, "flip": 100, "spot": 100, "callOI": 1, "putOI": 1, "byExpiry": {"2026-12-16": [40000, 50000]}}
json.dump({"history": [{"d": "2026-11-25", "br": 0.51, "n": 1964, "v": 2}, {"d": "2026-11-26", "br": 0.49, "n": 1505, "v": 2},
                       {"d": "2026-11-28", "br": 0.48, "n": 9, "v": 2}, {"d": "2026-12-07", "br": 0.47, "n": 1600, "v": 2}],
           "dealerHistory": [row("2026-11-26"), row("2026-11-26", "QQQ"), row("2026-12-07"), row("2026-12-08")]},
          open(os.path.join(fo.OPTIONS_DIR, "market.json"), "w"))
now11 = _dt.datetime(2026, 12, 9, 15, 0, tzinfo=_dt.timezone.utc)                                             # Wed 10:00 ET
_, _, mk = fo.build_outputs(fo.chain_files(), now=now11)
T(f"history: Thanksgiving's and a Saturday's rows out, the session's row added ({[h['d'] for h in mk['history']]})",
  [h["d"] for h in mk["history"]] == ["2026-11-25", "2026-12-07", "2026-12-09"])
dh = [(h["d"], h["sym"]) for h in mk["dealerHistory"]]
T(f"dealerHistory: the 11-26 rows out; SPY's Tuesday-evening chain is Tuesday's row (replacing it, once), not Wednesday's ({dh})",
  dh == [("2026-12-07", "SPY"), ("2026-12-08", "SPY")] and mk["dealer"]["SPY"]["session"] == "2026-12-08"
  and (mk["dealer"]["SPY"].get("change") or {}).get("prior") == "2026-12-07")

# main(): nothing happens on a closed day; a half day trades
calls11 = []
def fake11(t, r, tries=3, lite=False):
    calls11.append(t); g, _ = synth_chain(ticker=t, dte=30); g["asOf"] = "2026-12-24T16:00:00Z"; return fo.parity_iv(g)
fo.fetch_with_retry = fake11
reads11 = []
fo._read_universe = lambda: reads11.append(1) or ["AAA"]
os.environ.pop("OPTIONS_CLOSED_ANYWAY", None)
for f in os.listdir(fo.OPTIONS_DIR): os.remove(os.path.join(fo.OPTIONS_DIR, f))
for when in (_dt.datetime(2026, 12, 25, 15, 0, tzinfo=_dt.timezone.utc), _dt.datetime(2026, 11, 26, 21, 30, tzinfo=_dt.timezone.utc),
             _dt.datetime(2026, 12, 26, 15, 0, tzinfo=_dt.timezone.utc)):
    fo.main(now=when)
T("main on Christmas / Thanksgiving evening / a Saturday: no universe read, no fetch, no file written",
  calls11 == [] and reads11 == [] and os.listdir(fo.OPTIONS_DIR) == [])
fo.main(now=_dt.datetime(2026, 12, 24, 16, 0, tzinfo=_dt.timezone.utc))                                        # Christmas Eve 11:00 ET
T(f"main on Christmas Eve (a 13:00 half day): it runs ({calls11})", calls11 == ["AAA"] and os.path.exists(os.path.join(fo.OPTIONS_DIR, "market.json")))
calls11.clear(); os.environ["OPTIONS_CLOSED_ANYWAY"] = "1"
fo.main(now=_dt.datetime(2026, 12, 25, 15, 0, tzinfo=_dt.timezone.utc))
T("main: OPTIONS_CLOSED_ANYWAY=1 overrides", calls11 == ["AAA"])
# 12. z240 SR-F4 - ONE convention for what the app shows: skew = 25-delta put minus call (+ = puts richer), term = 90-day minus
#     30-day ATM IV (+ = normal). The breadth carries the median term and the skew leaders on that convention; a skew beyond
#     30 pts is a quote problem (IBN 153.9 pp) - out of the leaders, counted. The bot's appSignal / signals.json unchanged.
def _sum12(t, sk, ts):
    return {"t": t, "summ": {"skew25": sk, "termSlope": ts, "atmIv30": 0.3}}
b12 = fo.breadth_stats([_sum12("AAA", 0.04, 0.02), _sum12("BBB", 0.09, -0.03), _sum12("IBN", 1.539, 0.01),
                        _sum12("CCC", -0.01, 0.05), _sum12("DDD", 0.06, None)])
T(f"breadth: skew leaders on the shown convention, the 153.9-pt quote left out and counted ({b12.get('heaviestSkew25')}, {b12.get('skew25Suspect')})",
  [x["ticker"] for x in b12["heaviestSkew25"]] == ["BBB", "DDD", "AAA", "CCC"] and b12["skew25Suspect"] == 1)
T(f"breadth: median term on 90-day minus 30-day ({b12.get('medianTerm')})", b12["medianTerm"] == 0.015)
dA, _ = synth_chain(dte=30, skew=0.5, sig=0.30)
dB, _ = synth_chain(dte=91, skew=0.5, sig=0.24)
dA["expiries"] += dB["expiries"]; dA["expiries"][1]["expiry"] = "2027-01-14"
fo.parity_iv(dA)
s12 = fo.summarize_chain(dA)
a12 = fo.app_signal(dA)
T(f"one chain, both reads: the shown skew is the 25-delta put minus call (+{s12['skew25']}) and term 90 - 30 is negative when the near "
  f"month is richer ({s12['termSlope']}); the bot's app signal keeps its own measures ({a12})",
  s12["skew25"] > 0.03 and s12["termSlope"] < 0 and a12 is not None)

# 13. z250 - no mid without a two-sided market. A 11-09 0950 ET: the Jan-2027 180 call had no bid and an ask near 11.20;
#     the old mid averaged the missing bid as 0 -> 5.60, the bot stopped out on it and "sold" at 5.60 into no bid.
r13 = fo._row("call", {"strike": 180, "lastPrice": 9.8, "bid": 0, "ask": 11.2, "impliedVolatility": 0.41, "volume": 0, "openInterest": 300},
              176.13, 67 / 365, 0.04)
T(f"_row: ask only (bid 0, ask 11.20) -> no mid, oneSided 'ask', the last trade kept ({r13['mid']}, {r13.get('oneSided')}, {r13['last']})",
  r13["mid"] is None and r13.get("oneSided") == "ask" and r13["last"] == 9.8 and r13["bid"] == 0 and r13["ask"] == 11.2)
r13b = fo._row("put", {"strike": 50, "lastPrice": 1.2, "bid": 0.9, "ask": 0, "impliedVolatility": 0.3, "volume": 3, "openInterest": 300},
               52.0, 30 / 365, 0.04)
T(f"_row: bid only -> no mid, oneSided 'bid' ({r13b['mid']}, {r13b.get('oneSided')})", r13b["mid"] is None and r13b.get("oneSided") == "bid")
r13c = fo._row("call", {"strike": 100, "lastPrice": 2.5, "bid": 2.4, "ask": 2.6, "impliedVolatility": 0.25, "volume": 5, "openInterest": 500},
               100.0, 30 / 365, 0.04)
T(f"_row: two-sided -> mid (2.40 / 2.60 -> {r13c['mid']}), no oneSided", r13c["mid"] == 2.5 and "oneSided" not in r13c)
r13d = fo._row("call", {"strike": 100, "lastPrice": 2.5, "bid": 2.7, "ask": 2.6, "impliedVolatility": 0.25, "volume": 5, "openInterest": 500},
               100.0, 30 / 365, 0.04)
T(f"_row: a crossed quote (bid 2.70 > ask 2.60) -> no mid ({r13d['mid']})", r13d["mid"] is None)
r13e = fo._row("call", {"strike": 100, "lastPrice": 2.5, "bid": 0, "ask": 0, "impliedVolatility": 0.25, "volume": 5, "openInterest": 500},
               100.0, 30 / 365, 0.04)
T(f"_row: no quote at all -> no mid (was the last trade), breakeven from the last trade ({r13e['mid']}, {r13e['breakeven']})",
  r13e["mid"] is None and r13e["breakeven"] == 102.5 and "oneSided" not in r13e)


shutil.rmtree(tmp)
# 14. z347 - the skew from contracts with a real market, no expired expiry after the close, the Treasury's rate, the time left
import datetime as _dt
UTC = _dt.timezone.utc
at_et = lambda y, mo, da, h, m=0: _dt.datetime(y, mo, da, h, m, tzinfo=fo.ET).astimezone(UTC)
T("an expiry ends at 16:00 ET on its day", fo.expiry_live("2026-12-29", at_et(2026, 12, 29, 15, 59)) and not fo.expiry_live("2026-12-29", at_et(2026, 12, 29, 16)))
T("... at 13:00 on a half day (Dec 24, the day after Thanksgiving, July 2 is a full day in 2026)", not fo.expiry_live("2026-12-24", at_et(2026, 12, 24, 13))
  and not fo.expiry_live("2026-11-27", at_et(2026, 11, 27, 13, 5)) and fo.expiry_live("2026-07-02", at_et(2026, 7, 2, 15)))
T("... after midnight UTC it is still the same New York day", fo.expiry_live("2026-12-30", _dt.datetime(2026, 12, 30, 2, 0, tzinfo=UTC)))
T("a 1-day option at 10:00 ET has 1.25 days", abs(fo.years_left("2026-12-30", fo.quote_time(at_et(2026, 12, 29, 10))) * 365 - 1.25) < 1e-9)
T("... read in the evening it has 1 day (the closing quotes)", abs(fo.years_left("2026-12-30", fo.quote_time(at_et(2026, 12, 29, 18))) * 365 - 1.0) < 1e-9)
T("a Sunday read is Friday's close", fo.quote_time(at_et(2026, 12, 27, 12)) == at_et(2026, 12, 24, 13))   # Christmas Friday: Thursday's half day
T("the monthly expiry: the third Friday, the Thursday when it is Juneteenth", [str(fo.monthly_expiry(*x)) for x in ((2027, 1), (2026, 6), (2027, 6), (2027, 3))]
  == ["2027-01-15", "2026-06-18", "2027-06-17", "2027-03-19"])

CURVE = {"tenors": ["1mo", "1.5mo", "2mo", "3mo", "4mo", "6mo", "1yr", "2yr", "3yr", "5yr", "7yr", "10yr", "20yr", "30yr"],
         "rows": [["2026-12-28", 4.36, 4.45, 4.49, 4.5, 4.57, 4.64, 4.75, 4.85, 4.85, 4.87, 4.94, 5.04, 5.47, 5.44],
                  ["2026-12-29", 4.34, 4.43, 4.45, 4.47, 4.57, 4.63, 4.75, 4.85, 4.86, 4.89, 4.97, 5.07, 5.49, 5.46]]}
ry = fo.load_rates(_dt.date(2026, 12, 29), get=lambda u: CURVE)
T(f"the Treasury's 3-month point, compounded continuously ({ry.headline:.5f})", abs(ry.headline - 2 * math.log(1 + 0.0447 / 2)) < 1e-12 and ry.date == "2026-12-29")
T("... each expiry at its own maturity: 1 week = the 1-month point, 18 months between 1 and 2 years",
  ry.at(7 / 365) == ry.at(1 / 12) and ry.at(1.0) < ry.at(1.5) < ry.at(2.0))
rf = fo.load_rates(_dt.date(2026, 12, 29), get=lambda u: None)
T(f"no curve: 4.0 %, and it says so ({rf.source})", rf.at(1) == 0.04 and "could not be read" in rf.source and rf.date is None)
T("a curve weeks old is not today's", fo.load_rates(_dt.date(2027, 1, 20), get=lambda u: CURVE).date is None)

class _Side:
    def __init__(self, rows): self.rows = rows
    def iterrows(self): return enumerate(self.rows)
class _Chain:
    def __init__(self, exp, S, sig, t):
        F = S * math.exp((ry.at(t) - 0.01) * t)
        def side(typ):
            out = []
            for K in range(int(S * 0.8), int(S * 1.2) + 1, 2):
                p = fo._b76(typ, F, K, t, ry.at(t), sig + 0.4 * (1 - K / S))
                out.append({"strike": float(K), "lastPrice": round(p, 4), "bid": round(p * 0.98, 4) if p > 0.02 else 0.0, "ask": round(p * 1.02, 4) + (0 if p > 0.02 else 0.05),
                            "volume": 900 if K == S else 5, "openInterest": 100, "impliedVolatility": 0.9, "inTheMoney": False})
            return _Side(out)
        self.calls, self.puts = side("call"), side("put")
class _Tk:
    def __init__(self, t): self.options, self.fast_info = ["2026-12-29", "2026-12-30", "2027-01-15", "2027-01-29", "2027-02-19", "2027-06-17"], {"last_price": 100.0}
    def option_chain(self, exp): return _Chain(exp, 100.0, 0.30, fo.years_left(exp, fo.quote_time(NOW13)))
fo.yf.Ticker = _Tk
fo.fetch_ticker = _real_fetch_ticker
NOW13 = at_et(2026, 12, 29, 15, 30)
c_in = fo.fetch_ticker("SYN", ry, now=NOW13)
NOW13 = at_et(2026, 12, 29, 17, 30)
c_out = fo.fetch_ticker("SYN", ry, now=NOW13)
T("in the session today's expiry is fetched", [e["expiry"] for e in c_in["expiries"]][0] == "2026-12-29" and c_in["expiries"][0]["dte"] == 0)
T("after the close it is not", [e["expiry"] for e in c_out["expiries"]][0] == "2026-12-30")
T("... nor at 01:00 UTC, when the runner's date is already tomorrow: the days are New York's",
  fo.fetch_ticker("SYN", ry, now=_dt.datetime(2026, 12, 30, 1, 0, tzinfo=UTC))["expiries"][0]["dte"] == 1)
jan = [e for e in c_out["expiries"] if e["expiry"] == "2027-01-29"][0]
T(f"each expiry keeps its time and rate (t {jan['t']}, r {jan['r']})", abs(jan["t"] * 365 - 31) < 0.01 and abs(jan["r"] - ry.at(jan["t"])) < 1e-5)
T(f"the chain says where the rate came from ({c_out['rateSource']}, {c_out['rateDate']})", c_out["riskFreeRate"] == round(ry.headline, 4) and c_out["rateDate"] == "2026-12-29")
T("the standard monthly is marked: Jan 15, Feb 19, June 17 (Juneteenth)", [e["expiry"] for e in c_out["expiries"] if e["monthly"]] == ["2027-01-15", "2027-02-19", "2027-06-17"])
atm = [o for o in jan["calls"] if o["strike"] == 100.0][0]
T(f"the mid IV comes back exact with the expiry's own time and rate ({atm['ivMid']} for 0.30)", abs(atm["ivMid"] - 0.30) < 0.003)

s_in = fo.summarize_chain(c_in, NOW13)                       # fetched at 15:30, summed up at 17:30
T("a chain fetched before the close is summed up without the expiry that is over", s_in["nearestExpiry"] == "2026-12-30" and s_in["expiries"] == len(c_in["expiries"]) - 1)
T("... its unusual prints too", s_in["unusual"] and all(u["expiry"] != "2026-12-29" for u in s_in["unusual"]))
T("... and put / call open interest", fo.chain_oi(c_in, NOW13)[0] == fo.chain_oi(c_in)[0] - sum(o["openInterest"] for o in c_in["expiries"][0]["calls"]))
T("... it carries its session", s_in["session"] == "2026-12-29")
true_skew = None
F, t_, r_ = jan["forward"], jan["t"], jan["r"]
def _iv25(typ):
    lo, hi = (60.0, F) if typ == "put" else (F, 160.0)
    for _ in range(80):
        K = 0.5 * (lo + hi); v = 0.30 + 0.4 * (1 - K / 100)
        d1 = (math.log(F / K) + 0.5 * v * v * t_) / (v * math.sqrt(t_)); dl = fo._norm_cdf(d1) if typ == "call" else 1 - fo._norm_cdf(d1)
        if (dl > 0.25) == (typ == "put"): hi = K
        else: lo = K
    return 0.30 + 0.4 * (1 - K / 100)
true_skew = _iv25("put") - _iv25("call")
T(f"25-delta skew {s_in['skew25']} is the smile's own {true_skew:.4f}, though Yahoo's IV says 0.90 everywhere", abs(s_in["skew25"] - true_skew) < 0.002 and s_in["skewExpiry"] == "2027-01-29")
T(f"... with what the quotes leave open ({s_in['skew25Err']})", 0 < s_in["skew25Err"] < 0.02)

# XLRE, 12-29 as Yahoo had it (skew read +89.8 pts): the 47 call has no bid, the 50 put is in the money
rows = lambda side: [dict(strike=k, bid=b, ask=a, iv=iv, delta=dl, volume=5, openInterest=50, mid=None) for k, b, a, iv, dl in side]
xl = {"ticker": "XLRE", "spot": 44.875, "asOf": "2026-12-29T21:11:56Z", "riskFreeRate": 0.0442, "expiries": [{"expiry": "2027-01-15", "dte": 17,
      "puts": rows([(38, 0, 5.0, 1.4355, -0.2427), (42, 0, 0.2, 0.2808, -0.1243), (43, 0.05, 0.2, 0.21, -0.1573), (44, 0.15, 0.3, 0.1641, -0.2655), (50, 4.6, 7.6, 0.6748, -0.7444)]),
      "calls": rows([(35, 9.6, 11.0, 0.9121, 0.9147), (45, 0.35, 0.6, 0.166, 0.4969), (46, 0.1, 0.25, 0.1655, 0.2666), (47, 0, 0.3, 0.2539, 0.2168), (49, 0, 0.75, 0.5371, 0.2468)])}]}
fo.parity_iv(xl)
sx = fo.summarize_chain(xl, NOW13)
T(f"XLRE's quotes: a skew of a few points or none, never 89.8 ({sx['skew25']})", sx["skew25"] is None or abs(sx["skew25"]) < 0.05)
bad = json.loads(json.dumps(xl)); bad["expiries"][0]["puts"] = rows([(38, 0, 5.0, 1.4355, -0.2427), (42, 0, 0.2, 0.28, -0.12)])
T("no put with a bid: no skew", fo.summarize_chain(bad, NOW13)["skew25"] is None)
b14 = fo.breadth_stats([{"t": "A", "summ": fo.summarize_chain(bad, NOW13)}, {"t": "B", "summ": s_in}, {"t": "C", "summ": dict(s_in, skew25=0.07)}])
T(f"breadth: the share at 6 pts or more is of the names that have a skew, under its own name ({b14['skew6Share']} of {b14['skew25N']}, {b14['n']} names)",
  b14["skew6Share"] == 0.5 and b14["skew25N"] == 2 and b14["n"] == 3 and "skewHighShare" not in b14)

# 15. z380: the chains the Trading Floor's traders hold or wait for join the session's passes
import datetime as _dt15
_get15, _dir15, _list15, tmp15 = fo._get_json, fo.OPTIONS_DIR, fo._read_list, tempfile.mkdtemp()
fo.OPTIONS_DIR = tmp15
fo._read_list = lambda name: ["SPY", "AAPL"] if name == "options_universe.txt" else []
json.dump({"tickers": {"AAA": {"ladder": "full"}, "BBB": {"ladder": "lite"}, "AAPL": {"ladder": "full"}}}, open(os.path.join(tmp15, "summary.json"), "w"))
today15 = _dt15.datetime.now(fo.ET).date()
docs15 = {}
fo._get_json = lambda url: docs15.get(url.split("TheMostLocal/")[1])
BOT15 = {"trades": [{"ticker": "MSFT", "status": "open"}, {"ticker": "OLD", "status": "closed"}]}
watch15 = lambda names, days=0: {"schema": "valuatio-floor-watch/v1", "date": (today15 - _dt15.timedelta(days=days)).isoformat(), "tickers": names}
def uni15(watch, tier="core"):
    docs15.clear(); docs15["TRAPP2-BOT/main/data/bot_training_data.json"] = BOT15
    if watch is not None: docs15["TRAPP2-BOT/main/data/floor/watch.json"] = watch
    os.environ["OPTIONS_TIER"] = tier; fo.TIER_OF.clear()
    return read_universe()
CORE15 = ["SPY", "AAPL", "MSFT"]
T("no watch list: the core list is what it was", uni15(None) == CORE15 and fo.TIER_OF == {})
T("the traders' chains come after it, each name once", uni15(watch15({"AAA": ["VIK"], "BBB": ["VON", "VITO"], "AAPL": ["VIK"]})) == CORE15 + ["AAA", "BBB"])
T("a name keeps the ladder it has on file", fo.TIER_OF == {"BBB": "lite"})
T("held over a weekend: still read; a list from last week: not", uni15(watch15({"AAA": ["VIK"]}, 4)) == CORE15 + ["AAA"] and uni15(watch15({"AAA": ["VIK"]}, 8)) == CORE15)
T("a file that isn't a watch list adds nothing", all(uni15(w) == CORE15 for w in ([], {"tickers": ["AAA"]}, {"date": "x", "tickers": {"AAA": []}}, watch15(["AAA"]), {"date": today15.isoformat()})))
T("only symbols, and at most FLOOR_WATCH_MAX of them", uni15(watch15({"../X": [], "^VIX": [], "BTC-USD": [], "GLEN.L": [], "OK": []})) == CORE15 + ["OK"]
  and len(uni15(watch15({f"N{i:03d}": [] for i in range(90)}))) == 3 + fo.FLOOR_WATCH_MAX)
fo._book_universe, _book15 = (lambda: [("AAA", 2.0), ("BBB", 1.0)]), fo._book_universe
fo.FULL_TOP_N, _full15 = 0, fo.FULL_TOP_N
T("a broad pass doesn't read it: the evening's ladders are what they were", uni15(watch15({"BBB": ["VON"]}), "broad") == CORE15 + ["AAA", "BBB"] and fo.TIER_OF["BBB"] == "lite")
fo._get_json, fo.OPTIONS_DIR, fo._read_list, fo._book_universe, fo.FULL_TOP_N = _get15, _dir15, _list15, _book15, _full15
os.environ.pop("OPTIONS_TIER", None); fo.TIER_OF.clear(); shutil.rmtree(tmp15)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
