"""Discord: a door into the same chat. DMs from the owner go through char.say(); the slash commands are commands.json's text
forms; what it says first (proactive finds, its questions) comes to the owner as a DM. It answers one user id, in DMs only,
and nobody else gets anything. It connects out to Discord on the app's own event loop; no port is opened."""
import asyncio
import re
import threading
from contextlib import contextmanager
from typing import Any

import discord
from discord import app_commands

from harness_char import char, music, text_forms
from shared import db, llm, settings
from shared.settings import Settings

LIMIT = 2000  # Discord's most characters in one message
EVERY = 10  # seconds between two looks at the outbox
MARK = "Discord: sent"  # the sheet row that keeps the last turn the outbox sent
REMOTE = "Discord: remote"  # the sheet row that says remote mode is on: it texts you first only then
BOT: dict[str, Any] = {}  # the running client, its task, its outbox and the loop it runs on
_WORK = {"n": 0}  # replies or commands being made for Discord right now: the page shows it working
_WORK_LOCK = threading.Lock()


@contextmanager
def _working() -> Any:
    with _WORK_LOCK:
        _WORK["n"] += 1
    try:
        yield
    finally:
        with _WORK_LOCK:
            _WORK["n"] -= 1


def status() -> dict[str, Any]:
    """For the page's Discord chip: a token is set, the bot is connected, and whether it is making a reply now. Never the token."""
    c = BOT.get("client")
    up = bool(c) and c.is_ready() and not c.is_closed()
    return {"on": bool(settings.get_all().discord_token), "connected": up, "replying": _WORK["n"] > 0, "name": str(c.user) if up else ""}


def allowed(author_id: int, in_dm: bool, s: Settings) -> bool:
    return in_dm and bool(s.discord_owner_id) and str(author_id) == s.discord_owner_id


def split(text: str, limit: int = LIMIT) -> list[str]:
    """Messages under the limit, cut at sentence ends (or line ends); a sentence longer than the limit is cut at a space, or hard."""
    out, cur = [], ""
    for piece in re.split(r"(?<=[.!?])(?=\s)|(?<=\n)", text or ""):
        while len(piece) > limit:  # one sentence too long for a message
            cut = piece.rfind(" ", limit // 2, limit)
            cut = cut if cut > 0 else limit
            out += [cur, piece[:cut]]
            cur, piece = "", piece[cut:]
        if len(cur) + len(piece) > limit:
            out.append(cur)
            cur = ""
        cur += piece
    return [p.strip() for p in [*out, cur] if p.strip()]


TRIG = {"every": "every {}", "past": "past {}", "drops": "{} drops", "catches": "meets {}", "made": "new", "removed": "removed", "reset": "back to 0"}


def event_lines(events: list[dict[str, Any]]) -> list[str]:
    """One short line per thing that happened in a turn: a kept instruction, a steer, a voice change, a rule that fired."""
    out = []
    for e in events:
        if e.get("told"):
            out.append(f"Kept: {e['told']}")
        elif e.get("steered"):
            out.append(f"Steered toward {e['steered']}")
        elif e.get("trigger") == "adapted":
            out.append("Voice changed")
        elif e.get("trigger") == "set" and e.get("name"):
            out.append(f"Became {e['name']}")
        elif e.get("act_error"):
            out.append(f"{e.get('name', 'A rule')}: {e['act_error']}")
        elif e.get("name") and e.get("trigger") in TRIG:
            out.append(f"{e['name']} · {TRIG[e['trigger']].format(e.get('n', '')).strip()}")
    return out


def _short(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


def answer(text: str) -> list[str]:
    """The owner's DM through the same chat as the page: the messages to send back. A failure is one short message."""
    if (want := music.intent(text)) and want[0] == "stop":  # "stop the music": the Deck does it, no model call
        return [music.stop()]
    try:
        with _working():
            r = char.say(text, learn_mode=True) if text_forms.learning() else char.say(text)
    except Exception as e:  # the model failed or is loading: say so; the bot keeps running
        return [f"I couldn't answer just now: {_short(e)}"]
    return split("\n".join([r.get("reply") or "", *event_lines(r.get("events") or [])]).strip()) or ["…"]


def _run_text(name: str, arg: str) -> dict[str, Any]:
    with _working():
        return text_forms.run(name, arg)


# ---- the outbox: what it says first, sent once ----
def sent_upto() -> int:
    con = db.connect()
    row = con.execute("SELECT content FROM char_memories WHERE source = 'sheet' AND title = ? ORDER BY id DESC LIMIT 1", (MARK,)).fetchone()
    con.close()
    return int(row["content"]) if row and row["content"].isdigit() else 0


def outbox_mark(turn_id: int) -> None:
    """Sent up to this turn: one sheet row, kept up to date (not a new row per message)."""
    char.init_db()
    con = db.connect()
    with con:
        if not con.execute("UPDATE char_memories SET content = ? WHERE source = 'sheet' AND title = ?", (str(turn_id), MARK)).rowcount:
            con.execute("INSERT INTO char_memories (title, content, source) VALUES (?, ?, 'sheet')", (MARK, str(turn_id)))
    con.close()


def pending(after_id: int) -> list[dict[str, Any]]:
    """Its lines after this turn that answer nobody: a dot row whose previous row is not yours (an answer is sent where it was asked)."""
    char.init_db()
    con = db.connect()
    rows = con.execute("SELECT t.id, t.text, t.created_at, (SELECT p.role FROM char_turns p WHERE p.id < t.id ORDER BY p.id DESC LIMIT 1) AS prev "
                       "FROM char_turns t WHERE t.role = 'dot' AND t.id > ? ORDER BY t.id", (after_id,)).fetchall()
    con.close()
    return [{"id": r["id"], "text": r["text"], "created_at": r["created_at"]} for r in rows
            if r["prev"] != "user" and r["text"].strip() and not r["text"].startswith(("🔔 ", "📈 "))]  # a task's alert or update went out as a DM when made


def begin_outbox() -> None:
    """The first time: start from the newest turn, so the owner is not sent everything it ever said."""
    char.init_db()
    con = db.connect()
    if con.execute("SELECT 1 FROM char_memories WHERE source = 'sheet' AND title = ?", (MARK,)).fetchone():
        con.close()
        return
    top = con.execute("SELECT COALESCE(MAX(id), 0) AS m FROM char_turns").fetchone()["m"]
    con.close()
    outbox_mark(top)


def _sheet(title: str) -> str | None:
    char.init_db()
    con = db.connect()
    row = con.execute("SELECT content FROM char_memories WHERE source = 'sheet' AND title = ? ORDER BY id DESC LIMIT 1", (title,)).fetchone()
    con.close()
    return row["content"] if row else None


def remote() -> bool:
    return _sheet(REMOTE) == "on"


def set_remote(on: bool) -> None:
    char.init_db()
    con = db.connect()
    with con:
        if not con.execute("UPDATE char_memories SET content = ? WHERE source = 'sheet' AND title = ?", ("on" if on else "off", REMOTE)).rowcount:
            con.execute("INSERT INTO char_memories (title, content, source) VALUES (?, ?, 'sheet')", (REMOTE, "on" if on else "off"))
    con.close()


def intro() -> str:
    """The live persona says hello in its own voice, as the first text on the owner's phone."""
    p = char.get_profile()
    try:
        said = llm.chat(settings.get_all(), [{"role": "system", "content": p["persona"]}, {"role": "user", "content":
                        "I just left the room and switched you to my phone: from now on we text over Discord. Greet me in your own voice, "
                        "one or two short sentences, and say you'll text me when you find something."}], max_tokens=120).strip()
    except Exception:
        said = ""
    return said or f"{p['name']} here. I'm on your phone now, and I'll text you when I find something."


def _dm_now(text: str) -> bool:
    """Send one DM to the owner from any thread, waiting for it. False when the bot is not connected."""
    c, loop = BOT.get("client"), BOT.get("loop")
    if not c or not loop or loop.is_closed() or not c.is_ready():
        return False

    async def send() -> None:
        user = await c.fetch_user(int(settings.get_all().discord_owner_id))
        dm = user.dm_channel or await user.create_dm()
        for part in split(text):
            await dm.send(part, suppress_embeds=True)
    asyncio.run_coroutine_threadsafe(send(), loop).result(timeout=30)
    return True


def start_remote() -> str:
    """Remote mode on: the outbox starts from now (no backlog), and the live persona texts its hello."""
    s = settings.get_all()
    if not (s.discord_token and s.discord_owner_id):
        return "Discord is not set up: add the bot token and your user id in Settings → Discord."
    name = char.get_profile()["name"]
    con = db.connect()
    top = con.execute("SELECT COALESCE(MAX(id), 0) AS m FROM char_turns").fetchone()["m"]
    con.close()
    outbox_mark(top)
    set_remote(True)
    hello = intro()
    con = db.connect()
    with con:
        tid = con.execute("INSERT INTO char_turns (role, text) VALUES ('dot', ?)", (hello,)).lastrowid
    con.close()
    outbox_mark(tid)  # sent here, now: the outbox must not send it again
    if not _dm_now(hello):
        return f"Remote on, but Discord is not connected yet; {name} will text you when it is."
    return f"Remote on: {name} texted you. Their own finds come to your phone until /stop-remote."


def stop_remote() -> str:
    set_remote(False)
    return "Remote off: it stops texting you first. Your DMs still get answers."


async def flush(client: Any) -> None:
    """Send what is waiting to the owner's DM, each marked as it goes. Only in remote mode: it texts first only when you asked it to."""
    if not await asyncio.to_thread(remote):
        return
    s = settings.get_all()
    rows = await asyncio.to_thread(pending, await asyncio.to_thread(sent_upto))
    if not rows or not s.discord_owner_id:
        return
    user = await client.fetch_user(int(s.discord_owner_id))
    dm = user.dm_channel or await user.create_dm()
    for r in rows:
        for part in split(r["text"]):
            await dm.send(part, suppress_embeds=True)
        await asyncio.to_thread(outbox_mark, r["id"])


async def _outbox(client: Any) -> None:
    while True:
        await asyncio.sleep(EVERY)
        try:
            await flush(client)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # Discord away, or the DM refused: try again next time
            print(f"Discord outbox: {_short(e)}")


# ---- DMs, slash commands, buttons ----
def _view(buttons: list[dict[str, str]]) -> discord.ui.View:
    v = discord.ui.View(timeout=900)
    for b in buttons[:25]:
        btn = discord.ui.Button(label=b["label"][:80] or b["command"], style=discord.ButtonStyle.secondary)
        btn.callback = lambda i, b=b: run_command(i, b["command"], b["arg"])
        v.add_item(btn)
    return v


async def run_command(interaction: Any, name: str, arg: str) -> None:
    """A slash command or a button: owner only, in a DM; deferred at once (Discord waits 3 s), run off the loop, then answered."""
    if not allowed(interaction.user.id, interaction.guild_id is None, settings.get_all()):
        return
    await interaction.response.defer(thinking=True)
    try:
        out = await asyncio.to_thread(_run_text, name, arg)
    except Exception as e:
        out = {"text": f"I couldn't do that just now: {_short(e)}", "buttons": []}
    parts = split(out["text"]) or ["Done."]
    for i, p in enumerate(parts):
        last = i == len(parts) - 1 and out["buttons"]
        await (interaction.followup.send(p, view=_view(out["buttons"]), suppress_embeds=True) if last else interaction.followup.send(p, suppress_embeds=True))
    if name == "/browse" and arg and out["text"].startswith("On it"):  # it runs on: say how it ended, rather than leave you waiting
        asyncio.create_task(follow_browse(lambda t: interaction.followup.send(t, suppress_embeds=True)))


async def follow_browse(send: Any, every: float = 4, most: float = 900) -> None:
    """Wait for the browse it just started to end, then send how it went: what it found, or why it failed."""
    from harness_char import browse
    waited = 0.0
    while waited < most:
        await asyncio.sleep(every)
        waited += every
        st = await asyncio.to_thread(browse.status)
        if st.get("status") not in ("waiting", "planning", "running"):
            break
    else:
        return
    if st.get("opinion"):
        text = f"**Browse done:** {st.get('task', '')}\n{st['opinion']}"
    else:
        text = f"**Browse {st.get('status') or 'ended'}:** {st.get('task', '')}\n{st.get('error') or 'It found nothing to say.'}"
        if st.get("rejected"):
            text += "\nSteps it couldn't do: " + "; ".join(f"{r['cmd']} ({r['why']})" for r in st["rejected"][:4])
    for part in split(text):
        await send(part)


def slash_commands() -> list[app_commands.Command]:
    """One Discord command per command both surfaces run; aliases are not registered. Usable in the bot's DMs only."""
    def make(c: dict[str, Any]) -> app_commands.Command:
        if c["args"]:
            @app_commands.describe(arg="What to do it with: a task, a name, a rule, or a dial and a strength")
            async def callback(interaction: discord.Interaction, arg: str = "") -> None:
                await run_command(interaction, c["name"], arg)
        else:
            async def callback(interaction: discord.Interaction) -> None:
                await run_command(interaction, c["name"], "")
        cmd = app_commands.Command(name=c["name"][1:], description=c["does"][:100], callback=callback)
        cmd.allowed_contexts = app_commands.AppCommandContext(guild=False, dm_channel=True, private_channel=False)
        cmd.allowed_installs = app_commands.AppInstallationType(guild=True, user=True)
        return cmd
    return [make(c) for c in text_forms.COMMANDS if c["surface"] == "both"]


async def on_dm(message: Any) -> None:
    if message.author.bot or not allowed(message.author.id, message.guild is None, settings.get_all()):
        return
    text = (message.content or "").strip()
    if not text:
        return
    async with message.channel.typing():
        if (want := music.intent(text)) and want[0] == "play":  # a song: offer to play it on the Deck's speakers, with a button
            try:
                out = await asyncio.to_thread(music.offer, want[1])
            except Exception as e:
                out = {"text": f"I couldn't look that up: {_short(e)}", "buttons": []}
            await message.channel.send(out["text"][:LIMIT], view=_view(out["buttons"]) if out["buttons"] else discord.utils.MISSING)
            return
        if text.startswith("/") and text_forms.find(text.split()[0]):  # a command typed as text
            out = await asyncio.to_thread(_run_text, text.split()[0], text[len(text.split()[0]):].strip())
            parts = split(out["text"])
            if text_forms.find(text.split()[0])["name"] == "/browse" and out["text"].startswith("On it"):
                asyncio.create_task(follow_browse(lambda t: message.channel.send(t, suppress_embeds=True)))
        else:
            parts = await asyncio.to_thread(answer, text)
    for p in parts:
        await message.channel.send(p, suppress_embeds=True)


class Bot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.dm_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        for c in slash_commands():
            self.tree.add_command(c)
        self.synced = False

    async def on_ready(self) -> None:
        if not self.synced:  # once: the command list Discord shows
            self.synced = True
            await self.tree.sync()
            print(f"Discord: on as {self.user}, {len(self.tree.get_commands())} commands")
        if "outbox" not in BOT:
            BOT["outbox"] = asyncio.create_task(_outbox(self))

    async def on_message(self, message: discord.Message) -> None:
        await on_dm(message)


def _ended(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception():
        print(f"Discord stopped: {_short(task.exception())}")


def start(s: Settings) -> asyncio.Task | None:
    """Connect when a token is set (call on the running loop, from the app's lifespan). None when there is no token."""
    BOT["loop"] = asyncio.get_running_loop()
    if not s.discord_token:
        return None
    begin_outbox()
    client = Bot()
    BOT["client"], BOT["task"] = client, asyncio.create_task(client.start(s.discord_token))
    BOT["task"].add_done_callback(_ended)
    return BOT["task"]


async def stop() -> None:
    if t := BOT.pop("outbox", None):
        t.cancel()
    if c := BOT.pop("client", None):
        await c.close()
    if t := BOT.pop("task", None):
        t.cancel()


def restart() -> None:
    """The token changed in Settings: reconnect with it (from a request's thread, onto the app's loop)."""
    loop = BOT.get("loop")
    if loop is None or loop.is_closed():
        return

    async def again() -> None:
        await stop()
        start(settings.get_all())
    asyncio.run_coroutine_threadsafe(again(), loop)
