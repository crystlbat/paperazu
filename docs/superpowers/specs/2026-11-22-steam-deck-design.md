# Sherlock on the Steam Deck: always on, steered, texted over Discord

## Intent

The character (Sherlock today, whoever it becomes tomorrow) should live on the Steam Deck, running all the time, and the
owner should talk to it from their phone like texting a contact. The slash commands were designed so it can be driven
from a chat window. Steering is part of who it is, so it has to come along: dials, rules that steer, the fact picker,
and fitting new directions, all on the Deck with no Mac switched on.

Success: the Mac is off, the owner DMs the bot on Discord from their phone, Sherlock answers steered, learns while idle,
texts first when it finds something (proactive mode), and every slash command that makes sense in text works there.

## Goals

1. A steer engine that runs on the Deck: llama.cpp in process (Vulkan on the Deck, Metal on the Mac), with the same
   abilities as the MLX engine: add a vector per layer per reply, and read every layer's hidden state to fit new ones.
2. A Discord gateway: DMs with the owner go through the same `char.say()` as the web chat; slash commands are native
   Discord commands; the character's own messages (proactive) arrive as DMs.
3. The app learns by itself on the server, not only while the page is open.
4. The app runs on the Deck as an always-on service that survives reboots and restarts on a crash.

## Non-goals

- Anyone but the owner talking to it. The bot answers one Discord user id and ignores everyone else.
- Pictures of the 3D scene over Discord in this first version. Rendering the canvas needs a headless browser, which is
  heavy on the Deck. The visual-only commands say "open the page for this" instead. (Later, if wanted.)
- Remote access to the full web page from the phone. The page still runs on the Deck on the local network; making it
  reachable from outside (Tailscale) is a separate, later choice.
- Keeping the Mac and the Deck in sync. The Deck becomes where the character lives; see "Moving it over".
- Telegram, Signal or iMessage.
- Browsing with a real, visible Chrome window and a vision model on the Deck. `/browse` keeps that on the Mac; on the
  Deck a browse task is read through plain web requests and search (no screen, no "look").
- Vision, voice and embeddings on the Deck, for now. Every text job shares the one in-process model there.

## Anti-goals (a failure even if it works)

- Anyone who finds the bot can talk to it, run commands, or read what it knows.
- Two models in memory at once on the Deck (16 GB shared between CPU and GPU).
- A second copy of the reply logic for Discord. Discord is a door into `say()`, never its own chat.
- The MLX engine on the Mac breaking or getting worse.
- A command list kept by hand in two places (web and Discord) that drifts apart.

## Constraints

- Steam Deck: AMD APU (RDNA2 graphics, Vulkan), 16 GB shared memory, SteamOS with a read-only system partition.
  Anything installed goes in the home folder; building native code needs a container (distrobox ships with SteamOS 3.5+).
- The Deck must not sleep while it is meant to be on. Turning off auto-suspend when plugged in is a Steam setting the
  owner flips; the app can't.
- Steering vectors belong to one model. A vector fitted on one model only partly carries over to another, even of the
  same family (spike: the MLX sea direction lined up at cos 0.17 with the GGUF one, and still steered at 0.12 only with
  the GGUF model's own layer norms). So each machine fits its own vectors from the same source texts.
- Discord: a reply to a slash command must be acknowledged within 3 seconds (defer, then follow up); a message is at
  most 2000 characters. The bot connects out to Discord; no ports are opened.
- The owner makes the Discord bot and its token themselves in the Discord developer portal.

## Approaches considered

**Steer engine**
- **A. llama.cpp in process through llama-cpp-python (chosen).** Fast on the Deck's GPU through Vulkan; the vector is
  swapped before each reply with `llama_set_adapter_cvec`; every layer's state is read through the context's
  `cb_eval` callback on the `l_out-<il>` tensors. Proven in a spike on this Mac with Qwen3.5-4B Q4_K_M: 32 layers read,
  a fitted "sea" direction turned a breakfast answer into the sea at 0.12 and back off cleanly, 1.7 s a reply.
- B. PyTorch with layer hooks: the easiest port, but its speed rests on ROCm working on the Deck's chip, which AMD does
  not support; on the CPU a 4B model is too slow to chat.
- C. The Deck only applies vectors fitted on the Mac: nothing new can be fitted while the Mac is off, which breaks
  "steer toward ...", rules that steer and new facts.

**Remote connection**
- **Discord DMs with a bot (chosen).** Native slash commands with a menu and options, buttons and choices, notifications
  on the phone, nothing exposed at home. Discord can read the messages, which the owner accepted.
- Telegram: turned down by the owner. Tailscale plus the web page: not texting, and the page needs a phone layout.
  Signal: needs a spare number and a fragile helper; no command menu.

## The owner's answers (2026-11-22)

1. Idle learning moves to the server: a few steps an hour, quiet at night, a daily cap. While the server runs a step the
   page does not start another on the same model.
2. Every text role (planner, judge, chat, research notes, the pipeline's gather) shares the one in-process GGUF on the
   Deck. So the in-process path must honour JSON `response_format` (today the steer branch of `llm.chat` ignores it):
   with llama.cpp that is a grammar from the JSON schema. Vision, voice and embeddings are off on the Deck.
3. `/browse` with a window stays on the Mac/page. `/become` on the Deck uses web search only.
4. The page stays on the Deck itself (bound to 127.0.0.1, as now). Discord is the only remote door. A login can come
   later if the page is wanted elsewhere.
5. Directions start fresh on the Deck. Facts, persona, world, live and truth concepts are refitted there from the
   database and `env.json`, since their names come from their inputs. When the Deck refits a direction it writes its
   own passages with its own model.
6. Discord shows the Discord conversation plus whatever Sherlock says first (proactive messages). Things
   typed on the page stay on the page. No change to `char_turns` beyond what the outbox needs.

## Design

### 1. The steer engine becomes one interface with two backends

`shared/steer.py` keeps its public functions and their meaning: `load`, `unload`, `loaded`, `current`, `states`,
`generate`, `fit`, `vectors`, and everything built on them (directions, facts, persona, world, truth, the fact picker).
Underneath, a backend does the model work:

- `mlx` backend: today's code (the `Tap` layers, the single MLX thread).
- `llamacpp` backend: llama-cpp-python. `states()` sets the `cb_eval` callback to copy the last token's (or the mean,
  for `pool="mean"`) `l_out-<il>` output for each layer; `generate()` builds the per-layer vector array (only the band,
  when the npz has one) and calls `llama_set_adapter_cvec` before generating, and clears it after.

Which backend runs comes from the model name, the way `llm.is_steer` does today: `steer (mlx)` and `mlx:<repo>` stay
MLX; a new `gguf:<path or repo/file>` means llama.cpp. The engine list on Model connection gets a `llama.cpp (steer)`
kind beside `mlx`, seeded on a machine where llama-cpp-python is installed and a matching GGUF is found (the same scan
idea as `steer.local_models()`, over the Hugging Face cache where Unsloth saves its GGUFs).

Things the spike showed the backend must handle:
- Thinking off: format the prompt with the model's chat template and `enable_thinking=False`, as `_prompt()` does for
  MLX. Without it Qwen3.5 opens every reply with "Thinking Process:".
- Layer indexing: llama.cpp's control-vector rows start at layer 1; row `il-1` steers `l_out-<il>`, matching `states()`
  index `il`.
- One model thread, as with MLX: all llama.cpp calls go through one worker thread and one lock.
- Eps ranges are per backend. The spike needed 0.12 where MLX needed 0.08. `DIAL_KINDS` ranges and `DIRECTION_EPS`
  come from the backend (a scale factor per backend, measured once), not constants.

### 2. Vectors are fitted per model, from kept source texts

Vectors already live per model (`data/steer/` for the default, a subfolder per other model). Each fitted concept also
saves what it was fitted from (the positive and negative texts, method, pool, band, and the words or fact it came
from) beside the npz. A machine that is missing a concept for its own model refits it from those texts the first time
it is needed, the same lazy path `fact_concepts(fit_missing=True)` already takes. That is how the Mac's directions,
facts and persona reach the Deck: copied as sources, refitted there.

### 3. The Discord gateway

A new module (`harness_char/discord_bot.py`), started in the app's lifespan when a token is set, run on the app's own
event loop with `discord.py`.

- **Who:** settings gain `discord_token` (secret, never sent to the page) and `discord_owner_id`. Messages and command
  uses from anyone else get no answer at all. DMs only; it ignores servers.
- **Chat:** a DM from the owner calls `char.say(text)` in a worker thread (it is slow and blocking), shows "typing" while
  it runs, and posts the reply, split at sentence ends under 2000 characters. Rule events, the steer that fired, a
  "tell" that was kept, a voice change: one short line each under the reply, as the page shows them.
- **Its own messages:** a small outbox watches `char_turns` for `dot` rows that don't answer a user row (proactive
  finds, its correction questions, "I got curious: ...") and DMs them to the owner. A reply the owner already got over
  Discord is never sent twice; a sent-up-to id is kept in settings or a sheet row.
- **The page and Discord see one chat:** what is said on either shows on the other, because both read `char_turns`.

### 4. One command list for the page and for Discord

The commands now live only in `space.js`. They move to one data file the server owns (name, aliases, what it does,
whether it takes an argument, and how it runs on each surface), which `space.js` reads and the bot registers with
Discord at start-up. Each command declares its Discord form:

- **Text commands** (run on the server, answer in text): `/step`, `/sleep`, `/wake`, `/quiet`, `/curious`,
  `/proactive`, `/learn`, `/pipeline` (the five stages with done/now and counts, a button per stage action),
  `/steer` (the dials and their values, a choice per dial to set it, an option to fit a new direction from words),
  `/rules` (list, add from words, remove), `/mind` (counts and the latest notes), `/wiring` (its standing instructions
  and corrections, a button to remove one), `/report`, `/become <who>`, `/rehearse`, `/browse <task>` (its plan and
  what it found, in text).
- **Page-only commands** (the scene itself): `/expand-to-net`, `/scene`, `/follow-me`, `/sit`, `/dance`, `/tag-browse`,
  `/verse`, `/recipes`. On Discord they are not registered, or answer "That one is on the page" with the address.

Where a page command today only opens a dialog, the server gains the small endpoint the text form needs (most already
exist: `/char/pipeline`, `/char/steer`, `/char/steer/dial`, `/char/wiring`, the rule routes).

### 5. The server's own clock

A scheduler in the app (started in the lifespan, one thread) replaces the page's timers as the owner of idle work:
- Learning steps at the owner's pace: steps per hour, quiet hours and a daily cap, as settings, shown on the page.
  It runs only in the curious, proactive and planner modes, as now, and never while a reply is being made.
- The page's own 30-second rest timer and every-4th-reply step become requests to this scheduler, so two steps never
  run at once.

### 6. Running on the Deck

- Install into the home folder: `uv`, the repo, the virtualenv. llama-cpp-python is built with Vulkan inside a distrobox
  (SteamOS can't build natively); the wheel is then installed into the app's environment.
- A systemd user service (`~/.config/systemd/user/paperazu.service`) runs `uv run app.py`, restarts on failure, and
  starts at boot (user lingering on). `start.sh` / `stop.sh` stay for the Mac.
- The model: a plain Qwen3.5-4B GGUF (Q4_K_M, about 2.7 GB), the same weights as the Mac's MLX steer model, so the two
  behave alike. Downloaded once with the owner's OK.
- Desktop mode vs game mode: the user service runs in both; the owner turns off sleep-when-plugged-in.

### 7. Moving it over

The character's state is `data/` (the database, `data/steer/` with its sources) and the settings. Moving is a copy of
`data/` from the Mac to the Deck while both are stopped. After that the Deck is where it lives. Vectors for the Mac's
MLX model come along but go unused on the Deck; the Deck refits from the sources (section 2).

## Calls made in the design (not yet checked by the owner)

- Strengths stay stored in MLX units everywhere (`DIAL_KINDS`, `DIRECTION_EPS`, `PERSONA_EPS`, `PERSONA_STEP`,
  `FACT_EPS`, `TRUTH_EPS`, `steer.LEVELS`, the `steer_eps` setting) and are scaled by the backend at generation time,
  so a dial means the same on both machines.
- The new engine kind is `gguf` (the name `llama.cpp` is already Dory's kind).
- Settings copied from the Mac that name `steer (mlx)` or `mlx:<repo>` fall back to the `gguf:` model at start-up on a
  machine without MLX.

## What is left to the builder

- The exact command data format and file location; how `space.js` loads it without slowing the page.
- How the outbox remembers what it sent.
- The per-backend eps scale: measured with the sea and ice-cream checks used for MLX (on-topic in 4 of 5 replies,
  voice intact), and whether it is one factor or per dial kind.
- Message formatting on Discord (embeds or plain text), button layouts, and how long replies are split.
- Error wording when the model is loading, asleep or failed, following the page's current wording.
- Tests: the backend interface with a fake backend (as the MLX tests fake `states`); the gateway's owner check, splitting
  and outbox with a fake Discord client; the command list's two surfaces.

## Order of work

1. Steer backend interface + llama.cpp backend, on the Mac first (Metal), behind the existing tests; JSON output through
   a grammar.
2. Fit sources kept and lazy refit per model.
3. The server's clock: idle learning without the page.
4. The shared command list and its server-side text forms.
5. The Discord gateway and outbox.
6. Deck setup: distrobox build, service, model, moving `data/` over.

## Test once Discord works

The owner's own end-to-end check, run from the phone after step 5: DM Sherlock "browse, watch the stock price live and
alert me when it goes beyond <a limit>", then wait. It shows whether, with only the pieces above, he can take on a
standing task from a text, keep at it on the server's clock, and reach the phone first through the outbox when it
happens. Whatever falls short is the next thing to design; nothing is built ahead of the test for it.
