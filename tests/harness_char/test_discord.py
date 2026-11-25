import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from harness_char import char, discord_bot, text_forms
from shared import db, settings
from shared.settings import Settings


def _turns(rows):
    char.init_db()
    con = db.connect()
    with con:
        ids = [con.execute("INSERT INTO char_turns (role, text) VALUES (?, ?)", r).lastrowid for r in rows]
    con.close()
    return ids


def test_strangers_get_nothing():
    s = Settings(discord_owner_id="42")
    assert discord_bot.allowed(42, True, s)
    assert not discord_bot.allowed(7, True, s) and not discord_bot.allowed(42, False, s)
    assert not discord_bot.allowed(42, True, Settings(discord_owner_id=""))


def test_split_long_reply():
    text = ("Short one. " * 150) + "x" * 2500
    parts = discord_bot.split(text)
    assert all(len(p) <= 2000 for p in parts) and "".join(parts).replace(" ", "") == text.replace(" ", "")
    assert discord_bot.split("Hi there.") == ["Hi there."] and discord_bot.split("") == []
    assert all(p.endswith(".") for p in discord_bot.split("A sentence here. " * 300))  # cut at sentence ends when it can


def test_say_failure_is_one_message(monkeypatch):
    monkeypatch.setattr(char, "say", lambda t: (_ for _ in ()).throw(RuntimeError("model loading")))
    assert discord_bot.answer("hi") == ["I couldn't answer just now: model loading"]


def test_answer_is_the_reply_and_its_events(monkeypatch):
    monkeypatch.setattr(char, "say", lambda t: {"reply": "Elementary.", "events": [{"act": "tell", "told": "don't say ()", "name": "brackets", "trigger": "past"}]})
    assert discord_bot.answer("hi") == ["Elementary.\nKept: don't say ()"]
    got = {}
    monkeypatch.setattr(char, "say", lambda t, **kw: got.update(kw) or {"reply": "On it.", "events": []})
    monkeypatch.setitem(text_forms.LEARN, "on", True)
    assert discord_bot.answer("who is Irene?") == ["On it."] and got == {"learn_mode": True}  # learn mode set by /learn reaches the chat


def test_outbox_sends_only_what_it_said_first():
    # user "hi" -> dot "hello" (an answer: not sent); dot "I got curious: ..." alone (sent)
    ids = _turns([("user", "hi"), ("dot", "hello"), ("dot", "I got curious: who is Irene?")])
    assert [r["text"] for r in discord_bot.pending(0)] == ["I got curious: who is Irene?"]
    discord_bot.outbox_mark(ids[-1])
    assert discord_bot.pending(discord_bot.sent_upto()) == []
    discord_bot.outbox_mark(ids[-1])  # one row, kept up to date
    con = db.connect()
    assert con.execute("SELECT COUNT(*) FROM char_memories WHERE title = 'Discord: sent'").fetchone()[0] == 1
    con.close()
    assert not any(m["title"] == "Discord: sent" for m in char.mind()["memories"])


def test_events_become_short_lines():
    assert discord_bot.event_lines([{"act": "tell", "told": "don't say ()", "name": "brackets", "trigger": "past"}]) == ["Kept: don't say ()"]
    assert discord_bot.event_lines([{"name": "ocean", "trigger": "every", "act": "steer", "steered": "the sea"}]) == ["Steered toward the sea"]
    assert discord_bot.event_lines([{"var": 999997, "name": "Voice", "trigger": "adapted", "say": ""}]) == ["Voice changed"]
    assert discord_bot.event_lines([{"name": "apples", "trigger": "every", "n": 3, "say": "beep"}]) == ["apples · every 3"]


def test_no_token_no_bot():
    assert asyncio.run(_start(Settings())) is None


async def _start(s):
    return discord_bot.start(s)


def test_the_token_never_reaches_the_page():
    import app
    c = TestClient(app.app)
    assert c.patch("/settings", json={"discord_token": "secret-token", "discord_owner_id": "42"}).status_code == 200
    got = c.get("/settings").json()
    assert "discord_token" not in got and got["has_discord_token"] and got["discord_owner_id"] == "42"
    c.patch("/settings", json={"discord_token": ""})  # an empty box keeps the saved token
    assert settings.get_all().discord_token == "secret-token"
    assert "secret-token" not in c.patch("/settings", json={"temperature": 0.3}).text
    c.patch("/settings", json={"discord_token": None})  # null clears it
    assert settings.get_all().discord_token == "" and not c.get("/settings").json()["has_discord_token"]


class FakeChannel:
    def __init__(self, sent):
        self.sent = sent

    async def send(self, text, **kw):
        self.sent.append(text)


class FakeClient:
    """What the outbox needs from discord.Client: the owner as a user it can DM."""
    def __init__(self):
        self.sent = []

    async def fetch_user(self, uid):
        async def create_dm():
            return FakeChannel(self.sent)
        return SimpleNamespace(id=uid, dm_channel=None, create_dm=create_dm)


def test_outbox_dms_the_owner_once(monkeypatch):
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42"))
    monkeypatch.setattr(discord_bot, "remote", lambda: True)  # it texts first only in remote mode
    _turns([("user", "hi"), ("dot", "hello"), ("dot", "I got curious: who is Irene?")])
    fake = FakeClient()
    asyncio.run(discord_bot.flush(fake))
    asyncio.run(discord_bot.flush(fake))
    assert fake.sent == ["I got curious: who is Irene?"]


def test_the_owner_starts_from_now():
    """The first start does not DM every old line it ever said: the outbox begins at the newest turn."""
    ids = _turns([("dot", "an old find")])
    discord_bot.begin_outbox()
    assert discord_bot.sent_upto() == ids[-1] and discord_bot.pending(discord_bot.sent_upto()) == []
    _turns([("dot", "a new find")])
    discord_bot.begin_outbox()  # already begun: kept
    assert [r["text"] for r in discord_bot.pending(discord_bot.sent_upto())] == ["a new find"]


def test_slash_commands_are_the_both_surface_ones():
    names = [c.name for c in discord_bot.slash_commands()]
    assert names == [c["name"][1:] for c in text_forms.COMMANDS if c["surface"] == "both"]
    by = {c.name: c for c in discord_bot.slash_commands()}
    assert [p.name for p in by["browse"].parameters] == ["arg"] and by["step"].parameters == []
    assert all(len(c.description) <= 100 for c in by.values())


class FakeResponse:
    def __init__(self, log):
        self.log = log

    async def defer(self, **kw):
        self.log.append("defer")


class FakeFollowup:
    def __init__(self, log):
        self.log = log

    async def send(self, text, **kw):
        self.log.append((text, "view" in kw))


def _interaction(uid, log, guild=None):
    return SimpleNamespace(user=SimpleNamespace(id=uid), guild_id=guild, response=FakeResponse(log), followup=FakeFollowup(log))


def test_a_slash_command_defers_then_answers(monkeypatch):
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42"))
    monkeypatch.setattr(text_forms, "run", lambda n, a="": {"text": f"ran {n} {a}".strip(), "buttons": [{"label": "Step", "command": "/step", "arg": ""}]})
    log = []
    asyncio.run(discord_bot.run_command(_interaction(42, log), "/pipeline", ""))
    assert log == ["defer", ("ran /pipeline", True)]
    log.clear()
    asyncio.run(discord_bot.run_command(_interaction(7, log), "/pipeline", ""))
    asyncio.run(discord_bot.run_command(_interaction(42, log, guild=1), "/pipeline", ""))
    assert log == []  # a stranger, or a server: nothing at all


def test_a_dm_gets_the_reply(monkeypatch):
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42"))
    monkeypatch.setattr(char, "say", lambda t: {"reply": f"You said {t}.", "events": []})
    sent = []

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    ch = SimpleNamespace(send=FakeChannel(sent).send, typing=lambda: Typing())
    msg = lambda uid, dm=True, bot=False: SimpleNamespace(author=SimpleNamespace(id=uid, bot=bot), content="hi", channel=ch, guild=None if dm else object())
    for m in (msg(7), msg(42, dm=False), msg(42, bot=True)):
        asyncio.run(discord_bot.on_dm(m))
    assert sent == []
    asyncio.run(discord_bot.on_dm(msg(42)))
    assert sent == ["You said hi."]


def test_status_shows_connected_and_replying(monkeypatch):
    monkeypatch.setattr(discord_bot, "BOT", {})
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42"))
    assert discord_bot.status() == {"on": False, "connected": False, "replying": False, "name": ""}
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42", discord_token="t"))
    client = SimpleNamespace(is_ready=lambda: True, is_closed=lambda: False, user="Cortana#0001")
    discord_bot.BOT["client"] = client
    assert discord_bot.status() == {"on": True, "connected": True, "replying": False, "name": "Cortana#0001"}
    seen = []
    monkeypatch.setattr(char, "say", lambda t: seen.append(discord_bot.status()["replying"]) or {"reply": "ok", "events": []})
    discord_bot.answer("hi")
    assert seen == [True] and discord_bot.status()["replying"] is False


def test_status_route_has_no_token(monkeypatch):
    import app
    monkeypatch.setattr(discord_bot, "status", lambda: {"on": True, "connected": True, "replying": False, "name": "x"})
    assert TestClient(app.app).get("/char/discord").json() == {"on": True, "connected": True, "replying": False, "name": "x"}


def test_a_browse_from_discord_reports_how_it_ended(monkeypatch):
    from harness_char import browse
    seen = iter([{"status": "running"}, {"status": "failed", "task": "open x", "error": "nothing worked", "rejected": [{"cmd": "open x", "why": "no web address"}]}])
    monkeypatch.setattr(browse, "status", lambda: next(seen))
    sent = []

    async def send(t):
        sent.append(t)
    asyncio.run(discord_bot.follow_browse(send, every=0))
    assert len(sent) == 1 and "failed" in sent[0] and "nothing worked" in sent[0] and "no web address" in sent[0]
