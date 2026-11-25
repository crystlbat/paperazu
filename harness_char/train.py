"""Training runs: the live persona learns by itself until a target, and its progress is kept as a fine-tuning dataset.

You set how long it may run, the range curiosity should come down into, and a step budget. A background thread runs one
learning step at a time (a harness cycle in planner mode, else the Verifier's pick) and records curiosity, maturity and
its needs after each. Whenever curiosity falls or maturity rises by enough, it takes a snapshot: its reply prompt then,
what is working (notes let in, replies the Verifier passed, tones that met its traits, guesses that came out right),
what is not (notes turned away, mistakes, tones that missed, guesses far off), and the examples a fine-tune can learn from.
The dataset is JSONL in the shape Anthropic's Claude fine-tuning takes: {"system": ..., "messages": [user, assistant]}.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from harness_char import char, rehearse
from shared import db, llm, settings, steer

SCHEMA = """
CREATE TABLE IF NOT EXISTS train_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, persona TEXT NOT NULL, config TEXT NOT NULL, status TEXT NOT NULL,
  why TEXT NOT NULL DEFAULT '', log TEXT NOT NULL DEFAULT '[]', started_at TEXT DEFAULT (datetime('now')), ended_at TEXT);
CREATE TABLE IF NOT EXISTS train_snaps (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, step INTEGER NOT NULL, why TEXT NOT NULL,
  data TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')));
"""
DEFAULTS = {"minutes": 20.0, "lo": 0.0, "hi": 1.0, "max_steps": 60, "drop": 0.5, "rise": 0.05, "gather": "", "gather_steps": 4, "steer_steps": 4, "steer_model": llm.STEER}
IDLE_STOP = 6  # this many steps in a row that do nothing: there is nothing left to learn right now
FAIL_STOP = 3  # this many failures in a row: stop rather than spin
RUN: dict[str, Any] = {}  # the run in this process: id, its pause and stop flags, the thread
_lock = threading.Lock()


def _con() -> Any:
    con = db.connect()
    con.executescript(SCHEMA)
    return con


def active() -> bool:
    return bool(RUN.get("thread") and RUN["thread"].is_alive())


def _top() -> int:
    con = db.connect()
    try:
        return con.execute("SELECT COALESCE(MAX(id), 0) AS m FROM char_memories").fetchone()["m"]
    finally:
        con.close()


def _set(run_id: int, **cols: Any) -> None:
    con = _con()
    with con:
        con.execute(f"UPDATE train_runs SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*cols.values(), run_id))
    con.close()


def _rows(title_like: str, start: int) -> list[Any]:
    con = db.connect()
    rows = con.execute("SELECT id, title, content FROM char_memories WHERE source = 'sheet' AND title LIKE ? AND id > ? ORDER BY id", (title_like, start)).fetchall()
    con.close()
    return rows


def snapshot(run_id: int, step: int, why: str) -> dict[str, Any]:
    """What it is now: its prompt, what works and what does not, its numbers, and the examples a fine-tune learns from."""
    start, system = char._start(), char.prompt_now()
    con = db.connect()
    notes = {r["id"]: r for r in con.execute("SELECT id, title, content, source FROM char_memories WHERE title LIKE 'Reflection: %' AND id > ?", (start,))}
    turns = [dict(r) for r in con.execute("SELECT id, role, text FROM char_turns WHERE id IN (SELECT id FROM char_turns ORDER BY id DESC LIMIT 400) ORDER BY id")]
    con.close()
    checked = {int(r["title"].removeprefix("Checked: ")): r["content"] for r in _rows("Checked: %", start) if r["title"].removeprefix("Checked: ").isdigit()}
    reviewed = {int(r["title"].removeprefix("Reviewed: ")): r["content"] for r in _rows("Reviewed: %", start) if r["title"].removeprefix("Reviewed: ").isdigit()}
    tones = [json.loads(r["content"]) for r in _rows("Tone tried: %", start)]
    guesses = [(int(r["title"].removeprefix("Guess: ")), *r["content"].split("|", 1)) for r in _rows("Guess: %", start) if "|" in r["content"] and r["title"].removeprefix("Guess: ").isdigit()]
    asks = [json.loads(r["content"]) for r in _rows("A%: %", start) if r["title"].startswith(("Asking: ", "Answered: "))]
    specs = char.speculations()
    topic = lambda i: notes[i]["title"].removeprefix("Reflection: ") if i in notes else str(i)
    works = {"notes let in": [topic(i) for i, v in checked.items() if v == "keep"],
             "replies passed": [t["text"][:200] for t in turns if t["role"] == "dot" and reviewed.get(t["id"]) == "ok"],
             "tones that met its traits": [t["tone"][:300] for t in tones if t.get("met")],
             "guesses that came out right": [f"{topic(i)}: {g[:160]}" for i, s, g in guesses if float(s) < 0.3],
             "speculations that held up": [f"{x['question']}: {x['guess'][:160]}" for x in specs if x["held"]]}
    fails = {"notes turned away": [topic(i) for i, v in checked.items() if v == "drop"],
             "mistakes": [f"asked {a.get('asked', '')[:120]!r}, said {a.get('said', '')[:160]!r}: {a.get('why', '')}" for a in asks],
             "tones that missed": [f"{t.get('why', '')}: {t['tone'][:200]}" for t in tones if not t.get("met")],
             "guesses far off": [f"{topic(i)}: {g[:160]} ({round(float(s) * 100)}% off)" for i, s, g in guesses if float(s) >= 0.5],
             "speculations filtered out": [f"{x['question']}: {x['guess'][:160]} ({round(x['surprise'] * 100)}% off)" for x in specs if not x["held"]]}
    examples = []
    frustrated = {int(r["title"].removeprefix("Frustrated: ")) for r in _rows("Frustrated: %", start) if r["title"].removeprefix("Frustrated: ").isdigit()}
    for i, t in enumerate(turns):  # what it said well: a reply the Verifier passed, with what you asked
        if t["role"] == "dot" and reviewed.get(t["id"]) == "ok" and i and turns[i - 1]["role"] == "user" and t["id"] not in frustrated:
            examples.append({"kind": "reply", "user": turns[i - 1]["text"], "assistant": t["text"]})
    for t in tones:  # a better reply the tune step wrote and scored as meeting every trait
        if t.get("met") and t.get("trial") and t.get("asked"):
            examples.append({"kind": "tuned", "user": t["asked"], "assistant": t["trial"]})
    for x in specs:  # a guess it made on its own that the web then backed: only those under the keep line are taught
        if x["held"]:
            examples.append({"kind": "speculation", "user": x["question"], "assistant": x["guess"]})
    for i, v in checked.items():  # what it knows: a question it asked itself, answered by a note its Verifier let in
        if v == "keep" and i in notes and notes[i]["source"] == "reflection":
            q = topic(i)
            examples.append({"kind": "knowledge", "user": q if q.endswith("?") else f"Tell me about {q}.", "assistant": notes[i]["content"][:1500]})
    if r := rehearse.last():  # the prompted rehearsal answers that held every trait are what a trained model should say without the prompt
        took = [a for a in r["takes"]["prompted"]["answers"] if not a["held"]]  # held-out answers are never taught
        examples += [{"kind": "rehearsal", "user": a["q"], "assistant": a["a"]} for a in took if a["score"] == 1]
        fails["rehearsal misses"] = [f"{a['q']} -> {a['a'][:160]!r}: {a['why']}" for a in took if a["score"] is not None and a["score"] < 1]
    d = char.disposition()
    data = {"why": why, "step": step, "prompt": system, "works": works, "fails": fails, "examples": [e | {"system": system} for e in examples],
            "numbers": {"curiosity": d["curiosity"], "maturity": d["maturity"], "needs": char.needs(), "trust": char.trust()["value"]}}
    con = _con()
    with con:
        con.execute("INSERT INTO train_snaps (run_id, step, why, data) VALUES (?, ?, ?, ?)", (run_id, step, why, json.dumps(data)))
    con.close()
    return data


def _vars(d: dict[str, Any]) -> dict[str, float]:
    """Every number that moves while it learns, for the Story charts: its needs, trust and frontier beside curiosity and maturity."""
    fr, t = d.get("frontier") if isinstance(d.get("frontier"), dict) else {}, d.get("terms") or {}
    return {**{k: round(v, 3) for k, v in char.needs().items()}, "trust": char.trust()["value"], **({"frontier": round(fr["term"], 3)} if "term" in fr else {}),
            **({"names": t["names"], "damper": t["damper"]} if t else {}), **({"F": fr["F"], "D": fr["D"]} if "F" in fr else {}), **({"momentum": d["momentum"]} if "momentum" in d else {}), **({"score": d["score"]["J"]} if "score" in d else {}),
            **({"S": d["compression"]["S"], "phase": d["compression"]["phase"]} if "compression" in d else {}), **({"p_explore": char.drive(d)["p_explore"]} if "score" in d else {})}


WAIT_TURN = 300.0  # seconds a run step waits for a cycle already running


def _one_step() -> tuple[str, str]:
    """One learning step, the way idle time runs them: a harness cycle in planner mode, else the Verifier's pick. Forced: a run ignores tiredness and quiet."""
    if char.mode() == "planner":
        from harness_char import harness  # harness imports char
        until = time.time() + WAIT_TURN  # idle learning may be mid-cycle when the run starts: wait for it (stop still works), do not count it as a failure
        while harness._lock.locked() and time.time() < until and not RUN["stop"].is_set():
            time.sleep(0.5)
        if RUN["stop"].is_set():
            return "skipped", "stopped while waiting its turn"
        c = harness.cycle(force=True, wait=5)
        did = [x for x in c.get("executed", []) if x.get("outcome") == "ok"]
        if not did and c.get("planner_failed"):  # the model could not be reached or refused: say so, so FAIL_STOP ends the run with the real reason
            raise RuntimeError(f"the planner's model call failed: {c['planner_failed']}")
        if not did and c.get("self", {}).get("spent"):  # it saw for itself there is nothing left to try
            return "stuck", c["self"]["said"]
        return ("ok" if did else "skipped"), " · ".join(x["cmd"] for x in did) or "cycle did nothing"
    r = char.rest(True, None, force=True, wait=300)  # waits its turn behind a step the page or the clock is running
    if r.get("busy"):
        return "skipped", "another step was still running"
    return ("skipped", r.get("why") or "nothing to do") if r.get("done") else ("ok", f"{r['kind']}: {r['topic']}")


def _stage(cfg: dict[str, Any], step: int) -> str:
    g, i = cfg["gather_steps"], step % (cfg["gather_steps"] + 1 + cfg["steer_steps"])
    return "gather" if i < g else "fit" if i == g else "steer"


def _pipeline_step(cfg: dict[str, Any], step: int) -> tuple[str, str]:
    """One step of the staged run: gather on a server engine, one fit, then steer on the in-process engine, round after round."""
    stage = _stage(cfg, step)
    model = cfg["gather"] if stage == "gather" else cfg["steer_model"]
    settings.OVERRIDE.update({k: model for k in ("model_name", "chat_model", "planner_model", "judge_model")})
    try:
        if stage == "fit":
            llm.ensure(settings.get_all(), cfg["steer_model"])
            w, t = steer.world_concept(), steer.truth_concept()
            return "ok", f"fit: world {w or '-'} · truth {t or 'not enough facts yet'}"
        outcome, detail = _one_step()
        return outcome, f"{stage}: {detail}"
    finally:
        settings.OVERRIDE.clear()


def fit_all(models: list[str]) -> list[dict[str, Any]]:
    """Steering vectors for each MLX model from the same clean facts: one model in memory at a time, each fitted on its own states."""
    if not _fit_lock.acquire(blocking=False):
        raise RuntimeError("A fit is already going: each one swaps models, so they take turns.")
    try:
        return _fit_all(models)
    finally:
        _fit_lock.release()


_fit_lock = threading.Lock()


def _fit_all(models: list[str]) -> list[dict[str, Any]]:
    out = []
    for m in dict.fromkeys(models):
        if not llm.is_steer(m):
            raise ValueError(f"{m}: steering vectors need an in-process model (the steer engine, mlx:<repo> or gguf:<file>)")
    for m in dict.fromkeys(models):
        if active():
            raise RuntimeError("A run is going: fit when it ends, so the two do not swap models under each other.")
        t0 = time.time()
        llm.ensure(settings.get_all(), m)
        w, t, f = steer.world_concept(), steer.truth_concept(), steer.fact_concepts(); steer.live_keys()
        fit = lambda c: round(float(steer.vectors(c)["corr"].max()), 3) if c else None  # its best layer: how cleanly the concept separates
        out.append({"model": m, "world": w, "world_fit": fit(w), "truth": t, "truth_fit": fit(t), "facts": len(f), "seconds": round(time.time() - t0)})
        char._engine("fit", "ok" if w else "skipped", f"{m}: world {w or '-'} ({fit(w)}) · truth {t or 'not enough facts yet'} ({fit(t)})")
    return out


def _loop(run_id: int, cfg: dict[str, Any]) -> None:
    log: list[dict[str, Any]] = []
    steps = idle = fails = 0
    spent, t_last = 0.0, time.time()
    d = char.disposition()
    mark = {"curiosity": d["curiosity"], "maturity": d["maturity"]}
    peaked = d["curiosity"] > cfg["hi"]  # "came down into the range": a fresh persona starts low, rises as it meets names, then settles
    log.append({"step": 0, "t": 0, "curiosity": d["curiosity"], "maturity": d["maturity"], **_vars(d), "kind": "start", "outcome": "", "snap": True})
    snapshot(run_id, 0, "start")
    _set(run_id, log=json.dumps(log))  # the start point shows at once, not after the first whole cycle
    status, why = "done", ""
    while True:
        now = time.time()
        if not RUN["pause"].is_set():
            spent += now - t_last
        t_last = now
        if RUN["stop"].is_set():
            status, why = "stopped", "you stopped it"
            break
        if RUN["pause"].is_set():
            _set(run_id, status="paused")
            time.sleep(0.5)
            continue
        if spent >= cfg["minutes"] * 60:
            why = f"time ran out ({cfg['minutes']:g} min)"
            break
        if steps >= cfg["max_steps"]:
            why = f"used all {cfg['max_steps']} steps"
            break
        if steps and peaked and cfg["lo"] <= d["curiosity"] <= cfg["hi"]:
            why = f"reached the target: curiosity {d['curiosity']} settled between {cfg['lo']:g} and {cfg['hi']:g}"
            break
        if log[-1]["kind"] == "stuck":
            why = log[-1]["outcome"]
            break
        if idle >= IDLE_STOP:
            why = f"{IDLE_STOP} steps in a row did nothing: nothing left to learn right now"
            break
        if fails >= FAIL_STOP:
            status, why = "failed", f"{FAIL_STOP} steps in a row failed"
            break
        _set(run_id, status="running")
        try:
            outcome, detail = _pipeline_step(cfg, steps) if cfg["gather"] else _one_step()
            fails = 0
        except Exception as e:  # noqa: BLE001 — a run keeps going past one bad step, and stops after a few
            outcome, detail = "failed", str(e)[:200]
            fails += 1
        steps += 1
        idle = idle + 1 if outcome in ("skipped", "stuck") else 0
        d = char.disposition()
        peaked = peaked or d["curiosity"] > cfg["hi"]
        snap = ""
        if d["curiosity"] <= mark["curiosity"] - cfg["drop"]:
            snap = f"curiosity fell to {d['curiosity']}"
        elif d["maturity"] >= mark["maturity"] + cfg["rise"]:
            snap = f"maturity rose to {d['maturity']}"
        if snap:
            snapshot(run_id, steps, snap)
            mark = {"curiosity": d["curiosity"], "maturity": d["maturity"]}
        log.append({"step": steps, "t": round(spent), "curiosity": d["curiosity"], "maturity": d["maturity"], **_vars(d), "kind": outcome, "outcome": detail[:300], "snap": bool(snap), **({"stage": _stage(cfg, steps - 1)} if cfg["gather"] else {})})
        _set(run_id, log=json.dumps(log))
    settings.OVERRIDE.clear()
    from harness_char import harness
    harness.CANCEL.clear()  # idle learning after the run is not cancelled
    snapshot(run_id, steps, f"end: {why}")
    cfg["mem1"] = _top()
    char.prune_questions()  # the letter that follows asks you only what is left
    if log:
        log[-1]["snap"] = True  # the closing checkpoint shows on the trace too
    _set(run_id, status=status, why=why, log=json.dumps(log), config=json.dumps(cfg), ended_at=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))


def start(cfg: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        if active():
            raise RuntimeError("A run is already going: pause or stop it first.")
        c = {k: type(v)(cfg.get(k, v)) for k, v in DEFAULTS.items()}
        if llm.is_steer(c["gather"]):
            raise ValueError("gather on a server engine (dory or an Unsloth model), not the steer engine")
        if not llm.is_steer(c["steer_model"]):
            raise ValueError("steer on an in-process model: the steer engine, mlx:<repo> or gguf:<file>")
        c["gather_steps"], c["steer_steps"] = max(0, c["gather_steps"]), max(0, c["steer_steps"])
        if c["gather"] and c["gather_steps"] + c["steer_steps"] < 1:
            raise ValueError("a pipeline run needs at least one gather or steer step")
        if c["lo"] > c["hi"]:
            c["lo"], c["hi"] = c["hi"], c["lo"]
        c["minutes"], c["max_steps"] = max(0.5, min(c["minutes"], 600)), max(1, min(c["max_steps"], 2000))
        char._since(True, char.get_profile()["name"])
        if c["gather"]:
            char.set_mode("planner")  # only the planner's cycles run on the steer engine with steering on
        c["mem0"] = _top()  # what it knew before: every mesh node past this id was made by this run
        con = _con()
        with con:
            run_id = con.execute("INSERT INTO train_runs (persona, config, status) VALUES (?, ?, 'running')", (char.get_profile()["name"], json.dumps(c))).lastrowid
        con.close()
        RUN.clear()
        RUN.update(id=run_id, pause=threading.Event(), stop=threading.Event())
        RUN.update(lanes=[], clock=0.0)
        RUN["thread"] = threading.Thread(target=_loop, args=(run_id, c), daemon=True, name=f"train-{run_id}")
        RUN["thread"].start()
        threading.Thread(target=_sample, daemon=True, name=f"train-{run_id}-lanes").start()
    return status()


def _sample(every: float = 1.0) -> None:
    """While its run lives, once a second: the run's clock, and which system is at work, as lanes [sys, kind, t0, t1] the Story draws growing.
    It holds on to the run it was started for: a sampler outliving its run must not draw into the next one.
    shortcut: lanes live in memory, so a past run's lanes are gone after a restart; store them on the run row if that matters."""
    run = RUN
    th = run.get("thread")
    last, prev = time.time(), {}
    while th is not None and th.is_alive():
        time.sleep(every)
        if run.get("thread") is not th:  # RUN is cleared and refilled in place for the next run: same dict, not our run any more
            return
        now = time.time()
        if run["pause"].is_set():
            last, prev = now, {}
            continue
        t0 = round(run["clock"], 1)
        run["clock"] += now - last
        last = now
        lanes, w, t = run["lanes"], dict(char.NOW), round(run["clock"], 1)
        if lanes and w and w == prev:  # the same work seen at the last tick too: one lane, however late this tick came (a busy machine oversleeps)
            lanes[-1][3] = t
        elif w.get("sys") is not None:
            lanes.append([w["sys"], w["kind"], t0, t])
        prev = w


def control(action: str) -> dict[str, Any]:
    if not active():
        raise RuntimeError("No run is going.")
    from harness_char import harness  # harness imports char
    if action == "stop":
        harness.CANCEL.set()  # the cycle in hand skips what it has not started, so stop lands within one command
    {"pause": RUN["pause"].set, "resume": RUN["pause"].clear, "stop": RUN["stop"].set}[action]()
    return status()


def status() -> dict[str, Any]:
    """The persona's runs, newest first, each with its log and snapshot count; a run a restart cut short says so."""
    con = _con()
    rows = con.execute("SELECT r.*, (SELECT COUNT(*) FROM train_snaps s WHERE s.run_id = r.id) AS snaps, "
                       "(SELECT COALESCE(SUM(json_array_length(json_extract(s.data, '$.examples'))), 0) FROM train_snaps s WHERE s.run_id = r.id) AS examples "
                       "FROM train_runs r WHERE persona = ? ORDER BY id DESC LIMIT 20", (char.get_profile()["name"],)).fetchall()
    con.close()
    out = []
    for r in rows:
        live = active() and RUN.get("id") == r["id"]
        st = r["status"] if live or r["status"] not in ("running", "paused") else "stopped"  # its thread died with the server
        out.append({"id": r["id"], "status": ("paused" if live and RUN["pause"].is_set() else st), "why": r["why"] or ("the app restarted" if st != r["status"] else ""),
                    "config": json.loads(r["config"]), "log": json.loads(r["log"]), "snaps": r["snaps"], "examples": r["examples"], "started": r["started_at"], "ended": r["ended_at"],
                    **({"lanes": RUN.get("lanes", []), "clock": round(RUN.get("clock", 0), 1)} if RUN.get("id") == r["id"] else {})})
    return {"active": active(), "runs": out, "defaults": DEFAULTS}


def snapshots(run_id: int) -> list[dict[str, Any]]:
    con = _con()
    rows = con.execute("SELECT step, why, data, created_at FROM train_snaps WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
    con.close()
    return [{"step": r["step"], "why": r["why"], "at": r["created_at"], **json.loads(r["data"])} for r in rows]


def dataset(run_id: int) -> str:
    """The run's examples as JSONL for a Claude fine-tune: one {"system", "messages"} per line; the same exchange once, from its latest snapshot."""
    seen: dict[str, dict[str, Any]] = {}
    words = char.world_words()
    for s in snapshots(run_id):
        for e in s["examples"]:
            if not (char.on_world(e["user"], words) or sum(bool(re.search(rf"\b{re.escape(w)}\b", e["assistant"])) for w in words) >= 3):
                continue  # drift a note kept before the world check must not be taught: a news story that names its game once is not its world
            seen[e["user"].strip().lower()] = {"system": e["system"], "messages": [{"role": "user", "content": e["user"]}, {"role": "assistant", "content": e["assistant"]}]}
    return "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in seen.values())
