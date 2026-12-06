#!/usr/bin/env python3
"""Telegram bot @DramchevGoalsbot: sends the site's daily picks and results to subscribers.

Runs from GitHub Actions (.github/workflows/telegram-bot.yml) every 30 minutes and right
after the daily picks job. Each run:
  1. reads new messages to the bot: /start subscribes (and gets today's picks at once),
     /stop unsubscribes, anything else gets a short help text;
  2. once a day (from 06:00 Sofia) sends today's picks from index.html to every subscriber
     and to the public channel (TG_CHANNEL, if set and the bot is admin there);
  3. sends results of settled picks (only between 07:00 and 23:00 Sofia, so nobody is woken up).

Secrets / settings (environment):
  TG_TOKEN    bot token from @BotFather (GitHub secret). Without it the script does nothing.
  TG_CHANNEL  optional channel, e.g. @dramchevgoals (GitHub variable or secret).

State (subscriber chat ids, what was already sent) is kept encrypted with a key derived from
the token, so the public repository never shows who subscribed. Logs only print counts.

Usage: python3 scripts/telegram_bot.py --state FILE [--dry]
"""
import argparse, base64, datetime as dt, hashlib, html, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

SOFIA = ZoneInfo("Europe/Sofia")
ROOT = __file__.rsplit("/scripts/", 1)[0]
INDEX = ROOT + "/index.html"
SITE = "https://dramchevgoals.github.io/"
ICON = {"f": "⚽", "n": "🏀", "t": "🎾"}
DRY = False


# ---------- Telegram ----------

def api(token, method, **params):
    if DRY and method not in ("getUpdates", "getMe", "getWebhookInfo"):
        print(f"[dry] {method} {params.get('chat_id', '')}\n{params.get('text', '')}\n")
        return {"ok": True}
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", urllib.parse.urlencode(params).encode())
    for i in range(3):
        try:
            return json.load(urllib.request.urlopen(req, timeout=40))
        except urllib.error.HTTPError as e:
            try:
                r = json.load(e)
            except Exception:
                r = {"ok": False, "error_code": e.code}
            if e.code == 429:
                time.sleep(int((r.get("parameters") or {}).get("retry_after", 3)) + 1)
                continue
            return r
        except Exception as e:
            if i == 2:
                return {"ok": False, "error_code": 0, "description": str(e)}
            time.sleep(3)
    return {"ok": False, "error_code": 429}


def send(token, chat, text):
    return api(token, "sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview="true")


# ---------- encrypted state ----------

def fernet(token):
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("dg-tg-state|" + token).encode()).digest()))


def load_state(path, token):
    fresh = {"subs": {}, "offset": 0, "picks_sent": "", "ann": [], "channel_sent": ""}
    if not os.path.exists(path):
        return fresh, True
    try:
        return {**fresh, **json.loads(fernet(token).decrypt(open(path, "rb").read()))}, False
    except Exception:
        print("State could not be read (new token?): starting with an empty subscriber list")
        return fresh, True


def save_state(path, token, st):
    open(path, "wb").write(fernet(token).encrypt(json.dumps(st, ensure_ascii=False, sort_keys=True).encode()))


# ---------- site data ----------

def read_data():
    h = open(INDEX, encoding="utf-8").read()
    m = re.search(r"const DATA=/\*DATA\*/(.*?);\n", h)
    return json.loads(m.group(1))


def num(x):
    return f"{x:.2f}".replace(".", ",")


def ko_sofia(ko):
    return dt.datetime.strptime(ko[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).astimezone(SOFIA)


def line(p, day):
    t = ko_sofia(p["ko"]) if p.get("ko") else None
    when = (t.strftime("%H:%M") + (t.strftime(" (%d.%m)") if t.date() != day else "")) if t else ""
    odds = f"@ {num(p['o'])}" if p.get("o") else ""
    return (f"{ICON.get(p.get('sport'), '•')} <b>{html.escape(p.get('t', ''))}</b>\n"
            f"     🕖 {when} · {html.escape(p.get('mk', ''))} {odds}".rstrip())


def picks_msg(data, day, now, footer_stop=True):
    d = next((x for x in data if x["date"] == day.isoformat()), None)
    picks = [p for p in (d or {}).get("picks") or [] if p.get("ko") and ko_sofia(p["ko"]) > now]
    if not picks:
        return None
    strict = [p for p in picks if not p.get("lean")]
    lean = [p for p in picks if p.get("lean")]
    m = max(strict or lean, key=lambda p: p.get("p") or 0)
    out = [f"⚽🏀 <b>Dramchev Goals · Прогнози за {day.strftime('%d.%m')}</b>", "",
           "🔥 <b>МАЧ НА ДЕНЯ</b>", line(m, day) + f" · шанс {round((m.get('p') or 0) * 100)}%", ""]
    strict = [p for p in strict if p is not m]
    lean = [p for p in lean if p is not m]
    out.append("💎 <b>Залози със стойност</b>")
    if strict:
        out += [line(p, day) for p in strict]
    else:
        out.append("Само мачът на деня." if not m.get("lean") else "Днес няма залог със стойност. По-добре без залог, отколкото слаб залог.")
    safe = [p for p in lean if p.get("safe")]
    rest = [p for p in lean if not p.get("safe")]
    if safe:
        out += ["", "🛡️ <b>Най-сигурни (шанс 70%+)</b>"] + [line(p, day) for p in safe]
    if rest:
        out += ["", "🎯 <b>Най-вероятни за деня</b>"] + [line(p, day) for p in rest]
    out += ["", f"👉 <a href=\"{SITE}\">Всички детайли и шансове</a>",
            "<i>18+. Никоя прогноза не е сигурна. Залагай отговорно.</i>"]
    out.append("<i>Спиране на известията: /stop</i>" if footer_stop else "🤖 Прогнозите лично всяка сутрин: @DramchevGoalsbot")
    return "\n".join(out)


def settled(data, since):
    return [p for d in data if d["date"] >= since for p in d.get("picks") or [] if p.get("res") in ("w", "l", "p")]


def results_msg(ps):
    ps = sorted(ps, key=lambda p: p.get("ko") or "")
    w = sum(p["res"] == "w" for p in ps)
    l = sum(p["res"] == "l" for p in ps)
    pl = sum(p.get("pl") or 0 for p in ps)
    out = ["📊 <b>Dramchev Goals · Резултати</b>", ""]
    for p in ps:
        mark = {"w": "✅", "l": "❌", "p": "⏸️"}[p["res"]]
        out.append(f"{mark} {html.escape(p.get('t', ''))} <b>{html.escape(p.get('score') or '')}</b>\n"
                   f"     {html.escape(p.get('mk', ''))} @ {num(p['o'])}")
    out += ["", f"Познати {w} от {w + l} · баланс {'+' if pl >= 0 else ''}{num(pl)} единици (при 1 единица на залог)",
            f"👉 <a href=\"{SITE}\">Целият архив</a>"]
    return "\n".join(out)


# ---------- main ----------

WELCOME = ("✅ Записан си! Всяка сутрин тук ще получаваш прогнозите на Dramchev Goals, "
           "а след мачовете и резултатите. За спиране: /stop")
HELP = "Команди: /start за прогнозите всяка сутрин, /stop за спиране."


def main():
    global DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    DRY = a.dry
    token = os.environ.get("TG_TOKEN", "").strip()
    if not token:
        print("TG_TOKEN is not set: Telegram is off (add the secret to switch it on)")
        return
    channel = os.environ.get("TG_CHANNEL", "").strip()
    me = api(token, "getMe")
    if not me.get("ok"):
        print(f"Bad token or Telegram unreachable: {me.get('error_code')} {me.get('description', '')}")
        sys.exit(1)
    st, first = load_state(a.state, token)
    before = json.dumps(st, sort_keys=True)
    now = dt.datetime.now(SOFIA)
    day = now.date()
    data = read_data()
    if first:  # never replay old results on the first run
        st["ann"] = [p["id"] for p in settled(data, "0000")]

    # 1) new messages
    r = api(token, "getUpdates", offset=st["offset"], timeout=0, allowed_updates=json.dumps(["message", "my_chat_member"]))
    if not r.get("ok") and r.get("error_code") == 409:  # an old webhook is set: switch to polling
        api(token, "deleteWebhook")
        r = api(token, "getUpdates", offset=st["offset"], timeout=0)
    joined = left = 0
    for u in r.get("result") or []:
        st["offset"] = u["update_id"] + 1
        mc = u.get("my_chat_member") or {}
        if (mc.get("chat") or {}).get("type") == "channel" and not channel:
            if (mc.get("new_chat_member") or {}).get("status") == "administrator" and mc["chat"].get("username"):
                st["channel"] = "@" + mc["chat"]["username"]
            continue
        if mc and (mc.get("chat") or {}).get("type") == "private" and (mc.get("new_chat_member") or {}).get("status") == "kicked":
            if st["subs"].pop(str(mc["chat"]["id"]), None):
                left += 1
            continue
        m = u.get("message") or {}
        ch, text = m.get("chat") or {}, (m.get("text") or "").strip()
        if ch.get("type") != "private":
            continue
        cid = str(ch["id"])
        cmd = text.split()[0].split("@")[0].lower() if text else ""
        if cmd == "/stop":
            if st["subs"].pop(cid, None):
                left += 1
            api(token, "sendMessage", chat_id=cid, text="Спряхме известията. Ако искаш пак: /start")
        elif cmd == "/start" or (cid not in st["subs"] and cmd != "/stop"):
            if cid not in st["subs"]:
                st["subs"][cid] = {"name": ch.get("first_name") or ch.get("username") or "", "since": int(time.time())}
                joined += 1
            api(token, "sendMessage", chat_id=cid, text=WELCOME)
            msg = picks_msg(data, day, now)
            if msg and now.hour >= 6:
                send(token, cid, msg)
        else:
            api(token, "sendMessage", chat_id=cid, text=HELP)
    print(f"subscribers: {len(st['subs'])} (+{joined} / -{left})")

    def broadcast(text):
        sent, gone = 0, []
        for cid in list(st["subs"]):
            res = send(token, cid, text)
            if res.get("ok"):
                sent += 1
            elif res.get("error_code") in (400, 403):  # blocked the bot / chat gone
                gone.append(cid)
            time.sleep(0.05)
        for cid in gone:
            st["subs"].pop(cid, None)
        return sent, len(gone)

    ch_target = channel or st.get("channel")

    # 2) results (daytime only), recent days only
    if 7 <= now.hour < 23:
        since = (day - dt.timedelta(days=3)).isoformat()
        new = [p for p in settled(data, since) if p["id"] not in st["ann"]]
        if new:
            text = results_msg(new)
            print("results: sent %d, removed %d" % broadcast(text))
            if ch_target:
                ok = send(token, ch_target, text).get("ok")
                print("channel results:", "ok" if ok else "failed")
            st["ann"] = (st["ann"] + [p["id"] for p in new])[-500:]

    # 3) today's picks, once a day from 06:00
    if now.hour >= 6 and st["picks_sent"] != day.isoformat():
        msg = picks_msg(data, day, now)
        if msg:
            print("picks: sent %d, removed %d" % broadcast(msg))
            if ch_target and st.get("channel_sent") != day.isoformat():
                ok = send(token, ch_target, picks_msg(data, day, now, footer_stop=False)).get("ok")
                print("channel picks:", "ok" if ok else "failed (is the bot admin of the channel?)")
                st["channel_sent"] = day.isoformat()
            st["picks_sent"] = day.isoformat()

    if DRY:
        print("[dry] state not saved")
    elif json.dumps(st, sort_keys=True) != before:
        save_state(a.state, token, st)
        print("state saved")


if __name__ == "__main__":
    main()
