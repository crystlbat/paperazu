import threading
from datetime import datetime

from harness_char import char, clock, discord_bot
from shared import db, settings
from shared.settings import Settings

at = lambda h, m=0, d=22: datetime(2026, 11, d, h, m)  # noqa: E731


def test_due_respects_pace_quiet_hours_and_cap():
    s = Settings(idle_steps_per_hour=6, quiet_hours="23-7", idle_daily_cap=60)
    assert clock.due(at(12), None, 0, s)
    assert not clock.due(at(12, 5), at(12), 1, s)        # 6 an hour: every 10 minutes
    assert clock.due(at(12, 10), at(12), 1, s)
    assert not clock.due(at(23, 30), None, 0, s) and not clock.due(at(3), None, 0, s)  # quiet across midnight
    assert clock.due(at(7), None, 0, s) and clock.due(at(22, 59), None, 0, s)
    assert not clock.due(at(12), None, 60, s)            # the daily cap


def test_due_off_and_no_quiet_hours():
    assert not clock.due(at(12), None, 0, Settings(idle_steps_per_hour=0))
    assert clock.due(at(3), None, 0, Settings(quiet_hours=""))
    assert not clock.due(at(13), None, 0, Settings(quiet_hours="12-14")) and clock.due(at(14), None, 0, Settings(quiet_hours="12-14"))


def test_quiet_hours_must_be_two_hours():
    import pytest
    from pydantic import ValidationError
    for bad in ("23", "25-7", "a-b", "23-7-1"):
        with pytest.raises(ValidationError):
            Settings(quiet_hours=bad)
    assert Settings(quiet_hours=" 22 - 6 ").quiet_hours == "22-6"


def test_one_step_at_a_time(monkeypatch):
    with clock.STEP:
        assert char.rest(on_char=True, n=1) == {"busy": True}


def test_a_second_step_from_another_thread_is_refused(monkeypatch):
    """The clock's step is running (it holds the lock in its own thread): the page's /step comes back busy, no model call."""
    held, release = threading.Event(), threading.Event()

    def clock_step():
        with clock.STEP:
            held.set()
            release.wait(5)
    t = threading.Thread(target=clock_step)
    t.start()
    held.wait(5)
    try:
        monkeypatch.setattr(char, "_rest", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a second step ran")))
        assert char.rest(on_char=True, n=1) == {"busy": True}
    finally:
        release.set()
        t.join()


def _ran(monkeypatch):
    ran = []
    monkeypatch.setattr(char, "rest", lambda **k: ran.append(k) or {"done": False, "kind": "reflect", "topic": "x", "note": ""})
    monkeypatch.setattr(clock, "_now", lambda: at(12))
    return ran


def test_no_step_while_replying_or_in_quiet_modes(monkeypatch):
    ran = _ran(monkeypatch)
    char.REPLYING.set()
    try:
        assert clock.tick() is None and ran == []
    finally:
        char.REPLYING.clear()
    for m in ("sleeping", "quiet"):
        char.set_mode(m)
        assert clock.tick() is None and ran == []
    char.set_mode("curious")
    assert clock.tick()["kind"] == "reflect" and ran == [{"on_char": True, "n": 1}]


def test_say_marks_a_reply_in_flight(monkeypatch):
    seen = []
    monkeypatch.setattr(char, "_say", lambda *a, **k: seen.append(char.REPLYING.is_set()) or {"reply": "hi"})
    assert char.say("hello") == {"reply": "hi"} and seen == [True] and not char.REPLYING.is_set()
    monkeypatch.setattr(char, "_say", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        char.say("hello")
    except RuntimeError:
        pass
    assert not char.REPLYING.is_set()


def test_pace_and_cap_survive_a_restart(monkeypatch):
    ran = _ran(monkeypatch)
    settings.update({"idle_steps_per_hour": 6, "quiet_hours": "", "idle_daily_cap": 2})
    assert clock.tick() and len(ran) == 1
    assert clock.tick() is None and len(ran) == 1          # 10 minutes not up yet
    assert clock.state() == {"last": at(12), "done_today": 1}  # read back from the sheet row, as after a restart
    monkeypatch.setattr(clock, "_now", lambda: at(12, 10))
    assert clock.tick() and len(ran) == 2
    monkeypatch.setattr(clock, "_now", lambda: at(12, 30))
    assert clock.tick() is None and len(ran) == 2          # the cap: 2 today
    monkeypatch.setattr(clock, "_now", lambda: at(12, 30, d=23))
    assert clock.tick() and len(ran) == 3                  # a new day, a new count


def test_planner_mode_runs_a_cycle(monkeypatch):
    from harness_char import harness
    _ran(monkeypatch)
    monkeypatch.setattr(harness, "cycle", lambda: {"cycle": 4, "executed": [{"cmd": "reflect", "outcome": "ok"}]})
    char.set_mode("planner")
    assert clock.tick()["kind"] == "cycle"


def test_a_proactive_message_from_the_clock_reaches_the_outbox(monkeypatch):
    def rest(**k):
        con = db.connect()
        with con:
            con.execute("INSERT INTO char_turns (role, text) VALUES ('dot', 'I got curious: who is Irene?')")
        con.close()
        return {"done": False, "kind": "reflect", "topic": "Irene", "note": "", "said": "I got curious: who is Irene?"}
    monkeypatch.setattr(char, "rest", rest)
    monkeypatch.setattr(clock, "_now", lambda: at(12))
    char.set_mode("proactive")
    assert clock.tick()["said"]
    assert [r["text"] for r in discord_bot.pending(0)] == ["I got curious: who is Irene?"]


def test_start_and_stop(monkeypatch):
    monkeypatch.setattr(clock, "WAKE", 0.01)
    ticks = threading.Event()
    monkeypatch.setattr(clock, "tick", lambda: ticks.set())
    clock.start()
    try:
        assert ticks.wait(2)
    finally:
        clock.stop()
    assert not clock._T.get("thread")


def test_the_page_step_comes_back_busy_while_the_clock_steps():
    from fastapi.testclient import TestClient
    import app
    with clock.STEP:
        r = TestClient(app.app).post("/char/rest", json={"char": True, "n": 1, "force": True}).json()
    assert r["busy"] and r["done"] and r["why"] == "it is already working on a step"
