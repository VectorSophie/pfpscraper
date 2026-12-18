"""Background bot: saves tracked friends' Discord avatars to a folder on change.

Gateway-connected while the PC is on. On startup it reconciles anyone who
changed while offline; then reacts to live avatar-update events. Near-zero
API cost (only downloads bytes when an avatar actually changes).
"""
import asyncio
import io
import json
import logging
from datetime import datetime
from pathlib import Path

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent

# Runs headless under pythonw (no stdout/stderr), so log to a file in utf-8 --
# printing would die on the console's local codec.
logging.basicConfig(filename=HERE / "pfpscraper.log", level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    encoding="utf-8")
log = logging.getLogger("pfpscraper")
CONFIG_PATH = HERE / "config.json"
if not CONFIG_PATH.exists():  # fresh checkout: config.json is local-only
    CONFIG_PATH = HERE / "config.example.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
STATE_PATH = HERE / "state.json"
OUT = Path(CONFIG["output_dir"])
USERS = CONFIG["users"]              # {user_id: slug}
STAMPS = CONFIG.get("stamps", {})    # {slug: [letters]}
SAVE_MAIN = CONFIG.get("save_main", False)  # also store global pfp under main/
GUILD_ID = CONFIG.get("guild_id")    # restrict to this server (else all guilds)
KINDS = ["server"] + (["main"] if SAVE_MAIN else [])
SIZE = 512


def in_scope(guild) -> bool:
    return GUILD_ID is None or str(guild.id) == str(GUILD_ID)


def load_token():
    for line in (HERE / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("DISCORD_TOKEN"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DISCORD_TOKEN not found in .env")


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def to_png(data: bytes) -> Image.Image:
    """Decode any avatar (webp/gif/png) to a static RGBA image (first frame)."""
    return Image.open(io.BytesIO(data)).convert("RGBA")


def stamp(img: Image.Image, letter: str) -> Image.Image:
    """Draw `letter` bottom-right: bold white with a thin dark outline."""
    img = img.copy()
    draw = ImageDraw.Draw(img)
    fontsize = img.height // 4
    try:
        font = ImageFont.truetype("arialbd.ttf", fontsize)
    except OSError:
        font = ImageFont.load_default(fontsize)  # no Arial (e.g. Linux)
    stroke = max(2, fontsize // 16)
    l, t, r, b = draw.textbbox((0, 0), letter, font=font, stroke_width=stroke)
    margin = img.width // 20
    x = img.width - (r - l) - margin - l
    y = img.height - (b - t) - margin - t
    draw.text((x, y), letter, font=font, fill="white",
              stroke_width=stroke, stroke_fill=(0, 0, 0))
    return img


def targets(slug: str, suffix: str = ""):
    """Filenames to write for a slug (plain name; date is the folder).
    `suffix` disambiguates a second change on the same day."""
    if slug in STAMPS:
        return [(f"{slug}-{L}{suffix}.png", L) for L in STAMPS[slug]]
    return [(f"{slug}{suffix}.png", None)]


def sources(member: discord.Member):
    """(kind, asset) to save for a member; each kind gets its own folder.

    server: what the server shows (guild avatar if set, else global).
    main:   the global/default pfp, only if SAVE_MAIN."""
    out = [("server", member.display_avatar)]
    if SAVE_MAIN:
        out.append(("main", member.avatar or member.default_avatar))
    return out


FETCH_ERRORS = (discord.HTTPException, aiohttp.ClientError)


async def fetch_bytes(asset: discord.Asset, attempts: int = 3, delay: float = 2.0) -> bytes:
    """Discord's CDN can briefly error right after an avatar-update event fires
    (it hasn't propagated yet), and this machine's network drops DNS/connections
    often (see log history) -- retry a few times before giving up."""
    for attempt in range(attempts):
        try:
            return await asset.replace(size=SIZE).read()
        except FETCH_ERRORS:
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


STATE = load_state()         # single in-memory copy; handlers must never reload
STATE_LOCK = asyncio.Lock()  # on_member_update/on_user_update fire back-to-back
                              # for one avatar change; serialize state read-modify-write


async def save_member(member: discord.Member, state: dict = STATE) -> bool:
    """Save member's avatar(s) if the hash changed. Returns True if any saved."""
    uid = str(member.id)
    slug = USERS.get(uid)
    if slug is None:
        return False

    async with STATE_LOCK:
        seen = state.setdefault(uid, {})
        if isinstance(seen, str):  # migrate old single-hash format
            seen = state[uid] = {}
        now = datetime.now()
        changed = False

        for kind, asset in sources(member):
            day, current = OUT / kind / now.strftime("%y%m%d"), OUT / kind / "current"
            dirs = [day, current]  # dated history + always-latest mirror
            files = targets(slug)
            if seen.get(kind) == asset.key:
                # A newly configured stamp (or missing current file) needs a
                # current copy even when the avatar itself has not changed.
                missing = [(name, letter) for name, letter in files
                           if not (current / name).exists()]
                if not missing:
                    continue
                try:
                    base = to_png(await fetch_bytes(asset))
                except FETCH_ERRORS:
                    log.exception("failed to restore %s (%s); will retry on next event", slug, kind)
                    continue
                current.mkdir(parents=True, exist_ok=True)
                for name, letter in missing:
                    (stamp(base, letter) if letter else base).save(current / name)
                changed = True
                log.info("restored missing current files for %s (%s): %s",
                         slug, kind, [name for name, _ in missing])
                continue
            # Only trust files already on disk when we've never tracked this kind
            # before (e.g. state.json was reset). If we *have* a prior hash for it,
            # a same-day second change means those files are stale leftovers from
            # the first change and must be re-saved, not skipped.
            if kind not in seen and all((d / name).exists() for d in dirs for name, _ in files):
                seen[kind] = asset.key  # already have today's copy; remember hash
                continue
            try:
                base = to_png(await fetch_bytes(asset))
            except FETCH_ERRORS:
                log.exception("failed to fetch %s (%s); will retry on next event", slug, kind)
                continue
            # 2nd+ change today: keep the earlier file, add a time-tagged one
            tag = now.strftime("-%H%M%S") if (day / files[0][0]).exists() else ""
            for d, names in ((day, targets(slug, tag)), (current, files)):
                d.mkdir(parents=True, exist_ok=True)
                for name, letter in names:
                    (stamp(base, letter) if letter else base).save(d / name)
            seen[kind] = asset.key
            changed = True
            log.info("saved %s (%s): %s", slug, kind, [n for n, _ in targets(slug, tag)])

        save_state(state)
        return changed


intents = discord.Intents.default()
intents.members = True
client = discord.Client(intents=intents)


@client.event
async def on_ready():
    for kind in KINDS:  # always exists, even if nothing changed
        (OUT / kind / "current").mkdir(parents=True, exist_ok=True)
    saved = 0
    for guild in client.guilds:
        if not in_scope(guild):
            continue
        for member in guild.members:
            if str(member.id) in USERS:
                if await save_member(member):
                    saved += 1
    log.info("ready as %s: reconciled, %s new avatar(s)", client.user, saved)


@client.event
async def on_member_update(before, after):
    if in_scope(after.guild) and str(after.id) in USERS:
        await save_member(after)


@client.event
async def on_user_update(before, after):
    # global avatar change: find the member in the scoped guild
    for guild in client.guilds:
        if not in_scope(guild):
            continue
        m = guild.get_member(after.id)
        if m and str(m.id) in USERS:
            await save_member(m)
            return


if __name__ == "__main__":
    # log_handler=None: don't let discord.py attach its own stderr handler
    client.run(load_token(), log_handler=None)
