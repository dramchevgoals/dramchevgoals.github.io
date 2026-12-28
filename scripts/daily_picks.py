#!/usr/bin/env python3
"""Daily picks for dramchevgoals.github.io.

Runs once a day (GitHub Actions, see .github/workflows/daily-picks.yml):
  1. settles open picks from earlier days (ESPN results),
  2. scans today's football + NBA games with odds (ESPN / DraftKings lines),
  3. picks up to 5: value picks first (our estimate beats the odds), then the
     most likely outcomes ("Най-вероятна"),
  4. writes them into index.html (DATA) and appends them to the locked,
     SHA-256-chained archive (LEDGER).

Only public data is used; no tokens or personal data are needed.
Usage: python3 scripts/daily_picks.py [--date YYYY-MM-DD] [--dry]
"""
import argparse, datetime as dt, hashlib, json, math, re, sys, time, urllib.request
from zoneinfo import ZoneInfo
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tennis  # noqa: E402

SOFIA = ZoneInfo("Europe/Sofia")
ROOT = __file__.rsplit("/scripts/", 1)[0]
INDEX = ROOT + "/index.html"
API = "https://site.api.espn.com/apis/site/v2/sports/"
UA = {"User-Agent": "Mozilla/5.0 (compatible; dg-picks/1.0)"}

FOOTBALL = {
    "uefa.champions": "UEFA Champions League", "uefa.europa": "UEFA Europa League",
    "uefa.europa.conf": "UEFA Conference League", "eng.1": "English Premier League",
    "esp.1": "Spanish LALIGA", "ita.1": "Italian Serie A", "ger.1": "German Bundesliga",
    "fra.1": "French Ligue 1", "ned.1": "Dutch Eredivisie", "por.1": "Portuguese Primeira Liga",
    "sco.1": "Scottish Premiership", "bel.1": "Belgian Pro League", "tur.1": "Turkish Super Lig",
    "eng.2": "English Championship", "esp.2": "Spanish LALIGA 2", "ita.2": "Italian Serie B",
    "ger.2": "German 2. Bundesliga", "fra.2": "French Ligue 2", "aut.1": "Austrian Bundesliga",
    "sui.1": "Swiss Super League", "gre.1": "Greek Super League", "den.1": "Danish Superliga",
    "eng.fa": "English FA Cup", "esp.copa_del_rey": "Spanish Copa del Rey",
    "ita.coppa_italia": "Coppa Italia", "ger.dfb_pokal": "German DFB Pokal",
}
NBA = {"nba": "НБА"}
MAX_VALUE, LEAN_PER_SPORT, TENNIS_VALUE = 3, 5, 2  # до 3 със стойност + по 5 вероятни (над 60%) за футбол и за НБА


def get(url, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as r:
                return json.load(r)
        except Exception as e:  # network hiccup: retry
            if i == tries - 1:
                print("WARN", url, e, file=sys.stderr)
                return {}
            time.sleep(2 + 3 * i)


def dec(american):
    try:
        a = float(str(american).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if a == 0:
        return None
    return round(1 + (a / 100 if a > 0 else 100 / -a), 2)


def rec(c, typ):
    for r in c.get("records") or []:
        if r.get("type") == typ or (typ == "total" and r.get("name") in ("overall", "All Splits")):
            try:
                return [int(x) for x in r["summary"].split("-")]
            except Exception:
                return None
    return None


def short(c):
    t = c["team"]
    return t.get("shortDisplayName") or t.get("name") or t.get("displayName")


def pct(x):
    return f"{round(x * 100)}%"


def num(x, d=1):
    return f"{x:.{d}f}".replace(".", ",")


FORM_BG = {"W": "З", "D": "Р", "L": "П"}


def odds_of(comp, sport):
    """Decimal odds (home, draw, away) from the ESPN odds block."""
    for od in comp.get("odds") or []:
        if not isinstance(od, dict):
            continue
        ml = od.get("moneyline") or {}
        h = dec(((ml.get("home") or {}).get("close") or {}).get("odds"))
        a = dec(((ml.get("away") or {}).get("close") or {}).get("odds"))
        if h is None:
            h = dec((od.get("homeTeamOdds") or {}).get("moneyLine"))
            a = dec((od.get("awayTeamOdds") or {}).get("moneyLine"))
        d = None
        if sport == "f":
            d = dec(((ml.get("draw") or {}).get("close") or {}).get("odds")) or dec((od.get("drawOdds") or {}).get("moneyLine"))
            if d is None:
                continue
        if h and a:
            return h, d, a
    return None


def model_football(hc, ac):
    """Simple strength model from points-per-game (season record) + recent form."""
    def strength(c):
        r = rec(c, "total")
        ppg = (3 * r[0] + r[1]) / max(1, sum(r)) if r and sum(r) >= 3 else None
        f = (c.get("form") or "")[-5:]
        fp = sum({"W": 3, "D": 1}.get(x, 0) for x in f) / len(f) if f else None
        if ppg is None and fp is None:
            return None
        if ppg is None:
            return fp
        if fp is None:
            return ppg
        return 0.75 * ppg + 0.25 * fp
    sh, sa = strength(hc), strength(ac)
    if sh is None or sa is None:
        return None
    diff = (sh - sa) + 0.35  # home advantage in ppg units
    ph_raw = 1 / (1 + math.exp(-1.35 * diff))
    pd = max(0.16, 0.29 - 0.08 * abs(diff))
    return (ph_raw * (1 - pd), pd, (1 - ph_raw) * (1 - pd))


def model_nba(hc, ac):
    def wp(r):
        return (r[0] + 2) / (sum(r) + 4) if r else None
    h_all, a_all = wp(rec(hc, "total")), wp(rec(ac, "total"))
    if h_all is None or a_all is None:
        return None
    h_home, a_road = wp(rec(hc, "home")), wp(rec(ac, "road"))
    h = 0.7 * h_all + 0.3 * (h_home if h_home is not None else h_all)
    a = 0.7 * a_all + 0.3 * (a_road if a_road is not None else a_all)
    # log5 + home edge
    p = h * (1 - a) / (h * (1 - a) + a * (1 - h))
    p = min(0.97, max(0.03, p + 0.03))
    return (p, None, 1 - p)


def candidates(day):
    """All markets for games that start between now and 06:00 Sofia the next day."""
    start = dt.datetime.combine(day, dt.time(0, 0), SOFIA)
    end = start + dt.timedelta(days=1, hours=6)
    now = dt.datetime.now(dt.timezone.utc)
    dates = sorted({(start + dt.timedelta(hours=h)).astimezone(dt.timezone.utc).strftime("%Y%m%d") for h in (0, 12, 29)})
    out, scanned, seen = [], 0, set()
    for path, leagues in (("soccer", FOOTBALL), ("basketball", NBA)):
        sport = "f" if path == "soccer" else "n"
        for lg, lname in leagues.items():
            for ds in dates:
                sb = get(f"{API}{path}/{lg}/scoreboard?dates={ds}")
                for ev in sb.get("events") or []:
                    if ev["id"] in seen:
                        continue
                    ko = dt.datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
                    if not (start <= ko < end) or ko <= now + dt.timedelta(minutes=20):
                        continue
                    comp = (ev.get("competitions") or [None])[0]
                    if not comp:
                        continue
                    if (comp.get("status") or {}).get("type", {}).get("state") != "pre":
                        continue
                    seen.add(ev["id"])
                    scanned += 1
                    cs = {c["homeAway"]: c for c in comp["competitors"]}
                    hc, ac = cs.get("home"), cs.get("away")
                    if not hc or not ac:
                        continue
                    o = odds_of(comp, sport)
                    if not o:
                        continue
                    oh, odr, oa = o
                    inv = [1 / x for x in (oh, odr, oa) if x]
                    mkt = [x / sum(inv) for x in inv]
                    if sport == "f":
                        mh, md, ma = mkt
                    else:
                        mh, ma = mkt; md = None
                    mod = model_football(hc, ac) if sport == "f" else model_nba(hc, ac)
                    if not mod:
                        continue
                    w = 0.3  # weight of our model vs. the market
                    ph = (1 - w) * mh + w * mod[0]
                    pa = (1 - w) * ma + w * mod[2]
                    pdr = (1 - w) * md + w * mod[1] if sport == "f" else None
                    hn, an = hc["team"]["displayName"], ac["team"]["displayName"]
                    base = {
                        "sport": sport, "league": lname, "lp": f"{path}/{lg}",
                        "t": f"{hn} – {an}", "ko": ko.strftime("%Y-%m-%dT%H:%MZ"), "eid": ev["id"],
                        "st": {"hn": hc["team"].get("abbreviation", ""), "an": ac["team"].get("abbreviation", ""),
                               "pr": [round(ph, 3), round(pdr, 3), round(pa, 3)] if sport == "f" else [round(ph, 3), round(pa, 3)]},
                    }
                    ctx = context_lines(sport, hc, ac)
                    opts = [("h", f"Победа {short(hc)}" + (" (1)" if sport == "f" else ""), oh, ph, mh, mod[0]),
                            ("a", f"Победа {short(ac)}" + (" (2)" if sport == "f" else ""), oa, pa, ma, mod[2])]
                    if sport == "f":
                        opts.append(("d", "Равен (X)", odr, pdr, md, mod[1]))
                    for side, mk, odd, p, pm, pmod in opts:
                        out.append(dict(base, side=side, mk=mk, o=odd, minO=odd, p=round(p, 3),
                                        ev=round(p * odd - 1, 3), pm=pm, pmod=pmod, ctx=ctx))
    return out, scanned


def context_lines(sport, hc, ac):
    L = []
    for c, where in ((hc, "дома"), (ac, "като гост")):
        r = rec(c, "total")
        if not r:
            continue
        if sport == "f":
            L.append(f"{short(c)}: {r[0]} победи, {r[1]} равни, {r[2]} загуби този сезон")
        else:
            split = rec(c, "home" if where == "дома" else "road")
            L.append(f"{short(c)}: {r[0]}-{r[1]}" + (f" ({where} {split[0]}-{split[1]})" if split else ""))
    fh, fa = (hc.get("form") or "")[-5:], (ac.get("form") or "")[-5:]
    if fh and fa:
        tr = lambda f: "".join(FORM_BG.get(x, x) for x in f)
        L.append(f"Форма (последни 5): {short(hc)} {tr(fh)}, {short(ac)} {tr(fa)}")
    return L


def choose(cands, have=()):
    """have = already locked picks for the day (only missing slots are filled)."""
    picks, used = [], {p.get("eid") for p in have}
    n_value = sum(1 for p in have if not p.get("lean"))
    # strict value: our estimate beats the price by a margin, sensible odds
    val = [c for c in cands if c["ev"] >= 0.04 and c["p"] >= 0.42 and 1.4 <= c["o"] <= 3.2 and c["side"] != "d"]
    val.sort(key=lambda c: (-c["ev"] * c["p"], c["ko"]))
    for c in val:
        if n_value >= MAX_VALUE:
            break
        if c["eid"] in used:
            continue
        used.add(c["eid"]); n_value += 1
        picks.append(dict(c, lean=False, stakePct=1))
    # likely outcomes (60%+): up to LEAN_PER_SPORT per sport; prefer ones without a clear negative edge
    for sp in ("f", "n"):
        n = sum(1 for p in have if p.get("lean") and p.get("sport") == sp)
        lean = [c for c in cands if c["sport"] == sp and c["p"] >= 0.6 and c["o"] >= 1.15 and c["side"] != "d"]
        lean.sort(key=lambda c: (c["ev"] < -0.06, -(c["p"] + 0.5 * c["ev"]), c["ko"]))
        for c in lean:
            if n >= LEAN_PER_SPORT:
                break
            if c["eid"] in used:
                continue
            used.add(c["eid"]); n += 1
            picks.append(dict(c, lean=True, stakePct=0.5, safe=c["p"] >= 0.7))
    picks.sort(key=lambda c: c["ko"])
    res = []
    for c in picks:
        why = []
        if c["lean"]:
            why.append("Шанс над 70%, но без доказана стойност: залагай малко" if c.get("safe")
                       else "Най-вероятният изход тук, но без доказана стойност: залагай малко или пропусни")
        else:
            why.append(f"Стойност: очакван плюс {num(c['ev'] * 100)}% на всеки заложен лев")
        why.append(f"Нашата оценка {pct(c['p'])} срещу {pct(c['pm'])} в коефициента (моделът сам: {pct(c['pmod'])})")
        why += c["ctx"]
        p = {k: c[k] for k in ("sport", "league", "t", "ko", "mk", "o", "p", "ev", "minO", "stakePct", "lean", "st", "eid", "lp", "side")}
        if c.get("safe"):
            p["safe"] = True
        p["why"] = why
        res.append(p)
    return res


def tennis_picks(ds, have, earlier):
    """Up to TENNIS_VALUE value picks + LEAN_PER_SPORT likely (60%+) tennis picks for the day."""
    try:
        cands = tennis.candidates(ds)
    except Exception as e:  # tennis must never break the football/NBA run
        print("WARN tennis", e, file=sys.stderr)
        return []
    used = {p.get("eid") for p in have} | set(earlier)
    nv = sum(1 for p in have if p.get("sport") == "t" and not p.get("lean"))
    nl = sum(1 for p in have if p.get("sport") == "t" and p.get("lean"))
    out = []
    for c in cands:
        if c["eid"] in used:
            continue
        if not c["lean"] and nv < TENNIS_VALUE:
            nv += 1
        elif c["lean"] and nl < LEAN_PER_SPORT:
            nl += 1
        else:
            continue
        used.add(c["eid"])
        p = {k: c[k] for k in ("sport", "league", "t", "ko", "mk", "o", "p", "ev", "minO", "stakePct", "lean", "st", "eid", "why", "tour") if k in c}
        if c.get("noodds"):
            p["noodds"] = True
        if c["lean"] and c["p"] >= 0.7:
            p["safe"] = True
        out.append(p)
    return out


def settle(p):
    """Return (res, score) for a finished game, or None."""
    if p.get("res") or not p.get("eid"):
        return None
    if p.get("sport") == "t":
        r = tennis.result(p)
        g = tennis.grade(p, r)
        return (g, r["score"] or ("отказ" if r["void"] else "")) if g else None
    if not p.get("lp"):
        return None
    s = get(f"{API}{p['lp']}/summary?event={p['eid']}")
    comp = ((s.get("header") or {}).get("competitions") or [{}])[0]
    st = (comp.get("status") or {}).get("type") or {}
    if not st.get("completed"):
        if st.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED"):
            return "p", "отложен"
        return None
    cs = {c["homeAway"]: c for c in comp.get("competitors") or []}
    try:
        h, a = int(cs["home"]["score"]), int(cs["away"]["score"])
    except Exception:
        return None
    if p["sport"] == "f" and "shootout" in json.dumps(st).lower():
        pass  # 1X2 is settled on regular time; ESPN score = after ET for cups, accept as given
    side = p.get("side")
    if side is None:  # older picks without side: derive from market text
        side = "d" if p["mk"].startswith("Равен") else ("h" if p["mk"].endswith("(1)") else "a" if p["mk"].endswith("(2)") else None)
    if side is None:
        return None
    win = (h > a) if side == "h" else (a > h) if side == "a" else (h == a)
    return ("w" if win else "l"), f"{h}:{a}"


def n2(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "0"
    return str(int(x)) if x == int(x) else repr(x)


def chain(prev, e):
    s = "|".join([prev, e["id"], e["date"], e.get("ko") or "", e.get("sport") or "", e.get("t") or "", e.get("mk") or "",
                  n2(e.get("o")), n2(e.get("minO")), "1" if e.get("lean") else "0", e.get("gen") or "", e.get("rec") or ""])
    return hashlib.sha256(s.encode()).hexdigest()


def read_block(html, name):
    m = re.search(r"const %s=/\*%s\*/(.*?);\n" % (name, name), html)
    return json.loads(m.group(1)), m


def write_block(html, name, value):
    _, m = read_block(html, name)
    js = json.dumps(value, ensure_ascii=False).replace("</", "<\\/")
    return html[:m.start(1)] + js + html[m.end(1):]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--settle-only", action="store_true", help="night run: only settle results, never add picks")
    ap.add_argument("--backup", action="store_true",
                    help="reserve run: do nothing if today's picks are already on the site")
    a = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    day = dt.date.fromisoformat(a.date) if a.date else now.astimezone(SOFIA).date()
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    html = open(INDEX, encoding="utf-8").read()
    data, _ = read_block(html, "DATA")
    ledger, _ = read_block(html, "LEDGER")
    if a.backup and any(d["date"] == day.isoformat() and d.get("picks") for d in data):
        print(f"{day.isoformat()}: picks already published, backup run does nothing")
        return

    # 1) settle earlier picks
    settled = 0
    for d in data[:10]:
        for p in d.get("picks") or []:
            r = settle(p)
            if r:
                p["res"], p["score"] = r
                p["pl"] = round(p["o"] - 1, 2) if r[0] == "w" else (-1 if r[0] == "l" else 0)
                ledger.setdefault("r", {})[p["id"]] = {"r": p["res"], "s": p["score"], "pl": p["pl"]}
                settled += 1

    # 2) new picks (once per day; existing locked picks are never changed)
    ds = day.isoformat()
    today = next((d for d in data if d["date"] == ds), None)
    new = []
    earlier = {p.get("eid") for d in data if d["date"] != ds for p in d.get("picks") or []}
    if a.settle_only:
        print(f"{ds}: settle-only run")
    elif today is None or not today.get("picks"):
        cands, scanned = candidates(day)
        cands = [c for c in cands if c["eid"] not in earlier]  # a game is picked only once
        new = choose(cands)
        new += tennis_picks(ds, new, earlier)
        new.sort(key=lambda p: p["ko"])
        for i, p in enumerate(new, 1):
            p["id"] = f"{ds}-{i}"
        entry = {"date": ds, "generated": stamp, "scanned": scanned, "picks": new}
        if today is None:
            data.insert(0, entry)
        else:
            today.update(entry)
        data.sort(key=lambda d: d["date"], reverse=True)
        known = {e["id"] for e in ledger["e"]}
        prev = ledger.get("head") or "0" * 64
        for p in new:
            if p["id"] in known:
                continue
            e = {"id": p["id"], "date": ds, "ko": p["ko"], "sport": p["sport"], "league": p["league"], "t": p["t"],
                 "mk": p["mk"], "o": p["o"], "minO": p["minO"], "lean": p["lean"], "p": p["p"], "gen": stamp, "rec": stamp}
            e["h"] = prev = chain(prev, e)
            ledger["e"].append(e)
        ledger["head"] = prev
        print(f"{ds}: scanned {scanned} games, {len(new)} picks")
    else:
        have = today["picks"]
        need = any(sum(1 for p in have if p.get("lean") and p.get("sport") == sp) < LEAN_PER_SPORT for sp in ("f", "n", "t"))
        add = []
        if need:  # top up likely picks (new entries only; locked ones stay as they are)
            cands, scanned = candidates(day)
            cands = [c for c in cands if c["eid"] not in earlier]
            add = [p for p in choose(cands, have) if p["lean"]]
            add += [p for p in tennis_picks(ds, have + add, earlier) if p["lean"]]
        if add:
            k = max(int(p["id"].rsplit("-", 1)[1]) for p in have)
            prev = ledger.get("head") or "0" * 64
            for p in add:
                k += 1; p["id"] = f"{ds}-{k}"
                e = {"id": p["id"], "date": ds, "ko": p["ko"], "sport": p["sport"], "league": p["league"], "t": p["t"],
                     "mk": p["mk"], "o": p["o"], "minO": p["minO"], "lean": p["lean"], "p": p["p"], "gen": stamp, "rec": stamp}
                e["h"] = prev = chain(prev, e)
                ledger["e"].append(e)
            ledger["head"] = prev
            have.extend(add); have.sort(key=lambda p: p["ko"]); new = add
            print(f"{ds}: added {len(add)} likely picks")
        else:
            print(f"{ds}: picks already locked, only settling")
    ledger["updated"] = stamp
    print(f"settled {settled}")
    for p in new:
        print(f"  {p['ko']}  {p['t']}  {p['mk']}  @{p['o']}  p={p['p']} ev={p['ev']} {'lean' if p['lean'] else 'VALUE'}")

    if a.dry:
        return
    html = write_block(html, "DATA", data)
    html = write_block(html, "LEDGER", ledger)
    open(INDEX, "w", encoding="utf-8").write(html)


if __name__ == "__main__":
    main()
