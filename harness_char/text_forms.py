"""The slash commands in text: each one run on the server and answered as words and buttons, for a door with no page (Discord).
The list itself is commands.json, which the page reads too; a command for the scene itself says where the page is."""
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

from harness_char import browse, char, harness, rehearse, space, train
from shared import llm, settings, websearch

COMMANDS: list[dict[str, Any]] = json.loads((Path(__file__).resolve().parent / "commands.json").read_text(encoding="utf-8"))
PAGE = "http://127.0.0.1:8765/#char"
LEARN = {"on": False}  # learn mode: the page keeps its own; this one is for chat that comes in by text
DID = {"reflect": "Read about", "wonder": "Wondered about", "ask": "Asked", "plan": "Planned", "goal": "Set a goal", "check": "Checked", "fold": "Folded",
       "extract": "Picked names from", "speculate": "Guessed about", "fill": "Filled in", "cycle": "Ran"}
Out = dict[str, Any]


def find(name: str) -> dict[str, Any] | None:
    n = "/" + name.strip().lower().lstrip("/").replace(" ", "-")
    return next((c for c in COMMANDS if c["name"] == n or n in c.get("also", [])), None)


def learning() -> bool:
    return LEARN["on"]


def _out(text: str, buttons: list[tuple[str, str, str]] = ()) -> Out:
    return {"text": text.strip(), "buttons": [{"label": l[:80], "command": c, "arg": a} for l, c, a in buttons]}


def has_chrome() -> bool:
    """A window /browse can drive: Google Chrome (the Mac) or Playwright's Chromium (the Deck); without one a browse is a web search."""
    return browse.window()


def _mode(m: str, does: str) -> Callable[[str], Out]:
    def run(_: str) -> Out:
        char.set_mode(m)
        return _out(does)
    return run


def _step(_: str) -> Out:
    r = char.rest(on_char=True, n=1, force=True)
    if r.get("busy"):
        return _out("I'm already working on a step.")
    if r.get("done"):
        return _out(f"Nothing to do just now{': ' + r['why'] if r.get('why') else '.'}")
    line = f"{DID.get(r.get('kind', ''), 'Learned')} {r.get('topic', '')}".strip()
    return _out(f"{line}{': ' + r['note'][:600] if r.get('note') else '.'}" + (f"\n{r['said']}" if r.get("said") else ""))


def _learn(_: str) -> Out:
    LEARN["on"] = not LEARN["on"]
    return _out("Learn mode on: what you ask, it researches." if LEARN["on"] else "Learn mode off.")


ACTS = {"seed": ("Become someone", "/become", ""), "gather": ("Run a step", "/step", ""), "prune": ("See what it kept", "/mind", ""),
        "fit": ("Refit vectors", "/pipeline", "fit"), "steer": ("Open steering", "/steer", "")}


def _pipeline(arg: str) -> Out:
    said = ""
    if arg.strip() == "fit":
        train.fit_all([llm.steer_model(settings.get_all())])
        said = "Refitted its world and truth vectors.\n\n"
    d = char.pipeline()
    lines = [f"{d['who']} · pipeline"] + [f"{i}. {s['name'].upper()} ({'now' if s['state'] == 'now' else 'done' if s['done'] else 'to do'}): {s['about']} {' · '.join(s['counts'])}"
                                         for i, s in enumerate(d["stages"], 1)]
    return _out(said + "\n".join(lines), [(f"{s['name']}: {ACTS[s['key']][0]}", *ACTS[s["key"]][1:]) for s in d["stages"]])


def _steer(arg: str) -> Out:
    w = arg.split(None, 1)
    said = ""
    if w and w[0] == "fit":
        r = char.add_direction(w[1] if len(w) > 1 else "")
        said = f"“{w[1]}” is on, gently.\n\n"
    elif w and w[0] == "remove" and len(w) > 1:
        r = char.set_steer_dial(w[1].strip(), remove=True)
    elif w:
        eps = w[1].strip() if len(w) > 1 else ""
        r = char.set_steer_dial(w[0], None if eps in ("", "auto") else float(eps))
    r = char.steer_panel()
    pct = lambda v: "auto" if v is None else f"{v:+.3f}"
    lines = [f"**{'Steering' if r['steerable'] else 'Not steerable:'}** {llm.short_name(r['model']) if r['model'] else 'no model'}"]
    lines += [f"• {v['label']} (`{v['id']}`): **{'auto' if v.get('auto') else pct(v['eps'])}**, from {v['min']:g} to {v['max']:g}" for v in r["vectors"]]
    lines.append("Set one: `/steer <id> <strength>`. Fit a new one: `/steer fit <words>`.")
    buttons = []
    for v in r["vectors"]:  # a dial is kept even while the engine cannot steer: it applies once one can
        step, now = round((v["max"] - v["min"]) / 4, 4), v["eps"] or 0.0
        buttons += [(f"{v['label'][:60]} −", "/steer", f"{v['id']} {round(max(v['min'], now - step), 4)}"), (f"{v['label'][:60]} +", "/steer", f"{v['id']} {round(min(v['max'], now + step), 4)}")]
    return _out(said + "\n".join(lines), buttons[:25])


def _rules(arg: str) -> Out:
    said = ""
    if arg.lower().startswith("remove "):
        gone = space.forget(arg)
        said = f"Removed {', '.join(v['name'] for v in gone)}." if gone else "There was nothing to remove."
    elif arg:
        got = space._make(arg)
        said = got[0] if got else "I can't read that as a rule yet. Try: when I say X 3 times, say Y."
    rules = char.mine()
    lines = [f"{v['name']}: {v['about']}" for v in rules] or ["No rules yet. Teach one: /rules when I say ace of spades 3 times, say best gun."]
    return _out((said + "\n\n" if said else "") + "\n".join(lines), [(f"Remove {v['name']}", "/rules", f"remove {v['name']}") for v in rules][:25])


def _mind(_: str) -> Out:
    m = char.mind()
    counts: dict[str, int] = {}
    for r in m["memories"]:
        counts[r["source"]] = counts.get(r["source"], 0) + 1
    notes = [r for r in m["memories"] if r["source"] == "reflection" or r["source"].startswith("job:")][:5]
    lines = [f"{m['who']}'s mind: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) + f"; {len(m['open'])} open questions."]
    lines += [f"• {r['title'].split(': ', 1)[-1]}: {r['content'][:300]}" for r in notes] or ["No notes yet."]
    return _out("\n".join(lines))


def _wiring(arg: str) -> Out:
    said = ""
    if arg.startswith("remove "):
        said = "Removed.\n\n" if arg[7:].strip().isdigit() and char.remove_instruction(int(arg[7:])) else "That one is gone already.\n\n"
    w, told = char.wiring(), char.instructions()
    lines = [f"{w['who']} · mode {w['mode']} · {w['open']} open questions" + (f" · next: {w['next']}" if w.get("next") else "")]
    lines += [f"S{s['id']} {s['name']}: {'on' if s['on'] else 'off'}" if "id" in s else "" for s in w.get("systems", [])]
    lines += [f"Corrections: {', '.join(c.get('kind', '') + ' ' + c.get('state', '') for c in w['corrections'])}"] if w.get("corrections") else []
    lines += ["You told it:"] + [f"• {i['text']}" for i in told] if told else ["No standing instructions."]
    return _out(said + "\n".join(x for x in lines if x), [(f"Remove: {i['text'][:60]}", "/wiring", f"remove {i['id']}") for i in told][:25])


def _report(_: str) -> Out:
    r, loop = char.report(True, ""), harness.totals()
    t, L, c = r["totals"], r["learned"], r["corrections"]
    return _out(f"{r['who']} since {r['since'] or 'the start'}:\n"
                f"Steps {t['steps']} ({t['ok']} ok, {t['skipped']} skipped, {t['failed']} failed), {t['replies']} replies, {loop['cycles_run']} planner cycles.\n"
                f"Learned {L['notes']} notes ({L['verified']} verified, {L['rejected']} rejected), {L['names']} names, {L['questions']} questions ({L['answered']} answered).\n"
                f"Corrections: {c['reviewed']} reviewed, {c['mistakes']} mistakes, {c['instructions']} instructions, {c['prompt_fixes']} prompt fixes.")


def _become(arg: str) -> Out:
    if not arg.strip():
        return _out("Who should it become? /become Irene Adler")
    prof, said = char.become_persona(arg)
    return _out(f"I am {prof['name']} now ({said}).")


def _rehearse(arg: str) -> Out:
    r = rehearse.run(arg.strip())
    pct = lambda v: "not graded" if v is None else f"{round(v * 100)}%"
    take = lambda n, t: f"{n}: {pct(t['score'])} on held-out questions (practice {pct(t.get('practice'))}). " + "; ".join(f"{k} {pct(v)}" for k, v in t["traits"].items())
    p, tr = r["takes"]["prompted"], r["takes"].get("trained")
    lines = [take("With its prompt", p)] + ([take(f"{r['trained_model']}, no prompt", tr)] if tr else [])
    if tr and p["score"] is not None and tr["score"] is not None:
        lines.append(f"Learned into the model: {pct(tr['score'] / (p['score'] or 1))} of what the prompt gets.")
    return _out("\n".join(lines))


def _browse(arg: str) -> Out:
    task = arg.strip()
    if not task:
        st = browse.status()
        if not st.get("task"):
            return _out("Give me a web task, like: /browse open wikipedia and check about jarvis.")
        steps = [f"• {x.get('text') or x.get('cmd') or ''}" for x in st.get("steps", [])][-8:]
        return _out("\n".join([f"Browsing: {st['task']} ({st.get('status', '')})", *steps] + ([f"What I think: {st['opinion']}"] if st.get("opinion") else [])))
    if (want := _music().intent(task)) and want[0] == "play":  # a song: offer to play it on the Deck rather than browse for links
        return _music().offer(want[1])
    if has_chrome():  # the window stays where it is; it goes without waiting for a Go
        st = browse.start(task, auto=True)
        return _out(f"On it, in its window: {st.get('task', task)}. Ask /browse for how it goes, or watch: {PAGE}")
    found = websearch.search(settings.get_all(), task)
    hits = [f"• [{r['title'][:90]}](<{r['url']}>): {r.get('snippet', '')[:160]}" for r in found.get("results", [])[:5]]  # <url>: no link preview each
    if not hits:
        return _out(found.get("note") or "Nothing came back for that.")
    return _out("\n".join([f"**Searched the web for:** {task}", *hits]))


RUN: dict[str, Callable[[str], Out]] = {
    "/step": _step, "/learn": _learn, "/pipeline": _pipeline, "/steer": _steer, "/rules": _rules, "/mind": _mind, "/wiring": _wiring,
    "/report": _report, "/become": _become, "/rehearse": _rehearse, "/browse": _browse,
    "/sleep": _mode("sleeping", "Asleep: no replies and no learning. /wake wakes it."), "/wake": _mode("curious", "Awake: it answers again and learns while idle."),
    "/quiet": _mode("quiet", "Quiet: it only answers you and never learns by itself."), "/curious": _mode("curious", "Curious: it learns by itself while you are idle."),
    "/proactive": _mode("proactive", "Proactive: it learns, and tells you what it found."),
    "/song": lambda a: _music().run(a) if a else _out("Name a song, like: /song bohemian rhapsody. /song stop ends it."),
    "/start-remote": lambda _: _out(_bot().start_remote()), "/stop-remote": lambda _: _out(_bot().stop_remote()),
}


def _music() -> Any:
    from harness_char import music
    return music


def _bot() -> Any:
    from harness_char import discord_bot  # here: it imports this module
    return discord_bot


def run(name: str, arg: str = "") -> Out:
    """A command by name or alias, with its words: {"text", "buttons": [{"label", "command", "arg"}]}. A failure is said, never raised."""
    c = find(name)
    if c is None:
        return _out(f"{name} is not a command.")
    if c["surface"] == "page" or c["name"] not in RUN:
        return _out(f"That one is on the page: {PAGE}")
    try:
        return RUN[c["name"]](" ".join((arg or "").split()))
    except (ValueError, RuntimeError, llm.ModelError) as e:
        return _out(f"I couldn't do that: {str(e) or type(e).__name__}")
