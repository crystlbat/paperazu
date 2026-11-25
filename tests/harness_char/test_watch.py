import json

from harness_char import char, clock, discord_bot, watch
from shared import db, llm


def _fake_model(monkeypatch, understood=None, judged=None, calls=None):
    def chat(s, msgs, **k):
        sys = msgs[0]["content"]
        (calls if calls is not None else []).append(sys[:40])
        if "Turn it into JSON" in sys:
            return json.dumps(understood)
        if "You check one condition" in sys:
            return json.dumps(judged)
        return "Heads-up: it happened."
    monkeypatch.setattr(llm, "chat", chat)


BTC = {"standing": True, "goal": "Bitcoin price", "condition": "goes above 70000", "source": "price", "symbol": "btc-usd", "url": "", "query": "",
       "every_minutes": 60, "reply": "I'll keep an eye on Bitcoin for you."}


def _price(monkeypatch, *prices):
    it = iter(prices)
    monkeypatch.setattr(watch, "quote", lambda s: {"symbol": s, "name": "Bitcoin USD", "price": next(it), "currency": "USD"})


def test_plain_chat_costs_no_model_call(monkeypatch):
    calls = []
    _fake_model(monkeypatch, calls=calls)
    for text in ("what's the capital of Japan?", "play some lofi", "I watched a film yesterday", "tell me about Halo"):
        assert watch.ask(text) is None
    assert calls == []


def test_a_request_in_words_becomes_a_task_and_fires_once_when_it_crosses(monkeypatch):
    char.init_db()
    _fake_model(monkeypatch, understood=BTC)
    _price(monkeypatch, 61000, 65000, 71000, 72000)
    told = []
    monkeypatch.setattr(watch, "tell", told.append)
    said = watch.ask("hey, let me know when bitcoin goes above 70k")
    assert said.startswith("I'll keep an eye on Bitcoin") and "61,000.00 USD" in said and "every 5 minutes" in said
    [t] = watch.tasks()
    assert t["symbol"] == "BTC-USD" and t["armed"]
    assert watch.due(now=t["checked"] + 60) == []  # not due yet
    assert watch.due(now=t["checked"] + 301) == [] and told == []  # 65000: not yet
    [alert] = watch.due(now=t["checked"] + 700)  # 71000: over the line
    assert alert.startswith(watch.BELL) and told == [alert]
    assert watch.tasks() == []  # done: it fired once


def test_numbers_are_judged_in_code_not_by_the_model(monkeypatch):
    calls = []
    _fake_model(monkeypatch, judged={"met": True, "value": "wrong", "evidence": ""}, calls=calls)
    t = {"goal": "NVDA", "condition": "goes above 200", "source": "price", "currency": "USD"}
    assert watch.judge(t, "NVDA: 125.53", 125.53)["met"] is False and calls == []
    assert watch.judge({**t, "condition": "drops below 1.5k"}, "x", 1200.0)["met"] is True


def test_already_true_waits_for_the_next_time(monkeypatch):
    char.init_db()
    _fake_model(monkeypatch, understood={**BTC, "condition": "goes above 50000"})
    _price(monkeypatch, 61000, 61000, 49000, 52000)
    monkeypatch.setattr(watch, "tell", lambda a: None)
    assert "already so" in watch.ask("tell me when bitcoin goes above 50000")
    [t] = watch.tasks()
    assert not t["armed"]
    base = t["checked"]
    assert watch.due(now=base + 301) == []  # still over: nothing
    assert watch.due(now=base + 602) == []  # below: armed now
    assert len(watch.due(now=base + 903)) == 1  # over again: told


def test_a_page_is_read_as_text_and_judged_by_the_model(monkeypatch):
    char.init_db()
    seen = {}
    page = "<html><script>x()</script><body><h1>Steam Deck OLED</h1><p>Out of stock</p></body></html>"
    monkeypatch.setattr(watch, "_get", lambda url: seen.setdefault("url", url) and page)

    def chat(s, msgs, **k):
        if "Turn it into JSON" in msgs[0]["content"]:
            return json.dumps({"standing": True, "goal": "Steam Deck OLED stock", "condition": "it's back in stock", "source": "page",
                               "symbol": "", "url": "steampowered.com/steamdeck", "query": "", "every_minutes": 60, "reply": "I'll check the Steam page."})
        seen["read"] = msgs[1]["content"]
        return json.dumps({"met": False, "value": "out of stock", "evidence": "Out of stock"})
    monkeypatch.setattr(llm, "chat", chat)
    said = watch.ask("let me know when the steam deck oled is back in stock on store.steampowered.com/steamdeck")
    assert "out of stock" in said and seen["url"] == "https://store.steampowered.com/steamdeck"
    assert "Out of stock" in seen["read"] and "x()" not in seen["read"]


def test_you_manage_them_in_words(monkeypatch):
    char.init_db()
    _fake_model(monkeypatch, understood=BTC)
    _price(monkeypatch, 61000)
    watch.ask("tell me when bitcoin goes above 70000")
    assert "Bitcoin price" in watch.ask("what are you watching for me?")
    assert "stopped watching Bitcoin price" in watch.ask("stop watching bitcoin")
    assert "not watching anything" in watch.ask("what are you watching?")


def test_it_says_so_when_it_cannot_read_the_source(monkeypatch):
    _fake_model(monkeypatch, understood={**BTC, "symbol": "NOPE"})
    monkeypatch.setattr(watch, "quote", lambda s: (_ for _ in ()).throw(KeyError(s)))
    assert "not watching it" in watch.ask("tell me when NOPE goes above 5") and watch.tasks() == []


def test_the_clock_checks_tasks_but_never_over_a_reply_or_a_step(monkeypatch):
    ran = []
    monkeypatch.setattr(watch, "due", lambda: ran.append(1) or [])
    char.REPLYING.set()
    try:
        clock.tasks()
    finally:
        char.REPLYING.clear()
    with clock.STEP:
        clock.tasks()
    assert ran == []
    clock.tasks()
    assert ran == [1]


def test_an_alert_is_not_sent_twice_by_the_outbox():
    char.init_db()
    con = db.connect()
    with con:
        con.execute("INSERT INTO char_turns (role, text, events) VALUES ('dot', ?, '[]')", (watch.BELL + "Bitcoin is over 70k.",))
    con.close()
    assert discord_bot.pending(0) == []


def test_an_alert_that_says_nothing_is_replaced_by_the_facts(monkeypatch):
    t = {"goal": "bitcoin price", "condition": "bitcoin goes above 61390"}
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "I have noted the information you provided. I will continue to monitor the situation.")
    assert watch.tell_line(t, {"value": "61,469.75 USD"}) == watch.BELL + "Heads-up: bitcoin goes above 61390. Bitcoin price is 61,469.75 USD now."
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Bitcoin just crossed your line: it's at 61,469.75 now.")
    assert watch.tell_line(t, {"value": "61,469.75 USD"}) == watch.BELL + "Bitcoin just crossed your line: it's at 61,469.75 now."


REPORT = {**BTC, "kind": "report", "condition": "the status and the trend", "every_minutes": 30, "reply": "I'll keep you posted on Bitcoin."}


def test_a_report_every_two_minutes_sends_status_and_its_view(monkeypatch):
    char.init_db()
    seen = []

    def chat(s, msgs, **k):
        if "Turn it into JSON" in msgs[0]["content"]:
            return json.dumps(REPORT)
        seen.append(msgs[1]["content"])
        return "It's edging up; I lean up for the next few minutes, but that's a guess from a short trend."
    monkeypatch.setattr(llm, "chat", chat)
    _price(monkeypatch, 61000, 61100, 61050, 61300)
    told = []
    monkeypatch.setattr(watch, "tell", told.append)
    said = watch.ask("browse bitcoin and every 2 minutes tell me the status and what you think of the trend")
    assert "every 2 minutes" in said and "61,000.00" in said
    [t] = watch.tasks()
    assert t["kind"] == "report" and t["every"] == 2  # the interval you said, not the model's 30
    base = t["checked"]
    for i in range(1, 4):
        watch.due(now=base + 121 * i)
    assert len(told) == 3 and all(x.startswith(watch.CHART) for x in told)
    assert "61,300.00 USD" in told[-1] and "+250.00" in told[-1] and "since I started (4 looks)" in told[-1] and "lean up" in told[-1]
    assert "Lean: up" in told[-1]
    assert "61,000.00, 61,100.00, 61,050.00, 61,300.00" in seen[-1]
    assert watch.tasks()  # a report keeps going
    assert "stopped watching" in watch.ask("stop watching bitcoin") and watch.tasks() == []


def test_the_trend_is_worked_out_in_code():
    h = [[0, 100.0], [1, 101.0], [2, 102.0], [3, 103.0], [4, 104.0]]
    assert watch.trend(h, "USD") == "104.00 USD; +1.00 (+0.97%) since my last look; +4.00% since I started (5 looks); range 100.00–104.00; mostly rising"
    assert watch.trend([[0, "in stock"]]) == "now: in stock"


def test_its_catchphrases_are_dropped_and_the_lean_follows_the_numbers():
    assert watch.lean([[0, 1.0], [1, 2.0]]).startswith("Lean: too early")
    assert watch.lean([[0, 5.0], [1, 4.0], [2, 3.0], [3, 3.5]]).startswith("Lean: down")
    assert watch.lean([[0, 5.0], [1, 6.0], [2, 5.0], [3, 6.0], [4, 5.0]]).startswith("Lean: unclear")
    assert watch.FILLER_LINE.search("I am Cortana, your personal assistant.") and not watch.FILLER_LINE.search("It looks like consolidation.")
