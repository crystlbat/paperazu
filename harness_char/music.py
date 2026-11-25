"""Play a song: the first YouTube result for the words, opened in its own Chromium window on this machine's screen with autoplay on, so
it sounds from its speakers. The window is Playwright's Chromium (downloaded for /browse), started by the app with its own profile,
so it can always be closed again and never touches your own browser. One player at a time: a new song closes the old one; "stop" closes it."""
import json
import re
import subprocess
from pathlib import Path
import urllib.parse
import urllib.request
from typing import Any

PROFILE = str(Path.home() / ".cache" / "paperazu-player")  # its own profile: in the command line, so the player can be found and closed
_VIDEO = re.compile(r'"videoRenderer":\{"videoId":"([\w-]{11})".*?"title":\{"runs":\[\{"text":"((?:[^"\\]|\\.)*)"', re.S)
_PLAY = re.compile(r"^(?:hey\s+)?(?:\w+[,:]\s+)?(?:can you\s+|could you\s+|would you\s+|will you\s+|please\s+)*play\s+(?:me\s+|us\s+)?(.+?)"
                   r"(?:\s+(?:on|from)\s+youtube)?(?:,?\s+please)?\s*[.!?]*$", re.I)
_STOP = re.compile(r"^(?:\w+[,:]\s+)?(?:please\s+)?(?:stop|pause|turn off|kill)\s+(?:the\s+)?(?:music|song|video|youtube|playing)\b.*$|^stop\s*[.!]*$", re.I)
_NOT_SONGS = re.compile(r"^(?:a\s+game|games?|with|in your|chess|around|along|fair|nice|dead|it cool|some games?)\b", re.I)


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode("utf-8", "replace")


def find(query: str) -> dict[str, str] | None:
    """The first video YouTube lists for these words: {id, title, url}, or None."""
    m = _VIDEO.search(_get("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query)))
    if not m:
        return None
    return {"id": m.group(1), "title": json.loads(f'"{m.group(2)}"'), "url": f"https://www.youtube.com/watch?v={m.group(1)}"}


def _chromium() -> str | None:
    found = sorted(Path.home().joinpath(".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
    return str(found[-1]) if found else None


def _launch(argv: list[str]) -> None:
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _kill() -> bool:
    return subprocess.run(["pkill", "-f", "--", f"--user-data-dir={PROFILE}"], capture_output=True, timeout=15).returncode == 0


def play(query: str) -> str:
    query = query.strip()
    if not query:
        return "Name a song, like: /song bohemian rhapsody"
    v = find(query)
    if v is None:
        return f"I couldn't find {query} on YouTube."
    exe = _chromium()
    if exe is None:
        return "There is no player here: Playwright's Chromium is not downloaded (playwright install chromium)."
    _kill()
    _launch([exe, f"--user-data-dir={PROFILE}", "--autoplay-policy=no-user-gesture-required", "--no-first-run", "--no-default-browser-check",
             "--window-size=960,600", f"--app={v['url']}&autoplay=1"])
    return f"Playing {v['title']} on the Deck. Say stop the music to end it."


def stop() -> str:
    return "Stopped the music." if _kill() else "Nothing is playing."


def intent(text: str) -> tuple[str, str] | None:
    """Chat words that ask for a song or to stop it: ("play", words) or ("stop", ""); None for anything else."""
    t = " ".join((text or "").split())
    if _STOP.match(t):
        return "stop", ""
    m = _PLAY.match(t)
    if m and not _NOT_SONGS.match(m.group(1)) and "?" not in t.rstrip("?"):
        return "play", m.group(1).strip()
    return None


def offer(query: str) -> dict[str, Any]:
    """Asked for a song in words: find it and offer to play it here, on the Deck's speakers (a button), rather than just list links."""
    v = find(query)
    if v is None:
        return {"text": f"I couldn't find {query} on YouTube.", "buttons": []}
    return {"text": f"I found {v['title']} on YouTube. I can play it here on the Deck's speakers. Want me to?\n{v['url']}",
            "buttons": [{"label": "Play on the Deck", "command": "/song", "arg": query}]}


def run(arg: str) -> dict[str, Any]:
    arg = " ".join((arg or "").split())
    return {"text": stop() if arg.lower() in ("stop", "off", "pause") else play(arg), "buttons": [{"label": "Stop", "command": "/song", "arg": "stop"}] if arg and arg.lower() not in ("stop", "off", "pause") else []}
