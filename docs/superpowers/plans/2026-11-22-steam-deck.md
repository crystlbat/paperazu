# Sherlock on the Steam Deck Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The character runs always-on on a Steam Deck, steered by an in-process llama.cpp engine, learning on its own clock, and talked to over Discord DMs with native slash commands.

**Architecture:** `shared/steer.py` keeps its public API and dispatches model work to one of two backends (MLX, llama.cpp) chosen by model name. Concepts keep their source so each machine refits its own vectors. A server-side clock owns idle learning. One command list (JSON) feeds the page and a Discord gateway that calls the same `char.say()`.

**Tech Stack:** Python 3.13, FastAPI, numpy, mlx/mlx_lm (Mac), llama-cpp-python 0.3.37+ (Metal on Mac, Vulkan on the Deck), discord.py 2.x, systemd user service, distrobox.

**Spec:** `docs/superpowers/specs/2026-11-22-steam-deck-design.md`

## Global Constraints

- One model in memory at a time; every in-process model call goes through one worker thread and one lock (`steer._on_mlx`, `steer._gen_lock`).
- Discord answers only `discord_owner_id`, DMs only; nothing else gets a reply.
- `discord_token` is a secret: never returned to the page (treated like `api_key`).
- The page stays bound to `127.0.0.1`.
- Strengths are stored in MLX units everywhere (`DIAL_KINDS`, `DIRECTION_EPS`, `PERSONA_EPS`, `PERSONA_STEP`, `FACT_EPS`, `TRUTH_EPS`, `steer.LEVELS`, `steer_eps`); the backend scales at generation time.
- The new engine kind is `gguf`; model names `gguf:<absolute path to .gguf>`.
- Discord messages ≤ 2000 characters; slash commands deferred within 3 s.
- Vision, voice and embeddings are not available on the Deck; text roles share the one in-process model.
- Commit only when the owner says so: each task ends with its commit step, run on the owner's go-ahead.

## Review Focus

1. A DM from someone other than the owner, or a message in a server channel → no reply, nothing run (Task 5 `test_strangers_get_nothing`).
2. A reply over 2000 characters, including one sentence longer than that → several messages, none over the limit, no text lost (Task 5 `test_split_long_reply`).
3. `char.say` raising (model failed, loading) while a DM waits → one short error DM, the bot keeps running (Task 5 `test_say_failure_is_one_message`).
4. The page asks for a learning step while the clock runs one → the second is refused as busy, never two model calls at once (Task 3 `test_one_step_at_a_time`).
5. Settings copied from the Mac naming `steer (mlx)` on a machine without MLX → the app starts on the `gguf:` model; with no GGUF either, it starts and says steering is unavailable (Task 1 `test_mlx_names_fall_back_to_gguf`).

---

### Task 1: Steer backends: MLX and llama.cpp behind one API

**Files:**
- Create: `shared/steer_mlx.py` (today's `Tap`, `_load`, `states`, `generate` bodies, moved)
- Create: `shared/steer_gguf.py` (llama.cpp backend, from the spike `spike_cvec.py`)
- Modify: `shared/steer.py` (dispatch; `local_ggufs()`; scale), `shared/llm.py:20-35,225-280,492-505` (`gguf:` names), `shared/settings.py:25` (kind `gguf`), `shared/engines.py` (seed a `gguf` engine), `app.py` lifespan (fallback), `pyproject.toml` (llama-cpp-python as an optional extra `deck`)
- Test: `tests/shared/test_steer.py`, `tests/shared/test_engines.py`

**Interfaces:**
- Produces, in `shared/steer.py`:
  - `class Backend(Protocol)`: `name: str`, `n: int` (layers), `scale: float`, `load(name: str) -> None`, `unload() -> None`, `states(texts: list[str], pool: str, raw: bool) -> np.ndarray` (shape `[layers, texts, width]`), `generate(messages: list[dict], add: dict[int, np.ndarray], max_tokens: int, temp: float, schema: dict | None) -> str`
  - `backend_for(name: str) -> Backend` (`gguf:` prefix → llama.cpp, else MLX)
  - `local_ggufs() -> list[str]`: `gguf:<path>` for every `*.gguf` under the Hugging Face cache, skipping `mmproj`, `vocab` and audio/tts names; a `qwen3.5-4b` match first.
  - `mlx_available() -> bool` (today's `available()` renamed; `available()` = MLX or llama-cpp-python importable)
  - `generate(..., schema: dict | None = None)`; existing `states`, `fit`, `vectors`, `load`, `unload`, `current` unchanged in signature.
- Produces, in `shared/llm.py`: `GGUF = "gguf:"`; `is_steer(model)` true for `gguf:` too; `_mlx_name` renamed `_local_name`.
- `steer_gguf.SCALE = 1.5` (spike: 0.12 on GGUF ≈ 0.08 on MLX); `steer_mlx.SCALE = 1.0`.

- [ ] **Step 1: Write the failing tests** in `tests/shared/test_steer.py`

```python
def test_generate_scales_eps_by_backend(monkeypatch):
    got = {}
    fake = types.SimpleNamespace(name="gguf:/m.gguf", n=4, scale=1.5, load=lambda n: None, unload=lambda: None,
                                 generate=lambda msgs, add, max_tokens, temp, schema: got.update(add=add) or "ok")
    monkeypatch.setattr(steer, "backend_for", lambda name: fake)
    monkeypatch.setattr(steer, "vectors", lambda c: {"v": np.ones((4, 2)), "norm": np.full(4, 2.0), "band": np.array([0.25, 0.75])})
    assert steer.generate("hi", {"c": 0.1}, name="gguf:/m.gguf") == "ok"
    assert sorted(got["add"]) == [1, 2] and np.allclose(got["add"][1], 0.1 * 1.5 * 2.0)

def test_backend_for_picks_by_name():
    assert steer.backend_for("gguf:/x.gguf").__module__.endswith("steer_gguf")
    assert steer.backend_for(steer.MODEL).__module__.endswith("steer_mlx")

def test_local_ggufs_skips_projectors_and_puts_qwen_first(tmp_path, monkeypatch):
    for f in ("a/mmproj-x.gguf", "b/LFM-2B.gguf", "c/Qwen3.5-4B-Q4_K_M.gguf", "d/ggml-vocab-x.gguf"):
        (tmp_path / f).parent.mkdir(parents=True); (tmp_path / f).write_bytes(b"GGUF")
    monkeypatch.setattr(steer, "HF_CACHE", tmp_path)
    got = steer.local_ggufs()
    assert got[0].endswith("Qwen3.5-4B-Q4_K_M.gguf") and len(got) == 2 and all(g.startswith("gguf:") for g in got)

def test_json_schema_reaches_the_backend(monkeypatch): ...  # llm.chat(s with model_name "gguf:/m.gguf", response_format={"type":"json_schema","json_schema":{"schema":S}}) passes schema=S to backend.generate
```

In `tests/shared/test_engines.py`:

```python
def test_mlx_names_fall_back_to_gguf(monkeypatch):
    monkeypatch.setattr(steer, "mlx_available", lambda: False)
    monkeypatch.setattr(steer, "local_ggufs", lambda: ["gguf:/q.gguf"])
    settings.update({"model_name": "steer (mlx)", "chat_model": "mlx:foo/bar"})
    engines.fallback_local()
    s = settings.get_all()
    assert s.model_name == "gguf:/q.gguf" and s.chat_model == "gguf:/q.gguf"
    monkeypatch.setattr(steer, "local_ggufs", lambda: [])
    settings.update({"model_name": "steer (mlx)"})
    assert engines.fallback_local() == "Steering is not available here: no MLX and no GGUF model found."
```

- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/shared -q` → the new tests FAIL (no `backend_for`, `local_ggufs`, `fallback_local`).
- [ ] **Step 3: Move the MLX bodies** into `shared/steer_mlx.py` as module functions matching `Backend`; `steer.states/generate` keep the `@_on_mlx` thread and `_gen_lock`, build `add` (band, `eps * backend.scale * norm[i] * v[i]`) and call the backend.
- [ ] **Step 4: Write `shared/steer_gguf.py`** from the spike: `llama_cpp.Llama(path, n_gpu_layers=-1, n_ctx=4096)`, `cb_eval` set through `llama_context_default_params` (the spike's `_with_cb`), `states` reads `l_out-<il>` (last token, or mean for `pool="mean"`), `generate` calls `llama_set_adapter_cvec` with rows `il-1` for layers in the band, clears it in `finally`, formats the prompt with the model's own chat template with `enable_thinking=False`, and uses `LlamaGrammar.from_json_schema` when `schema` is given.
- [ ] **Step 5: Wire names and engines**: `llm.is_steer`/`_local_name`/`_to_mlx` accept `gguf:`; `settings.Engine.kind` gains `"gguf"`; `engines._seeds` adds a `gguf` engine when `local_ggufs()` is non-empty; `engines.fallback_local() -> str | None` (returns the message above or None) runs in `app.py` lifespan after `db.init()`.
- [ ] **Step 6: Run** `.venv/bin/python -m pytest -q` → all pass (559 + new).
- [ ] **Step 7: Live check on the Mac** (one model only: stop MLX first): set chat model to `gguf:<Qwen3.5-4B GGUF>`, DM-free check through the page: a reply with no "Thinking Process", `/steer` → fit "the sea" → 4 of 5 breakfast replies on topic at the default direction dial, voice intact; adjust `steer_gguf.SCALE` if not, and write the measured value in its comment.
- [ ] **Step 8: Commit** (on the owner's go-ahead) `git commit -m "Steer on llama.cpp: one steer API, MLX and GGUF backends"`

### Task 2: Concepts keep their source; each model refits its own

**Files:**
- Modify: `shared/steer.py` (`fit`, `vectors`, `direction_concept`)
- Test: `tests/shared/test_steer.py`

**Interfaces:**
- Consumes: Task 1 `backend_for`, `current()`.
- Produces: `fit(..., source: dict | None = None)` writes `data/steer/sources/<concept>.json` (model-independent): `{"pos", "neg", "method", "pool", "raw", "keys", "band"}` or, for directions, `{"kind": "direction", "words": str}`; `refit(concept: str) -> bool`; `vectors(concept)` calls `refit` once when the npz for `current()` is missing and a source exists, else raises `FileNotFoundError` as now.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_missing_vector_is_refit_from_its_source(monkeypatch, tmp_path):
    monkeypatch.setattr(steer, "states", lambda texts, name=None, pool="last", raw=False: np.random.rand(4, len(texts), 3))
    steer.fit("c-1", ["a", "b"], ["c", "d"], method="mean")
    (steer._dir() / "c-1.npz").unlink()
    assert steer.vectors("c-1")["v"].shape == (4, 3)

def test_a_direction_source_rewrites_its_passages_with_this_model(monkeypatch):
    seen = []
    monkeypatch.setattr(steer, "direction_concept", lambda words, passages=None: seen.append(words) or "dir-x")
    steer._save_source("dir-x", {"kind": "direction", "words": "the sea"})
    assert steer.refit("dir-x") and seen == ["the sea"]
```

- [ ] **Step 2: Run** `pytest tests/shared/test_steer.py -q` → FAIL.
- [ ] **Step 3: Implement** `_save_source(concept: str, src: dict) -> None`, `refit`, the `source` argument (every existing `fit` caller passes its texts; `direction_concept` saves `{"kind": "direction", "words": words}`), and the lazy refit in `vectors`.
- [ ] **Step 4: Run** `pytest -q` → all pass.
- [ ] **Step 5: Commit** (on go-ahead) `git commit -m "Steering concepts keep their source and refit per model"`

### Task 3: The server's own clock for idle learning

**Files:**
- Create: `harness_char/clock.py`
- Modify: `shared/settings.py` (three fields), `harness_char/char.py` (`rest` takes the step lock; `say` marks a reply in flight), `harness_char/routes.py:402` (busy reply), `app.py` lifespan (start/stop), `harness_char/static/space.js:1036-1045` (remove the page's idle timer; keep `/step` and the every-4th-reply call, which now may come back busy)
- Test: `tests/harness_char/test_clock.py`

**Interfaces:**
- Produces: settings `idle_steps_per_hour: int = 6` (0–60), `quiet_hours: str = "23-7"` (`"H-H"`, may wrap midnight, `""` = none), `idle_daily_cap: int = 60`; `clock.due(now: datetime, last: datetime | None, done_today: int, s: Settings) -> bool`; `clock.STEP = threading.Lock()`; `char.rest(...)` returns `{"busy": True}` without stepping when `clock.STEP` is held; `char.REPLYING: threading.Event`; `clock.start() -> None`, `clock.stop() -> None` (a daemon thread waking every 30 s).

- [ ] **Step 1: Write the failing tests**

```python
def test_due_respects_pace_quiet_hours_and_cap():
    s = Settings(idle_steps_per_hour=6, quiet_hours="23-7", idle_daily_cap=60)
    at = lambda h, m=0: datetime(2026, 11, 22, h, m)
    assert clock.due(at(12), None, 0, s)
    assert not clock.due(at(12, 5), at(12), 1, s)        # 6 an hour: every 10 minutes
    assert clock.due(at(12, 10), at(12), 1, s)
    assert not clock.due(at(23, 30), None, 0, s) and not clock.due(at(3), None, 0, s)  # quiet across midnight
    assert not clock.due(at(12), None, 60, s)            # the daily cap

def test_one_step_at_a_time(monkeypatch):
    with clock.STEP:
        assert char.rest(on_char=True, n=1) == {"busy": True}

def test_no_step_while_replying_or_in_quiet_modes(monkeypatch): ...  # clock.tick() steps nothing when char.REPLYING is set, or mode() in ("sleeping", "quiet")
```

- [ ] **Step 2: Run** `pytest tests/harness_char/test_clock.py -q` → FAIL.
- [ ] **Step 3: Implement** `clock.py` (`due`, `tick() -> dict | None` which calls `char.rest(on_char=True, n=1)` when due and allowed, keeping `last` and `done_today` in a sheet row so a restart doesn't reset the cap), the lock in `char.rest`, `REPLYING` set/cleared around the body of `say`, and the settings fields (shown on the Controls page with the other learning settings).
- [ ] **Step 4: Remove the page's idle timer** in `space.js` (the 30 s `setInterval` that posts `/char/rest`); the page shows a step the clock ran through its existing refresh. Bump `space.js?v=` in `shared/static/index.html`.
- [ ] **Step 5: Run** `pytest -q` → all pass; in the app, with the page closed for 15 minutes in curious mode, the Report shows a new cycle.
- [ ] **Step 6: Commit** (on go-ahead) `git commit -m "Idle learning on the server's own clock"`

### Task 4: One command list for the page and Discord

**Files:**
- Create: `harness_char/commands.json`, `harness_char/text_forms.py`
- Modify: `harness_char/routes.py` (`GET /char/commands`, `POST /char/command`), `harness_char/static/space.js:52-80` (names, aliases, descriptions and args come from `/char/commands`; runners stay in a `RUN` map keyed by name)
- Test: `tests/harness_char/test_commands.py`

**Interfaces:**
- Produces: `commands.json`: list of `{"name": "/pipeline", "also": ["/stages"], "does": str, "args": bool, "surface": "both" | "page"}` covering every command now in `space.js` (both: `/step /sleep /wake /quiet /curious /proactive /learn /pipeline /steer /rules /mind /wiring /report /become /rehearse /browse`; page: `/expand-to-net /scene /follow-me /sit /dance /tag-browse /verse /recipes`).
- Produces: `text_forms.run(name: str, arg: str = "") -> dict` → `{"text": str, "buttons": [{"label": str, "command": str, "arg": str}]}`; a `page` command returns `{"text": "That one is on the page: http://127.0.0.1:8765/#char", "buttons": []}`. `/steer` lists dials (`char.steer_panel()`), arg `"<id> <eps>"` sets one (`char.set_steer_dial`), arg `"fit <words>"` calls `char.add_direction`; `/pipeline` uses `char.pipeline()` with one button per stage action; `/rules` lists `space.define` lines, arg = a rule in words → `space._make`, `"remove <name>"` → `space.forget`; `/wiring` lists `char.instructions()` with a remove button each; mode commands call the existing mode setter; `/step` calls `char.rest(on_char=True, n=1)` (busy → "I'm already working on a step."); `/browse` and `/become` on a machine without Chrome use web search only (the Mac keeps the window).

- [ ] **Step 1: Write the failing tests**

```python
def test_every_command_has_a_page_runner_and_a_surface():
    names = {c["name"] for c in json.loads(COMMANDS.read_text())}
    js = (STATIC / "space.js").read_text()
    assert names == set(re.findall(r'"(/[\w-]+)":\s*\(', js[js.index("const RUN"):]))

def test_text_forms_answer_without_the_page():
    assert "SEED" in text_forms.run("/pipeline")["text"].upper()
    r = text_forms.run("/steer")
    assert "persona" in r["text"].lower() and r["buttons"]
    assert text_forms.run("/dance")["text"].startswith("That one is on the page")

def test_rules_from_words_and_removal(monkeypatch): ...  # run("/rules", "count ( in its replies, when it reaches 5 tell it don't say ()") makes the rule; run("/rules", "remove brackets") removes it
```

- [ ] **Step 2: Run** `pytest tests/harness_char/test_commands.py -q` → FAIL.
- [ ] **Step 3: Write `commands.json`** from the current `COMMANDS` (names, aliases, `does` text verbatim), and `text_forms.py`.
- [ ] **Step 4: Change `space.js`** to fetch `/char/commands` once at start and pair each with `RUN[name]`; bump its version.
- [ ] **Step 5: Run** `pytest -q` → pass; in the app, `/` lists the same commands as before.
- [ ] **Step 6: Commit** (on go-ahead) `git commit -m "One command list for the page and for text"`

### Task 5: The Discord gateway and outbox

**Files:**
- Create: `harness_char/discord_bot.py`
- Modify: `shared/settings.py` (`discord_token: str = ""` secret, `discord_owner_id: str = ""`), the settings page (two fields, token masked), `app.py` lifespan (start when a token is set, close on shutdown), `pyproject.toml` (`discord.py>=2.4`)
- Test: `tests/harness_char/test_discord.py`

**Interfaces:**
- Consumes: Task 4 `text_forms.run`, `commands.json`; `char.say(text) -> dict` (`reply`, `events`).
- Produces: `split(text: str, limit: int = 2000) -> list[str]` (at sentence ends, hard cut if one sentence is too long); `allowed(author_id: int, in_dm: bool, s: Settings) -> bool`; `event_lines(events: list[dict]) -> list[str]` (rule fired, steer, "Kept: <instruction>", voice changed; one line each); `pending(after_id: int) -> list[dict]` (`dot` rows with id > after_id whose previous row is not a `user` row); `outbox_mark(id: int)` kept in a sheet row `Discord: sent`; `answer(text: str) -> list[str]` (runs `char.say`, returns the messages to send; on an exception, `["I couldn't answer just now: <short reason>"]`); `start(s: Settings) -> asyncio.Task | None`, `stop()`.

- [ ] **Step 1: Write the failing tests**

```python
def test_strangers_get_nothing():
    s = Settings(discord_owner_id="42")
    assert discord_bot.allowed(42, True, s)
    assert not discord_bot.allowed(7, True, s) and not discord_bot.allowed(42, False, s)
    assert not discord_bot.allowed(42, True, Settings(discord_owner_id=""))

def test_split_long_reply():
    text = ("Short one. " * 150) + "x" * 2500
    parts = discord_bot.split(text)
    assert all(len(p) <= 2000 for p in parts) and "".join(parts).replace(" ", "") == text.replace(" ", "")

def test_say_failure_is_one_message(monkeypatch):
    monkeypatch.setattr(char, "say", lambda t: (_ for _ in ()).throw(RuntimeError("model loading")))
    assert discord_bot.answer("hi") == ["I couldn't answer just now: model loading"]

def test_outbox_sends_only_what_it_said_first():
    # user "hi" -> dot "hello" (an answer: not sent); dot "I got curious: ..." alone (sent)
    ids = _turns([("user", "hi"), ("dot", "hello"), ("dot", "I got curious: who is Irene?")])
    assert [r["text"] for r in discord_bot.pending(0)] == ["I got curious: who is Irene?"]
    discord_bot.outbox_mark(ids[-1])
    assert discord_bot.pending(discord_bot.sent_upto()) == []

def test_events_become_short_lines():
    assert discord_bot.event_lines([{"act": "tell", "told": "don't say ()", "name": "brackets", "trigger": "past"}]) == ["Kept: don't say ()"]
```

- [ ] **Step 2: Run** `pytest tests/harness_char/test_discord.py -q` → FAIL.
- [ ] **Step 3: Implement the pure helpers**, then the client: `discord.Client` with `intents.dm_messages` and `message_content`; `on_message` → `allowed` → typing → `await loop.run_in_executor(None, answer, text)` → send each part; one `app_commands.Command` per `surface == "both"` entry (name without "/", aliases not registered, an optional `arg: str` when `args`), each deferring, running `text_forms.run` in the executor, following up with text and a `discord.ui.View` of buttons that call `text_forms.run(command, arg)`; an outbox task every 10 s sends `pending(sent_upto())` to the owner's DM and marks it; the command tree syncs once on ready.
- [ ] **Step 4: Run** `pytest -q` → all pass.
- [ ] **Step 5: Live check** (owner makes the bot in the Discord developer portal and pastes token + their user id): DM "hi" → reply; `/pipeline` → stages with buttons; a proactive "I got curious" turn → arrives as a DM; a DM from a second account → no reply.
- [ ] **Step 6: Commit** (on go-ahead) `git commit -m "Discord: DMs and slash commands into the same chat"`

### Task 6: Running on the Deck

**Files:**
- Create: `deploy/steamdeck/README.md`, `deploy/steamdeck/setup.sh`, `deploy/steamdeck/paperazu.service`, `deploy/steamdeck/build-llama.sh`

**Interfaces:**
- Consumes: Task 1 (`gguf:` engine, `fallback_local`), Task 3 (clock), Task 5 (bot).
- Produces: `paperazu.service` — systemd user unit: `WorkingDirectory=%h/paperazu`, `ExecStart=%h/.local/bin/uv run app.py`, `Restart=on-failure`, `RestartSec=5`, `WantedBy=default.target`. `build-llama.sh` — in a distrobox (`archlinux`), `CMAKE_ARGS="-DGGML_VULKAN=on" pip wheel llama-cpp-python` into `~/paperazu/wheels/`. `setup.sh` — installs uv to `~/.local/bin` if missing, runs `uv sync --extra deck` with the built wheel, installs and enables the unit (`systemctl --user enable --now paperazu`), and prints the owner's steps.

- [ ] **Step 1: Write the four files.** README covers, in order: Desktop Mode; set a sudo password; `sudo loginctl enable-linger deck`; turn off sleep when plugged in (Settings → Power); clone the repo to `~/paperazu`; `deploy/steamdeck/build-llama.sh`; download the plain Qwen3.5-4B Q4_K_M GGUF (about 2.7 GB, owner's OK) with `uv run huggingface-cli download`; stop the app on the Mac and copy `data/` over (`rsync -a mac:~/Desktop/paperazu/data/ ~/paperazu/data/`); `deploy/steamdeck/setup.sh`; paste the Discord token and owner id into Settings at `http://127.0.0.1:8765` on the Deck.
- [ ] **Step 2: Shell check**: `bash -n deploy/steamdeck/*.sh` → no output; `systemd-analyze --user verify deploy/steamdeck/paperazu.service` on the Deck → no errors.
- [ ] **Step 3: On the Deck**: reboot; without logging into anything, DM the bot "hi" from the phone → a steered reply; `journalctl --user -u paperazu -n 50` shows the clock's steps over an hour.
- [ ] **Step 4: Commit** (on go-ahead) `git commit -m "Steam Deck: service, Vulkan build, setup"`

## After Task 5: the owner's test

From the phone, DM "browse, watch the stock price live and alert me when it goes beyond <a limit>" and wait. What falls short is the next design; nothing is built for it ahead of the test (spec, "Test once Discord works").
