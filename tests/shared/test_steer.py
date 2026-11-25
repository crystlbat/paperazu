import json
import types

import numpy as np
import pytest

from shared import steer


def test_rfm_finds_the_direction_the_labels_hang_on():
    rng = np.random.default_rng(1)
    n, d = 120, 64
    true = rng.standard_normal(d)
    true /= np.linalg.norm(true)
    y = np.array([1] * (n // 2) + [0] * (n // 2))
    X = rng.standard_normal((n, d)) + np.outer(y * 3.0, true)  # the concept shifts its texts along one direction, the rest is noise
    v, r = steer.rfm(X, y)
    assert abs(np.linalg.norm(v) - 1) < 1e-6
    assert v @ true > 0.8 and r > 0.7  # found it, and signed toward the concept
    v2, _ = steer.rfm(X, 1 - y)
    assert v2 @ true < -0.8  # flip the labels and the direction flips


def test_the_steer_engine_is_a_model_like_dory_and_unsloth(monkeypatch):
    from shared import llm, settings
    got = {}

    def gen(messages, on, max_tokens=0, temp=0.0, **k):
        got.update(messages=messages, on=dict(on))
        return "<think>hm</think>Guardian reporting."

    monkeypatch.setattr(steer, "generate", gen)
    monkeypatch.setattr(steer, "_M", {"name": steer.MODEL})  # already loaded: no real weights in a test
    s = settings.get_all().model_copy(update={"model_name": llm.STEER})
    assert llm.chat(s, [{"role": "user", "content": "hi"}]) == "Guardian reporting."  # no server: in-process, thinking stripped
    assert got["on"] == {}  # outside the harness's executor nothing is steered
    monkeypatch.setattr(steer, "mlx_available", lambda: True)
    monkeypatch.setattr(llm, "_model_status", lambda s: {"status": "not_running", "label": "Model not running", "models": []})
    st = llm.model_status(s)
    assert llm.STEER in st["models"] and st["status"] == "ready"  # on offer even with Unsloth down


def test_only_one_engine_holds_a_model_at_a_time(monkeypatch):
    from shared import llm, settings
    calls, state, active = [], {"loaded": False}, ["unsloth/Qwen"]

    def api(s, method, path, body=None, timeout=10):
        calls.append((method, path, body))
        if path == "load":
            active[0] = body["model_path"]
        return {"active_model": active[0], "loaded": [active[0]], "loading": []} if path == "status" else {}

    monkeypatch.setattr(llm, "_api", api)
    monkeypatch.setattr(steer, "_M", {})
    monkeypatch.setattr(steer, "loaded", lambda: state["loaded"])
    monkeypatch.setattr(steer, "load", lambda name=steer.MODEL: state.update(loaded=True))
    monkeypatch.setattr(steer, "unload", lambda: (was := state["loaded"], state.update(loaded=False))[0])
    s = settings.get_all()
    got = llm.ensure(s, llm.STEER)
    assert got["ok"] and state["loaded"] and ("POST", "unload", {"model_path": "unsloth/Qwen"}) in calls  # Unsloth's model left first
    calls.clear()
    llm.ensure(s, "unsloth/Other")
    assert not state["loaded"] and ("POST", "load", {"model_path": "unsloth/Other"}) in calls  # and the steer engine leaves before Unsloth loads


def test_another_mlx_model_chats_and_steers_in_process_one_at_a_time(monkeypatch):
    from harness_char import harness
    from shared import llm, settings
    got, events = {}, []
    monkeypatch.setattr(llm, "_api", lambda *a, **k: {})
    monkeypatch.setattr(steer, "_M", {"name": steer.MODEL})
    monkeypatch.setattr(steer, "unload", lambda: (events.append("unload"), steer._M.clear(), True)[2])
    monkeypatch.setattr(steer, "load", lambda name=steer.MODEL: (events.append(name), steer._M.update(name=name)))
    monkeypatch.setattr(steer, "generate", lambda messages, on, name=steer.MODEL, **k: (got.update(on=dict(on), name=name), "Ghost here.")[1])
    monkeypatch.setitem(steer.ON, "world-x", 0.02)
    s = settings.get_all().model_copy(update={"model_name": "mlx:org/gemma", "chat_model": "mlx:org/gemma"})
    assert llm.chat(s, [{"role": "user", "content": "hi"}]) == "Ghost here."
    assert events == ["unload", "org/gemma"] and got == {"on": {"world-x": 0.02}, "name": "org/gemma"}  # Qwen out before gemma loads
    monkeypatch.setattr(steer, "available", lambda: True)
    assert harness.steerable(s) and llm.mlx_loaded() == "mlx:org/gemma"
    assert steer._dir().name == "org--gemma" and steer._dir().parent.name == "steer"  # gemma's concepts apart from Qwen's


def test_the_tap_keeps_a_layers_own_fields_and_call_arguments(monkeypatch):
    mx = pytest.importorskip("mlx.core")
    import mlx.nn as nn
    import mlx_lm

    from shared import steer_mlx

    class Layer(nn.Module):
        def __init__(self):
            super().__init__()
            self.layer_type = "sliding_attention"

        def __call__(self, x, mask=None, cache=None, per_layer_input=None):
            return x + per_layer_input

    class Model(nn.Module):
        def __init__(self):
            super().__init__()
            self.layers = [Layer()]

    monkeypatch.setattr(mlx_lm, "load", lambda name: (Model(), None))
    monkeypatch.setattr(steer_mlx, "_M", {})
    m = steer_mlx._load("org/fake")
    tap = m["model"].layers[0]
    m["grab"] = {}
    out = tap(mx.zeros((1, 2, 3)), None, None, per_layer_input=mx.ones((1, 2, 3)))
    assert tap.layer_type == "sliding_attention" and out.tolist() == [[[1.0] * 3] * 2] and 0 in m["grab"]
    Layer.__call__ = lambda self, x, mask=None, cache=None: (x, "kv", 7)  # Gemma's layers return (hidden, kv, offset)
    m["add"] = {0: mx.ones((3,))}
    h, kv, off = tap(mx.zeros((1, 2, 3)))
    assert h.tolist() == [[[1.0] * 3] * 2] and (kv, off) == ("kv", 7) and m["grab"][0].tolist() == [[1.0] * 3]


def _claims(kept, dropped=(), source="reflection", checked=""):
    from harness_char import char
    i = char.add_memory("Reflection: t", "a note", source=source)["id"] if kept or dropped else 0
    if checked:
        char.add_memory(f"Checked: {i}", checked, source="sheet")
    char.add_memory(f"Claims: {i}", json.dumps({"kept": list(kept), "dropped": list(dropped)}), source="sheet")


def test_facts_reads_kept_and_dropped_once_each_oldest_first():
    _claims(["a", "b"], ["x"])
    _claims(["b", "c"], ["x", "y"])
    assert steer.facts() == (["a", "b", "c"], ["x", "y"])


def test_facts_count_kept_claims_only_of_notes_still_admitted():
    _claims(["good"], ["bad"])
    _claims(["turned away"], source="sheet")  # the intake gate made it a sheet row
    _claims(["unchecked"], checked="drop")  # the Verifier dropped it
    _claims(["verified"], checked="keep")
    assert steer.facts() == (["good", "verified"], ["bad", "turned away", "unchecked"])


def test_truth_concept_waits_for_enough_facts_then_names_its_data(monkeypatch, tmp_path):
    from harness_char import char
    monkeypatch.setattr(steer, "_dir", lambda: tmp_path)
    monkeypatch.setattr(char, "world_words", lambda: {"Alpha", "Beta", "Gamma"})
    fitted = []
    monkeypatch.setattr(steer, "fit", lambda c, pos, neg: fitted.append((c, pos, neg)) or (tmp_path / f"{c}.npz").touch())
    _claims([f"Alpha holds gate {i}." for i in range(11)], [f"junk {i}" for i in range(12)])
    assert steer.truth_concept() == "" and not fitted  # 11 kept: too few
    _claims(["Gamma rules the sea."])  # the last world word wraps round to the first
    _claims(["The sea is wide."])  # names nothing of its world: no corrupted copy
    _claims(["The Alpha of the sea."])  # only world words are swapped, never "of" or "the"
    c1 = steer.truth_concept()
    _, pos, neg = fitted[0]
    assert c1.startswith("truth-") and len(pos) == 14 and len(neg) == 12 + 13  # 12 dropped + 13 copies, not 14
    assert "Note: Beta holds gate 0." in neg and "Note: Alpha rules the sea." in neg and "Note: The Beta of the sea." in neg and "Note: Alpha holds gate 0." in pos
    assert steer.truth_concept() == c1 and len(fitted) == 1  # same data, already fitted
    _claims(["Beta guards the keep."])
    assert steer.truth_concept() != c1 and len(fitted) == 2  # a new fact is a new name, and a refit


def test_world_concept_contrasts_its_world_with_the_other_worlds(monkeypatch, tmp_path):
    from harness_char import char, chibi
    monkeypatch.setattr(steer, "_dir", lambda: tmp_path)
    monkeypatch.setattr(char, "world_words", lambda: {"Alpha", "Beta", "Gamma"})
    monkeypatch.setattr(chibi, "where_from", lambda persona: "Zed")
    got = []
    monkeypatch.setattr(steer, "fit", lambda c, pos, neg: got.append((pos, neg)))
    steer.world_concept()
    pos, neg = got[0]
    assert all(p.startswith("You live in the world of Zed") for p in pos)
    assert [n[:len(steer.OTHER_WORLDS[i % 4])] for i, n in enumerate(neg)] == [steer.OTHER_WORLDS[i % 4] for i in range(len(neg))]
    assert [n.removeprefix(steer.OTHER_WORLDS[i % 4]) for i, n in enumerate(neg)] == steer.GENERIC


def test_each_harness_fact_gets_its_own_vector_and_keys_that_pick_it(monkeypatch, tmp_path):
    import numpy as np
    monkeypatch.setattr(steer, "_dir", lambda: tmp_path)
    d = json.loads(steer.ENV_FILE.read_text())["facts"]
    rng = np.random.default_rng(0)
    base = rng.standard_normal((len(d) + 1, 32))  # a fake model: every question about fact i sits near base[i], the live ones near the last
    live = json.loads(steer.ENV_FILE.read_text())["live"]
    home = ({q: i for i, f in enumerate(d) for q in f["questions"]} | {q: len(d) for q in live}
            | {"so how much RAM has your laptop got?": 0, "so how many cycles so far?": len(d)})
    fake = lambda texts, name=None, **k: np.stack([np.stack([base[home[t.split("\n\n")[-1]]] + 0.3 * rng.standard_normal(32) if t.split("\n\n")[-1] in home
                                                       else 3 * rng.standard_normal(32) for t in texts])] * 6)
    monkeypatch.setattr(steer, "states", fake)
    fitted = []
    real_fit = steer.fit
    monkeypatch.setattr(steer, "fit", lambda c, pos, neg, keys=False: (fitted.append((c, pos, neg)), real_fit(c, pos, neg, keys=keys))[1])
    assert steer.fact_for("so how much RAM has your laptop got?") == ""  # nothing fitted yet: a reply never waits on a fit
    cs = steer.fact_concepts()
    assert len(cs) == len(fitted) == len(d) and len({c for c, _ in cs}) == len(d)
    c, pos, neg = fitted[0]
    assert neg == d[0]["questions"] and pos[0] == f"Remember this about yourself: {d[0]['fact']}\n\n{neg[0]}"  # the fact in mind vs asked cold
    assert steer.fact_concepts() == cs and len(fitted) == len(d)  # already fitted, keys and all: no refit
    assert steer.fact_for("so how much RAM has your laptop got?") == cs[0][0]  # matched by its state, sharing no question's words
    assert steer.fact_for("Tell me a joke.") == ""  # near no key: no fact pushed
    base[len(d)] = base[0] + 0.5 * rng.standard_normal(32)  # a live question sitting near a fact's keys, as on the real model
    assert steer.live_keys() is not None
    assert steer.fact_for("so how many cycles so far?") == ""  # nearer the live keys: what changes is the harness line's, no fact pushed


def test_local_models_lists_downloaded_mlx_chat_models_only(monkeypatch, tmp_path):
    def snap(repo, cfg, files=("model.safetensors",), tpl=True):
        d = tmp_path / f"models--{repo.replace('/', '--')}" / "snapshots" / "abc"
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps(cfg))
        for f in files:
            (d / f).write_text("")
        if tpl:
            (d / "chat_template.jinja").write_text("{{ messages }}")
    q = {"quantization": {"bits": 4}}
    snap("a/gemma-mlx", {"architectures": ["Gemma4ForConditionalGeneration"], **q})
    snap(steer.MODEL, {"architectures": ["Qwen3_5ForConditionalGeneration"], **q})  # the default: the steer engine already
    snap("b/base-llama", {"architectures": ["LlamaForCausalLM"]}, tpl=False)  # no chat template, not MLX
    snap("c/audio-mlx", {"architectures": ["Lfm3AudioForConditionalGeneration"], **q})
    snap("d/no-weights", {"architectures": ["Qwen3_5ForConditionalGeneration"], **q}, files=())
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    assert steer.local_models() == ["a/gemma-mlx"]


def test_a_direction_is_fitted_from_balanced_passages_and_rides_the_middle_band(monkeypatch, tmp_path):
    import numpy as np
    monkeypatch.setattr(steer, "_dir", lambda: tmp_path)
    seen = []
    monkeypatch.setattr(steer, "states", lambda texts, name=None, pool="last", raw=False: (seen.append((len(texts), pool, raw)),
                        np.stack([np.stack([np.ones(8) * ("sea" in t) + np.arange(8) * .01 for t in texts])] * 10))[1])
    asked = []
    c = steer.direction_concept("the  sea", passages=lambda p: asked.append(p) or p)
    others = [o for o in steer.OTHER_TOPICS if "sea" not in o]
    assert asked.count("Write three vivid sentences about the sea.") == 2 and len(asked) == len(steer.PASSAGE_ANGLES) * (2 + len(others))
    assert all(sum(a.format(o) in asked for o in others) == len(others) for a in steer.PASSAGE_ANGLES)  # every style on both sides: style cancels
    assert seen[0][1:] == ("mean", True)  # each passage's mean state, read as plain text
    z = steer.vectors(c)
    assert tuple(z["band"]) == steer.MEAN_BAND and z["v"][3] @ np.ones(8) > 0  # points toward the sea
    assert steer.direction_concept("the sea", passages=lambda p: 1 / 0) == c  # its words name it: reused, nothing written again


def test_every_mlx_call_runs_on_one_thread():
    import threading
    from concurrent.futures import ThreadPoolExecutor
    name = steer._on_mlx(lambda: threading.current_thread().name)
    with ThreadPoolExecutor(3) as ex:
        names = set(ex.map(lambda _: name(), range(6)))
    assert len(names) == 1 and names.pop().startswith("mlx")


def test_generate_scales_eps_by_backend(monkeypatch):
    got = {}
    fake = types.SimpleNamespace(name="gguf:/m.gguf", n=4, scale=1.5, load=lambda n: None, unload=lambda: None,
                                 generate=lambda msgs, add, max_tokens, temp, schema: got.update(add=add) or "ok")
    monkeypatch.setattr(steer, "_M", {})
    monkeypatch.setattr(steer, "backend_for", lambda name: fake)
    monkeypatch.setattr(steer, "vectors", lambda c: {"v": np.ones((4, 2)), "norm": np.full(4, 2.0), "band": np.array([0.25, 0.75])})
    assert steer.generate("hi", {"c": 0.1}, name="gguf:/m.gguf") == "ok"
    assert sorted(got["add"]) == [1, 2] and np.allclose(got["add"][1], 0.1 * 1.5 * 2.0)


def test_backend_for_picks_by_name():
    assert steer.backend_for("gguf:/x.gguf").__name__.endswith("steer_gguf")
    assert steer.backend_for(steer.MODEL).__name__.endswith("steer_mlx")


def test_local_ggufs_skips_projectors_and_puts_qwen_first(tmp_path, monkeypatch):
    for f in ("a/mmproj-x.gguf", "b/LFM-2B.gguf", "c/Qwen3.5-4B-Q4_K_M.gguf", "d/ggml-vocab-x.gguf"):
        (tmp_path / f).parent.mkdir(parents=True); (tmp_path / f).write_bytes(b"GGUF")
    monkeypatch.setattr(steer, "HF_CACHE", tmp_path)
    got = steer.local_ggufs()
    assert got[0].endswith("Qwen3.5-4B-Q4_K_M.gguf") and len(got) == 2 and all(g.startswith("gguf:") for g in got)


def test_json_schema_reaches_the_backend(monkeypatch):
    from shared import llm, settings
    got = {}
    fake = types.SimpleNamespace(name="gguf:/m.gguf", n=4, scale=1.5, load=lambda n: None, unload=lambda: None,
                                 generate=lambda msgs, add, max_tokens, temp, schema: got.update(msgs=msgs, schema=schema) or '{"a": 1}')
    monkeypatch.setattr(steer, "backend_for", lambda name: fake)
    monkeypatch.setattr(steer, "_M", {"name": "gguf:/m.gguf", "backend": fake, "n": 4})  # already loaded: no swap
    S = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    s = settings.get_all().model_copy(update={"model_name": "gguf:/m.gguf"})
    out = llm.chat(s, [{"role": "user", "content": "hi"}], response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": S}})
    assert out == '{"a": 1}' and got["schema"] == S and got["msgs"] == [{"role": "user", "content": "hi"}]


def test_a_gguf_label_is_its_file_name():
    from shared import llm
    assert llm.short_name("gguf:/a/b/LFM3-Omni-2B-Q4_K_M.gguf") == "LFM3-Omni-2B-Q4_K_M"
    assert llm.short_name("mlx:foo/bar") == "mlx:foo/bar"


def test_fit_uses_the_steerable_model_this_machine_runs():
    from shared import llm
    from shared.settings import Settings
    assert llm.steer_model(Settings(model_name="gguf:/m.gguf")) == "gguf:/m.gguf"
    assert llm.steer_model(Settings(model_name="qwen-on-a-server")) == llm.STEER
