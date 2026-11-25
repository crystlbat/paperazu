"""Standing tasks: anything you ask the character to keep an eye on ("tell me when NVDA goes above 200", "let me know if the Steam
Deck OLED is back in stock on steampowered.com"). No command and no fixed phrasing: a cheap look for the shape of such a request,
then one model call turns your words into a task (what to check, when to tell you, where to look, how often). The server clock
checks it; each check reads its source as text (an exact price feed, a page, or a web search) and one model call judges it as JSON
(met, value, evidence). When it is met the character tells you in its own voice: a line in the chat and, with Discord set up, a DM
at once. Tasks are sheet rows ("Task"), so they survive a restart; a task that fired is done. You manage them in words too."""
import html
import json
import re
import time
import urllib.parse
import urllib.request
from typing import Any

from shared import db, llm, settings

TITLE = "Task"
BELL = "🔔 "  # its line when a task fires: sent as a DM when made, so the outbox leaves it alone
CHART = "📈 "  # a report's update: the same
SENT = (BELL, CHART)
MIN_EVERY, MAX_EVERY = 2, 24 * 60  # minutes
SHAPE = re.compile(r"\b(?:tell|let|alert|notify|ping|text|message|warn|remind)\b[^.?!]{0,30}\bme\b[^.?!]{0,20}\b(?:when|if|once|as soon as|whenever|the moment)\b"
                   r"|\b(?:keep|stay)\s+(?:an\s+eye|checking|watching|track)|\b(?:watch|monitor|track)\b.{0,80}\b(?:when|if|until|once)\b"
                   r"|\bevery\s+(?:\d+\s*)?(?:min|minute|minutes|hour|hours|day)\b|\bkeep\s+me\s+(?:posted|updated|informed)\b|\b(?:regular|hourly|daily)\s+updates?\b", re.I)
WHAT = re.compile(r"\bwhat\b.{0,20}\b(?:are you|you're|you are)\b.{0,15}\b(?:watching|tracking|monitoring|keeping an eye on|checking)\b"
                  r"|\b(?:my|your|the)\s+(?:standing\s+)?(?:tasks|watches|alerts)\b", re.I)
STOP = re.compile(r"\b(?:stop|quit|cancel|forget|drop|no longer|don't|do not)\b.{0,25}\b(?:watching|tracking|monitoring|checking|alerts?|watch|task)\b", re.I)
SCHEMA = {"type": "object", "properties": {
    "standing": {"type": "boolean"}, "kind": {"type": "string", "enum": ["alert", "report"]},
    "goal": {"type": "string"}, "condition": {"type": "string"},
    "source": {"type": "string", "enum": ["price", "page", "search"]},
    "symbol": {"type": "string"}, "url": {"type": "string"}, "query": {"type": "string"},
    "every_minutes": {"type": "integer"}, "reply": {"type": "string"}},
    "required": ["standing", "kind", "goal", "condition", "source", "symbol", "url", "query", "every_minutes", "reply"]}
JUDGE = {"type": "object", "properties": {"met": {"type": "boolean"}, "value": {"type": "string"}, "evidence": {"type": "string"}},
         "required": ["met", "value", "evidence"]}
LINE = re.compile(r"\b(above|over|past|beyond|more than|higher than|exceeds?|at least|below|under|less than|lower than|at most)\s*\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(k\b)?", re.I)


def _model(system: str, user: str, schema: dict[str, Any], max_tokens: int = 300) -> dict[str, Any]:
    out = llm.chat(settings.get_all(), [{"role": "system", "content": system}, {"role": "user", "content": user}], max_tokens=max_tokens, temperature=0,
                   response_format={"type": "json_schema", "json_schema": {"name": "out", "schema": schema}})
    m = re.search(r"\{.*\}", out or "", re.S)
    return json.loads(m[0]) if m else {}


def _persona() -> tuple[str, str]:
    from harness_char import char  # here: char imports this module
    p = char.get_profile()
    return p["name"], p["persona"]


# ---- reading a source as text ----
def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(3_000_000).decode("utf-8", "replace")


def quote(symbol: str) -> dict[str, Any]:
    """An exact price: {symbol, name, price, currency} from Yahoo Finance's chart feed (stocks, funds, crypto as BTC-USD, futures)."""
    m = json.loads(_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=1m&range=1d"))["chart"]["result"][0]["meta"]
    return {"symbol": m["symbol"], "name": m.get("longName") or m.get("shortName") or m["symbol"], "price": float(m["regularMarketPrice"]), "currency": m.get("currency") or ""}


def page_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", page)
    return " ".join(html.unescape(re.sub(r"(?s)<[^>]+>", " ", page)).split())


def _focus(text: str, about: str, n: int = 6000) -> str:
    """The parts of a long page near the words the task is about, so a small model reads what matters."""
    if len(text) <= n:
        return text
    words = [w for w in re.findall(r"[a-z0-9]{3,}", about.lower()) if w not in ("when", "tell", "the", "and", "for", "than", "goes")]
    hits = sorted({m.start() for w in words for m in re.finditer(re.escape(w), text.lower())})[:40]
    if not hits:
        return text[:n]
    parts, end = [], -1
    for h in hits:
        a, b = max(0, h - 250), h + 350
        if a > end:
            parts.append(text[a:b])
        end = b
    return " … ".join(parts)[:n]


def read(task: dict[str, Any]) -> tuple[str, float | None]:
    """What its source says now, as text for the judge, and the exact number when the source is a price."""
    if task["source"] == "price":
        q = quote(task["symbol"])
        task["name"], task["currency"] = q["name"], q["currency"]
        return f"{q['name']} ({q['symbol']}): {q['price']:,.2f} {q['currency']} right now.", q["price"]
    if task["source"] == "page" and task.get("url"):
        return _focus(page_text(_get(task["url"])), task["goal"] + " " + task["condition"]), None
    from shared import websearch
    found = websearch.search(settings.get_all(), task.get("query") or task["goal"])
    return "\n".join(f"- {r['title']}: {r.get('snippet', '')} ({r['url']})" for r in found.get("results", [])[:8]) or found.get("note", ""), None


def _numeric(condition: str, number: float | None) -> bool | None:
    """A condition with a number in it, on a source that is a number: decided in code, where a small model slips."""
    if number is None or not (m := LINE.search(condition)):
        return None
    v = float(m[2].replace(",", "")) * (1000 if m[3] else 1)
    up = m[1].lower() in ("above", "over", "past", "beyond", "more than", "higher than", "exceed", "exceeds", "at least")
    return (number >= v if m[1].lower() == "at least" else number > v) if up else (number <= v if m[1].lower() == "at most" else number < v)


def judge(task: dict[str, Any], text: str, number: float | None = None) -> dict[str, Any]:
    exact = _numeric(task["condition"], number)
    if exact is not None:
        return {"met": exact, "value": f"{number:,.2f} {task.get('currency', '')}".strip(), "evidence": text[:200]}
    out = _model("You check one condition against what a web source says now. Judge only from the text given; if it doesn't say, met is false. "
                 "value: the current value or state in a few words. evidence: the exact words from the text that show it, quoted.",
                 f"Goal: {task['goal']}\nCondition to tell them: {task['condition']}\n\nThe source says:\n{text[:7000]}", JUDGE, 200)
    return {"met": bool(out.get("met")), "value": str(out.get("value", ""))[:200], "evidence": str(out.get("evidence", ""))[:300]}


# ---- understanding a request ----
def understand(text: str) -> dict[str, Any] | None:
    """Your words as a task, or None when they aren't asking for one (a question about watching, say)."""
    name, persona = _persona()
    out = _model(f"{persona}\n\nYou are {name}. The person may be asking you to keep checking something on the web and tell them when something happens. "
                 "Turn it into JSON. standing: true only if they want you to keep checking over time and tell them later. kind: \"alert\" to tell them once when "
                 "something happens, \"report\" to tell them how it is going regularly (every few minutes, keep me posted). goal: what to watch, in a few words. "
                 "condition: for an alert, exactly when to tell them, in their words; for a report, what they want to hear (like: the status and the trend). source: \"price\" for the price of a stock, fund, index or crypto (symbol: its Yahoo Finance "
                 "ticker, like NVDA, AAPL, BTC-USD, ETH-USD, ^GSPC); \"page\" when they name a web page or site to look at (url: its full address); else "
                 "\"search\" (query: what to search the web for to see it). every_minutes: how often to look, from 2 to 1440: the interval they asked for, if they "
                 "said one; else about 5 for prices, 60 for stock or availability, 360 for news. reply: one or two sentences in your own voice saying what you will watch and when you will tell them.",
                 text, SCHEMA)
    kind = "report" if out.get("kind") == "report" else "alert"
    if not out.get("standing") or not out.get("goal") or (kind == "alert" and not out.get("condition")):
        return None
    if m := re.search(r"\bevery\s+(\d+)\s*(min|minute|minutes|hour|hours)\b", text, re.I):  # an interval said in numbers is taken as said
        out["every_minutes"] = int(m[1]) * (60 if m[2].lower().startswith("hour") else 1)
    src = out.get("source") if out.get("source") in ("price", "page", "search") else "search"
    if src == "page" and not re.match(r"https?://", out.get("url", "")):
        src = "page" if (u := re.search(r"https?://\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|co|uk|de|gov|edu)\b\S*", text)) else "search"
        out["url"] = (u[0] if u[0].startswith("http") else f"https://{u[0]}") if u else ""
    if src == "price" and not out.get("symbol"):
        src = "search"
    return {"kind": kind, "goal": out["goal"][:200], "condition": (out.get("condition") or "the status and the trend")[:200], "source": src, "symbol": out.get("symbol", "").upper()[:20],
            "url": out.get("url", "")[:500], "query": (out.get("query") or out["goal"])[:200],
            "every": max(MIN_EVERY, min(5 if src == "price" else MAX_EVERY, int(out.get("every_minutes") or 30))),  # a price moves by the minute
            "reply": out.get("reply", "")[:400], "said": text[:400]}


# ---- the tasks ----
def tasks(active: bool = True) -> list[dict[str, Any]]:
    con = db.connect()
    rows = con.execute("SELECT id, content FROM char_memories WHERE source = 'sheet' AND title = ? ORDER BY id", (TITLE,)).fetchall()
    con.close()
    out = [{"id": r["id"], **json.loads(r["content"])} for r in rows]
    return [t for t in out if not t.get("done")] if active else out


def _save(t: dict[str, Any]) -> None:
    con = db.connect()
    with con:
        con.execute("UPDATE char_memories SET content = ? WHERE id = ?", (json.dumps({k: v for k, v in t.items() if k != "id"}), t["id"]))
    con.close()


def add(t: dict[str, Any]) -> dict[str, Any]:
    """Save a task and look once now: it says where things stand, and it waits for a change rather than firing on what is already so."""
    text, number = read(t)
    if t.get("kind") == "report":
        j = {"value": f"{number:,.2f} {t.get('currency', '')}".strip() if number is not None else _value(t, text), "met": False}
        t["history"] = [[time.time(), number if number is not None else j["value"]]]
    else:
        j = judge(t, text, number)
    t.update(made=time.time(), checked=time.time(), last=j["value"], armed=not j["met"], done=False)
    con = db.connect()
    with con:
        t["id"] = con.execute("INSERT INTO char_memories (title, content, source) VALUES (?, ?, 'sheet')", (TITLE, json.dumps(t))).lastrowid
    con.close()
    return t


def ask(text: str) -> str | None:
    """Chat words: make a task, list them, or stop one. None when the words are none of these (the chat goes on as before)."""
    if WHAT.search(text) and not SHAPE.search(text):
        return listing()
    if STOP.search(text) and (live := tasks()):
        return stop(text, live)
    if not SHAPE.search(text):
        return None
    t = understand(text)
    if t is None:
        return None
    try:
        t = add(t)
    except Exception as e:  # noqa: BLE001 - its source didn't answer: say so, keep nothing
        return f"I couldn't reach what I'd need to watch for that ({type(e).__name__}), so I'm not watching it. Try naming the site or the ticker."
    now = f" Right now: {t['last']}." if t.get("last") else ""
    if t.get("kind") == "report":
        return f"{t['reply'] or 'I will keep you posted on ' + t['goal'] + '.'}{now} You'll hear from me every {_every(t['every'])}; say stop watching {t['goal']} to end it."
    wait = "" if t["armed"] else " That's already so, so I'll tell you the next time it happens."
    return f"{t['reply'] or 'I will watch ' + t['goal'] + ' and tell you when ' + t['condition'] + '.'}{now}{wait} I'll look every {_every(t['every'])}."


def _every(m: int) -> str:
    return f"{m} minutes" if m < 60 else "hour" if m == 60 else f"{m // 60} hours"


def listing() -> str:
    live = tasks()
    if not live:
        return "I'm not watching anything for you. Ask me to tell you when something happens, and I will."
    return "I'm watching:\n" + "\n".join(f"• {t['goal']}: " + (f"an update every {_every(t['every'])}" if t.get("kind") == "report" else f"I'll tell you when {t['condition']}, looking every {_every(t['every'])}")
                                          + f" (last: {t.get('last') or 'not read yet'})" for t in live)


def stop(text: str, live: list[dict[str, Any]]) -> str:
    words = set(re.findall(r"[a-z0-9]{3,}", text.lower())) - {"stop", "watching", "tracking", "monitoring", "checking", "the", "that", "please", "for", "you", "alert", "alerts", "task"}
    gone = live if re.search(r"\b(?:all|everything|every)\b", text, re.I) else [t for t in live if words & set(re.findall(r"[a-z0-9]{3,}", f"{t['goal']} {t['symbol']} {t['condition']}".lower()))]
    if not gone and len(live) == 1:
        gone = live
    if not gone:
        return "Which one? " + listing()
    for t in gone:
        t["done"] = True
        _save(t)
    return "Done, I've stopped watching " + "; ".join(t["goal"] for t in gone) + "."


def tell_line(t: dict[str, Any], j: dict[str, Any]) -> str:
    """Its alert in its own voice, as long as that says what happened: a small model can write a line that says nothing
    ("I will continue to monitor the situation"), so its words are kept only when they carry the value; else a plain line."""
    plain = f"Heads-up: {t['condition']}. {t['goal'][:1].upper() + t['goal'][1:]} is {j['value']} now."
    name, persona = _persona()
    try:
        said = llm.chat(settings.get_all(), [{"role": "system", "content": f"{persona}\n\nYou are {name}. Write one or two short sentences, plain text."},
                                             {"role": "user", "content": f"You were watching {t['goal']} for me, to tell me when {t['condition']}. "
                                                                         f"It just happened: it is {j['value']} now. Tell me, and say the value."}],
                        max_tokens=100, temperature=0.3).strip()
    except Exception:  # noqa: BLE001
        said = ""
    digits = re.sub(r"\D", "", j["value"])[:4]
    return BELL + (said if said and digits and digits in re.sub(r"\D", "", said) else plain)


def check(t: dict[str, Any], now: float | None = None) -> str | None:
    """Look once. The alert when the condition just became true; a task that started out true arms itself once it isn't."""
    text, number = read(t)
    if t.get("kind") == "report":
        return report(t, text, number, now or time.time())
    j = judge(t, text, number)
    t.update(checked=now or time.time(), last=j["value"], evidence=j["evidence"])
    alert = None
    if not t.get("armed"):
        t["armed"] = not j["met"]
    elif j["met"]:
        t["done"] = True
        alert = tell_line(t, j)
    _save(t)
    return alert


def _value(t: dict[str, Any], text: str) -> str:
    """What a page or search says about the goal now, in a few words (a report on something that isn't a number)."""
    out = _model("Say the current value or state of the goal from the text, in a few words, and quote the words that show it. If it doesn't say, value is \"unknown\".",
                 f"Goal: {t['goal']}\n\nThe source says:\n{text[:7000]}", JUDGE, 150)
    return str(out.get("value") or "unknown")[:120]


def trend(history: list[list[Any]], currency: str = "") -> str:
    """The numbers of a trend, worked out in code: now, the change since the last look and since it started, the range."""
    xs = [h[1] for h in history if isinstance(h[1], (int, float))]
    if not xs:
        return f"now: {history[-1][1]}" if history else ""
    cur, f = xs[-1], (lambda x: f"{x:,.2f}")
    pct = lambda a, b: f"{(b - a) / a * 100:+.2f}%" if a else ""
    parts = [f"{f(cur)} {currency}".strip()]
    if len(xs) > 1:
        parts.append(f"{cur - xs[-2]:+,.2f} ({pct(xs[-2], cur)}) since my last look")
        parts.append(f"{pct(xs[0], cur)} since I started ({len(xs)} looks)")
        parts.append(f"range {f(min(xs))}–{f(max(xs))}")
        last5 = xs[-5:]
        ups = sum(b > a for a, b in zip(last5, last5[1:]))
        downs = sum(b < a for a, b in zip(last5, last5[1:]))
        parts.append("mostly rising" if ups > downs + 1 else "mostly falling" if downs > ups + 1 else "going sideways")
    return "; ".join(parts)


def report(t: dict[str, Any], text: str, number: float | None, now: float) -> str:
    """A report's update: the status worked out in code, then what it makes of the trend, in its own voice."""
    value: Any = number if number is not None else _value(t, text)
    t["history"] = (t.get("history") or [])[-59:] + [[now, value]]
    t.update(checked=now, last=f"{number:,.2f} {t.get('currency', '')}".strip() if number is not None else value)
    status = trend(t["history"], t.get("currency", ""))
    series = ", ".join(f"{h[1]:,.2f}" if isinstance(h[1], (int, float)) else str(h[1]) for h in t["history"][-12:])
    name, persona = _persona()
    try:
        view = llm.chat(settings.get_all(), [{"role": "system", "content": f"{persona}\n\nYou are {name}. Plain text, one or two short sentences."},
                                             {"role": "user", "content": f"You're keeping me posted on {t['goal']}. Your last looks, oldest first: {series}. "
                                                                         f"The numbers: {status}. What do you make of the trend, and do you lean up or down for the next few minutes? "
                                                                         f"Say it is a guess from a short trend, give no buy or sell advice, don't repeat the numbers and don't invent any."}],
                        max_tokens=90, temperature=0.4).strip()
    except Exception:  # noqa: BLE001
        view = ""
    _save(t)
    view = " ".join(x for x in re.split(r"(?<=[.!?])\s+", view) if x and not FILLER_LINE.search(x))  # its catchphrases say nothing here
    return f"{CHART}{t['goal'][:1].upper() + t['goal'][1:]}: {status}." + (f"\n{view}" if view else "") + (f"\n{l}" if (l := lean(t["history"])) else "")


FILLER_LINE = re.compile(r"^I am \w+|\bpersonal assistant\b|\bI will do my best\b|\bhow (?:can|may) I (?:help|assist)\b", re.I)


def lean(history: list[list[Any]]) -> str:
    """Which way it leans next, from its last moves, worked out in code so it agrees with the numbers; always called a guess."""
    xs = [h[1] for h in history if isinstance(h[1], (int, float))][-6:]
    if len(xs) < 3:
        return "Lean: too early to say; I need a few more looks."
    steps = [b - a for a, b in zip(xs, xs[1:])]
    ups, downs = sum(d > 0 for d in steps), sum(d < 0 for d in steps)
    way = "up" if ups > downs and xs[-1] > xs[0] else "down" if downs > ups and xs[-1] < xs[0] else "unclear"  # back where it started: unclear
    return f"Lean: {way}, for the next few minutes (a guess from {len(xs)} looks, not advice; minute-to-minute moves are mostly noise)."


def due(now: float | None = None) -> list[str]:
    """Check each task whose time has come; post each alert in the chat and DM it."""
    now = now or time.time()
    out = []
    for t in tasks():
        if now - t.get("checked", 0) < t["every"] * 60:
            continue
        try:
            alert = check(t, now)
        except Exception as e:  # noqa: BLE001 - the source or the model is away: try next time
            print(f"task {t['id']}: check failed: {e}")
            t["checked"] = now
            _save(t)
            continue
        if alert:
            out.append(alert)
            tell(alert)
    return out


def tell(alert: str) -> None:
    con = db.connect()
    with con:
        con.execute("INSERT INTO char_turns (role, text, events) VALUES ('dot', ?, '[]')", (alert,))
    con.close()
    try:
        from harness_char import discord_bot  # here: discord.py loads only when there is a bot
        sent = discord_bot._dm_now(alert)
        print(f"task alert: {'sent as a DM' if sent else 'not sent: Discord is not connected'}", flush=True)
    except Exception as e:  # noqa: BLE001 - no Discord, or it is away: the line is in the chat
        print(f"task alert: the DM failed: {type(e).__name__}: {e}", flush=True)
