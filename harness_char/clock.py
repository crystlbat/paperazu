"""The server's own clock for idle learning: one daemon thread that wakes every 30 s and, when a step is due, runs one.
It owns idle work now, so learning goes on with the page closed. Its pace, quiet hours and daily cap are settings;
it runs only in the curious, proactive and planner modes, and never while a reply is being made.
STEP is the one lock every learning step takes (char.rest): a step asked for while another runs comes back busy."""
import json
import threading
from datetime import datetime
from typing import Any

from shared import db, settings
from shared.settings import Settings

STEP = threading.Lock()
WAKE = 30.0  # seconds between looks at the clock
MARK = "Clock: idle"  # the sheet row that keeps the last step and today's count, so a restart neither resets the cap nor hurries the pace
_T: dict[str, Any] = {}  # the running thread and its stop event


def _now() -> datetime:
    return datetime.now()


def quiet(now: datetime, hours: str) -> bool:
    """"23-7": from 23:00 up to 7:00, across midnight; "12-14" within a day; "" or "7-7" never."""
    if not hours:
        return False
    a, b = (int(x) for x in hours.split("-"))
    return a <= now.hour < b if a <= b else now.hour >= a or now.hour < b


def due(now: datetime, last: datetime | None, done_today: int, s: Settings) -> bool:
    if s.idle_steps_per_hour <= 0 or done_today >= s.idle_daily_cap or quiet(now, s.quiet_hours):
        return False
    return last is None or (now - last).total_seconds() >= 3600 / s.idle_steps_per_hour


def _row() -> dict[str, Any]:
    con = db.connect()
    row = con.execute("SELECT content FROM char_memories WHERE source = 'sheet' AND title = ? ORDER BY id DESC LIMIT 1", (MARK,)).fetchone()
    con.close()
    try:
        return json.loads(row["content"]) if row else {}
    except ValueError:
        return {}


def state(now: datetime | None = None) -> dict[str, Any]:
    """The last step the clock ran, and how many it ran today (a new day starts at 0)."""
    now = now or _now()
    r = _row()
    last = datetime.fromisoformat(r["last"]) if r.get("last") else None
    return {"last": last, "done_today": int(r.get("done", 0)) if r.get("day") == now.date().isoformat() else 0}


def _save(now: datetime, done_today: int) -> None:
    content = json.dumps({"last": now.isoformat(timespec="seconds"), "day": now.date().isoformat(), "done": done_today})
    con = db.connect()
    with con:
        if not con.execute("UPDATE char_memories SET content = ? WHERE source = 'sheet' AND title = ?", (content, MARK)).rowcount:
            con.execute("INSERT INTO char_memories (title, content, source) VALUES (?, ?, 'sheet')", (MARK, content))
    con.close()


def tick() -> dict[str, Any] | None:
    """One look at the clock: runs one learning step when one is due and allowed, and returns what it did; else None."""
    from harness_char import browse, char, harness, train  # here: char imports this module for STEP
    char.init_db()
    m = char.mode()
    if char.REPLYING.is_set() or m not in ("curious", "proactive", "planner"):
        return None
    if STEP.locked() or harness._lock.locked() or train.active() or browse.active():  # a step, a cycle, a training run or browsing holds the model
        return None
    now, st = _now(), state()
    if not due(now, st["last"], st["done_today"], settings.get_all()):
        return None
    _save(now, st["done_today"] + 1)  # counted before it runs: a step that fails is not retried every 30 s
    if m == "planner":  # as the page's idle step did: planner mode runs one harness cycle instead of the rule loop
        try:
            c = harness.cycle()
        except RuntimeError as e:
            return {"busy": str(e)}
        return {"done": not any(x["outcome"] == "ok" for x in c["executed"]), "kind": "cycle", "topic": f"cycle {c.get('cycle', '')}".strip(), "cycle": c}
    return char.rest(on_char=True, n=1)


def tasks() -> list[str]:
    """Your standing tasks: checked whatever the mode or hour (you asked for them), but never over a reply or a learning step."""
    from harness_char import char, watch  # here: char imports this module for STEP
    if char.REPLYING.is_set() or not STEP.acquire(blocking=False):
        return []
    try:
        return watch.due()
    finally:
        STEP.release()


def _loop(stop: threading.Event) -> None:
    while not stop.wait(WAKE):
        try:
            for a in tasks():
                print(f"clock: told you: {a}")
        except Exception as e:  # noqa: BLE001 - a task that went wrong must not stop the clock
            print(f"clock: a task failed: {e}")
        try:
            r = tick()
            if r and r.get("kind"):
                print(f"clock: {r['kind']} {r.get('topic', '')}".rstrip())
        except Exception as e:  # noqa: BLE001 - a step that went wrong must not stop the clock
            print(f"clock: a step failed: {e}")


def start() -> None:
    if _T.get("thread"):
        return
    stop = threading.Event()
    t = threading.Thread(target=_loop, args=(stop,), name="idle-clock", daemon=True)
    _T.update(thread=t, stop=stop)
    t.start()


def stop() -> None:
    if not (t := _T.pop("thread", None)):
        return
    _T.pop("stop").set()
    t.join(timeout=2)  # a step under way finishes in its daemon thread; shutdown does not wait for the model
