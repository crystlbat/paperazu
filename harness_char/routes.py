"""Routes for the live character: the Dot space, /char, the harness cycle, training, the verse, and chibi forms."""
import re
import time
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse


from harness_char import browse, char, chibi, clock, harness, rehearse, space, text_forms, train, verse
from shared import llm, settings

router = APIRouter()


@router.get("/space")
def get_space() -> dict[str, Any]:
    return space.state()


@router.get("/space/notes")
def get_space_notes() -> dict[str, Any]:
    return {"notes": space.all_notes()}


@router.post("/space/say")
def space_say(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(422, detail="Say something to Dot.")
    return space.say(text)


@router.delete("/space/vars/{var_id}")
def space_remove_var(var_id: int) -> dict[str, Any]:
    if not space.remove_var(var_id):
        raise HTTPException(404, detail="That variable is gone.")
    return space.state()


@router.delete("/space")
def space_clear() -> dict[str, Any]:
    space.clear()
    return space.state()


@router.get("/char")
def char_entry(request: Request) -> Any:
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(url="/#char")
    return char.state()


@router.get("/char/commands")
def char_commands() -> list[dict[str, Any]]:
    """Every slash command: name, aliases, what it does, whether it takes words, and where it runs (both, or the page only)."""
    return text_forms.COMMANDS


@router.post("/char/command")
def char_command(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """A command run on the server and answered in text: {"name": "/pipeline", "arg": ""} -> {"text", "buttons"}."""
    return text_forms.run(str(body.get("name") or ""), str(body.get("arg") or ""))


@router.get("/char/notes")
def get_char_notes() -> dict[str, Any]:
    return {"notes": char.all_notes()}


@router.get("/char/questions")
def get_char_questions() -> dict[str, Any]:
    return {"questions": char.get_questions()}


@router.post("/char/say")
def char_say(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(422, detail="Say something to Jarvis.")
    learn_mode = bool(body.get("learn_mode") or False)
    return char.say(text, learn_mode=learn_mode, answering=bool(body.get("answering")))


@router.post("/space/preview")
def space_preview(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """How a rule sentence would be read, without saving it."""
    return {"rules": space.preview(str(body.get("text") or "")[:600])}


@router.post("/char/speak")
def char_speak(body: dict[str, Any] = Body(...)) -> Response:
    try:
        return Response(char.speak(str(body.get("text") or "")), media_type="audio/mpeg")
    except Exception as e:  # e.g. "The loaded model cannot answer in speech."
        raise HTTPException(503, detail=f"No speaking model: {getattr(e, 'read', lambda: str(e).encode())()[:200].decode(errors='ignore')}")


@router.get("/char/mind")
def char_mind() -> dict[str, Any]:
    return char.mind()


@router.get("/char/mesh")
def char_mesh() -> dict[str, Any]:
    return char.mesh()


@router.post("/char/creatures/asker")
def char_asker() -> dict[str, Any]:
    return {"asked": char.asker(), "open": char._open_questions(char._start())}


@router.post("/char/creatures/pruner")
def char_pruner() -> dict[str, Any]:
    return char.pruner()


@router.post("/char/creatures/sorter")
def char_sorter(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return char.sorter(int(body.get("limit") or 1))


@router.get("/char/pipeline")
def char_pipeline() -> dict[str, Any]:
    """Where the live character is in seed, gather, prune, fit, steer: each stage's state and counts, read from its own rows."""
    return char.pipeline()


@router.get("/char/steer")
def char_steer() -> dict[str, Any]:
    """The steering panel: the chat engine, whether it can steer, and each vector's strength and range."""
    return char.steer_panel()


@router.post("/char/steer/dial")
def char_steer_dial(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Turn one vector up or down ({"id", "eps"}; "world" with eps null goes back to auto), or take a direction off ({"id", "remove": true})."""
    try:
        return char.set_steer_dial(str(body.get("id") or ""), body.get("eps"), remove=bool(body.get("remove")))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, detail=str(e))


@router.post("/char/steer/direction")
def char_steer_direction(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Fit a new direction from words ({"words": "calmer"}) and switch it on: about 20 s the first time."""
    try:
        return char.add_direction(str(body.get("words") or ""))
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, detail=str(e))


@router.post("/char/steer/fit")
def char_steer_fit(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Fit the world and truth vectors for each named in-process model in turn (default: the steerable model this machine runs)."""
    try:
        return {"fits": train.fit_all([str(m) for m in body.get("models") or [llm.steer_model(settings.get_all())]])}
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, detail=str(e))


@router.post("/char/polish")
def char_polish(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Prune the old notes on one engine (default: the saved model); the next fit refits the truth concept from what is left."""
    model = (body.get("model") or "").strip()
    if llm.is_steer(model):
        raise HTTPException(400, "polish on a server engine (dory or an Unsloth model), not an in-process MLX model")
    if model:
        llm.ensure(settings.get_all(), model)
        settings.OVERRIDE["model_name"] = model
    try:
        out = char.polish()
    finally:
        settings.OVERRIDE.pop("model_name", None)
    return out


@router.post("/char/reflect")
def char_reflect(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return char.reflect(on_char=bool(body.get("char")))


@router.get("/char/systems")
def char_systems() -> dict[str, Any]:
    return char.systems()


@router.post("/char/systems")
def char_set_system(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        char.set_system(int(body.get("id", -1)), bool(body.get("on")))
    except ValueError as e:
        raise HTTPException(404, detail=str(e))
    return char.systems()


_model_seen: dict[str, Any] = {}  # the last model status and when, so polling the engines does not list the models each time


def _model() -> tuple[bool, str]:
    if time.time() - _model_seen.get("t", 0) > 10:
        _model_seen.update(llm.model_status(settings.get_all()), t=time.time())
    return _model_seen["status"] == "ready", _model_seen["label"]


@router.get("/char/engines")
def char_engines() -> dict[str, Any]:
    return char.engines(*_model())


@router.post("/char/dial")
def char_dial(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        return {"dial": char.set_dial(float(body.get("curiosity"))), "disposition": char.disposition()}
    except (TypeError, ValueError):
        raise HTTPException(422, detail="curiosity must be a number from 0 to 3")


@router.get("/char/note/{note_id}")
def char_note(note_id: int) -> dict[str, Any]:
    try:
        return char.note(note_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/char/journal")
def char_journal() -> dict[str, Any]:
    """Its study journal, newest page first."""
    return {"pages": char.journal()}


@router.get("/char/train")
def char_train() -> dict[str, Any]:
    """The live persona's training runs, newest first, with their logs."""
    return train.status()


@router.post("/char/train")
def char_train_do(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """start (with minutes, lo, hi, max_steps), pause, resume or stop a training run."""
    action = str(body.get("action") or "start")
    try:
        return train.start(body) if action == "start" else train.control(action)
    except (RuntimeError, KeyError, ValueError) as e:
        raise HTTPException(409, detail=str(e) if not isinstance(e, KeyError) else f"no action {action}")


@router.get("/char/train/{run_id}/snapshots")
def char_train_snaps(run_id: int) -> dict[str, Any]:
    return {"snapshots": train.snapshots(run_id)}


@router.get("/char/train/{run_id}/dataset.jsonl")
def char_train_dataset(run_id: int) -> Response:
    """The run's fine-tuning set: JSONL, one {"system", "messages"} example per line."""
    return Response(train.dataset(run_id), media_type="application/jsonl", headers={"Content-Disposition": f'attachment; filename="{char.get_profile()["name"].replace(" ", "-").lower()}-run-{run_id}.jsonl"'})


@router.post("/char/you")
def char_you(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Tell it who you are in your own words (`about`), or make it forget one thing it learned about you (`forget`: name, theirs, mine, role, work)."""
    return {"you": char.set_you(body.get("about") if "about" in body else None, body.get("forget"))}


@router.get("/char/letter")
def char_letter() -> dict[str, Any]:
    return char.letter()


@router.post("/char/letter")
def char_letter_answer(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """[{id, text, skip}]: your answers to its letter; blank ones wait for the next letter."""
    return char.answer_letter(list(body.get("answers") or []))


@router.get("/char/tools")
def char_tools() -> dict[str, Any]:
    """Its tools as a graph, wired into its mesh: what each step made, which feeds which, and the model they run on."""
    return char.toolnet(char.mesh()["nodes"])


@router.get("/char/life")
def char_life() -> dict[str, Any]:
    """Its needs, mood shifts, wants and trust."""
    return char.life()


@router.post("/char/want/{want_id}")
def char_want(want_id: int, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Give it what it asked for (the gift becomes a note it reads), or let the want go (no gift)."""
    w = char.give_want(want_id, str(body.get("gift") or ""))
    if w is None:
        raise HTTPException(404, detail="no such want")
    return w


@router.get("/char/report")
def char_report() -> dict[str, Any]:
    return {**char.report(*_model()), "harness_loop": harness.totals(), "cycles": harness.cycles(30), "mode": char.mode(), "tracker": char.tracker(),
            "race": verse.live_race(), "train": train.status(), "letter": char.letter(), "now": dict(char.NOW),
            "model_name": (lambda c: c.chat_model or c.model_name or "")(settings.get_all()), "models": [m for m in _model_seen.get("models", []) if "embed" not in m.lower()]}  # an embedding model cannot think: picking one breaks every reply


@router.post("/char/cycle")
def char_cycle(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        budget = max(1, min(12, int(body.get("budget") or harness.BUDGET)))
    except (TypeError, ValueError):
        raise HTTPException(422, detail="budget must be a whole number")
    try:
        return harness.cycle(budget)
    except RuntimeError as e:
        raise HTTPException(409, detail=str(e))


@router.get("/char/rehearse")
def char_rehearsal() -> dict[str, Any]:
    """The live persona's latest rehearsal, or {} before its first."""
    return rehearse.last() or {}


@router.post("/char/rehearse")
def char_rehearse(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Rehearse its personality: the prompted take, and the trained model named in `model` (optional) with no persona prompt."""
    try:
        return rehearse.run(str(body.get("model") or "").strip())
    except RuntimeError as e:
        raise HTTPException(409, detail=str(e))


@router.get("/char/cycles")
def char_cycles(limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
    return {"cycles": harness.cycles(limit)}


@router.get("/char/browse")
def char_browse() -> dict[str, Any]:
    """The browse in hand: task, intent, plan, each step as it happens, the page it is on, and its opinion."""
    return browse.status()


@router.get("/char/browse/frame")
def char_browse_frame() -> Response:
    """The browser's picture right now, one JPEG: the page asks again when it has drawn it (an MJPEG <img> stays blank in some browsers)."""
    d = browse.DRIVER.get("d")
    if not (d and d.alive() and d.frame):
        raise HTTPException(404, detail="Its browser is not open.")
    return Response(d.frame, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/char/browse/live")
def char_browse_live() -> StreamingResponse:
    """The browser's live picture, as MJPEG for an <img> on Dot's screen."""
    return StreamingResponse(browse.frames(), media_type="multipart/x-mixed-replace; boundary=frame", headers={"Cache-Control": "no-store"})


@router.get("/char/browse/recipes")
def char_recipes() -> dict[str, Any]:
    """How it knows to do things on each site: learned from browses that worked, or taught by you."""
    return {"recipes": browse.recipes(), "commands": browse.status()["commands"]}


@router.post("/char/browse/recipes")
def char_recipe_save(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Teach or change a recipe: {site, steps}. Steps are checked like a plan."""
    try:
        return browse.save_recipe(str(body.get("site") or ""), str(body.get("steps") or ""))
    except ValueError as e:
        raise HTTPException(422, detail=str(e))


@router.delete("/char/browse/recipes/{site:path}")
def char_recipe_forget(site: str) -> dict[str, Any]:
    if not browse.forget_recipe(site):
        raise HTTPException(404, detail="no recipe for that site")
    return {"ok": True}


@router.post("/char/browse")
def char_browse_do(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """start (task), replan (note), go (plan: the commands as you edited them), stop, close (the browser), you (kind, x, y, text), or ask."""
    action = str(body.get("action") or "start")
    try:
        if action == "start":  # auto and plan: /tag-browse opens a page and goes, with no plan to approve
            return browse.start(str(body.get("task") or ""), auto=bool(body.get("auto")), plan=str(body.get("plan") or ""))
        if action == "replan":
            return browse.replan(str(body.get("note") or ""))
        if action == "go":
            return browse.go(body.get("plan") if isinstance(body.get("plan"), str) else None)
        if action == "stop":
            return browse.stop()
        if action == "close":
            return browse.close_browser()
        if action == "you":  # you, on its screen: click, scroll or type, between its own steps
            return browse.yours(str(body.get("kind") or ""), float(body.get("x") or 0), float(body.get("y") or 0), str(body.get("text") or ""))
        if action == "ask":
            return browse.ask()
        if action == "fit":  # the panel it is shown in: its page takes that shape
            return browse.fit(float(body.get("w") or 0), float(body.get("h") or 0))
    except ValueError as e:
        raise HTTPException(422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(409, detail=str(e))
    raise HTTPException(422, detail=f"no action {action}")


@router.get("/model/swap")
def model_swap() -> dict[str, Any]:
    return dict(llm.SWAP)


@router.get("/char/discord")
def char_discord() -> dict[str, Any]:
    """Whether the phone is connected over Discord and whether a reply for it is being made now (the page's Discord chip)."""
    from harness_char import discord_bot  # here: discord.py loads only when asked
    return discord_bot.status()


@router.get("/char/clock")
def char_clock() -> dict[str, Any]:
    """The server's idle-learning clock for the Controls page: its pace, quiet hours and cap, and what it ran today."""
    s, st = settings.get_all(), clock.state()
    return {"idle_steps_per_hour": s.idle_steps_per_hour, "quiet_hours": s.quiet_hours, "idle_daily_cap": s.idle_daily_cap,
            "done_today": st["done_today"], "last": st["last"].isoformat(timespec="minutes") if st["last"] else None, "quiet_now": clock.quiet(clock._now(), s.quiet_hours)}


@router.post("/char/rest")
def char_rest(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    if body.get("char") and train.active() and not body.get("only"):  # a training run is driving it: idle learning stands aside, one step at a time
        return {"done": True, "kind": "", "topic": "", "note": "", "why": "a training run is driving it", "training": True, "questions": char._open_questions(char._start())[::-1][:3], "graph": char.graph()}
    if body.get("char") and browse.active() and not body.get("only"):  # browsing holds the model: idle learning waits
        return {"done": True, "kind": "", "topic": "", "note": "", "why": "it is browsing", "questions": char._open_questions(char._start())[::-1][:3], "graph": char.graph()}
    if body.get("char") and char.mode() == "planner" and not body.get("only"):  # planner mode: idle time runs one harness cycle instead of the rule loop; a step you ask for by name still runs
        try:
            c = harness.cycle()
        except RuntimeError as e:
            c = {"busy": str(e), "executed": []}
        did = [x for x in c["executed"] if x["outcome"] == "ok"]
        return {"done": not did, "kind": "cycle", "topic": f"cycle {c.get('cycle', '')}".strip(), "note": " · ".join(x["cmd"] for x in did),
                "cycle": c, "questions": char._open_questions(char._start())[::-1][:3], "graph": char.graph()}
    only = body.get("only")
    if only is not None and only not in char.SYS_OF:
        raise HTTPException(422, detail=f"no step called {only}")
    r = char.rest(on_char=bool(body.get("char")), n=None if body.get("n") is None else int(body["n"]), force=bool(body.get("force")), only=only)
    if r.get("busy"):  # the server's clock (or another page) is running a step: one at a time, so this one is refused, not queued
        return {"busy": True, "done": True, "kind": "", "topic": "", "note": "", "why": "it is already working on a step"}
    return r


@router.get("/verse")
def verse_page() -> RedirectResponse:
    return RedirectResponse("/#verse")


@router.get("/verse/personas")
def verse_list() -> dict[str, Any]:
    return verse.personas()


@router.post("/verse/enter")
def verse_enter(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        p = verse.enter(str(body.get("name") or ""))
    except KeyError:
        raise HTTPException(404, detail="There is no persona by that name.")
    char._engine("persona", "ok", f"entered {p['name']}")
    return verse.personas()


@router.post("/verse/new")
def verse_new(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    who = str(body.get("who") or "").strip()
    if not who:
        raise HTTPException(422, detail="Name who it should become.")
    if who.startswith("/") or not any(c.isalpha() for c in who):  # a slash command typed in the wrong box once made a persona called "/Step"
        raise HTTPException(422, detail="That looks like a command, not someone to become.")
    _, said = char.become_persona(who)  # puts the live one away first, then looks the new one up
    return {**verse.personas(), "said": said}  # says so when the model was down and it got a generic voice


@router.post("/verse/reset")
def verse_reset(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Delete every persona and all they learned, then (when `then` names someone) become them fresh."""
    verse.reset_all()
    said = char.become_persona(str(body["then"]))[1] if body.get("then") else "reset"
    for p in verse.personas()["personas"]:  # becoming someone puts the blank placeholder away: it is not a persona of yours
        if not p["live"] and p["name"] == "Dot":
            verse.delete("Dot")
    return {**verse.personas(), "said": said}


@router.delete("/verse/personas/{name:path}")  # :path so a name with a "/" in it can still be deleted
def verse_delete(name: str) -> dict[str, Any]:
    try:
        verse.delete(name)
    except KeyError:
        raise HTTPException(404, detail="There is no persona by that name.")
    except ValueError as e:
        raise HTTPException(409, detail=str(e))
    return verse.personas()


@router.get("/char/chibi/refs")
def char_chibi_refs() -> dict[str, Any]:
    """Chibi pictures of the live persona from an image search, to pour Dot into."""
    p = char.get_profile()
    return {"refs": chibi.find_refs(p["name"], p["persona"])}


@router.post("/char/chibi/pick")
def char_chibi_pick(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Pour Dot into the picture at `url` (its `thumb` if the site refuses); an empty url goes back to the drawn look."""
    p = char.get_profile()
    try:
        return chibi.pick(p["name"], str(body.get("url") or ""), str(body.get("thumb") or ""), p["look"])
    except ValueError as e:
        raise HTTPException(422, detail=str(e))


@router.post("/char/chibi/cut")
def char_chibi_cut(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Trace round its picture's figure, so the background is left out; no outline goes back to cutting it out by itself."""
    try:
        return chibi.set_cut(char.get_profile()["name"], body.get("outline") or [])
    except ValueError as e:
        raise HTTPException(422, detail=str(e))


@router.post("/char/chibi/eyes")
def char_chibi_eyes(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Mark where its picture's eyes are, so it can blink and make faces with them; no eyes goes back to finding them by itself."""
    try:
        return chibi.set_eyes(char.get_profile()["name"], body.get("eyes") or [])
    except ValueError as e:
        raise HTTPException(422, detail=str(e))


@router.get("/char/chibi/saved")
def char_chibi_saved() -> dict[str, Any]:
    """The forms it has learned before, to switch between."""
    return {"refs": chibi.saved()}


@router.get("/char/chibi/image/{name}")
def char_chibi_image(name: str) -> FileResponse:
    if not re.fullmatch(r"[0-9a-f]{16}\.(png|jpg|webp|gif)", name) or not (chibi.image_dir() / name).is_file():
        raise HTTPException(404)
    return FileResponse(chibi.image_dir() / name)


@router.get("/char/chibi")
def char_chibi(name: str = "") -> dict[str, Any]:
    """The look Dot's chibi form takes for a persona (the live one by default), from a reference looked up on the web once and stored."""
    p = char.get_profile()
    if name and name != p["name"]:
        try:
            p = verse.profile(name)
        except KeyError:
            raise HTTPException(404, detail="There is no persona by that name.")
    return chibi.reference(p["name"], p["look"], p["persona"])


@router.get("/char/monitor")
def char_monitor() -> dict[str, Any]:
    return {**char.monitor(), "growth": rehearse.history()}


@router.post("/char/tint")
def char_tint(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    tint = str(body.get("tint") or "")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", tint):
        raise HTTPException(422, detail="Pick a colour.")
    p = char.get_profile()
    char.update_profile(p["name"], p["persona"], p["look"], tint)
    return char.state()


@router.get("/char/wiring")
def char_wiring() -> dict[str, Any]:
    return char.wiring()


@router.post("/char/wiring")
def char_wire(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        if body.get("correction"):
            char.set_correction(str(body["correction"]), bool(body.get("accept")))
            return char.wiring()
        if body.get("mode"):
            char.set_mode(str(body["mode"]))
            return char.wiring()
        return char.wire(str(body.get("text") or ""))
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/char/correction")
def char_correction(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        char.answer_correction(str(body.get("text") or ""))
    except ValueError as e:
        raise HTTPException(400, detail=str(e))
    return char.wiring()


@router.post("/char/tracker")
def char_tracker(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        return char.set_tracker(body.get("sleep_at"), body.get("max"))
    except (TypeError, ValueError):
        raise HTTPException(422, detail="sleep_at and max must be numbers")


@router.delete("/char/correction")
def char_skip_correction() -> dict[str, Any]:
    char.skip_correction()
    return char.wiring()


@router.delete("/char/instructions/{note_id}")
def char_remove_instruction(note_id: int) -> dict[str, Any]:
    if not char.remove_instruction(note_id):
        raise HTTPException(404, detail="No such instruction.")
    return char.wiring()


@router.delete("/char/vars/{var_id}")
def char_remove_var(var_id: int) -> dict[str, Any]:
    if not char.remove_var(var_id):
        raise HTTPException(404, detail="That variable is gone.")
    return char.state()


@router.delete("/char")
def char_clear() -> dict[str, Any]:
    char.clear()
    return char.state()
