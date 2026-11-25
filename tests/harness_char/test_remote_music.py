import asyncio
from types import SimpleNamespace

from harness_char import char, discord_bot, music, text_forms
from shared import db, llm, settings
from shared.settings import Settings

PAGE = '{"videoRenderer":{"videoId":"dQw4w9WgXcQ","thumbnail":{},"title":{"runs":[{"text":"Rick Astley - Never Gonna Give You Up"}]}}}'


def test_a_song_is_found_on_youtube(monkeypatch):
    monkeypatch.setattr(music, "_get", lambda url: PAGE)
    got = music.find("never gonna give you up")
    assert got == {"id": "dQw4w9WgXcQ", "title": "Rick Astley - Never Gonna Give You Up", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
    monkeypatch.setattr(music, "_get", lambda url: "<html>nothing</html>")
    assert music.find("zzz") is None


def test_play_opens_one_player_and_stop_closes_it(monkeypatch):
    ran = []
    monkeypatch.setattr(music, "_get", lambda url: PAGE)
    monkeypatch.setattr(music, "_launch", lambda argv: ran.append(("open", argv[-1])))
    monkeypatch.setattr(music, "_kill", lambda: ran.append(("stop",)) or True)
    assert "Never Gonna Give You Up" in music.play("rick astley")
    assert ran[0] == ("stop",) and ran[1][0] == "open" and "dQw4w9WgXcQ" in ran[1][1] and "autoplay=1" in ran[1][1]
    assert music.stop().startswith("Stopped")


def test_chat_words_that_mean_play_or_stop():
    assert music.intent("play bohemian rhapsody on youtube") == ("play", "bohemian rhapsody")
    assert music.intent("Cortana, can you play some lofi beats please?") == ("play", "some lofi beats")
    assert music.intent("stop the music") == ("stop", "")
    assert music.intent("pause the song") == ("stop", "")
    assert music.intent("what do you play in your free time?") is None
    assert music.intent("let's play a game") is None


def test_asking_for_a_song_offers_to_play_it_on_the_deck(monkeypatch):
    monkeypatch.setattr(music, "_get", lambda url: PAGE)
    monkeypatch.setattr(text_forms, "has_chrome", lambda: False)
    out = text_forms.run("/browse", "play never gonna give you up from YouTube")
    assert "Deck's speakers" in out["text"] and out["buttons"] == [{"label": "Play on the Deck", "command": "/song", "arg": "never gonna give you up"}]
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42"))
    sent = []

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def send(text, view=None):
        sent.append((text, view is not None and view is not discord_bot.discord.utils.MISSING))
    ch = SimpleNamespace(send=send, typing=lambda: Typing())
    monkeypatch.setattr(char, "say", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model call for a song")))
    asyncio.run(discord_bot.on_dm(SimpleNamespace(author=SimpleNamespace(id=42, bot=False), content="play never gonna give you up", channel=ch, guild=None)))
    assert len(sent) == 1 and "Deck's speakers" in sent[0][0] and sent[0][1]


def test_stop_the_music_in_a_dm(monkeypatch):
    monkeypatch.setattr(music, "stop", lambda: "Stopped the music.")
    assert discord_bot.answer("stop the music") == ["Stopped the music."]


def test_song_command(monkeypatch):
    monkeypatch.setattr(music, "play", lambda q: f"Playing {q}.")
    monkeypatch.setattr(music, "stop", lambda: "Stopped the music.")
    assert text_forms.run("/song", "lofi")["text"] == "Playing lofi."
    assert text_forms.run("/song", "stop")["text"] == "Stopped the music."
    assert text_forms.run("/song")["text"].startswith("Name a song")


def test_start_remote_texts_the_persona_intro_and_opens_the_outbox(monkeypatch):
    db.init()
    char.init_db()
    monkeypatch.setattr(settings, "get_all", lambda: Settings(discord_owner_id="42", discord_token="t"))
    monkeypatch.setattr(char, "get_profile", lambda: {"name": "Cortana", "persona": "You are Cortana.", "look": [], "tint": ""})
    monkeypatch.setattr(llm, "chat", lambda s, msgs, **k: "Chief. I'm on your phone now.")
    sent = []
    monkeypatch.setattr(discord_bot, "_dm_now", lambda text: sent.append(text) or True)
    discord_bot.set_remote(False)
    assert not discord_bot.remote()
    out = text_forms.run("/start-remote")
    assert discord_bot.remote() and sent == ["Chief. I'm on your phone now."] and "Cortana" in out["text"]
    assert discord_bot.pending(discord_bot.sent_upto()) == []  # the intro is not sent twice
    assert text_forms.run("/stop-remote")["text"].startswith("Remote off")
    assert not discord_bot.remote()


def test_the_outbox_waits_for_remote(monkeypatch):
    monkeypatch.setattr(discord_bot, "remote", lambda: False)
    monkeypatch.setattr(discord_bot, "pending", lambda after: (_ for _ in ()).throw(AssertionError("read while remote is off")))
    asyncio.run(discord_bot.flush(SimpleNamespace()))


def test_start_remote_without_discord_says_so(monkeypatch):
    monkeypatch.setattr(settings, "get_all", lambda: Settings())
    assert "Settings" in text_forms.run("/start-remote")["text"]
