"""Tennis (ATP/WTA singles) for dramchevgoals.github.io, sport code "t".

ESPN gives schedules, rankings and results but no odds. With the repository secret
ODDS_API_KEY (the-odds-api.com, free plan) real prices are used and value picks are
possible; without it, picks are "most likely" by ranking only, with minO = the lowest
odds worth taking. Ported from the project's earlier app/tennis.py.
"""
import datetime as dt, json, math, os, re, ssl, sys, urllib.parse, urllib.request
from difflib import SequenceMatcher

ESPN = "https://site.api.espn.com/apis"
UA = {"User-Agent": "Mozilla/5.0 (compatible; dg-picks/1.0)"}


def get(path):
    try:
        with urllib.request.urlopen(urllib.request.Request(ESPN + path, headers=UA), timeout=25) as r:
            return json.load(r)
    except Exception as e:
        print("WARN", path, e, file=sys.stderr)
        return None


class OA:  # minimal the-odds-api client
    KEY = os.environ.get("ODDS_API_KEY", "").strip()
    BASE = "https://api.the-odds-api.com/v4"
    SKIP_BOOKS = ("betfair_ex", "matchbook", "smarkets")
    remaining = None

    @classmethod
    def _get(cls, path, **params):
        params["apiKey"] = cls.KEY
        url = f"{cls.BASE}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as r:
                cls.remaining = r.headers.get("x-requests-remaining", cls.remaining)
                return json.load(r)
        except Exception as e:
            print("WARN odds-api", path, getattr(e, "code", type(e).__name__), file=sys.stderr)
            return None

    @staticmethod
    def _norm(s):
        s = (s or "").lower().replace("&", "and")
        return re.sub(r"[^a-z0-9]", "", s)

    @classmethod
    def _sim(cls, a, b):
        a, b = cls._norm(a), cls._norm(b)
        if not a or not b:
            return 0
        if a in b or b in a:
            return 1
        return SequenceMatcher(None, a, b).ratio()

    @staticmethod
    def _devig(prices):
        inv = [1 / p for p in prices if p and p > 1]
        if len(inv) != len(prices):
            return None
        s = sum(inv)
        return [i / s for i in inv]

TOURS = (("atp", "ATP"), ("wta", "WTA"))
MIN_P, MAX_PICKS = 0.60, 8
MIN_P_VALUE, MIN_EV = 0.55, 0.04  # value picks when real odds exist (same as picks.py)
from zoneinfo import ZoneInfo
SOFIA = ZoneInfo("Europe/Sofia")

def _rankings(tour):
    d = get(f"/site/v2/sports/tennis/{tour}/rankings") or {}
    out = {}
    for r in (d.get("rankings") or [{}])[0].get("ranks", []):
        a = r.get("athlete") or {}
        if a.get("id"):
            out[str(a["id"])] = (r.get("current"), float(r.get("points") or 0))
    return out

def _p(pa, pb):
    raw = pa / (pa + pb)
    return min(0.88, 0.5 + (raw - 0.5) * 0.85)

def _pct(x):
    return f"{round(x * 100)}%"

def _odds_book():
    """Real tennis prices from the-odds-api (only when ODDS_API_KEY is valid). Listing sports is
    free; each active ATP/WTA tournament costs 1 credit (regions=eu, h2h). Returns a list of
    (name_a, name_b, {name: best_price}, {name: no-vig prob}, best_book)."""
    if not OA.KEY:
        return []
    sports = OA._get("/sports") or []
    out = []
    for sp in sports:
        k = sp.get("key", "")
        if not (k.startswith("tennis_atp") or k.startswith("tennis_wta")) or not sp.get("active"):
            continue
        for e in OA._get(f"/sports/{k}/odds", regions="eu", markets="h2h", oddsFormat="decimal") or []:
            best, bookof, pin, allp = {}, {}, None, {}
            for b in e.get("bookmakers", []):
                if b.get("key") in OA.SKIP_BOOKS:
                    continue
                for m in b.get("markets", []):
                    if m.get("key") != "h2h":
                        continue
                    pr = {o["name"]: o["price"] for o in m.get("outcomes", [])}
                    if len(pr) != 2:
                        continue
                    if b.get("key") == "pinnacle":
                        pin = pr
                    for n, v in pr.items():
                        allp.setdefault(n, []).append(v)
                        if v > best.get(n, 0):
                            best[n], bookof[n] = v, b.get("title", b.get("key"))
            if len(best) != 2:
                continue
            names = list(best)
            if pin:
                fair = OA._devig([pin[n] for n in names])
            else:
                fair = OA._devig([sum(allp[n]) / len(allp[n]) for n in names])
            if fair:
                out.append((names[0], names[1], best, dict(zip(names, fair)), bookof, bool(pin)))
    return out

def _match_odds(book, a, b):
    for x in book:
        n0, n1 = x[0], x[1]
        if OA._sim(a, n0) >= 0.8 and OA._sim(b, n1) >= 0.8:
            return x, (n0, n1)
        if OA._sim(a, n1) >= 0.8 and OA._sim(b, n0) >= 0.8:
            return x, (n1, n0)
    return None

def candidates(date, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    try:
        book = _odds_book()
    except Exception:
        book = []
    for tour, label in TOURS:
        rk = _rankings(tour)
        if not rk:
            continue
        sb = get(f"/site/v2/sports/tennis/{tour}/scoreboard") or {}
        for ev in sb.get("events", []):
            evn, evid = ev.get("name", ""), ev.get("id")
            for g in ev.get("groupings", []):
                if "Singles" not in ((g.get("grouping") or {}).get("displayName") or ""):
                    continue
                for c in g.get("competitions", []):
                    if (c.get("status") or {}).get("type", {}).get("state") != "pre":
                        continue
                    try:
                        ko = dt.datetime.fromisoformat(c["date"].replace("Z", "+00:00"))
                    except Exception:
                        continue
                    if ko.astimezone(SOFIA).date().isoformat() != date or ko < now + dt.timedelta(minutes=30):
                        continue
                    cs = c.get("competitors") or []
                    if len(cs) != 2 or not all((x.get("athlete") or {}).get("displayName") for x in cs):
                        continue
                    r = [rk.get(str(x.get("id"))) for x in cs]
                    if not all(r) or any(x["athlete"]["displayName"].upper() == "TBD" for x in cs):
                        continue  # both players must be in the top 150 (an unranked name can be an injured star)
                    pts = [x[1] for x in r]
                    names = [x["athlete"]["displayName"] for x in cs]
                    p0 = _p(pts[0], pts[1])
                    rtxt = lambda i: f"№{r[i][0]} ({int(r[i][1])} т.)"
                    rnd = (c.get("round") or {}).get("displayName") or ""
                    mo = _match_odds(book, names[0], names[1]) if book else None
                    if mo:  # real prices: blend market (60%) with the ranking model (40%), like other sports
                        x, (k0, k1) = mo
                        pm0 = x[3][k0]
                        if abs(pm0 - p0) > 0.15:
                            continue  # model and market disagree too much: the ranking misses something
                        pb0 = 0.6 * pm0 + 0.4 * p0
                        sides = []
                        for i, k, pb, pm, pmod in ((0, k0, pb0, pm0, p0), (1, k1, 1 - pb0, 1 - pm0, 1 - p0)):
                            o = x[2][k]
                            sides.append((pb * o - 1, i, k, pb, pm, pmod, o))
                        evv, fav, k, p, pm, pmod, o = max(sides, key=lambda t: (t[3] >= MIN_P_VALUE and t[0] >= MIN_EV, t[3]))
                        value = p >= MIN_P_VALUE and evv >= MIN_EV and 1.30 <= o <= 3.20
                        if not value and p < MIN_P:
                            continue
                        if not value and evv < -0.05:
                            continue  # heavy margin on the favourite: not worth it
                        dog = 1 - fav
                        kelly = max(0.0, evv / (o - 1))
                        out.append({
                            "sport": "t", "league": f"{label} · {evn}",
                            "t": f"{names[0]} – {names[1]}", "ko": c["date"], "eid": str(c["id"]), "tour": tour, "tev": str(evid),
                            "mk": f"Победа {names[fav]}", "o": round(o, 2), "p": round(p, 3), "pm": round(pm, 3), "pmod": round(pmod, 3),
                            "ev": round(evv, 3), "minO": round(math.ceil(100 * 1.01 / p) / 100, 2),
                            "stakePct": round(min(2.0, max(0.5, kelly * 25)) * 2) / 2 if value else 0.5,
                            "lean": not value, "book": x[4].get(k, ""), "books": {x[4].get(k, ""): round(o, 2)}, "sharp": x[5], "st": {},
                            "why": ([] if value else ["Най-вероятният изход тук, но без доказана стойност: залагай малко или пропусни"]) + [
                                f"Нашата оценка {_pct(p)} срещу {_pct(pm)} в коефициента (ранглистата сама: {_pct(pmod)})",
                                f"Най-добър коефициент: {x[4].get(k, '')} {str(round(o, 2)).replace('.', ',')}" + (" (Pinnacle без марж за шанса)" if x[5] else ""),
                                f"{names[fav]}: {rtxt(fav)}; {names[dog]}: {rtxt(dog)}"] + ([f"Кръг: {rnd}"] if rnd else []),
                        })
                        continue
                    fav = 0 if p0 >= 0.5 else 1
                    p = p0 if fav == 0 else 1 - p0
                    if p < MIN_P:
                        continue
                    dog = 1 - fav
                    fair = 1 / p
                    minO = round(math.ceil(100 * 1.03 * fair) / 100, 2)
                    out.append({
                        "sport": "t", "league": f"{label} · {evn}", "t": f"{names[0]} – {names[1]}",
                        "ko": c["date"], "eid": str(c["id"]), "tour": tour, "tev": str(evid),
                        "mk": f"Победа {names[fav]}", "o": minO, "p": round(p, 3), "pm": None, "pmod": round(p, 3),
                        "ev": 0.0, "minO": minO, "stakePct": 0.5, "lean": True, "noodds": True,
                        "why": ["Най-вероятният изход по ранглистата. За тенис няма коефициенти в данните: "
                                f"залагай само при коефициент поне {str(minO).replace('.', ',')}",
                                f"{names[fav]}: {rtxt(fav)}; {names[dog]}: {rtxt(dog)}",
                                f"Шанс по точките в ранглистата: {_pct(p)}"] + ([f"Кръг: {rnd}"] if rnd else []),
                        "book": "", "books": {}, "sharp": False, "st": {},
                    })
    out.sort(key=lambda x: (x["lean"], -x["p"]))
    return out[:MAX_PICKS]

def result(pick):
    """Find a tennis match by id on its tour scoreboard (by start date)."""
    tour = pick.get("tour") or "atp"
    ymd = (pick.get("ko") or "")[:10].replace("-", "")
    for q in (f"?dates={ymd}", ""):
        sb = get(f"/site/v2/sports/tennis/{tour}/scoreboard{q}") or {}
        for ev in sb.get("events", []):
            for g in ev.get("groupings", []):
                for c in g.get("competitions", []):
                    if str(c.get("id")) != str(pick.get("eid")):
                        continue
                    st = (c.get("status") or {}).get("type") or {}
                    cs = c.get("competitors") or []
                    win = next((x for x in cs if x.get("winner")), None)
                    name = st.get("name", "")
                    sets = []
                    if len(cs) == 2:
                        for a, b in zip(cs[0].get("linescores") or [], cs[1].get("linescores") or []):
                            sets.append(f"{int(a.get('value', 0))}-{int(b.get('value', 0))}")
                    return {"completed": bool(st.get("completed")), "status": name,
                            "void": any(k in name.upper() for k in ("RETIRED", "WALKOVER", "CANCELED", "POSTPONED", "ABANDONED")),
                            "winner": ((win or {}).get("athlete") or {}).get("displayName"),
                            "score": " ".join(sets)}
    return None

def grade(pick, r):
    if not r or not r["completed"]:
        return None
    if r["void"]:
        return "p"  # retirement / walkover: most books void the match bet before it is complete
    m = re.fullmatch(r"Победа (.+)", pick["mk"])
    if not m or not r["winner"]:
        return None
    return "w" if m.group(1).strip().lower() == r["winner"].strip().lower() else "l"

