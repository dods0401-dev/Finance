#!/usr/bin/env python3
"""Five investment streams on one Alpaca PAPER account, each with its own budget.

Every order carries its stream in client_order_id ("s1-", "s2-", "dt-", "sh-", "op-");
the books of each stream are rebuilt from the account's order history, so nothing is
stored and nothing gets lost when a scheduled session starts from scratch.

  s1 Bilanciato   50% SPY + 50% top-10 momentum, monthly           (autopilot.py rebalance)
  s2 Settori      3 strongest sectors x 4 strongest stocks, monthly (autopilot.py rebalance)
  dt Day trading  the intraday engine                               (autopilot.py run / flatten)
  sh Short        short a stock hit by severe news, hedged with its sector ETF, 5 days
  op Opzioni      long calls/puts on the strongest/weakest sector ETFs, defined risk

Commands (via autopilot.py): short, options, streams [--weekly]
Pause one stream from Telegram: "pausa short", "riprendi short"; "pausa" stops all.
A stream that loses 20% of its budget stops itself and says so.
"""
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(SKILLS, "trader-journal"))
sys.path.insert(0, os.path.join(SKILLS, "trader-research"))
import journal as J  # noqa: E402

NY = J.NY
DEFAULT = {
    "start_date": "2026-11-16",
    "stop_loss_pct": 0.20,
    "list": {
        "s1": {"name": "Bilanciato", "emoji": "🟦", "budget": 10000, "kind": "portfolio", "core": "SPY", "core_weight": 0.5},
        "s2": {"name": "Settori", "emoji": "🧭", "budget": 10000, "kind": "portfolio", "mode": "sectors",
               "sectors": 3, "per_sector": 4, "core_weight": 0.0},
        "dt": {"name": "Day trading", "emoji": "⚡", "budget": 10000, "kind": "daytrade"},
        "sh": {"name": "Short", "emoji": "🔻", "budget": 5000, "kind": "short", "slots": 4, "slot_usd": 1000,
               "hold_days": 5, "stop_pct": 0.08, "min_dollar_volume": 5e7},
        "dl": {"name": "Day lungo", "emoji": "🌙", "budget": 5000, "kind": "daytrade_long", "max_days": 5,
               "max_extension": 0.10},
        "op": {"name": "Opzioni", "emoji": "🎯", "budget": 5000, "kind": "options", "max_open": 4,
               "max_premium_usd": 600, "min_days": 30, "max_days": 60, "take_profit": 1.0, "stop_loss": 0.5,
               "exit_days_before_expiry": 10, "entry_weekdays": [0, 3]},
    },
}
LEGACY = {"ap": "dt", "pf": "s1"}
OCC = re.compile(r"^[A-Z]+\d{6}[CP]\d{8}$")
OPTION_ETFS = {"XLE": "energia e petrolio", "XLF": "finanza", "XLK": "tecnologia", "XLU": "energia elettrica (utility)",
               "XLV": "salute", "XLI": "industria", "XLB": "materiali", "XLP": "beni di consumo di base",
               "XLY": "consumi", "SMH": "semiconduttori (AI)", "GLD": "oro", "TLT": "titoli di Stato USA",
               "IWM": "piccole aziende USA", "XBI": "biotecnologie", "KRE": "banche regionali", "GDX": "miniere d'oro"}


def cfg():
    a = J.load(os.path.join(HERE, "autopilot.json"), {}) or {}
    s = json.loads(json.dumps(DEFAULT))
    user = a.get("streams") or {}
    for k, v in user.items():
        if k == "list":
            for sid, x in v.items():
                s["list"].setdefault(sid, {}).update(x)
        else:
            s[k] = v
    return s


def sid_of(cid):
    p = (cid or "").split("-")[0]
    return p if p in DEFAULT["list"] else LEGACY.get(p)


def send(method, path, body=None):
    import urllib.request
    req = urllib.request.Request(J.ALPACA + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method, headers=dict(J.PLACEHOLDER_HEADERS, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def err_text(e):
    return e.read().decode()[:160] if hasattr(e, "read") else type(e).__name__


DUST = 1e-5  # shares: a rounding leftover, not a position


def qty_str(q):
    """Quantity for an order, rounded DOWN to Alpaca's 9 decimals: rounding up asks for more than is held."""
    return "%.9f" % (math.floor(q * 1e9 + 1e-3) / 1e9)


def cid(sid, tag, sym):
    return "%s-%s-%s-%s" % (sid, tag, sym.replace("/", ""), J.now_utc().strftime("%m%d%H%M%S%f")[:14])


# ---------------------------------------------------------------- books
def all_orders(since):
    out, until = [], None
    for _ in range(40):
        p = {"status": "all", "after": since + "T00:00:00Z", "limit": 500, "nested": "true", "direction": "desc"}
        if until:
            p["until"] = until
        page = J.alpaca_get("/v2/orders", p) or []
        out += page
        if len(page) < 500:
            break
        until = page[-1]["submitted_at"]
    return out


def flat_orders(orders):
    """(order, stream) for every order and bracket leg; legs belong to their parent's stream."""
    for o in orders:
        s = sid_of(o.get("client_order_id"))
        yield o, s
        for leg in o.get("legs") or []:
            yield leg, s


def stock_splits(symbols, since):
    """{symbol: [(ex_date, factor)]}, factor 8.0 for an 8-for-1 split. Errors propagate on purpose:
    wrong quantities must never reach an order."""
    out, syms = {}, sorted(symbols)
    end = J.now_utc().astimezone(NY).date().isoformat()
    for i in range(0, len(syms), 50):
        token = None
        while True:
            p = {"symbols": ",".join(syms[i:i + 50]), "types": "forward_split,reverse_split",
                 "start": since, "end": end, "limit": 1000}
            if token:
                p["page_token"] = token
            r = J.alpaca_get("/v1/corporate-actions", p, J.DATA) or {}
            for rows in (r.get("corporate_actions") or {}).values():
                for x in rows:
                    out.setdefault(x["symbol"], []).append((x["ex_date"], float(x["new_rate"]) / float(x["old_rate"])))
            token = r.get("next_page_token")
            if not token:
                break
    return out


def adjust_splits(orders, splits):
    """Restate fills made before a split in today's shares (quantity x factor, price / factor), once per order."""
    for o, _ in flat_orders(orders):
        if o.get("_split_adjusted") or float(o.get("filled_qty") or 0) <= 0:
            continue
        day = (o.get("filled_at") or o.get("submitted_at") or "")[:10]
        f = 1.0
        for ex, k in splits.get(o["symbol"], []):
            if day < ex:
                f *= k
        if f != 1.0:
            o["filled_qty"] = float(o["filled_qty"]) * f
            o["filled_avg_price"] = float(o["filled_avg_price"]) / f
        o["_split_adjusted"] = True
    return orders


def expired_options(since):
    """{option symbol: contracts that expired worthless} from the account activities."""
    out = {}
    for a in J.alpaca_get("/v2/account/activities/OPEXP", {"after": since + "T00:00:00Z", "page_size": 100}) or []:
        out[a["symbol"]] = out.get(a["symbol"], 0.0) + abs(float(a["qty"]))
    return out


def books_mismatch(b, positions):
    """{symbol: (qty in the books, qty in the account)} where the two differ."""
    mine, real = {}, {p["symbol"]: float(p["qty"]) for p in positions}
    for x in b.values():
        for sym, q in x["qty"].items():
            mine[sym] = mine.get(sym, 0.0) + q
    return {s: (mine.get(s, 0.0), real.get(s, 0.0)) for s in sorted(set(mine) | set(real))
            if abs(mine.get(s, 0.0) - real.get(s, 0.0)) > 1e-4}


def books(c=None, orders=None):
    """Per stream: cash change, holdings {symbol: qty}, cost, opened time, value.
    Quantities are in today's shares (splits applied); expired options are closed at zero."""
    c = c or cfg()
    orders = orders if orders is not None else all_orders(c["start_date"])
    traded = {o["symbol"] for o, s in flat_orders(orders) if s and float(o.get("filled_qty") or 0) > 0}
    stocks = {x for x in traded if not OCC.match(x)}
    if stocks:
        adjust_splits(orders, stock_splits(stocks, c["start_date"]))
    b = {sid: {"cash": 0.0, "qty": {}, "cost": {}, "opened": {}, "fills": 0} for sid in c["list"]}
    fills = []
    for o, s in flat_orders(orders):
        q = float(o.get("filled_qty") or 0)
        if not s or s not in b or q <= 0:
            continue
        fills.append((o.get("filled_at") or o.get("submitted_at") or "", s, o))
    for when, s, o in sorted(fills, key=lambda x: x[0]):
        sym, q, px = o["symbol"], float(o["filled_qty"]), float(o["filled_avg_price"])
        mult = 100 if o.get("asset_class") == "us_option" else 1
        sign = 1 if o["side"] == "buy" else -1
        x = b[s]
        before = x["qty"].get(sym, 0.0)
        x["qty"][sym] = before + sign * q
        x["cash"] -= sign * q * px * mult
        x["cost"][sym] = x["cost"].get(sym, 0.0) + sign * q * px * mult
        x["fills"] += 1
        if abs(before) < DUST:
            x["opened"][sym] = when
        if abs(x["qty"][sym]) < DUST:
            x["qty"].pop(sym)
            x["cost"].pop(sym, None)
            x["opened"].pop(sym, None)
    if any(OCC.match(sym) for x in b.values() for sym in x["qty"]):
        for sym, left in expired_options(c["start_date"]).items():
            for x in b.values():
                q = x["qty"].get(sym, 0.0)
                gone = min(abs(q), left)
                if gone <= 0:
                    continue
                left -= gone
                if abs(q) - gone < 1e-9:  # premium already left the cash: the loss is booked
                    for k in ("qty", "cost", "opened"):
                        x[k].pop(sym, None)
                else:
                    x["cost"][sym] *= (abs(q) - gone) / abs(q)
                    x["qty"][sym] = q * (abs(q) - gone) / abs(q)
    positions = J.alpaca_get("/v2/positions") or []
    prices = {p["symbol"]: float(p["current_price"]) for p in positions}
    mismatch = books_mismatch(b, positions)
    for sid, x in b.items():
        hold = 0.0
        for sym, q in x["qty"].items():
            mult = 100 if re.match(r"^[A-Z]+\d{6}[CP]\d{8}$", sym) else 1
            px = prices.get(sym)
            if px is None:  # not in the account any more: last cost
                px = abs(x["cost"].get(sym, 0.0) / (q * mult)) if q else 0.0
            hold += q * px * mult
        x["value"] = c["list"][sid]["budget"] + x["cash"] + hold
        x["invested"] = sum(abs(q) * prices.get(sym, 0) * (100 if re.match(r"^[A-Z]+\d{6}[CP]\d{8}$", sym) else 1)
                            for sym, q in x["qty"].items())
        x["prices"] = prices
        x["mismatch"] = mismatch
    return b, orders


# ---------------------------------------------------------------- pause per stream (Telegram)
ALIASES = {"s1": ["bilanciato", "1"], "s2": ["settori", "aggressivo", "2"], "dl": ["day lungo", "lungo", "6"],
           "dt": ["day trading", "daytrading", "day", "3"], "sh": ["short", "4"], "op": ["opzioni", "opzione", "5"]}


def paused():
    """Set of paused stream ids ("all" when everything is paused)."""
    return J.pause_state(ALIASES, {k: v["name"] for k, v in cfg()["list"].items()})


def is_paused(sid, ps=None):
    ps = paused() if ps is None else ps
    return "all" in ps or sid in ps


def auto_stop(sid, value, c, dry=False):
    """True if the stream lost too much; pauses it and says so once (a dry run only answers)."""
    budget = c["list"][sid]["budget"]
    if value < budget * (1 - c["stop_loss_pct"]):
        if dry:
            return True
        J.pause_add(sid, ALIASES, {k: v["name"] for k, v in c["list"].items()},
                    "⛔ %s %s fermato: ha perso più del %d%% del suo budget (%s su %s)." % (
                        c["list"][sid]["emoji"], c["list"][sid]["name"], round(100 * c["stop_loss_pct"]),
                        J.usd(value), J.usd(budget)))
        return True
    return False


# ---------------------------------------------------------------- market helpers
def stock_snaps(symbols):
    out = {}
    for i in range(0, len(symbols), 100):
        d = J.safe(J.alpaca_get, "/v2/stocks/snapshots", {"symbols": ",".join(symbols[i:i + 100]), "feed": "iex"}, J.DATA) or {}
        out.update(d)
    return out


def last_price(snap):
    return J.num((snap.get("latestTrade") or {}).get("p")) or J.num((snap.get("dailyBar") or {}).get("c"))


def trading_days_between(d0, d1):
    cal = J.alpaca_get("/v2/calendar", {"start": d0, "end": d1}) or []
    return max(0, len(cal) - 1)


def session_today():
    """False on weekends and exchange holidays (True if the calendar cannot be read: better one message too many)."""
    day = J.now_utc().astimezone(NY).date().isoformat()
    cal = J.safe(J.alpaca_get, "/v2/calendar", {"start": day, "end": day})
    return True if cal is None else any(x.get("date") == day for x in cal)


def tell(args, text, worth):
    """Telegram only for what is worth a message (orders, problems); the rest is just printed."""
    print(J.telegram(text) if worth and not args.no_telegram else text)


QUIET = ("Nessun", "Tutti i ", "⏸", "⛔", "ℹ️")  # lines that alone do not deserve a message (⛔ is sent by auto_stop)


def market_open():
    return bool((J.alpaca_get("/v2/clock") or {}).get("is_open"))


def closing_soon(minutes=20):
    """True in the last minutes of the session. On half days (13:00 close) the 15:40/15:50 closing tasks
    come too late, so the last hourly pass does their job."""
    clock = J.safe(J.alpaca_get, "/v2/clock") or {}
    try:
        left = (dt.datetime.fromisoformat(clock["next_close"]) - J.now_utc()).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return False
    return bool(clock.get("is_open")) and 0 <= left <= minutes


ORDER_DONE = ("filled", "canceled", "expired", "rejected", "replaced")


def working_orders(orders, sid, sym=None):
    """Orders and bracket legs of a stream not finished yet (legs carry no stream tag of their own)."""
    return [o for o, s in flat_orders(orders) if s == sid and o.get("status") not in ORDER_DONE
            and (sym is None or o.get("symbol") == sym)]


def cancel_and_wait(todo, seconds=20):
    """Cancels orders and waits for the confirmation: until then Alpaca keeps their shares reserved and
    refuses a sale. Returns the shares filled meanwhile (a stop can trigger first), not to be traded twice."""
    for o in todo:
        J.safe(send, "DELETE", "/v2/orders/%s" % o["id"])
    end, extra = time.time() + seconds, 0.0
    for o in todo:
        while True:
            x = J.safe(J.alpaca_get, "/v2/orders/%s" % o["id"]) or {}
            if x.get("status") in ORDER_DONE or time.time() >= end:
                break
            time.sleep(1)
        extra += max(0.0, float(x.get("filled_qty") or 0) - float(o.get("filled_qty") or 0))
    return extra


def close_order(body, tries=4):
    """Sends a closing order; retries only while the shares are still reserved (403). Returns "" or the error."""
    for i in range(tries):
        try:
            send("POST", "/v2/orders", body)
            return ""
        except Exception as e:
            if getattr(e, "code", None) != 403 or i == tries - 1:
                return err_text(e)
            time.sleep(2)


def wait_fill(order_id, seconds=30):
    for _ in range(seconds // 2):
        o = J.safe(J.alpaca_get, "/v2/orders/%s" % order_id) or {}
        if o.get("status") in ("filled", "canceled", "rejected", "expired"):
            return o
        time.sleep(2)
    return J.safe(J.alpaca_get, "/v2/orders/%s" % order_id) or {}


def header(sid, c, text, dry):
    x = c["list"][sid]
    return "%s <b>%s · %s</b>%s" % (x["emoji"], x["name"].upper(), text, "  <i>(prova, nessun ordine)</i>" if dry else "")


# ---------------------------------------------------------------- stream 4: hedged short on severe news
def cmd_short(args):
    c = cfg()
    p, sid = c["list"]["sh"], "sh"
    dry = args.dry_run
    if not dry and not market_open():
        print("market closed: nothing to do")
        return 0
    b, orders = books(c)
    me = b[sid]
    lines = []
    # exits first
    today = J.now_utc().astimezone(NY).date().isoformat()
    for sym, q in list(me["qty"].items()):
        if q >= 0:
            continue
        opened = (me["opened"].get(sym) or today)[:10]
        days = trading_days_between(opened, today)
        if days < p["hold_days"]:
            continue
        lines.append(("exit", sym, -q, days))
    failed = {}
    for kind, sym, qty, days in lines:
        if not dry:
            qty -= cancel_and_wait(working_orders(orders, sid, sym))
            err = close_order({"symbol": sym, "qty": str(int(qty)), "side": "buy", "type": "market",
                               "time_in_force": "day", "client_order_id": cid(sid, "x", sym)}) if qty >= 1 else ""
            if err:
                failed[sym] = err
    lines = [x for x in lines if x[1] not in failed]  # still open: keep the hedge and the slot
    # hedges whose short is gone (closed by the stop or by the exit above)
    hedges = hedge_book(orders)
    closing = {s_ for _, s_, _, _ in lines}
    hedge_sold = []
    for short_sym, (etf, hq) in hedges.items():
        if hq > 1e-6 and (short_sym not in me["qty"] or short_sym in closing):
            if not dry:
                J.safe(send, "POST", "/v2/orders", {"symbol": etf, "qty": qty_str(hq), "side": "sell", "type": "market",
                                                     "time_in_force": "day", "client_order_id": cid(sid, "hx", short_sym)})
            hedge_sold.append((short_sym, etf))
    out = ["⚠️ Non sono riuscito a chiudere lo short su <b>%s</b> (%s): è ancora aperto e senza protezione."
           % (J.esc(s_), J.esc(e)) for s_, e in failed.items()]
    for _, sym, qty, days in lines:
        out.append("✅ Chiuso lo short su <b>%s</b> dopo %d giorni di borsa (%d azioni ricomprate)." % (J.esc(sym), days, qty))
    stopped = [s_ for s_, _ in hedge_sold if s_ not in closing]
    for s_ in stopped:
        out.append("🛑 Lo short su <b>%s</b> è stato chiuso dalla protezione (il titolo è salito): venduta anche la copertura." % J.esc(s_))
    # entries
    ps = paused()
    if is_paused(sid, ps):
        out.append("⏸ In pausa: nessun nuovo short.")
    elif auto_stop(sid, me["value"], c, dry):
        out.append("⛔ Fermato per perdite: nessun nuovo short.")
    else:
        open_n = sum(1 for q in me["qty"].values() if q < 0) - len(lines)
        free = int(p["slots"]) - open_n
        if free > 0:
            out += short_entries(c, p, sid, b, free, dry)
        else:
            out.append("Tutti i %d posti sono occupati: nessun nuovo short oggi." % p["slots"])
    if not out:
        print("short: nothing to report")
        return 0
    text = header(sid, c, "scommesse sul calo", dry) + "\n" + "\n\n".join(out)
    tell(args, text, any(not x.startswith(QUIET) for x in out))
    return 0


def hedge_book(orders):
    """{short symbol: (etf, hedge qty still held)} from the sh-h-/sh-hx- orders."""
    out = {}
    for o, s in flat_orders(orders):
        cid_ = o.get("client_order_id") or ""
        q = float(o.get("filled_qty") or 0)
        if s != "sh" or q <= 0:
            continue
        parts = cid_.split("-")
        if len(parts) < 3 or parts[1] not in ("h", "hx"):
            continue
        short_sym = parts[2]
        etf, hq = out.get(short_sym, (o["symbol"], 0.0))
        out[short_sym] = (o["symbol"], hq + (q if o["side"] == "buy" else -q))
    return out


def short_entries(c, p, sid, b, free, dry):
    import context as C
    import data as D
    words = (J.load(os.path.join(D.RES, "themes.json"), {}) or {}).get("red_flag_words", {})
    news = C.news_24h(60)
    flags = C.red_flags(news, words)
    uni = {r["symbol"]: r for r in D.load_universe() if r["type"] == "stock"}
    held_long = {sym for x in b.values() for sym, q in x["qty"].items() if q > 0}
    held_long |= {pp["symbol"] for pp in J.alpaca_get("/v2/positions") or [] if float(pp["qty"]) > 0}
    cands = [s_ for s_, x in flags.items() if x["real"] and s_ in uni and float(uni[s_]["adv_usd"]) >= p["min_dollar_volume"]
             and float(uni[s_]["price"]) >= 10 and s_ not in held_long and s_ not in b[sid]["qty"]
             and D.SECTOR_ETF.get(uni[s_]["sector"])]
    snaps = stock_snaps(cands)
    ranked = []
    for s_ in cands:
        sn = snaps.get(s_) or {}
        last, prev = last_price(sn), J.num((sn.get("prevDailyBar") or {}).get("c"))
        if not last or not prev or last >= prev:      # only stocks already falling
            continue
        a = J.safe(J.alpaca_get, "/v2/assets/%s" % s_) or {}
        if not (a.get("shortable") and a.get("easy_to_borrow")):
            continue
        ranked.append((last / prev - 1, s_, last))
    ranked.sort()
    out = []
    if not ranked:
        return ["Nessuna azienda oggi con notizie gravi, in calo e vendibile allo scoperto: nessun nuovo short."]
    for move, s_, px in ranked[:free]:
        etf = D.SECTOR_ETF[uni[s_]["sector"]]
        qty = int(p["slot_usd"] // px)
        if qty < 1:
            continue
        stop_px = round(px * (1 + p["stop_pct"]), 2)
        head = flags[s_]["real"][0]
        if not dry:
            try:
                o = send("POST", "/v2/orders", {"symbol": s_, "qty": str(qty), "side": "sell", "type": "market",
                                                "time_in_force": "day", "client_order_id": cid(sid, "e", s_)})
                f = wait_fill(o["id"])
                fpx = J.num(f.get("filled_avg_price")) or px
                stop_px = round(fpx * (1 + p["stop_pct"]), 2)
                send("POST", "/v2/orders", {"symbol": s_, "qty": str(qty), "side": "buy", "type": "stop", "stop_price": "%.2f" % stop_px,
                                            "time_in_force": "gtc", "client_order_id": cid(sid, "stop", s_)})
                send("POST", "/v2/orders", {"symbol": etf, "notional": "%.2f" % (qty * fpx), "side": "buy", "type": "market",
                                            "time_in_force": "day", "client_order_id": "%s-h-%s-%s" % (sid, s_, J.now_utc().strftime("%m%d%H%M%S"))})
            except Exception as e:
                out.append("⚠️ %s: ordine non riuscito (%s)" % (J.esc(s_), J.esc(err_text(e))))
                continue
        out.append("🔻 <b>Scommetto sul calo di %s</b> (%s)\n"
                   "Venduto allo scoperto: %d azioni a %s $ (%s)\n"
                   "📰 Perché: notizie gravi: «%s»; oggi %s.\n"
                   "🛡 Copertura: comprato %s di %s (il suo settore) → guadagno solo se %s fa peggio del settore.\n"
                   "🛑 Se sale fino a %s $ chiudo: perdita massima circa %s.\n"
                   "⏱ Chiudo comunque tra %d giorni di borsa." % (
                       J.esc(s_), J.esc(uni[s_]["name"][:32]), qty, J.price(px), J.usd(qty * px), J.esc(head[:120]),
                       J.pct(100 * move), J.usd(qty * px), etf, J.esc(s_), J.price(stop_px), J.usd(qty * px * p["stop_pct"]),
                       p["hold_days"]))
    return out or ["Nessun nuovo short oggi."]


# ---------------------------------------------------------------- stream 5: options with defined risk
def occ_parse(sym):
    m = re.match(r"^([A-Z]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$", sym)
    if not m:
        return None
    return {"under": m.group(1), "expiry": "20%s-%s-%s" % (m.group(2), m.group(3), m.group(4)),
            "type": "call" if m.group(5) == "C" else "put", "strike": int(m.group(6)) / 1000}


def cmd_options(args):
    c = cfg()
    p, sid = c["list"]["op"], "op"
    dry = args.dry_run
    if not dry and not market_open():
        print("market closed: nothing to do")
        return 0
    b, _ = books(c)
    me = b[sid]
    out = []
    today = J.now_utc().astimezone(NY).date()
    # exits: doubled, halved, or close to expiry
    for sym, q in list(me["qty"].items()):
        info = occ_parse(sym)
        if not info or q <= 0:
            continue
        paid = me["cost"].get(sym, 0.0)
        now_px = me["prices"].get(sym)
        if now_px is None:
            continue
        worth = q * now_px * 100
        gain = worth / paid - 1 if paid else 0
        left = (dt.date.fromisoformat(info["expiry"]) - today).days
        why = ("è raddoppiata" if gain >= p["take_profit"] else "ha perso metà del valore" if gain <= -p["stop_loss"]
               else "mancano %d giorni alla scadenza" % left if left <= p["exit_days_before_expiry"] else None)
        if not why:
            continue
        if not dry:
            try:
                send("POST", "/v2/orders", {"symbol": sym, "qty": str(int(q)), "side": "sell", "type": "market",
                                            "time_in_force": "day", "client_order_id": cid(sid, "x", sym)})
            except Exception as e:
                out.append("⚠️ Vendita di %s non riuscita (%s)" % (sym, J.esc(err_text(e))))
                continue
        out.append("%s <b>Venduta</b> l'opzione %s su %s (%s): %s → <b>%s</b> (%s)" % (
            "✅" if gain > 0 else "🛑", info["type"], info["under"], OPTION_ETFS.get(info["under"], ""), why,
            J.usd(worth - paid, True), J.pct(100 * gain, True, 0)))
    # entries on the configured weekdays
    if today.weekday() in p["entry_weekdays"] or args.force:
        ps = paused()
        if is_paused(sid, ps):
            out.append("⏸ In pausa: nessuna nuova opzione.")
        elif auto_stop(sid, me["value"], c, dry):
            out.append("⛔ Fermato per perdite: nessuna nuova opzione.")
        else:
            open_n = sum(1 for s_ in me["qty"] if occ_parse(s_))
            if open_n < p["max_open"]:
                out += option_entries(c, p, sid, me, p["max_open"] - open_n, dry, today)
    if not out:
        print("options: nothing to report")
        return 0
    text = header(sid, c, "scommesse a rischio limitato", dry) + "\n" + "\n\n".join(out)
    tell(args, text, any(not x.startswith(QUIET) for x in out))
    return 0


def option_entries(c, p, sid, me, free, dry, today):
    import data as D
    held_under = {occ_parse(s_)["under"] for s_ in me["qty"] if occ_parse(s_)}
    start = (today - dt.timedelta(days=45)).isoformat()
    bars = D.bars_multi(list(OPTION_ETFS), "1Day", start)
    mom = {}
    for s_, bs in bars.items():
        if len(bs) >= 22:
            mom[s_] = bs[-1]["c"] / bs[-22]["c"] - 1
    ranked = sorted(mom, key=lambda s_: -mom[s_])
    ideas = [(s_, "call") for s_ in ranked[:2]] + ([(ranked[-1], "put")] if ranked and mom[ranked[-1]] < 0 else [])
    ideas = [(s_, t) for s_, t in ideas if s_ not in held_under][:free]
    budget_cap = min(p["max_premium_usd"], 0.12 * me["value"])
    out = []
    for under, typ in ideas:
        px = bars[under][-1]["c"]
        pick = choose_contract(under, typ, px, today, p, budget_cap)
        if not pick:
            out.append("ℹ️ %s (%s): nessuna opzione liquida sotto i %s, salto." % (under, OPTION_ETFS[under], J.usd(budget_cap)))
            continue
        sym, ask, strike, expiry = pick
        cost = ask * 100
        e_ = dt.date.fromisoformat(expiry)
        expiry = "%d %s" % (e_.day, J.MESI[e_.month - 1])
        if not dry:
            try:
                send("POST", "/v2/orders", {"symbol": sym, "qty": "1", "side": "buy", "type": "limit",
                                            "limit_price": "%.2f" % ask, "time_in_force": "day",
                                            "client_order_id": cid(sid, "e", sym)})
            except Exception as e:
                out.append("⚠️ %s: ordine non riuscito (%s)" % (under, J.esc(err_text(e))))
                continue
        direction = "rialzo" if typ == "call" else "calo"
        out.append("🎯 <b>Scommessa sul %s di %s</b> (%s)\n"
                   "Comprata 1 opzione %s, scadenza %s, prezzo di riferimento %s $ (oggi %s $)\n"
                   "💰 Costo: <b>%s</b> = il massimo che posso perdere\n"
                   "📈 Perché: è il settore %s dell'ultimo mese (%s)\n"
                   "✅ Se raddoppia vendo (+%s) · 🛑 se dimezza vendo (−%s) · esco comunque %d giorni prima della scadenza" % (
                       direction, under, OPTION_ETFS[under], typ, expiry, J.price(strike), J.price(px), J.usd(cost),
                       "più forte" if typ == "call" else "più debole", J.pct(100 * mom[under]),
                       J.usd(cost * p["take_profit"]), J.usd(cost * p["stop_loss"]), p["exit_days_before_expiry"]))
    return out or ["Nessuna nuova opzione oggi."]


def choose_contract(under, typ, px, today, p, cap):
    """The listed contract 30-60 days out, closest to 2% out of the money, affordable and liquid."""
    lo, hi = (today + dt.timedelta(days=p["min_days"])).isoformat(), (today + dt.timedelta(days=p["max_days"])).isoformat()
    q = {"underlying_symbols": under, "type": typ, "expiration_date_gte": lo, "expiration_date_lte": hi, "limit": 200,
         "strike_price_gte": "%.2f" % (px * (0.85 if typ == "put" else 1.0)),
         "strike_price_lte": "%.2f" % (px * (1.0 if typ == "put" else 1.15))}
    cons = (J.safe(J.alpaca_get, "/v2/options/contracts", q) or {}).get("option_contracts") or []
    if not cons:
        return None
    exp = sorted({x["expiration_date"] for x in cons})[0]
    cons = [x for x in cons if x["expiration_date"] == exp]
    target = px * (1.02 if typ == "call" else 0.98)
    cons.sort(key=lambda x: abs(float(x["strike_price"]) - target))
    syms = [x["symbol"] for x in cons[:12]]
    snaps = (J.safe(J.alpaca_get, "/v1beta1/options/snapshots", {"symbols": ",".join(syms), "feed": "indicative"}, J.DATA) or {}).get("snapshots") or {}
    for x in cons[:12]:
        qt = (snaps.get(x["symbol"]) or {}).get("latestQuote") or {}
        ask, bid = J.num(qt.get("ap")), J.num(qt.get("bp"))
        if not ask or not bid or bid <= 0:
            continue
        mid = (ask + bid) / 2
        if (ask - bid) / mid > 0.35 or ask * 100 > cap:
            continue
        return x["symbol"], ask, float(x["strike_price"]), exp
    return None


# ---------------------------------------------------------------- league table
def spy_since(start):
    import data as D
    bs = D.bars_multi(["SPY"], "1Day", (dt.date.fromisoformat(start) - dt.timedelta(days=7)).isoformat()).get("SPY") or []
    before = [x for x in bs if x["t"][:10] < start]
    if not before or not bs:
        return None
    sn = stock_snaps(["SPY"]).get("SPY") or {}
    last = last_price(sn) or bs[-1]["c"]
    return last / before[-1]["c"] - 1


def history_path():
    return os.path.join(J.TRADER, "journal", "streams_history.jsonl")


STALE_DAYS = {"dt": 3, "dl": 3, "sh": 10, "op": 10}  # sessions without orders before the alarm


def stale_alarms(c, b, orders, sessions, ps=()):
    """[(stream, reason)] for strategies that look stopped. sessions = trading dates (ISO) from the start
    date to today. Paused strategies are skipped: there the silence is wanted."""
    if not sessions:
        return []
    today, out, sent = sessions[-1], [], {}
    for o, s in flat_orders(orders):
        day = (o.get("submitted_at") or o.get("filled_at") or "")[:10]
        if s and day:
            sent.setdefault(s, []).append((day, o.get("client_order_id") or ""))
    for sid, x in c["list"].items():
        if "all" in ps or sid in ps:
            continue
        mine, me = sent.get(sid, []), b[sid]
        if x["kind"] == "portfolio":
            due = next(d for d in sessions if d[:7] == today[:7])
            if due > sessions[0] and not any(d >= due and "-r-" in k for d, k in mine):
                out.append((sid, "saltato il ribilanciamento del %d %s" % (int(due[8:]), J.MESI[int(due[5:7]) - 1])))
            continue
        late = []
        for sym in me["qty"]:
            opened = (me["opened"].get(sym) or today)[:10]
            age = sum(1 for d in sessions if d > opened)
            if x["kind"] == "options":
                info = occ_parse(sym)
                left = (dt.date.fromisoformat(info["expiry"]) - dt.date.fromisoformat(today)).days if info else 99
                if left < x["exit_days_before_expiry"] - 4:  # 4 = a long weekend
                    late.append("%s scade tra %d giorni" % (info["under"], left))
            else:
                limit = {"short": x.get("hold_days", 5), "daytrade_long": x.get("max_days", 5)}.get(x["kind"], 0)
                if age > limit:
                    late.append("%s aperta da %d giorni di borsa (massimo %d)" % (sym, age, limit))
        if late:
            out.append((sid, "posizioni non chiuse in tempo: " + ", ".join(late)))
        elif not me["qty"]:
            last = max([d for d, _ in mine] or [sessions[0]])
            idle = sum(1 for d in sessions if d > last)
            if idle >= x.get("stale_days", STALE_DAYS.get(sid, 10)):
                out.append((sid, "nessun ordine da %d giorni di borsa" % idle))
    return out


def alarm_text(c, b, orders, today, ps):
    """Alarm lines for the evening report ("" when all is well); a failed check is said, never hidden."""
    try:
        cal = J.alpaca_get("/v2/calendar", {"start": c["start_date"], "end": today}) or []
        since = c.get("resumed") or c["start_date"]  # after a known stop, count from the restart
        found = stale_alarms(c, b, orders, [x["date"] for x in cal if x["date"] >= since], ps)
    except Exception as e:
        return "⚠️ Controllo delle strategie ferme non riuscito (%s)." % type(e).__name__
    if not found:
        return ""
    return "\n".join(["🚨 <b>Strategie che sembrano ferme</b>"] + [
        "%s %s: %s" % (c["list"][sid]["emoji"], c["list"][sid]["name"], J.esc(why)) for sid, why in found] + [
        "<i>Controlla che le loro attività programmate siano accese.</i>"])


def trades_today(c, orders, today):
    """One line with what was bought and sold today: stops and targets fill without a message of their own."""
    done = {}
    for o, s in flat_orders(orders):
        when = o.get("filled_at")
        if s not in c["list"] or not when or float(o.get("filled_qty") or 0) <= 0:
            continue
        if dt.datetime.fromisoformat(when[:19] + "+00:00").astimezone(NY).date().isoformat() != today:
            continue
        info = occ_parse(o["symbol"])
        name = "opzione " + info["under"] if info else o["symbol"]
        syms = done.setdefault((s, o["side"]), [])
        if name not in syms:
            syms.append(name)
    parts = ["%s %s %s" % (c["list"][s]["emoji"], "comprato" if side == "buy" else "venduto",
                           ", ".join(v[:6]) + ("…" if len(v) > 6 else "")) for (s, side), v in sorted(done.items())]
    return "🧾 Oggi: " + (J.esc("; ".join(parts)) if parts else "nessuna operazione")


def cmd_streams(args):
    if not args.dry_run and not session_today():
        print("no session today: no report")
        return 0
    c = cfg()
    b, orders = books(c)
    ps = paused()
    today = J.now_utc().astimezone(NY).date().isoformat()
    prev = {}
    try:
        for line in open(history_path()):
            r = json.loads(line)
            if r["date"] < today:
                prev = r
    except OSError:
        pass
    rows = []
    for sid, x in c["list"].items():
        v = b[sid]["value"]
        rows.append((v / x["budget"] - 1, sid, v))
        auto_stop(sid, v, c, args.dry_run)
    rows.sort(reverse=True)
    medals = ["🥇", "🥈", "🥉", "4.", "5.", "6.", "7.", "8."]
    tot_b = sum(x["budget"] for x in c["list"].values())
    tot_v = sum(r[2] for r in rows)
    lines = []
    for i, (ret, sid, v) in enumerate(rows):
        x = c["list"][sid]
        bar = "▰" * max(0, min(5, int(round(abs(ret) * 100 / 2)))) or "·"
        mark = " ⏸" if is_paused(sid, ps) else ""
        lines.append("%s %s %-11s %9s %7s %s%s" % (medals[i], x["emoji"], x["name"], J.usd(round(v)), J.pct(100 * ret),
                                                 ("🟢" if ret >= 0 else "🔴") + bar, mark))
    spy = J.safe(spy_since, c["start_date"])
    title = "🏁 <b>LE %d STRATEGIE</b> · %s%s" % (len(c["list"]), J.it_date(J.now_utc()), " · <b>settimana</b>" if args.weekly else "")
    out = [title, "<pre>%s</pre>" % J.esc("\n".join(lines))]
    if spy is not None:
        out.append("📈 S&amp;P 500 dallo stesso giorno: <b>%s</b>" % J.pct(100 * spy))
    out.append("💼 Totale: %s → <b>%s</b> (%s)" % (J.usd(tot_b), J.usd(round(tot_v)), J.pct(100 * (tot_v / tot_b - 1))))
    if prev.get("values"):
        moves = []
        for ret, sid, v in rows:
            pv = prev["values"].get(sid)
            if pv is not None:
                d_ = v - pv
                moves.append("%s %s" % (c["list"][sid]["emoji"], J.usd(round(d_), True)))
        if moves:
            out.append("📆 Da ieri: " + " · ".join(moves))
    held = []
    for sid in c["list"]:
        n = len(b[sid]["qty"])
        if n:
            held.append("%s %d" % (c["list"][sid]["emoji"], n))
    if held:
        out.append("📂 Posizioni aperte: " + " · ".join(held))
    out.append(trades_today(c, orders, today))
    alarm = alarm_text(c, b, orders, today, ps)
    if alarm:
        out.insert(1, alarm)
    bad = next(iter(b.values()))["mismatch"] if b else {}
    if bad:
        out.append("⚠️ Conteggi da verificare, non coincidono con il conto: " + J.esc(", ".join(
            "%s (%g contro %g)" % (k, round(v[0], 4), round(v[1], 4)) for k, v in bad.items())))
    if ps:
        names = "tutte" if "all" in ps else ", ".join(c["list"][s_]["name"] for s_ in ps if s_ in c["list"])
        out.append("⏸ In pausa: %s (scrivi «riprendi» + nome)" % names)
    out.append("<i>Pausa di una sola strategia: rispondi «pausa short», «pausa opzioni»…</i>")
    text = "\n".join(out)
    if not args.dry_run:
        os.makedirs(os.path.dirname(history_path()), exist_ok=True)
        with open(history_path(), "a") as f:
            f.write(json.dumps({"date": today, "values": {sid: round(b[sid]["value"], 2) for sid in c["list"]}}) + "\n")
    print(text if args.no_telegram else J.telegram(text))
    return 0


# ---------------------------------------------------------------- stream 6: day trading that lets winners run
def open_orders_of(sid, sym=None):
    return [o for o, s_ in flat_orders(J.alpaca_get("/v2/orders", {"status": "open", "nested": "true"}) or [])
            if s_ == sid and (sym is None or o.get("symbol") == sym)]


def first_stop(orders, sid, sym):
    """The protective stop placed with the entry (its price defines the initial risk)."""
    st = [o for o, s_ in flat_orders(orders) if s_ == sid and o.get("symbol") == sym and "-stop0-" in (o.get("client_order_id") or "")]
    st.sort(key=lambda o: o.get("submitted_at") or "")
    return J.num(st[-1].get("stop_price")) if st else None


def long_buy_card(sym, o, why, verdict, cfg):
    plan = o["plan"]
    entry, stop, qty = float(plan["entry"]), float(o["stop_loss_stop_price"]), float(o["qty"])
    risk = (entry - stop) * qty
    return ("🟢 <b>Ho comprato %s</b>  <i>(conto di prova)</i>\n"
            "%s azioni a %s $ → investiti <b>%s</b>\n"
            "<b>Perché</b>: %s\n"
            "🛑 Protezione: se scende a %s $ vendo → <b>%s</b> (il massimo che rischio)\n"
            "📈 Nessun obiettivo fisso: se sale, alzo la protezione e lascio correre il guadagno.\n"
            "🌙 Alle 21:40 decido se tenerla anche stanotte (al massimo %d giorni)." % (
                J.esc(sym), J.qty_s(qty), J.price(entry), J.usd(entry * qty), J.esc(why), J.price(stop),
                J.usd(-risk, True), cfg_max_days()))


def cfg_max_days():
    return int(cfg()["list"]["dl"].get("max_days", 5))


def trail_stops(dry=False):
    """Raise each Day-lungo stop to (highest price since entry − initial risk), never lower it."""
    import data as D
    c = cfg()
    b, orders = books(c)
    me, out = b["dl"], []
    for sym, q in me["qty"].items():
        if q <= 0:
            continue
        entry = me["cost"].get(sym, 0.0) / q
        s0 = first_stop(orders, "dl", sym)
        stops = [o for o in open_orders_of("dl", sym) if o.get("type") == "stop" and o.get("side") == "sell"]
        if not s0 or not stops or entry <= s0:
            continue
        risk = entry - s0
        opened = me["opened"].get(sym) or J.now_utc().isoformat()
        bars = (D.bars_multi([sym], "5Min", opened[:19] + "Z").get(sym) or [])
        if not bars:
            continue
        high = max(x["h"] for x in bars)
        last = me["prices"].get(sym) or bars[-1]["c"]
        cur = float(stops[0]["stop_price"])
        new = round(high - risk, 2)
        if new <= cur + 0.01 or new >= last:
            continue
        if not dry:
            try:
                send("PATCH", "/v2/orders/%s" % stops[0]["id"], {"stop_price": "%.2f" % new})
            except Exception as e:
                out.append("⚠️ %s: non riesco ad alzare lo stop (%s)" % (J.esc(sym), J.esc(err_text(e))))
                continue
        locked = (new - entry) * q
        out.append("🔼 <b>%s</b>: è salito fino a %s $, alzo la protezione da %s a <b>%s $</b> → %s" % (
            J.esc(sym), J.price(high), J.price(cur), J.price(new),
            ("guadagno minimo garantito %s" % J.usd(locked, True)) if locked > 0 else ("perdita massima ora %s" % J.usd(locked, True))))
    return out


def cmd_evening(args):
    """15:40 New York: keep each Day-lungo position overnight only if all conditions hold."""
    import data as D
    import context as C
    sys.path.insert(0, HERE)
    import autopilot as A
    c = cfg()
    p, sid = c["list"]["dl"], "dl"
    dry = args.dry_run
    if not dry and not market_open():
        print("market closed: nothing to do")
        return 0
    b, orders = books(c)
    me = b[sid]
    held = {sym: q for sym, q in me["qty"].items() if q > 0}
    if not held:
        print("day lungo: nothing open")
        return 0
    today = J.now_utc().astimezone(NY).date()
    daily = D.bars_multi(["SPY"] + list(held), "1Day", (today - dt.timedelta(days=320)).isoformat())
    spy = [x["c"] for x in daily.get("SPY") or []]
    spy_ok = len(spy) >= 200 and spy[-1] > sum(spy[-200:]) / 200
    words = (J.load(os.path.join(D.RES, "themes.json"), {}) or {}).get("red_flag_words", {})
    names = {r["symbol"]: r["name"] for r in D.load_universe()}
    flags = {k for k, x in C.red_flags(C.news_24h(30), words).items() if C.avoid_reason(x["headlines"], names.get(k), k)}
    out = [header(sid, c, "decisione serale", dry)]
    for sym, q in held.items():
        cost = me["cost"].get(sym, 0.0)
        last = me["prices"].get(sym, 0.0)
        gain = q * last - cost
        closes = [x["c"] for x in daily.get(sym) or []]
        ext = (last / (sum(closes[-20:]) / 20) - 1) if len(closes) >= 20 else 0.0
        days = trading_days_between((me["opened"].get(sym) or today.isoformat())[:10], today.isoformat())
        blocked, _ = A.earnings_block(sym, today, J.config())
        why_not = ("è in perdita" if gain <= 0 else
                   "il mercato è debole (S&amp;P 500 sotto la media di 200 giorni)" if not spy_ok else
                   "è salito troppo in fretta (%s sopra la media di 20 giorni)" % J.pct(100 * ext) if ext >= p["max_extension"] else
                   "ci sono i conti trimestrali in arrivo" if blocked else
                   "ci sono notizie negative sull'azienda" if sym in flags else
                   "sono passati %d giorni, il massimo" % days if days >= p["max_days"] else None)
        if why_not:
            if not dry:
                q -= cancel_and_wait(working_orders(orders, sid, sym))
                err = close_order({"symbol": sym, "qty": qty_str(q), "side": "sell", "type": "market",
                                   "time_in_force": "day", "client_order_id": cid(sid, "x", sym)}) if q > DUST else ""
                if err:
                    out.append("⚠️ Non sono riuscito a vendere <b>%s</b> (%s): è ancora aperta e senza protezione."
                               % (J.esc(sym), J.esc(err)))
                    continue
            out.append("💤 <b>Vendo %s</b>: %s (%s). Motivo: %s." % (J.esc(sym), J.usd(gain, True),
                                                                   J.pct(100 * gain / cost if cost else 0), why_not))
            continue
        low = min((x["l"] for x in (D.bars_multi([sym], "5Min", today.isoformat()).get(sym) or [])), default=None)
        stops = [o for o in open_orders_of(sid, sym) if o.get("type") == "stop" and o.get("side") == "sell"]
        msg = ""
        if low and stops and low > float(stops[0]["stop_price"]) + 0.01 and low < last:
            if not dry:
                J.safe(send, "PATCH", "/v2/orders/%s" % stops[0]["id"], {"stop_price": "%.2f" % low})
            msg = " Protezione alzata a %s $ (il minimo di oggi)." % J.price(low)
        out.append("🌙 <b>Tengo %s stanotte</b>: %s (%s), giorno %d di %d. Mercato in salute, nessuna notizia negativa, "
                   "niente conti in arrivo.%s" % (J.esc(sym), J.usd(gain, True), J.pct(100 * gain / cost if cost else 0),
                                                  days + 1, p["max_days"], msg))
    text = "\n".join(out)
    print(text if args.no_telegram else J.telegram(text))
    return 0
