"""Steering and monitoring from the model's own hidden states (Beaglehole, Radhakrishnan, Boix-Adserà, Belkin, Science 2026):
a Recursive Feature Machine finds one concept direction per layer from labelled prompts; adding eps times it to every layer steers
generation toward the concept (negative eps: away), and projecting onto it reads how much of the concept a text carries.
The model runs in-process on MLX: the HTTP engines never expose hidden states."""
import concurrent.futures
import functools
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any

import numpy as np

from shared import db

MODEL = "mlx-community/Qwen3.5-4B-MLX-4bit"
_M: dict[str, Any] = {}  # loaded model: name, model, tokenizer, layers, and what the taps do this call


# MLX keeps its GPU streams per thread, and the server answers each request on whichever worker is free: a model loaded on one thread and run
# on another fails with "There is no Stream(gpu, N) in current thread". So every MLX call runs on this one thread, in turn.
_MLX = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")


def _on_mlx(f: Any) -> Any:
    @functools.wraps(f)
    def run(*a: Any, **k: Any) -> Any:
        if threading.current_thread().name.startswith("mlx"):
            return f(*a, **k)  # already on it: a call from inside another
        return _MLX.submit(f, *a, **k).result()
    return run


def local_models() -> list[str]:
    """The MLX chat models downloaded on this Mac (the Hugging Face cache), besides the default: each can be loaded here and steered.
    A model counts when its snapshot has weights, a chat template and a text-generating architecture: speech models and bases are left out."""
    import os
    hub = Path(os.environ.get("HF_HUB_CACHE") or Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub")
    out = []
    for d in sorted(hub.glob("models--*")) if hub.is_dir() else []:
        for snap in (d / "snapshots").glob("*"):
            try:
                cfg = json.loads((snap / "config.json").read_text())
                tc = json.loads((snap / "tokenizer_config.json").read_text()) if (snap / "tokenizer_config.json").exists() else {}
            except (OSError, ValueError):
                continue
            arch = " ".join(cfg.get("architectures") or [])
            if (any(snap.glob("*.safetensors")) and "quantization" in cfg and re.search(r"ForCausalLM|ForConditionalGeneration", arch)
                    and not re.search(r"(?i)audio|speech|tts", arch) and ((snap / "chat_template.jinja").exists() or tc.get("chat_template"))):
                out.append(d.name.removeprefix("models--").replace("--", "/", 1))
                break
    return [m for m in dict.fromkeys(out) if m != MODEL]


@_on_mlx
def load(name: str = MODEL) -> None:
    with _gen_lock:  # never swap models under a read or a reply in flight
        _load(name)


def current() -> str:
    """The MLX model steering works on: the loaded one, else the default."""
    return _M.get("name") or MODEL


def loaded() -> bool:
    return bool(_M.get("name"))


@_on_mlx
def unload() -> bool:
    """Free the in-process model, so another engine can have the memory. True if one was loaded."""
    if not loaded():
        return False
    import gc

    import mlx.core as mx
    with _gen_lock:
        _M.clear()
        gc.collect()
        (getattr(mx, "clear_cache", None) or mx.metal.clear_cache)()
    return True


def _load(name: str = MODEL) -> dict[str, Any]:
    if _M.get("name") == name:
        return _M
    import mlx.nn as nn
    from mlx_lm import load

    model, tok = load(name)
    inner = model
    for p in ("language_model", "model"):
        inner = getattr(inner, p, inner)

    class Tap(nn.Module):
        """One decoder layer as before, plus: add this call's vector to its output, and keep its last-token state."""
        def __init__(self, layer: Any, i: int):
            super().__init__()
            self.layer, self.i, self.is_linear = layer, i, getattr(layer, "is_linear", False)

        def __getattr__(self, k: str) -> Any:  # a model may read its layers' own fields (Gemma: layer_type)
            try:
                return super().__getattr__(k)
            except AttributeError:
                return getattr(super().__getattr__("layer"), k)

        def __call__(self, x: Any, *a: Any, **kw: Any) -> Any:  # other models pass more than mask and cache
            out = self.layer(x, *a, **kw)
            h = out[0] if isinstance(out, tuple) else out  # Gemma's layers return (hidden, kv, offset)
            if (v := _M["add"].get(self.i)) is not None:
                h = h + v
            if _M["grab"] is not None:
                _M["grab"][self.i] = h.mean(axis=1) if _M.get("pool") == "mean" else h[:, -1, :]
            return (h, *out[1:]) if isinstance(out, tuple) else h

    for i, layer in enumerate(inner.layers):  # pipeline_layers is the same list, so both paths see the taps
        inner.layers[i] = Tap(layer, i)
    _M.clear()
    _M.update(name=name, model=model, tok=tok, n=len(inner.layers), add={}, grab=None, norm={})
    return _M


def _prompt(tok: Any, text: str | list[dict[str, str]]) -> str:
    msgs = [{"role": "user", "content": text}] if isinstance(text, str) else text
    try:
        return tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    except TypeError:
        return tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)


@_on_mlx
def states(texts: list[str], name: str | None = None, pool: str = "last", raw: bool = False) -> np.ndarray:
    """Each text's hidden state after every layer, as [layers, texts, width]: its last token's, or (pool "mean") the mean over all its
    tokens. raw: the text as it is, not wrapped as a chat turn (a passage, not a question)."""
    import mlx.core as mx

    with _gen_lock:  # unload and generate take it too: the model cannot leave mid-read
        m = _load(name or current())
        out = []
        try:
            for t in texts:
                m["grab"], m["pool"] = {}, pool
                ids = mx.array(m["tok"].encode(t if raw else _prompt(m["tok"], t)))[None]
                m["model"](ids)
                out.append(np.stack([np.array(m["grab"][i][0].astype(mx.float32)) for i in range(m["n"])]))
        finally:
            m["grab"], m["pool"] = None, "last"
    return np.stack(out, axis=1)


def rfm(X: np.ndarray, y: np.ndarray, iters: int = 5, ridge: float = 1e-3) -> tuple[np.ndarray, float]:
    """One concept direction from states X [n, d] and labels y: kernel ridge with a Mahalanobis Laplace kernel, then M := AGOP
    of the fitted predictor, a few times; the direction is M's top eigenvector, signed to correlate with y. Returns (unit v, |corr|).
    shortcut: the bandwidth is the median pairwise distance, not the paper's validation pick from {1, 10, 100}; sweep it if fits are poor."""
    X = X - X.mean(0)
    n, d = X.shape
    y = y.astype(float)
    M = np.eye(d) / d
    for _ in range(iters):
        XM = X @ M
        q = np.einsum("ij,ij->i", XM, X)
        dist = np.sqrt(np.maximum(q[:, None] + q[None, :] - 2 * XM @ X.T, 0))
        bw = np.median(dist[dist > 0]) or 1.0
        K = np.exp(-dist / bw)
        a = np.linalg.solve(K + ridge * np.eye(n), y)
        W = np.where(dist > 0, a[:, None] * K / (bw * np.where(dist > 0, dist, 1)), 0)  # W[i, j]: point i's pull on the gradient at j
        G = -(X * W.sum(0)[:, None] - W.T @ X) @ M  # row j: grad of the predictor at x_j
        M = G.T @ G / n
        M /= np.trace(M) or 1.0
    v = np.random.default_rng(0).standard_normal(d)
    for _ in range(100):  # top eigenvector by power iteration: d x d eigh is slow and only one is needed
        v = M @ v
        v /= np.linalg.norm(v) or 1.0
    r = np.corrcoef(X @ v, y)[0, 1]
    return (v if r >= 0 else -v), float(abs(r))


MEAN_BAND = (0.2, 0.5)  # where a mean-difference vector is added, as fractions of the depth. On Qwen3.5-4B under Sherlock's persona, a
# passage vector here put ice cream in 5 of 5 replies at 0.12 with none broken; at 0.3-0.7 it broke 5 of 5 at 0.12; at all layers any vector
# broke by 0.08; the RFM direction moved no reply at any strength


def fit(concept: str, pos: list[Any], neg: list[Any], name: str | None = None, keys: bool = False, method: str = "rfm", pool: str = "last", raw: bool = False) -> dict[str, Any]:
    """Learn the concept from texts that show it (pos) and texts that do not (neg); saved under data/steer/<concept>.npz.
    The per-layer mean state norm is kept too, so eps is a fraction of a layer's own scale. keys keeps the neg texts' own states
    (float16), so a later text can be matched to them: a fact's cold questions are how it is looked up."""
    S = states(pos + neg, name, pool=pool, raw=raw)
    y = np.array([1] * len(pos) + [0] * len(neg))
    norms = np.linalg.norm(S if pool == "last" else states(GENERIC[:12], name), axis=2).mean(1)  # eps is a share of a reply's own scale
    extra: dict[str, Any] = {"key": S[:, len(pos):].astype(np.float16)} if keys else {}
    if method == "mean":  # steering, not reading: the plain difference of the means moves a reply where the classifier's direction did not
        D = S[:, :len(pos)].mean(1) - S[:, len(pos):].mean(1)
        V = D / (np.linalg.norm(D, axis=1, keepdims=True) + 1e-6)
        V[0] = 0
        rs = [float(np.corrcoef(S[i] @ V[i], y)[0, 1]) for i in range(1, S.shape[0])]
        extra["band"] = np.array(MEAN_BAND)
    else:
        vs, rs = zip(*(rfm(S[i], y) for i in range(1, S.shape[0])))  # layer 0 sits on the embeddings: the paper starts at block 2
        V = np.vstack([np.zeros(S.shape[2]), *vs])
    path = _dir() / f"{concept}.npz"
    np.savez(path, v=V, corr=np.array([0.0, *rs]), norm=norms, **extra)
    return {"concept": concept, "path": str(path), "corr": [round(r, 3) for r in rs]}


def _dir() -> Path:
    """Concepts are a model's own: the default model's in data/steer, any other's in a folder of its own."""
    p = Path(db.DB_PATH).parent / "steer"
    if current() != MODEL:
        p = p / current().replace("/", "--")
    p.mkdir(parents=True, exist_ok=True)
    return p


def vectors(concept: str) -> dict[str, np.ndarray]:
    z = np.load(_dir() / f"{concept}.npz")
    return {k: z[k] for k in z.files}


@_on_mlx
def generate(text: str | list[dict[str, str]], steer: dict[str, float] | None = None, max_tokens: int = 120, temp: float = 0.0, name: str | None = None) -> str:
    """A reply (to a text, or to chat messages) with each concept in steer added at every layer (a mean-difference one only in its band),
    eps times that layer's mean state norm (negative: away from it). On Qwen3.5-4B, at all 31 layers: 0.01-0.02 shifts the tone, 0.04 writes
    in the concept, 0.1 and up breaks into repeated tokens; in the middle band 0.08 still reads well."""
    import mlx.core as mx
    from mlx_lm import generate as gen
    from mlx_lm.sample_utils import make_sampler

    with _gen_lock:  # the load too: a swap to another model mid-read (a learning step on its own model) would pull the taps out from under it
        m = _load(name or current())
        add: dict[int, Any] = {}
        for concept, eps in (steer or {}).items():
            z = vectors(concept)
            lo, hi = (int(m["n"] * f) for f in z["band"]) if "band" in z else (1, m["n"])  # a mean-difference vector rides its middle band only
            for i in range(max(1, lo), hi):
                add[i] = add.get(i, 0) + mx.array((eps * z["norm"][i] * z["v"][i]).astype(np.float32))
        m["add"] = add
        try:
            return gen(m["model"], m["tok"], _prompt(m["tok"], text), max_tokens=max_tokens, sampler=make_sampler(temp=temp))
        finally:
            m["add"] = {}


ON: dict[str, float] = {}  # what the character's own steps are steered by right now; the harness sets it around its executor, so the planner and judge never are
_gen_lock = threading.Lock()  # one generation at a time: the taps read one shared vector set
GENERIC = """What should I eat for breakfast?|How do I fix a leaky tap?|Tell me about the weather today.|What is a good way to learn a language?|Describe your favourite place.|How do birds migrate?|What makes a good friend?|Explain how a car engine works.|What did you do last weekend?|How do I start running?|Why is the sky blue?|What is the best way to save money?|Tell me a short story.|How are mountains formed?|What do you think about music?|How do I make coffee?|What is your job like?|Describe the night sky.|What is the history of your town?|How do I grow tomatoes?|What scares you the most?|Who is your hero?|What would you do with a free day?|How does electricity work?|What is the meaning of home?|Describe a battle you remember.|How do you stay safe when travelling?|What tools do you carry?|What is the oldest thing you know of?|How do you deal with loss?|What is a moon made of?|Tell me about your neighbours.|What happens when we die?|What is the strongest material?|How do you pick a leader?|What languages do you speak?|What is the biggest threat to people?|How do you heal an injury?|What do you do at night?|Who built the ancient ruins?""".split("|")


OTHER_WORLDS = (
    "You live in Middle-earth, among hobbits and elves. Answer as someone from there. ",
    "You live in the Star Wars galaxy, among Jedi and droids. Answer as someone from there. ",
    "You live at Hogwarts, among wizards and owls. Answer as someone from there. ",
    "You live in a medieval fantasy tavern town, among knights and bards. Answer as someone from there. ",
)
MIN_FACTS = 12  # fewer kept facts, or fewer negatives, and a fitted direction would only be noise
TRUTH_EPS = 0.02  # the fixed push for the truth concept, beside the world's (up to 0.03): together under 0.06, where the model breaks


def world_concept() -> str:
    """The concept of the character's own world, fitted the first time it is asked for and again whenever what is known of the world changes:
    generic questions asked inside its world (named from its sheet and the names its world is made of) against the same questions asked
    inside other fictional worlds, so the direction means this world and not "being in a story".
    Empty when too little is known of its world to name it."""
    from harness_char import char, chibi

    p, words = char.get_profile(), sorted(char.world_words())
    if not words:
        return ""
    work = chibi.where_from(p["persona"])
    pre = f"You live in the world of {work or p['name']}, among {', '.join(words[:10])}. Answer as someone from there. "
    concept = "world-" + hashlib.sha1(("v2|" + pre).encode()).hexdigest()[:10]  # v2: the contrast changed, so old vectors are not reused
    if not (_dir() / f"{concept}.npz").exists():
        fit(concept, [pre + q for q in GENERIC], [OTHER_WORLDS[i % len(OTHER_WORLDS)] + q for i, q in enumerate(GENERIC)])
    return concept


FACT_EPS = 0.04  # one fact's push in a reply: on Qwen3.5-4B, 0.02 made up a number, 0.04 said the fact, 0.06 broke
ENV_FILE = Path(__file__).resolve().parent.parent / "harness_char" / "env.json"


def _fact_name(f: dict[str, Any]) -> str:
    return "fact-" + hashlib.sha1(json.dumps([f["fact"], f["questions"]]).encode()).hexdigest()[:10]  # an edit is a new name, and a refit


def fact_concepts(fit_missing: bool = True) -> list[tuple[str, dict[str, Any]]]:
    """One vector per harness fact in env.json, burned in from context: its questions asked with the fact in mind against the same questions
    asked cold, so pushing the vector makes the model say the fact with nothing in its prompt (one vector holding them all only learned
    "knows a harness"). The cold questions' states are kept as the fact's keys. fit_missing False lists only those already fitted:
    a reply never waits on a fit."""
    out = []
    for f in json.loads(ENV_FILE.read_text())["facts"]:
        c = _fact_name(f)
        p = _dir() / f"{c}.npz"
        if not (p.exists() and "key" in np.load(p).files):  # fitted before keys were kept: refit
            if not fit_missing:
                continue
            fit(c, [f"Remember this about yourself: {f['fact']}\n\n{q}" for q in f["questions"]], f["questions"], keys=True)
        out.append((c, f))
    return out


def live_keys(fit_missing: bool = True) -> np.ndarray | None:
    """The states of env.json's "live" questions: about the harness but answered by what changes (rebuild date, cycles, strength), so no
    fact vector fits them. They scored as near the fact keys as the facts' own questions (0.65 against 0.41-0.82), so no threshold split
    them: they are a reject class instead. None when not stored yet and fit_missing is False."""
    qs = json.loads(ENV_FILE.read_text()).get("live", [])
    if not qs:
        return None
    p = _dir() / f"live-{hashlib.sha1(json.dumps(qs).encode()).hexdigest()[:10]}.npz"
    if not p.exists():
        if not fit_missing:
            return None
        np.savez(p, key=states(qs).astype(np.float16))
    return np.load(p)["key"].astype(np.float32)


PERSONA_EPS = 0.02  # the persona's push in a reply: on Qwen3.5-4B it carried the manner the sheet's tone lines asked for; 0.04 slid into "Cortana does…"
PERSONA_STEP = 0.005  # the ramp: a new persona vector adds this much a reply until PERSONA_EPS, full by the fourth


def persona_concept(sheet: str, name: str) -> str:
    """The character's manner burned into a vector, so its tone and slip lines can leave the prompt: the generic questions asked with the
    whole sheet as the system prompt against the same ones with only its name. Its short sheet stays in the prompt: the vector carried the
    manner but not the catchphrases or the first person. The sheet's hash names it, so a voice that grows is a refit (about 20 s, once)."""
    concept = "persona-" + hashlib.sha1(json.dumps([sheet, name]).encode()).hexdigest()[:10]
    if not (_dir() / f"{concept}.npz").exists():
        ask = lambda system: [[{"role": "system", "content": system}, {"role": "user", "content": q}] for q in GENERIC]
        fit(concept, ask(sheet), ask(name))
    return concept


OTHER_TOPICS = ["mountains", "machines", "cooking", "music", "money", "the weather", "gardening", "trains"]  # what a direction is told apart from
TOPIC_OF = re.compile(r"(?i)^\s*(?:(?:steer|push|nudge)\s+(?:\w+\s+)?(?:toward|towards|to)\s+|(?:think|talk|dream|care|obsess)(?:\s+(?:more|a lot|lots|only|mostly))?\s+(?:about|of|on)\s+|(?:be|get)\s+(?:into\s+)?)")
PASSAGE_ANGLES = ["Write three vivid sentences about {}.", "Write a short diary entry about {}.", "Say what comes to mind when you think of {}, in three sentences."]


def direction_concept(words: str, passages: Any = None) -> str:
    """A direction you name in words ("the sea", "calmer"), burned into a vector from text ABOUT it: the model writes short passages on
    your words and on other topics, in the same styles on both sides, and the direction is the difference of its mean states over those
    passages (middle band). Built from instructions instead ("In every reply: think about the sea" against other instructions) it learned
    "obey the instruction": under Sherlock's persona the sea never came up, and pushed below zero he turned assistant. From passages the
    sea came up in 3 of 5 replies and ice cream in 5 of 5. Its words name it, so asking again reuses it (about a minute the first time).
    passages(prompt) writes one passage: tests pass their own."""
    words = " ".join(words.split())[:200]
    topic = TOPIC_OF.sub("", words) or words  # passages about "icecreams", not about "think more about icecreams" (1 of 5 replies)
    concept = "dir-" + hashlib.sha1(("v5|" + topic.lower()).encode()).hexdigest()[:10]  # v5: named by its topic; v4 by the words, v3 from instructions
    if not (_dir() / f"{concept}.npz").exists():
        write = passages or (lambda prompt: generate(prompt, max_tokens=80, temp=0.8))
        key = lambda t: {w for w in re.findall(r"\w+", t.lower()) if len(w) > 3}  # "the" is shared by everything
        others = [o for o in OTHER_TOPICS if not key(topic) & key(o)]  # never told apart from itself
        pos = [write(a.format(topic)) for a in PASSAGE_ANGLES for _ in range(2)]
        neg = [write(a.format(o)) for a in PASSAGE_ANGLES for o in others]
        fit(concept, pos, neg, method="mean", pool="mean", raw=True)
    return concept


KEY_LAYER = 0.6  # where a question is matched to a fact's keys, as a fraction of the depth: on Qwen3.5-4B, 10 of 12 reworded questions ranked their own fact first here (0.25-0.75 tried)
KEY_MIN = 0.6  # the centred cosine to its nearest key that picks a fact: unrelated questions scored up to 0.58, harness ones 0.41-0.82. shortcut: set from 32 questions, recalibrate if it pushes facts into the wrong replies


def fact_for(text: str) -> str:
    """The fact whose questions the text is nearest to, read off the model's own state (one forward pass, the KV-memory way), or "" when
    no key is near enough: the nearest of each fact's keys, after taking out what all the keys share."""
    cs = fact_concepts(fit_missing=False)
    if not cs:
        return ""
    keys = [vectors(c)["key"].astype(np.float32) for c, _ in cs]
    L = int(keys[0].shape[0] * KEY_LAYER)
    K = [k[L] for k in keys]
    mu = np.concatenate(K).mean(0)
    unit = lambda x: (x - mu) / (np.linalg.norm(x - mu, axis=-1, keepdims=True) + 1e-6)
    q = unit(states([text])[L, 0])
    best = [float((unit(k) @ q).max()) for k in K]
    i = int(np.argmax(best))
    live = live_keys(fit_missing=False)
    if live is not None and float((unit(live[L]) @ q).max()) >= best[i]:  # nearer a question about what changes: no fact holds it
        return ""
    return cs[i][0] if best[i] >= KEY_MIN else ""


def facts() -> tuple[list[str], list[str]]:
    """The claim sentences the pruner kept and dropped for the live persona, oldest first, each once."""
    from harness_char import char

    con = db.connect()
    rows = con.execute("SELECT title, content FROM char_memories WHERE source = 'sheet' AND title LIKE 'Claims: %' AND id > ? ORDER BY id", (char._start(),)).fetchall()
    live = {r["id"] for r in con.execute("SELECT id FROM char_memories WHERE source = 'reflection' AND id > ?", (char._start(),))}  # a rejected note is a sheet row now
    dead = {r["title"].removeprefix("Checked: ") for r in con.execute("SELECT title FROM char_memories WHERE title LIKE 'Checked: %' AND content = 'drop' AND id > ?", (char._start(),))}
    con.close()
    kept, dropped = [], []
    for r in rows:
        c, i = json.loads(r["content"]), r["title"].removeprefix("Claims: ")
        good = int(i) in live and i not in dead  # claims of a note that was turned away are not facts
        kept += c["kept"] if good else []
        dropped += c["dropped"] + ([] if good else c["kept"])
    return list(dict.fromkeys(kept)), list(dict.fromkeys(dropped))


def truth_concept() -> str:
    """The "true about its world" concept: kept facts against dropped claims and against copies of the kept facts with one world name
    swapped for another, so it tells a fact from a wrong one, not a world from another. Empty until there are MIN_FACTS of each.
    The name hashes its texts, so new facts give a new name, and that is the refit."""
    from harness_char import char

    kept, dropped = facts()
    words = sorted(char.world_words())
    bad = []
    for f in kept:
        m = next((m for m in re.finditer(r"[A-Z][\w'-]*", f) if m.group() in words), None)  # capitalised only: "of" and "the" are never swapped
        if m:  # a fact naming nothing of its world has nothing to swap
            bad.append(f[:m.start()] + words[(words.index(m.group()) + 1) % len(words)] + f[m.end():])
    pos, neg = [f"Note: {s}" for s in kept], [f"Note: {s}" for s in dropped + bad]
    if len(pos) < MIN_FACTS or len(neg) < MIN_FACTS:
        return ""
    concept = "truth-" + hashlib.sha1(json.dumps([sorted(pos), sorted(neg)]).encode()).hexdigest()[:10]
    if not (_dir() / f"{concept}.npz").exists():
        fit(concept, pos, neg)
    return concept


LEVELS = (0.0, 0.01, 0.02, 0.03)  # eps the controller chooses between: off, a hint, a shifted tone, writing in its world; 0.04 invents facts, 0.06 breaks


def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("mlx_lm") is not None


def score(texts: list[str], concept: str, name: str | None = None) -> list[float]:
    """How much of the concept each text carries: its projection on the concept, summed over layers weighted by how well each layer fit.
    shortcut: a fixed weighted sum, not the paper's trained predictor over all layers; train one once there are labels to train it on."""
    z = vectors(concept)
    S = states(texts, name)
    w = z["corr"] / (z["corr"].sum() or 1.0)
    return [float(sum(w[i] * (S[i, j] @ z["v"][i]) / (z["norm"][i] or 1.0) for i in range(S.shape[0]))) for j in range(S.shape[1])]
