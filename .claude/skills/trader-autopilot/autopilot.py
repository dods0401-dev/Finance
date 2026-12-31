#!/usr/bin/env python3
"""trader-autopilot: rules-based, data-driven day trading on the Alpaca PAPER account.

Commands
  run       One decision pass (meant for an hourly scheduled task, 09:52-14:52 New York):
            guards -> daily scan candidates -> entry trigger (opening-range breakout, or a
            close above yesterday's high for daily setups) -> earnings filter (SEC 8-K) ->
            exit plan at the live price (1.5R and 2R) -> Time Machine (10,000 replays +
            history) -> budget -> risk check -> one bracket order (stop + target live at
            Alpaca). Every decision goes to the journal; orders and problems to Telegram.
  flatten   Cancels open orders and closes every position (flat-by, 15:50 New York).
  status    Prints the guards and today's state; sends nothing.

Flags: --dry-run (decide and report, never send an order), --now "YYYY-MM-DD HH:MM"
(New York; implies --dry-run), --no-telegram (print only). A pass with nothing bought, sold or wrong sends no message.

Hard limits, in code: paper endpoint only; the playbook's limits (rules.md, config.json)
and the extra autopilot ones below; one open position at a time; kill switches:
  - .claude/skills/trader-autopilot/autopilot.json  {"enabled": false}  (in git)
  - a Telegram message "/pausa" to the bot (holds while it is among the bot's last 24h
    of messages and newer than any "/riprendi")
Standard library only.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(SKILLS, "trader-journal"))
import journal as J  # noqa: E402
sys.path.insert(0, HERE)
import streams as ST  # noqa: E402

ROOT = J.ROOT
TRADER = J.TRADER
WORK = os.path.join(TRADER, "autopilot")
NY = J.NY
PAPER = "https://paper-api.alpaca.markets"
assert J.ALPACA == PAPER, "autopilot runs on the paper endpoint only"

SCAN = os.path.join(SKILLS, "trader-scanner", "scan.py")
ENTRY = os.path.join(SKILLS, "trader-entry", "entry.py")
EXIT = os.path.join(SKILLS, "trader-exit", "exit.py")
TM = os.path.join(SKILLS, "trader-timemachine", "timemachine.py")
SIZE = os.path.join(SKILLS, "trader-budget", "size.py")
RISK = os.path.join(SKILLS, "trader-risk", "check.py")

# FOMC decision days (statement 14:00 New York): no new entries before 14:30.
# 2027: federalreserve.gov schedule as revised on 2026-11-12 (October has no rate decision).
FOMC_DAYS = {"2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17"}
DAILY_SETUPS = {"breakout_20d", "bull_flag", "reclaim_ma20"}
SETTINGS_DEFAULT = {"enabled": True, "max_candidates": 40, "min_price": 10, "max_open_positions": 1,
                    "min_tm_avg_r": 0.05, "min_history_trades": 8, "max_chase_r": 0.25,
                    "targets": ["1.5R", "2R"], "level_stop": "atr:1", "orb_stop": "or-mid"}


# ---------------------------------------------------------------- helpers
def settings():
    s = dict(SETTINGS_DEFAULT)
    s.update(J.load(os.path.join(HERE, "autopilot.json"), {}) or {})
    return s


def ny_now(args):
    if args.now:
        return dt.datetime.strptime(args.now, "%Y-%m-%d %H:%M").replace(tzinfo=NY)
    return J.now_utc().astimezone(NY)


def hhmm(s):
    h, m = (int(x) for x in s.split(":"))
    return h * 60 + m


def run_json(cmd, timeout=180):
    """Runs an upstream script with --json; returns (dict or None, error text)."""
    try:
        p = subprocess.run([sys.executable] + cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    try:
        return json.loads(p.stdout), None
    except ValueError:
        return None, (p.stderr or p.stdout).strip().splitlines()[-1:] or ["no output"]


def alpaca_send(method, path, body=None):
    url = PAPER + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=dict(J.PLACEHOLDER_HEADERS, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


SID = "dt"   # the intraday engine serves "dt" (day trading) and "dl" (day trading lungo)
TITLES = {"dt": "⚡ <b>DAY TRADING</b>", "dl": "🌙 <b>DAY TRADING LUNGO</b>"}


def telegram_paused(sid="dt"):
    ps = J.safe(ST.paused)
    return bool(ps) and ST.is_paused(sid, ps)


# ---------------------------------------------------------------- earnings (SEC EDGAR 8-K item 2.02)
_CIK = None


def sec_ua(cfg):
    ua = os.environ.get("SEC_USER_AGENT") or str(cfg.get("sec_user_agent") or "")
    return ua if ua and "SET-ME" not in ua else "FinanceLab paper-trading research contact@example.org"


def earnings_block(symbol, today, cfg):
    """(blocked, reason). Blocks the earnings day and the day before, estimated from the
    8-K 2.02 filed for the same quarter a year earlier (+364 days, window -4/+1 days),
    and the day after a 2.02 filing (the report just came out)."""
    global _CIK
    ua = {"User-Agent": sec_ua(cfg)}
    try:
        if _CIK is None:
            raw = J.http_json("https://www.sec.gov/files/company_tickers.json", ua, timeout=30)
            _CIK = {v["ticker"].upper(): int(v["cik_str"]) for v in raw.values()}
        cik = _CIK.get(symbol.upper().replace(".", "-"))
        if not cik:
            return False, "nessun CIK SEC (ADR/estero?): filtro utili non applicabile"
        d = J.http_json("https://data.sec.gov/submissions/CIK%010d.json" % cik, ua, timeout=20)
        r = d["filings"]["recent"]
        dates = [dt.date.fromisoformat(r["filingDate"][i]) for i in range(len(r["form"]))
                 if r["form"][i] in ("8-K", "6-K") and "2.02" in (r["items"][i] or "")]
    except Exception as e:
        return False, "SEC non raggiungibile (%s): filtro utili saltato" % type(e).__name__
    for f in dates:
        if 0 <= (today - f).days <= 1:
            return True, "risultati appena pubblicati (8-K del %s)" % f
    for f in dates:
        est = f + dt.timedelta(days=364)
        if -4 <= (today - est).days <= 1 and 330 <= (today - f).days <= 400:
            return True, "utili attesi intorno al %s (stima da 8-K del %s)" % (est, f)
    return False, None


# ---------------------------------------------------------------- state from Alpaca
def day_state(cfg, now):
    """Today's state of the current intraday stream only (orders tagged dt- or dl-)."""
    c = ST.cfg()
    b, orders = ST.books(c)
    me = b[SID]
    dt_ids = {o["id"] for o, s_ in ST.flat_orders(orders) if s_ == SID}
    fills = [f for f in J.all_fills(J.parse_ts(c["start_date"] + "T00:00:00+00:00")) if f.get("order_id") in dt_ids]
    trades, _ = J.build_trades(fills, cfg)
    start = dt.datetime(now.year, now.month, now.day, tzinfo=NY)
    today_trades = [t for t in trades if t.get("close_ts") and t["close_ts"] >= start]
    today_orders = [o for o in orders if ST.sid_of(o.get("client_order_id")) == SID
                    and J.parse_ts(o.get("submitted_at")) and J.parse_ts(o["submitted_at"]) >= start]
    entries = [o for o in today_orders if o.get("side") == "buy" and not (
        o.get("status") in ("canceled", "rejected", "expired") and float(o.get("filled_qty") or 0) == 0)]
    budget = float(c["list"][SID]["budget"])
    positions = []
    for sym, q in me["qty"].items():
        px = me["prices"].get(sym, 0.0)
        positions.append({"symbol": sym, "qty": q, "market_value": q * px,
                          "avg_entry_price": me["cost"].get(sym, 0.0) / q if q else 0.0,
                          "unrealized_pl": q * px - me["cost"].get(sym, 0.0)})
    open_risk = 0.0
    for o, s_ in ST.flat_orders(J.alpaca_get("/v2/orders", {"status": "open", "nested": "true"}) or []):
        if s_ == SID and o.get("type") == "stop" and o.get("side") == "sell":
            pos = next((p_ for p_ in positions if p_["symbol"] == o["symbol"]), None)
            if pos:
                open_risk += max(0.0, (pos["avg_entry_price"] - float(o["stop_price"])) * float(o["qty"]))
    losses = -sum(t["pnl"] for t in today_trades if t["pnl"] < 0)
    streak = 0
    for t in reversed(today_trades):
        if t["pnl"] < 0:
            streak += 1
        else:
            break
    shorted = {sym for sym, q in b["sh"]["qty"].items() if q < 0}
    snap = {"trades": trades, "positions": positions, "budget": budget, "equity": me["value"],
            "brake": me["value"] < budget * 0.9, "unreal": sum(p_["unrealized_pl"] for p_ in positions), "maxdd": 0.0}
    return {"snap": snap, "today_trades": today_trades, "entries": len(entries), "losses": losses,
            "open_risk": open_risk, "streak": streak, "traded": {o.get("symbol") for o in today_orders} | shorted,
            "value": me["value"]}


def guards(args, cfg, st, now):
    """Reasons not to look for a new entry now (empty list = go)."""
    s, why = settings(), []
    if not s.get("enabled", True):
        why.append("il pilota automatico è spento")
    if not args.now and telegram_paused(SID):
        why.append("questa strategia è in pausa (scrivi «riprendi» + nome per ripartire)")
    if not args.now and ST.auto_stop(SID, st["value"], ST.cfg(), args.dry_run):
        why.append("questa strategia si è fermata: ha perso troppo")
    if not args.now:
        clock = J.alpaca_get("/v2/clock")
        if not clock.get("is_open"):
            why.append("la borsa è chiusa")
    m = now.hour * 60 + now.minute
    if m < hhmm(cfg["no_entries_before"]) or m > hhmm(cfg["no_entries_after"]):
        why.append("compro solo tra le %s e le %s" % (J.ny_to_it(cfg["no_entries_before"]), J.ny_to_it(cfg["no_entries_after"])))
    if now.date().isoformat() in FOMC_DAYS and m < hhmm("14:30"):
        why.append("oggi decide la Fed: aspetto la sua decisione")
    if st["entries"] >= int(cfg["max_trades_per_day"]):
        why.append("ho già fatto %d operazioni, il massimo di oggi" % st["entries"])
    if st["streak"] >= int(cfg.get("max_losses_in_a_row", 2)):
        why.append("%d perdite di fila, per oggi mi fermo" % st["streak"])
    if st["losses"] >= float(cfg["max_daily_loss_usd"]):
        why.append("ho raggiunto la perdita massima di oggi")
    if len(st["snap"]["positions"]) >= int(s["max_open_positions"]):
        why.append("ho già %d posizioni aperte, il massimo (%d)" % (len(st["snap"]["positions"]), s["max_open_positions"]))
    return why


def run_config(cfg, st, extra_risk=0.0, extra_value=0.0, extra_entries=0):
    """The config handed to budget and risk for this order: the brake, today's room, and
    the capital split in max_open_positions slots (cash = basis minus what is invested)."""
    c = dict(J.load(os.path.join(TRADER, "config.json"), {}) or {})
    slots = max(1, int(settings()["max_open_positions"]))
    basis = float(st["snap"]["budget"])
    invested = sum(abs(float(p.get("market_value") or 0)) for p in st["snap"]["positions"]) + extra_value
    risk = J.risk_per_trade(st["snap"], cfg)
    room = float(cfg["max_daily_loss_usd"]) - st["losses"] - st["open_risk"] - extra_risk
    c["max_loss_per_trade_usd"] = round(max(0.0, min(risk, room)), 2)
    c["max_daily_loss_usd"] = round(max(0.0, room), 2)
    c["max_trades_per_day"] = max(0, int(cfg["max_trades_per_day"]) - st["entries"] - extra_entries)
    c["budget"] = round(max(0.0, basis - invested), 2)          # free cash on the training basis
    c["max_order_usd"] = round(min(float(c.get("max_order_usd") or basis), basis / slots), 2)
    c["max_position_pct"] = 100                                  # the slot size above is the cap
    c["paper"] = True
    path = os.path.join(WORK, "config.json")
    with open(path, "w") as f:
        json.dump(c, f, indent=2)
    return path, c


# ---------------------------------------------------------------- candidates
def ensure_watchlist(now, args):
    wl = J.load(os.path.join(TRADER, "watchlist.json"), {}) or {}
    made = str(wl.get("created_at") or "")[:10]
    if wl.get("hits") and wl.get("mode") == "daily" and made >= (now.date() - dt.timedelta(days=1)).isoformat():
        return wl, None
    if not os.path.exists(os.path.join(TRADER, "universe.txt")):
        subprocess.run([sys.executable, SCAN, "universe"], cwd=ROOT, capture_output=True, timeout=300)
    cmd = [sys.executable, SCAN, "daily"] + (["--now", args.now] if args.now else [])
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600)
    wl = J.load(os.path.join(TRADER, "watchlist.json"), {}) or {}
    return wl, None if wl.get("hits") else "scan fallito: %s" % (p.stdout or p.stderr).strip()[-200:]


def snapshots(symbols):
    out = {}
    for i in range(0, len(symbols), 50):
        chunk = [s for s in symbols[i:i + 50]]
        d = J.safe(J.alpaca_get, "/v2/stocks/snapshots", {"symbols": ",".join(chunk), "feed": "iex"}, J.DATA) or {}
        out.update(d)
    return out


def find_triggers(wl, st, args, s, log):
    hits = [h for h in wl.get("hits") or [] if (h.get("price") or 0) >= s["min_price"]
            and h.get("symbol") not in st["traded"]][:int(s["max_candidates"])]
    snaps = snapshots([h["symbol"] for h in hits])
    now_flag = ["--now", args.now] if args.now else []
    found = []
    for h in hits:
        sym = h["symbol"]
        d, err = run_json([ENTRY, "check", sym, "--json"] + now_flag, timeout=60)
        if d and d.get("status") == "triggered":
            found.append({"symbol": sym, "setup": "orb", "entry": d, "hit": h})
            continue
        if set(h.get("setups") or []) & DAILY_SETUPS:
            prev = (snaps.get(sym) or {}).get("prevDailyBar") or {}
            lvl = prev.get("h")
            if args.now:  # replay: yesterday relative to the pinned day comes from the entry check
                lvl = None
            if lvl:
                d2, _ = run_json([ENTRY, "check", sym, "--setup", "level", "--level", "%.2f" % lvl, "--json"] + now_flag, timeout=60)
                if d2 and d2.get("status") == "triggered":
                    found.append({"symbol": sym, "setup": "level", "entry": d2, "hit": h, "level": lvl})
    log.append("%d titoli controllati, %d segnali di entrata" % (len(hits), len(found)))
    return found, snaps


def live_price(sym, snaps, entry):
    sn = snaps.get(sym) or {}
    p = J.num((sn.get("latestTrade") or {}).get("p"))
    return p or J.num((entry.get("forming") or {}).get("price")) or J.num((entry.get("trigger") or {}).get("price"))


_ATR = {}


def daily_atr_pct(sym):
    """Average daily range of the last 14 sessions, as % of the price (cached per run)."""
    if sym in _ATR:
        return _ATR[sym]
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import data as D
    v = None
    try:
        bs = D.bars_multi([sym], "1Day", (J.now_utc().date() - dt.timedelta(days=40)).isoformat()).get(sym) or []
        if len(bs) >= 15:
            trs = [max(b["h"] - b["l"], abs(b["h"] - p_["c"]), abs(b["l"] - p_["c"])) for p_, b in zip(bs[-15:-1], bs[-14:])]
            v = 100 * (sum(trs) / len(trs)) / bs[-1]["c"]
    except Exception:
        pass
    _ATR[sym] = v
    return v


def min_stop_pct(sym):
    """Day lungo: the stop is at least 1% (or half the usual daily range) under the entry, at most 4%."""
    x = ST.cfg()["list"].get("dl", {})
    lo, hi = float(x.get("min_stop_pct", 1.0)), float(x.get("max_stop_pct", 4.0))
    atr = daily_atr_pct(sym)
    return min(hi, max(lo, 0.5 * atr if atr else lo))


def evaluate(c, s, args, now, snaps):
    """Plans and replays one triggered candidate; returns the best variant or a reason."""
    sym, setup, e = c["symbol"], c["setup"], c["entry"]
    d = os.path.join(WORK, sym)
    os.makedirs(d, exist_ok=True)
    epath = os.path.join(d, "entry.json")
    with open(epath, "w") as f:
        json.dump(e, f)
    trig = J.num((e.get("trigger") or {}).get("price"))
    px = trig if args.now else live_price(sym, snaps, e)
    stop_rule = s["orb_stop"] if setup == "orb" else s["level_stop"]
    if args.now:
        etime = (e.get("trigger") or {}).get("time")
    else:  # entering now: the last completed 5-minute bar
        b = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        etime = b.strftime("%I:%M %p").lstrip("0")
    now_flag = ["--now", args.now] if args.now else []
    best, notes = None, []
    for tgt in s["targets"]:
        ppath = os.path.join(d, "plan_%s.json" % tgt)
        plan, err = run_json([EXIT, "plan", "--from", epath, "--entry", "%.2f" % px, "--stop", stop_rule,
                              "--target", tgt, "--write", ppath, "--json"] + (["--time", etime] if etime else []) + now_flag)
        if not plan or plan.get("error") or not plan.get("stop"):
            notes.append("piano %s rifiutato: %s" % (tgt, (plan or {}).get("error") or err))
            continue
        if SID == "dl":  # give the trade room: never a stop inside the normal noise
            need = min_stop_pct(sym)
            if (plan["entry"] - plan["stop"]) / plan["entry"] * 100 < need:
                wide = round(plan["entry"] * (1 - need / 100), 2)
                plan2, err2 = run_json([EXIT, "plan", "--from", epath, "--entry", "%.2f" % px, "--stop", "price:%.2f" % wide,
                                        "--target", tgt, "--write", ppath, "--json"] + (["--time", etime] if etime else []) + now_flag)
                if plan2 and plan2.get("stop") and not plan2.get("error"):
                    plan = plan2
        rps = plan["entry"] - plan["stop"]
        if trig and rps > 0 and px - trig > s["max_chase_r"] * rps:
            return None, ("chase", "prezzo %.2f, segnale %.2f, oltre %.2fR" % (px, trig, s["max_chase_r"]))
        tm, err = run_json([TM, "run", "--plan", ppath, "--until", "15:55", "--json",
                            "--write", os.path.join(d, "tm_%s.json" % tgt)] + now_flag, timeout=240)
        if not tm or "mc" not in tm:
            notes.append("Time Machine %s fallita: %s" % (tgt, err))
            continue
        v = {"target": tgt, "plan": plan, "ppath": ppath, "tm": tm, "avg_r": tm["mc"].get("avg_R") or 0.0,
             "verdict": tm.get("verdict") or "", "hist": tm.get("history") or {}}
        if best is None or v["avg_r"] > best["avg_r"]:
            best = v
    if not best:
        return None, ("noplan", "; ".join(str(n) for n in notes) or "nessun piano valido")
    head = best["verdict"].split(":")[0]
    h = best["hist"]
    if "toward the stop" in head:
        return None, ("tm_bad", "%s, avgR %+.2f" % (head, best["avg_r"]))
    if "toward the target" not in head:
        return None, ("tm_flip", "%s, avgR %+.2f" % (head, best["avg_r"]))
    if best["avg_r"] < s["min_tm_avg_r"]:
        return None, ("tm_small", "avgR %+.2f < %+.2f" % (best["avg_r"], s["min_tm_avg_r"]))
    if setup == "orb" and (h.get("triggered") or 0) >= s["min_history_trades"] and (h.get("avg_R") or 0) <= 0:
        return None, ("hist_bad", "%d casi, avgR %+.2f" % (h["triggered"], h.get("avg_R") or 0))
    return best, None


# ---------------------------------------------------------------- context diary (exogenous factors)
CTXDIR = os.path.join(ROOT, "research", "context")


def recent_contexts(now, days=5):
    if not os.path.isdir(CTXDIR):
        return []
    files = sorted(f for f in os.listdir(CTXDIR) if f.endswith(".json") and f[:10] <= now.date().isoformat())
    return [J.load(os.path.join(CTXDIR, f)) for f in files[-days:]]


def red_flags(now):
    """{symbol: reason} for companies really in trouble (context.avoid_reason) in the last 5 diaries."""
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import context as C
    names = {r["symbol"]: r["name"] for r in C.D.load_universe()}
    out = {}
    for doc in recent_contexts(now):
        for sym, x in ((doc or {}).get("data", {}).get("red_flags") or {}).items():
            why = C.avoid_reason(x.get("headlines", []), names.get(sym), sym)
            if why:
                out[sym] = why
    return out


def sector_note(sym):
    try:
        import csv
        sec = {r["symbol"]: r["sector"] for r in csv.DictReader(open(os.path.join(ROOT, "research", "universe.csv")))}.get(sym)
        doc = recent_contexts(J.now_utc().astimezone(NY), 1)[-1]
        a = ((doc or {}).get("assessment") or {}).get("sectors", {}).get(sec)
    except Exception:
        return ""
    if not a:
        return ""
    mood = {2: "molto positivo", 1: "positivo", 0: "neutro", -1: "negativo", -2: "molto negativo"}.get(a.get("tone"), "")
    return "Clima del settore %s: %s." % (sec, mood) if mood else ""


# ---------------------------------------------------------------- commands
REASONS = {
    "earnings": "conti in arrivo o appena usciti: troppo imprevedibile",
    "chase": "era già salito troppo: comprarlo ora vorrebbe dire rincorrerlo",
    "noplan": "il prezzo era già ricaduto sotto il livello di rottura",
    "tm_bad": "sui dati passati operazioni così hanno perso più spesso che guadagnato",
    "tm_flip": "sui dati passati il risultato è da testa o croce",
    "tm_small": "il guadagno atteso era troppo piccolo",
    "hist_bad": "in passato questo segnale su questo titolo ha fatto perdere",
    "redflag": "notizie negative recenti sull'azienda (indagini, cause, dimissioni...)",
    "budget": "con i limiti di rischio la posizione sarebbe stata troppo piccola",
    "risk": "bloccato dai controlli di sicurezza",
    "slots": "buono, ma ho già il numero massimo di posizioni aperte",
    "room": "buono, ma per oggi ho già usato il rischio disponibile",
    "rejected": "il broker ha rifiutato l'ordine",
}
SETUP_PLAIN = {"orb": "ha superato il prezzo massimo della prima mezz'ora di contrattazione",
               "level": "ha superato il prezzo massimo di ieri"}


def log_decisions(now, rows):
    if not rows:
        return
    path = os.path.join(TRADER, "journal", "decisions.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(dict(r, ts=J.now_utc().isoformat(timespec="seconds"), ny=now.strftime("%Y-%m-%d %H:%M")),
                               ensure_ascii=False) + "\n")


def cmd_run(args):
    global SID
    SID = getattr(args, "stream", None) or "dt"
    os.makedirs(WORK, exist_ok=True)
    cfg, s, now = J.config(), settings(), ny_now(args)
    if not args.now and ST.closing_soon():  # half day: the 15:40/15:50 closing tasks would come after the close
        return ST.cmd_evening(args) if SID == "dl" else cmd_flatten(args)
    if SID == "dl":
        moved = ST.trail_stops(args.dry_run or bool(args.now))
        if moved:
            ST.tell(args, TITLES["dl"] + " · stop alzati\n" + "\n".join(moved), any("⚠️" in x for x in moved))
    if s.get("day_trading") is False:
        print("day trading is switched off (autopilot.json): nothing to do")
        return 0
    dry = args.dry_run or bool(args.now)
    log, sent_order, dec, checked, problem = [], None, [], 0, False
    try:
        st = day_state(cfg, now)
    except Exception as e:
        J.telegram("🤖 Non riesco a leggere il conto (%s): controllo saltato." % J.esc(type(e).__name__))
        return 1
    stop = guards(args, cfg, st, now)
    if not stop:
        wl, err = ensure_watchlist(now, args)
        if err:
            log.append(err)
            problem = True
        found, snaps = find_triggers(wl, st, args, s, log)
        checked = len([h for h in wl.get("hits") or []][:int(s["max_candidates"])])
        flags = red_flags(now)
        good = []
        for c in found:
            sym = c["symbol"]
            if sym in flags:
                dec.append({"symbol": sym, "outcome": "skip", "code": "redflag", "detail": flags[sym]})
                continue
            blocked, why = earnings_block(sym, now.date(), cfg)
            if blocked:
                dec.append({"symbol": sym, "outcome": "skip", "code": "earnings", "detail": why})
                continue
            best, why = evaluate(c, s, args, now, snaps)
            if not best:
                dec.append({"symbol": sym, "outcome": "skip", "code": why[0], "detail": why[1], "setup": c["setup"]})
                continue
            best["c"] = c
            good.append(best)
        good.sort(key=lambda v: -v["avg_r"])
        slots = int(s["max_open_positions"]) - len(st["snap"]["positions"])
        left = int(cfg["max_trades_per_day"]) - st["entries"]
        used_risk = used_value = 0.0
        n = 0
        for v in good:
            sym = v["c"]["symbol"]
            if n >= min(slots, left):
                dec.append({"symbol": sym, "outcome": "skip", "code": "slots"})
                continue
            cfg_path, rcfg = run_config(cfg, st, used_risk, used_value, n)
            if rcfg["max_loss_per_trade_usd"] < 5 or rcfg["budget"] < 100:
                dec.append({"symbol": sym, "outcome": "skip", "code": "room"})
                continue
            o, code, detail = place(v, cfg_path, rcfg, args, dry, cfg, st)
            if o:
                sent_order = o
                n += 1
                used_risk += float(o["plan"].get("max_loss") or 0)
                used_value += float(o["qty"]) * float(o["plan"].get("entry") or 0)
                dec.append({"symbol": sym, "outcome": "would_buy" if dry else "bought", "qty": o["qty"],
                            "plan": o["plan"], "avg_r": v["avg_r"], "verdict": v["verdict"]})
            else:
                dec.append({"symbol": sym, "outcome": "skip", "code": code, "detail": detail})
    if not dry:
        log_decisions(now, dec + ([{"outcome": "no_search", "detail": stop}] if stop else []))
    text = summary_text(now, stop, checked, dec, log, dry)
    # a purchase has already sent its own card: here only what went wrong is worth a message
    rejected = [d["symbol"] for d in dec if d.get("code") == "rejected"]
    if problem or rejected:
        text += "\n⚠️ " + J.esc("ordini rifiutati: " + ", ".join(rejected) if rejected else "elenco dei titoli non aggiornato: " + "; ".join(log)[:200])
    ST.tell(args, text, problem or bool(rejected))
    return 0


def summary_text(now, stop, checked, dec, log, dry):
    it = now.astimezone(J.IT).strftime("%H:%M")
    head = "%s · controllo delle %s%s" % (TITLES.get(SID, SID), it, "  <i>(prova, nessun ordine)</i>" if dry else "")
    if stop:
        return head + "\nOggi non cerco nuove operazioni: " + J.esc("; ".join(stop)) + "."
    bought = [d for d in dec if d["outcome"] in ("bought", "would_buy")]
    skipped = [d for d in dec if d["outcome"] == "skip"]
    out = [head, "Ho guardato %d titoli: %d avevano un segnale d'acquisto." % (checked, len(bought) + len(skipped))]
    for d in bought:
        out.append("✅ %s %s (%s azioni)" % ("Comprerei" if dry else "Comprato", J.esc(d["symbol"]), d["qty"]))
    if skipped:
        by = {}
        for d in skipped:
            by.setdefault(d.get("code"), []).append(d["symbol"])
        out.append("❌ Non comprati:")
        for code, syms in sorted(by.items(), key=lambda kv: -len(kv[1])):
            out.append("• %s: %s" % (REASONS.get(code, code), J.esc(", ".join(syms[:6]) + ("…" if len(syms) > 6 else ""))))
    if not bought and not skipped:
        out.append("Nessun segnale d'acquisto in questo momento.")
    return "\n".join(out)


def place(v, cfg_path, rcfg, args, dry, cfg, st):
    sym, plan = v["c"]["symbol"], v["plan"]
    d = os.path.join(WORK, sym)
    opath = os.path.join(d, "orders.json")
    now_flag = ["--now", args.now] if args.now else []
    sz, err = run_json([SIZE, "--plan", v["ppath"], "--config", cfg_path, "--write", opath, "--json",
                        "--portfolio", os.path.join(d, "portfolio.json")] + now_flag)
    orders = (J.load(opath, {}) or {}).get("orders") or []
    if not orders:
        return None, "budget", str((sz or {}).get("error") or err or "stop too wide")
    rk, err = run_json([RISK, "--orders", opath, "--config", cfg_path, "--state", os.path.join(d, "broker.json"),
                        "--portfolio", os.path.join(d, "portfolio.json"), "--out", os.path.join(d, "risk.json"),
                        "--json"] + now_flag)
    res = ((rk or {}).get("results") or [{}])[0]
    if res.get("verdict") != "PASS":
        return None, "risk", "; ".join(res.get("reasons") or [str(err or "?")])
    o = orders[0]
    h = v["hist"]
    why = "%s; %s%s." % (SETUP_PLAIN.get(v["c"]["setup"], "segnale d'acquisto"), J.verdict_it(v["verdict"]),
                         (" e nelle ultime %d volte in cui si è presentato su questo titolo ha guadagnato in media" % h["triggered"])
                         if (h.get("triggered") or 0) >= 8 and (h.get("avg_R") or 0) > 0 else "")
    ctx = sector_note(sym)
    if ctx:
        why += " " + ctx
    if SID == "dl":
        body = {"symbol": sym, "qty": str(o["qty"]), "side": "buy", "type": "market", "time_in_force": "day",
                "client_order_id": ST.cid("dl", "e", sym)}
    else:
        body = {"symbol": sym, "qty": str(o["qty"]), "side": "buy", "type": "market", "time_in_force": "day",
                "order_class": "bracket", "take_profit": {"limit_price": str(o["take_profit_limit_price"])},
                "stop_loss": {"stop_price": str(o["stop_loss_stop_price"])},
                "client_order_id": ST.cid("dt", "e", sym)}
    card_fn = (lambda snap_: ST.long_buy_card(sym, o, why, v["verdict"], cfg)) if SID == "dl" else \
        (lambda snap_: J.buy_card({"symbol": sym, "qty": o["qty"], "type": "market", "side": "buy"}, o["plan"], why, v["verdict"], cfg, snap_))
    if dry:
        card = "🧪 <b>PROVA</b> (nessun ordine inviato)\n" + TITLES.get(SID, "") + "\n" + card_fn(None)
        print(card if args.no_telegram else J.telegram(card))
        return o, None, None
    try:
        resp = alpaca_send("POST", "/v2/orders", body)
        if SID == "dl":  # protective stop, good until cancelled: it also covers the nights
            f = ST.wait_fill(resp["id"])
            alpaca_send("POST", "/v2/orders", {"symbol": sym, "qty": str(o["qty"]), "side": "sell", "type": "stop",
                                               "stop_price": "%.2f" % float(o["stop_loss_stop_price"]), "time_in_force": "gtc",
                                               "client_order_id": ST.cid("dl", "stop0", sym)})
    except Exception as e:
        detail = e.read().decode()[:200] if hasattr(e, "read") else type(e).__name__
        return None, "rejected", detail
    J.append_journal({"ts": J.now_utc().isoformat(timespec="seconds"), "event": "place_stock_order", "paper": True,
                      "autopilot": True, "symbol": sym, "side": "buy", "qty": o["qty"], "input": body,
                      "order_id": resp.get("id"), "why": why, "plan": o["plan"], "timemachine": v["verdict"],
                      "tm_avg_r": v["avg_r"], "response": json.dumps(resp)[:600]})
    J.telegram(TITLES.get(SID, "") + "\n" + card_fn(None))
    return o, None, None


def cmd_flatten(args):
    """Closes the day-trading stream only: cancels its orders and sells its shares."""
    dry = args.dry_run
    lines = []
    try:
        b, orders = ST.books()
        is_open = ST.market_open()
    except Exception as e:
        print(J.telegram("⚡ Chiusura serale: non riesco a leggere il conto (%s)" % J.esc(type(e).__name__)))
        return 1
    # bracket legs have no stream tag: they are found through their parent order
    todo, sold = ST.working_orders(orders, "dt"), {}
    if not dry:
        for sym in {o["symbol"] for o in todo}:
            sold[sym] = ST.cancel_and_wait([o for o in todo if o["symbol"] == sym])
    me = b["dt"]
    for sym, held in me["qty"].items():
        q = held - sold.get(sym, 0.0)  # what the stop or the target sold meanwhile
        if q <= ST.DUST:
            continue
        pl = q * me["prices"].get(sym, 0) - me["cost"].get(sym, 0) * q / held
        err = "" if dry else ST.close_order({"symbol": sym, "qty": ST.qty_str(q), "side": "sell", "type": "market",
                                             "time_in_force": "day", "client_order_id": ST.cid("dt", "flat", sym)})
        if err:
            lines.append("⚠️ vendita di %s non riuscita (%s): è ancora aperta e senza protezione" % (sym, err))
        else:
            lines.append("%s %s (%s azioni): %s" % ("venduto" if is_open else "borsa chiusa, vendita alla prossima apertura:",
                                                    sym, "%g" % q, J.usd(pl, True)))
    if not lines:
        print("flat: nothing open in the day-trading stream")
        return 0
    print(J.telegram("⚡ <b>DAY TRADING · chiusura serale</b>%s\nNiente posizioni di notte:\n" % ("  <i>(prova)</i>" if dry else "")
                     + "\n".join("• " + J.esc(l) for l in lines)))
    return 0


def cmd_status(args):
    cfg, now = J.config(), ny_now(args)
    st = day_state(cfg, now)
    g = guards(args, cfg, st, now)
    print(json.dumps({"now_ny": now.strftime("%Y-%m-%d %H:%M"), "settings": settings(), "entries_today": st["entries"],
                      "losses_today": st["losses"], "open_risk": st["open_risk"], "loss_streak": st["streak"],
                      "equity_basis": round(st["snap"]["equity"], 2), "brake": st["snap"]["brake"],
                      "open_positions": [p["symbol"] for p in st["snap"]["positions"]],
                      "guards": g or "GO"}, indent=2, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- monthly portfolio (core + satellite)
PORTFOLIO_DEFAULT = {"core": "SPY", "core_weight": 0.5, "satellite_n": 10, "min_dollar_volume": 1e8,
                     "min_price": 10, "lookback_days": 252, "skip_days": 21, "min_trade_usd": 25,
                     "basis_usd": 6000, "account_start_equity": 100000}


def portfolio_settings():
    p = dict(PORTFOLIO_DEFAULT)
    p.update(settings().get("portfolio") or {})
    return p


SCORES, R6 = {}, {}


def sector_picks(p, n_sectors=3, per_sector=4, exclude=()):
    """Rotation: the 3 sectors whose stocks rose most over 6 months (median), then the strongest
    stocks of each by 12-month return skipping the last month. Needs momentum_picks() first."""
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import data as D
    import statistics as stx
    info = {r["symbol"]: (r["name"], r["sector"]) for r in D.load_universe()}
    by = {}
    for sym, r6 in R6.items():
        sec = info.get(sym, ("", ""))[1]
        if sec and sec not in ("Altro", "ETF"):
            by.setdefault(sec, []).append(r6)
    strength = {sec: stx.median(v) for sec, v in by.items() if len(v) >= 5}
    top = sorted(strength, key=lambda s_: -strength[s_])[:n_sectors]
    picks = []
    for sec in top:
        names = sorted([s_ for s_ in SCORES if info.get(s_, ("", ""))[1] == sec and s_ not in exclude],
                       key=lambda s_: -SCORES[s_])[:per_sector]
        picks += [(s_, SCORES[s_], info[s_]) for s_ in names]
    return picks, [(sec, strength[sec]) for sec in top]


def momentum_picks(p, today):
    """The satellite: the most traded large stocks that rose most over the last year,
    skipping the last month. Uses research/universe.csv and Alpaca daily bars."""
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import data as D
    uni = [r for r in D.load_universe() if r["type"] == "stock" and float(r["adv_usd"]) >= p["min_dollar_volume"]
           and float(r["price"]) >= p["min_price"]]
    syms = [r["symbol"] for r in uni]
    start = (today - dt.timedelta(days=int(p["lookback_days"] * 1.6))).isoformat()
    score = {}
    for i in range(0, len(syms), 100):
        try:
            got = D.bars_multi(syms[i:i + 100], "1Day", start)
        except Exception:
            continue
        for sym, bs in got.items():
            c = [b["c"] for b in bs]
            v = [b["c"] * b["v"] for b in bs]
            if len(c) <= p["lookback_days"]:
                continue
            if sum(v[-20:]) / 20 < p["min_dollar_volume"] or c[-1] < p["min_price"]:
                continue
            score[sym] = c[-1 - p["skip_days"]] / c[-1 - p["lookback_days"]] - 1
            if len(c) > 126:
                R6[sym] = c[-1] / c[-127] - 1
    names = {r["symbol"]: (r["name"], r["sector"]) for r in uni}
    SCORES.clear()
    SCORES.update(score)
    top = sorted(score, key=lambda s_: -score[s_])[:int(p["satellite_n"])]
    return [(s_, score[s_], names.get(s_, ("", ""))) for s_ in top], len(score)


def first_trading_day_of_month(today):
    cal = J.alpaca_get("/v2/calendar", {"start": today.replace(day=1).isoformat(), "end": today.isoformat()}) or []
    return bool(cal) and cal[0]["date"] == today.isoformat()


def strategy_health(p, today):
    """The monthly time machine: replays the same rules month by month over the last 12 months
    (Alpaca daily bars, today's liquid list) and compares them with the S&P 500 alone."""
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import data as D
    uni = [r["symbol"] for r in D.load_universe() if r["type"] == "stock" and float(r["adv_usd"]) >= p["min_dollar_volume"] / 2]
    start = (today - dt.timedelta(days=760)).isoformat()
    closes, dvol = {}, {}
    for i in range(0, len(uni) + 1, 100):
        chunk = uni[i:i + 100] + ([p["core"]] if i == 0 else [])
        try:
            got = D.bars_multi(chunk, "1Day", start)
        except Exception:
            continue
        for sym, bs in got.items():
            closes[sym] = {b["t"][:10]: b["c"] for b in bs}
            dvol[sym] = {b["t"][:10]: b["c"] * b["v"] for b in bs}
    core = closes.get(p["core"]) or {}
    days = sorted(core)
    if len(days) < 300:
        return None
    starts = [i for i in range(1, len(days)) if days[i][5:7] != days[i - 1][5:7]][-13:]
    months = []
    for a_, b_ in zip(starts[:-1], starts[1:]):
        d0, d1 = days[a_ - 1], days[b_ - 1]
        if a_ - 1 - p["lookback_days"] < 0:
            continue
        dl, ds = days[a_ - 1 - p["lookback_days"]], days[a_ - 1 - p["skip_days"]]
        last20 = days[a_ - 21:a_ - 1]
        score = {}
        for sym, c in closes.items():
            if sym == p["core"] or d0 not in c or dl not in c or ds not in c or c[d0] < p["min_price"]:
                continue
            v = [dvol[sym].get(x, 0) for x in last20]
            if sum(v) / 20 < p["min_dollar_volume"]:
                continue
            score[sym] = c[ds] / c[dl] - 1
        picks = sorted(score, key=lambda x: -score[x])[:int(p["satellite_n"])]
        rs = [closes[x][d1] / closes[x][d0] - 1 for x in picks if d1 in closes[x]]
        sat = sum(rs) / len(rs) if rs else 0.0
        idx = core[d1] / core[d0] - 1
        months.append((d0[:7], p["core_weight"] * idx + (1 - p["core_weight"]) * sat, idx))
    if not months:
        return None
    strat = mkt = 1.0
    for _, s_, m_ in months:
        strat *= 1 + s_
        mkt *= 1 + m_
    behind = 0
    for _, s_, m_ in reversed(months):
        if s_ < m_:
            behind += 1
        else:
            break
    return {"months": len(months), "strategy": strat - 1, "market": mkt - 1, "behind_streak": behind,
            "last": months[-1]}


def health_text(h):
    if not h:
        return "🩺 Controllo della strategia non disponibile questo mese (dati insufficienti)."
    line = "🩺 <b>Controllo della strategia</b>: con le stesse regole, negli ultimi %d mesi avrebbe fatto <b>%s</b> contro %s del solo mercato." % (
        h["months"], J.pct(100 * h["strategy"], True, 0), J.pct(100 * h["market"], True, 0))
    if h["behind_streak"] >= 3:
        return line + "\n⚠️ Da %d mesi di fila fa peggio del mercato: è il momento di rivederla insieme." % h["behind_streak"]
    if h["strategy"] >= h["market"]:
        return line + "\n✅ Sta funzionando: fa meglio del semplice indice."
    return line + "\n➖ Per ora fa un po' peggio dell'indice, ma non abbastanza a lungo da preoccuparsi."


def cmd_health(args):
    h = strategy_health(portfolio_settings(), ny_now(args).date())
    text = health_text(h)
    print(text if args.no_telegram else J.telegram(text))
    return 0


def portfolio_outlook(p, weights, value, sims=10000, horizon=21, seed=19):
    """Time machine for the portfolio: 10,000 possible next months, built by drawing random
    trading days of the last year (all holdings on the same day, so they move together)."""
    import random
    sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
    import data as D
    syms = [x for x in weights if weights[x] > 0]
    start = (J.now_utc().date() - dt.timedelta(days=400)).isoformat()
    got = {}
    for i in range(0, len(syms), 100):
        got.update(D.bars_multi(syms[i:i + 100], "1Day", start))
    ret = {}
    for sym, bs in got.items():
        c = {b["t"][:10]: b["c"] for b in bs}
        ds = sorted(c)
        r = {ds[k]: c[ds[k]] / c[ds[k - 1]] - 1 for k in range(1, len(ds))}
        r = {d: v for d, v in r.items() if d >= ds[max(0, len(ds) - 253)]}
        mu = sum(r.values()) / len(r) if r else 0.0
        # keep the size of the swings, replace each stock's own past trend with a prudent drift
        drift = (1 + p.get("outlook_annual_return", 0.15)) ** (1 / 252) - 1
        ret[sym] = {d: v - mu + drift for d, v in r.items()}
    days = sorted(set().union(*[set(r) for r in ret.values()]))[-252:] if ret else []
    if len(days) < 120:
        return None
    rng = random.Random(seed)
    outs = []
    for _ in range(sims):
        pick = [rng.choice(days) for _ in range(horizon)]
        tot = 0.0
        for sym, w in weights.items():
            g = 1.0
            r = ret.get(sym, {})
            for d in pick:
                g *= 1 + r.get(d, 0.0)
            tot += w * g
        outs.append(value * (tot / sum(weights.values()) - 1))
    outs.sort()
    q = lambda f: outs[int(f * (len(outs) - 1))]
    return {"median": q(0.5), "p05": q(0.05), "p95": q(0.95), "p01": q(0.01),
            "p_loss": sum(1 for x in outs if x < 0) / len(outs), "value": value}


def outlook_text(o):
    if not o:
        return "🔮 Simulazione del prossimo mese non disponibile (dati insufficienti)."
    return ("🔮 <b>Il prossimo mese, in 10.000 simulazioni</b> (oscillazioni reali dell'ultimo anno dei titoli in "
            "portafoglio, crescita media prudente del 15%% annuo):\n"
            "• caso tipico: <b>%s</b>\n• 9 volte su 10 tra %s e %s\n• probabilità di chiudere il mese in perdita: %d%%\n"
            "• caso molto negativo (1 volta su 100): %s" % (
                J.usd(round(o["median"]), True), J.usd(round(o["p05"]), True), J.usd(round(o["p95"]), True),
                round(100 * o["p_loss"]), J.usd(round(o["p01"]), True)))


def stream_settings(sid):
    p = portfolio_settings()
    x = ST.cfg()["list"][sid]
    p.update({k: x[k] for k in ("core", "core_weight") if k in x})
    p["basis_usd"] = x["budget"]
    return p, x


def stream_holdings(me):
    """{symbol: market value} of one stream."""
    return {sym: q * me["prices"].get(sym, 0.0) for sym, q in me["qty"].items()}


def cmd_outlook(args):
    c = ST.cfg()
    b, _ = ST.books(c)
    out = []
    for sid in [k for k, v in c["list"].items() if v["kind"] == "portfolio"]:
        p, x = stream_settings(sid)
        hold = stream_holdings(b[sid])
        if not hold:
            out.append("%s %s: portafoglio ancora vuoto." % (x["emoji"], x["name"]))
            continue
        out.append("%s <b>%s</b>\n%s" % (x["emoji"], x["name"], outlook_text(J.safe(portfolio_outlook, p, hold, b[sid]["value"]))))
    text = "\n\n".join(out)
    print(text if args.no_telegram else J.telegram(text))
    return 0


def cmd_rebalance(args):
    """Monthly rebalance of the portfolio streams (Bilanciato, Aggressivo), each on its own books."""
    s, now = settings(), ny_now(args)
    dry = args.dry_run or bool(args.now)
    c = ST.cfg()
    sids = [k for k, v in c["list"].items() if v["kind"] == "portfolio"]
    if args.stream:
        sids = [x for x in sids if x == args.stream]
    if not s.get("enabled", True):
        print(J.telegram("📅 Ribilanciamento saltato: il pilota automatico è spento."))
        return 0
    if args.if_first_day and not first_trading_day_of_month(now.date()):
        print("not the first trading day of the month: nothing to do")
        return 0
    if not dry and not J.alpaca_get("/v2/clock").get("is_open"):
        print("market closed: nothing to do")
        return 0
    b, _ = ST.books(c)
    ps = J.safe(ST.paused) or set()
    shorted = {sym for sym, q in b["sh"]["qty"].items() if q < 0}
    base_p = portfolio_settings()
    picks_all, ranked = momentum_picks(dict(base_p, satellite_n=int(base_p["satellite_n"]) + len(shorted)), now.date())
    picks = [x for x in picks_all if x[0] not in shorted][:int(base_p["satellite_n"])]
    if len(picks) < int(base_p["satellite_n"]):
        print(J.telegram("📅 Ribilanciamento saltato: dati insufficienti (%d titoli valutati)." % ranked))
        return 1
    rc = 0
    for sid in sids:
        p, x = stream_settings(sid)
        me = b[sid]
        if ST.is_paused(sid, ps):
            J.telegram("%s <b>%s</b>: ribilanciamento saltato, è in pausa." % (x["emoji"], x["name"]))
            continue
        if ST.auto_stop(sid, me["value"], c):
            continue
        value = me["value"]
        hold = stream_holdings(me)
        sectors_mode = x.get("mode") == "sectors"
        if sectors_mode:
            spicks, top_secs = sector_picks(p, int(x.get("sectors", 3)), int(x.get("per_sector", 4)), shorted)
            target, each = {}, value / max(1, len(spicks))
            for sym, _, _ in spicks:
                target[sym] = each
        else:
            target = {p["core"]: value * p["core_weight"]}
            each = value * (1 - p["core_weight"]) / len(picks)
            for sym, _, _ in picks:
                target[sym] = target.get(sym, 0) + each
        orders = [(sym, target.get(sym, 0.0) - hold.get(sym, 0.0)) for sym in sorted(set(target) | set(hold))]
        orders = sorted([o for o in orders if abs(o[1]) >= p["min_trade_usd"]], key=lambda o: o[1])
        done, failed = [], []
        buying = sum(d for _, d in orders if d > 0)
        for sym, diff in orders:
            if diff > 0:  # money from sales that failed is not there: buy less, never beyond the budget
                diff *= max(0.0, 1 - sum(f[3] for f in failed if f[1] == "sell") / buying)
                if diff < 1:
                    continue
            side = "buy" if diff > 0 else "sell"
            if side == "sell":
                q = me["qty"].get(sym, 0.0)
                px = me["prices"].get(sym) or 0
                qty = q if target.get(sym, 0) == 0 or not px else min(q, abs(diff) / px)
                body = {"symbol": sym, "qty": ST.qty_str(qty), "side": "sell", "type": "market", "time_in_force": "day",
                        "client_order_id": ST.cid(sid, "r", sym)}
            else:
                body = {"symbol": sym, "notional": "%.2f" % diff, "side": "buy", "type": "market", "time_in_force": "day",
                        "client_order_id": ST.cid(sid, "r", sym)}
            if dry:
                done.append((sym, side, abs(diff)))
                continue
            try:
                r = alpaca_send("POST", "/v2/orders", body)
                done.append((sym, side, abs(diff)))
                J.append_journal({"ts": J.now_utc().isoformat(timespec="seconds"), "event": "rebalance", "paper": True,
                                  "stream": sid, "symbol": sym, "side": side, "notional": round(abs(diff), 2),
                                  "order_id": r.get("id"), "why": "ribilanciamento mensile"})
            except Exception as e:
                failed.append((sym, side, e.read().decode()[:120] if hasattr(e, "read") else type(e).__name__, abs(diff)))
        core_name = "nell'indice delle 500 maggiori aziende USA (SPY)" if p["core"] == "SPY" else \
            "nell'indice S&amp;P 500 a leva 2× (SSO: si muove il doppio del mercato)" if p["core"] == "SSO" else "in " + p["core"]
        out = [ST.header(sid, c, "ribilanciamento del mese", dry),
               "💼 Capitale: <b>%s</b> (partito da %s)" % (J.usd(round(value)), J.usd(x["budget"]))]
        if sectors_mode:
            out.append("🧭 I 3 settori più forti degli ultimi 6 mesi: " + ", ".join(
                "<b>%s</b> (%s)" % (J.esc(sec), J.pct(100 * st_, True, 0)) for sec, st_ in top_secs))
            out.append("🚀 Dentro ciascuno, le aziende più forti dell'ultimo anno, %s ciascuna:" % J.usd(round(each)))
            out.append("<pre>%s</pre>" % J.esc("\n".join("%-5s +%4d%%  %s" % (sym, round(100 * sc), sec[:14])
                                                          for sym, sc, (name, sec) in spicks)))
        else:
            out += ["🏛 %d%% (%s) %s" % (round(100 * p["core_weight"]), J.usd(round(target[p["core"]])), core_name),
                    "🚀 %d%% su %d aziende salite di più nell'ultimo anno, %s ciascuna:" % (
                        round(100 * (1 - p["core_weight"])), len(picks), J.usd(round(each)))]
            out.append("<pre>%s</pre>" % J.esc("\n".join("%-5s +%4d%%  %s" % (sym, round(100 * sc), (name or "")[:22])
                                                          for sym, sc, (name, sec) in picks)))
        buys = [d for d in done if d[1] == "buy"]
        sells = [d for d in done if d[1] == "sell"]
        if sells:
            out.append("🔴 Venduto: " + ", ".join("%s %s" % (d[0], J.usd(round(d[2]))) for d in sells))
        if buys:
            out.append("🟢 Comprato: " + ", ".join("%s %s" % (d[0], J.usd(round(d[2]))) for d in buys))
        if not done:
            out.append("✔️ Nessuna modifica necessaria questo mese.")
        if failed:
            out.append("⚠️ Non riusciti: " + J.esc(", ".join("%s (%s)" % (d[0], d[2]) for d in failed)))
            rc = 1
        if not sectors_mode:
            out.append(health_text(J.safe(strategy_health, p, now.date())))
        out.append(outlook_text(J.safe(portfolio_outlook, p, dict(target), value)))
        text = "\n".join(out)
        print(text if args.no_telegram else J.telegram(text))
    return rc


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true")
    common.add_argument("--now", help="pin the New York clock (replay; implies --dry-run)")
    common.add_argument("--quiet", action="store_true", help="kept for old calls: passes with nothing to say are always silent")
    common.add_argument("--no-telegram", action="store_true", help="print instead of sending")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    rn = sub.add_parser("run", parents=[common])
    rn.add_argument("--stream", choices=["dt", "dl"], default="dt")
    for n in ("flatten", "status"):
        sub.add_parser(n, parents=[common])
    ev = sub.add_parser("evening", parents=[common])
    sub.add_parser("health", parents=[common])
    sub.add_parser("outlook", parents=[common])
    rb = sub.add_parser("rebalance", parents=[common])
    rb.add_argument("--if-first-day", action="store_true", help="only on the first trading day of the month")
    rb.add_argument("--stream", choices=["s1", "s2"], help="only this portfolio stream")
    sub.add_parser("short", parents=[common])
    op = sub.add_parser("options", parents=[common])
    op.add_argument("--force", action="store_true", help="look for new entries even if today is not an entry day")
    sp = sub.add_parser("streams", parents=[common])
    sp.add_argument("--weekly", action="store_true")
    args = ap.parse_args(argv)
    if args.no_telegram:
        J.DRY_RUN = True
    return {"run": cmd_run, "flatten": cmd_flatten, "status": cmd_status, "rebalance": cmd_rebalance, "health": cmd_health, "outlook": cmd_outlook,
            "short": ST.cmd_short, "evening": ST.cmd_evening, "options": ST.cmd_options, "streams": ST.cmd_streams}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
