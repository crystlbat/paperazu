import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from harness_char import char, space, text_forms
from pdf_research import jobs

HERE = Path(__file__).resolve().parents[2] / "harness_char"
COMMANDS, STATIC = HERE / "commands.json", HERE / "static"


def test_every_command_has_a_page_runner_and_a_surface():
    cs = json.loads(COMMANDS.read_text())
    names = {c["name"] for c in cs}
    js = (STATIC / "space.js").read_text()
    assert names == set(re.findall(r'"(/[\w-]+)":\s*\(', js[js.index("const RUN"):]))
    assert all(c["surface"] in ("both", "page") and c["does"] and isinstance(c["args"], bool) for c in cs)
    both = {c["name"] for c in cs if c["surface"] == "both"}
    assert both == {"/step", "/sleep", "/wake", "/quiet", "/curious", "/proactive", "/learn", "/pipeline", "/steer", "/rules", "/mind", "/wiring", "/report", "/become", "/rehearse", "/browse", "/song", "/start-remote", "/stop-remote"}
    alias = [a for c in cs for a in c.get("also", [])]
    assert len(alias) == len(set(alias)) and not names & set(alias)


def test_the_page_reads_the_list():
    import app
    assert TestClient(app.app).get("/char/commands").json() == json.loads(COMMANDS.read_text())


def test_text_forms_answer_without_the_page():
    assert "SEED" in text_forms.run("/pipeline")["text"].upper()
    r = text_forms.run("/steer")
    assert "persona" in r["text"].lower() and r["buttons"]
    assert text_forms.run("/dance")["text"].startswith("That one is on the page")
    assert text_forms.run("/stages")["text"] == text_forms.run("/pipeline")["text"]  # an alias runs its command
    assert "not a command" in text_forms.run("/nope")["text"]


def test_pipeline_has_a_button_per_stage():
    r = text_forms.run("/pipeline")
    assert len(r["buttons"]) == len(char.PIPELINE) and all(b["command"].startswith("/") for b in r["buttons"])


def test_steer_sets_a_dial_and_fits_from_words(monkeypatch):
    text_forms.run("/steer", "persona 0.03")
    assert char.dials()["persona"]["eps"] == 0.03
    got = []
    monkeypatch.setattr(char, "add_direction", lambda w: got.append(w) or char.steer_panel())
    text_forms.run("/steer", "fit the sea")
    assert got == ["the sea"]
    assert "no dial" in text_forms.run("/steer", "nothing 0.1")["text"]


def test_modes_and_learn(monkeypatch):
    text_forms.run("/quiet")
    assert char.mode() == "quiet"
    text_forms.run("/wake")
    assert char.mode() == "curious"
    was = text_forms.learning()
    assert "on" in text_forms.run("/learn")["text"] and text_forms.learning() != was
    text_forms.run("/learn")
    assert text_forms.learning() == was


def test_step_busy_is_said(monkeypatch):
    monkeypatch.setattr(char, "rest", lambda **kw: {"busy": True})
    assert text_forms.run("/step")["text"] == "I'm already working on a step."
    seen = {}
    monkeypatch.setattr(char, "rest", lambda **kw: seen.update(kw) or {"done": False, "kind": "reflect", "topic": "Irene", "note": "She outwitted him."})
    assert "Irene" in text_forms.run("/step")["text"] and seen["on_char"] and seen["n"] == 1


def test_rules_from_words_and_removal(monkeypatch):
    raw = {"name": "brackets", "kind": "count", "pattern": "(", "past": 5, "past_say": "don't say ()"}
    monkeypatch.setattr(jobs, "complete", lambda s, m, **kw: json.dumps({"reply": "", "vars": [raw]}))
    made = text_forms.run("/rules", "count ( in its replies, when it reaches 5 tell it don't say ()")
    assert "brackets" in made["text"] and [v["name"] for v in char.mine()] == ["brackets"]
    listed = text_forms.run("/rules")
    assert "in its replies" in listed["text"] and listed["buttons"] == [{"label": "Remove brackets", "command": "/rules", "arg": "remove brackets"}]
    gone = text_forms.run("/rules", "remove brackets")
    assert "brackets" in gone["text"] and char.mine() == [] and not space.variables()


def test_wiring_lists_instructions_with_a_remove_each():
    char.add_instruction("don't say ()")
    r = text_forms.run("/wiring")
    assert "don't say ()" in r["text"] and r["buttons"][0]["command"] == "/wiring" and r["buttons"][0]["arg"].startswith("remove ")
    text_forms.run("/wiring", r["buttons"][0]["arg"])
    assert char.instructions() == []


def test_mind_and_report_are_text():
    char.add_memory("Reflection: Irene", "She outwitted him.", source="reflection")
    assert "She outwitted him." in text_forms.run("/mind")["text"]
    assert text_forms.run("/report")["text"]


def test_browse_without_chrome_searches(monkeypatch):
    from shared import websearch
    monkeypatch.setattr(text_forms, "has_chrome", lambda: False)
    monkeypatch.setattr(websearch, "search", lambda s, q: {"results": [{"title": "Jarvis", "url": "https://en.wikipedia.org/wiki/J.A.R.V.I.S.", "snippet": "An AI."}]})
    r = text_forms.run("/browse", "check about jarvis")
    assert "Jarvis" in r["text"] and "wikipedia" in r["text"]
    assert "web task" in text_forms.run("/browse")["text"]
