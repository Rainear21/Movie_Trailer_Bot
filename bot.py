"""Discord bot that posts new movie trailers, with a web dashboard for setup.

Runs the Discord bot and the dashboard website in one process. Each server
picks its channel, studios and filters on the dashboard (or with slash commands).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from db import Database
from sources import (TMDB_POSTER, fetch_tmdb, fetch_youtube, guess_title, is_full_trailer,
                     keyword_in, normalize_channel_ref, title_movie_key, tmdb_classify, tmdb_movie_key,
                     tmdb_movie_trailer, tmdb_release_info, tmdb_releases_between, tmdb_search_movies,
                     tmdb_where_to_watch)
from version import VERSION

BASE = Path(__file__).resolve().parent
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("trailerbot")

BOT_PERMISSIONS = 1024 | 2048 | 16384  # View Channel, Send Messages, Embed Links
BRAND_COLOR = 0xF2B544
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MAX_FOLLOWER_PINGS = 40        # per message; more followers get a second message
DAILY_HOUR = 10                # local hour for release day reminders and the monthly top list
MOVIE_ID_PREFIX = "tmdb-id:"   # what a picked /trailer suggestion sends instead of the typed text
CHECK_COOLDOWN = 300           # seconds between /trailers check runs in one server
CHECK_MIN_GAP = 60             # ...and between manual checks overall, whoever asks

HELP_TEXT = """**Movie trailers**
`/trailer <movie>` - find any movie's official trailer
`/trailers latest` - trailers recently posted here
`/trailers upcoming` - movies out in theaters this week
`/trailers top` - this month's most hyped trailers
`/watch <movie>` - where to stream, rent or buy a movie
`/follow <name>` - get pinged for a movie, franchise or studio (`/unfollow`, `/following`)

**Under each trailer**
🔔 **Follow** - get pinged for new trailers of that movie, and on the day it comes out
🔥 **Hype** - vote for the trailer; the server's top list comes out monthly

**For people with Manage Server**
`/trailers setchannel` - post new trailers in a channel
`/trailers stop` - pause posts
`/trailers check` - look for new trailers now
`/trailers dashboard` - studios, filters, genres, role pings and the weekly list

-# Version """ + VERSION


def load_config() -> dict:
    try:
        return json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit("config.json is missing.")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"config.json is not valid JSON: {exc}")


def guild_tz(guild: dict) -> ZoneInfo:
    try:
        return ZoneInfo(guild.get("timezone") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


# ---------------------------------------------------------------------- matching
def guild_source_keys(guild: dict, handle_cache: dict, tmdb_on: bool) -> set[str]:
    keys = set()
    for ref in guild["youtube_channels"]:
        channel_id, handle = normalize_channel_ref(ref)
        channel_id = channel_id or handle_cache.get(handle.lower())
        if channel_id:
            keys.add(f"yt:{channel_id}")
    if tmdb_on and guild["use_tmdb"]:
        keys.add("tmdb")
    return keys


def genres_ok(guild: dict, genres: list[int]) -> bool:
    include, exclude = set(guild.get("genres_include") or []), set(guild.get("genres_exclude") or [])
    if include and not include & set(genres):
        return False  # also skips trailers whose genre is unknown
    return not exclude & set(genres)


def trailer_rank(video: dict) -> tuple:
    """Higher is better: a full trailer over a teaser, official over not, then the newest."""
    t = video["title"].lower()
    return ("trailer" in t, "teaser" not in t, "official" in t,
            video.get("published") or video.get("discovered_at") or "")


def best_per_movie(videos: list[dict]) -> dict[str, dict]:
    """movie key -> the one trailer to post for that movie."""
    best: dict[str, dict] = {}
    for v in videos:
        key = v["movie_key"]
        if key not in best or trailer_rank(v) > trailer_rank(best[key]):
            best[key] = v
    return best


def video_matches(guild: dict, video: dict, keys: set[str]) -> bool:
    via = video["sources"] & keys
    if not via:
        return False
    if guild["skip_shorts"] and "/shorts/" in video["url"]:
        return False
    if guild.get("movies_only", True) and video.get("media_type") == "tv":
        return False
    if not genres_ok(guild, video.get("genres") or []):
        return False
    # Keywords match from the start of a word, so "review" doesn't block "Preview".
    title = video["title"]
    if any(keyword_in(w, title) for w in guild["exclude_keywords"]):
        return False
    if "tmdb" in via:  # TMDB already tells us it's a trailer or teaser
        return True
    return not guild["include_keywords"] or any(keyword_in(w, title) for w in guild["include_keywords"])


# ---------------------------------------------------------------------- formatting
def short_date(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def format_release(release_date: str | None) -> str | None:
    """'2026-12-18' -> 'Releases Dec 18, 2026' (or 'Released ...' if it's in the past)."""
    try:
        d = date.fromisoformat(release_date or "")
    except ValueError:
        return None
    verb = "Releases" if d >= date.today() else "Released"
    return f"{verb} {short_date(d)}, {d.year}"


def format_post(video: dict, ping_role_id: int | None, follower_ids: list[int] = ()) -> str:
    lines = [f"<@&{ping_role_id}>"] if ping_role_id else []
    lines.append(f"🎬 **{video['title']}**")
    details = [f"via {video['source_name']}"]
    release = format_release(video.get("release_date"))
    if release:
        details.append(release)
    lines.append(" · ".join(details))
    lines.append(video["url"])  # Discord turns this into a playable YouTube embed
    if follower_ids:
        lines.append(ping_line(follower_ids))
    return "\n".join(lines)


def ping_line(user_ids: list[int]) -> str:
    return "🔔 " + " ".join(f"<@{uid}>" for uid in user_ids)


def ping_mentions(user_ids: list[int], role_id: int | None = None) -> discord.AllowedMentions:
    return discord.AllowedMentions(
        everyone=False, roles=[discord.Object(role_id)] if role_id else False,
        users=[discord.Object(u) for u in user_ids] if user_ids else False)


def format_reminder(movie: dict, follower_ids: list[int]) -> str:
    where = {"theaters": "is in theaters today!", "home": "is out today to watch at home!"}
    lines = [f"🎟️ **{movie['title']}** {where.get(movie['kind'], 'is out today!')}"]
    if movie["trailer"]:
        lines.append(movie["trailer"])
    lines.append(ping_line(follower_ids))
    return "\n".join(lines)


def watch_embed(movie: dict, offers: dict, region: str) -> discord.Embed:
    year = (movie.get("release_date") or "")[:4]
    embed = discord.Embed(title=f"📺 {movie.get('title', 'Unknown')}" + (f" ({year})" if year else ""),
                          url=offers["link"], color=BRAND_COLOR)
    for key, label in (("stream", "Stream"), ("free", "Free"), ("rent", "Rent"), ("buy", "Buy")):
        if offers[key]:
            embed.add_field(name=label, value=", ".join(offers[key][:10])[:1024], inline=False)
    if not embed.fields:
        embed.description = f"Not on any streaming, rental or purchase service in {region} that we know of."
        release = format_release(movie.get("release_date"))
        if release and release.startswith("Releases"):
            embed.description += f" {release}."
    if movie.get("poster_path"):
        embed.set_thumbnail(url=f"{TMDB_POSTER}{movie['poster_path']}")
    embed.set_footer(text=f"Availability in {region} · Data from JustWatch via TMDB")
    return embed


def month_start(day: date, tz: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, 1, tzinfo=tz)


def hype_embed(rows: list[dict], month: date) -> discord.Embed:
    embed = discord.Embed(title=f"🔥 Most hyped trailers · {month.strftime('%B %Y')}", color=BRAND_COLOR)
    embed.description = "\n".join(
        f"**{i}.** [{r['title'].replace('[', '(').replace(']', ')')}]({r['url']}) · 🔥 {r['votes']}"
        for i, r in enumerate(rows, 1)) or "No votes yet. Press 🔥 under a trailer to start."
    return embed


def digest_embed(movies: list[dict], start: date, end: date, region: str) -> discord.Embed:
    embed = discord.Embed(title=f"🍿 Out in theaters this week · {short_date(start)} – {short_date(end)}",
                          color=BRAND_COLOR)
    if movies:
        lines = []
        for m in movies:
            line = f"**{m['title']}** — {m['date'].strftime('%a')}, {short_date(m['date'])}"
            if m["trailer"]:
                line += f" · [Trailer]({m['trailer']})"
            lines.append(line)
        embed.description = "\n".join(lines)[:4000]
        poster = next((m["poster"] for m in movies if m["poster"]), None)
        if poster:
            embed.set_thumbnail(url=poster)
    else:
        embed.description = "No new theatrical releases this week."
    embed.set_footer(text=f"Theatrical release dates for {region} · Data from TMDB")
    return embed


def digest_due(guild: dict, local_now: datetime) -> bool:
    """Is it time for this server's weekly post? (local_now is in the server's time zone)"""
    return (guild["digest_enabled"] and local_now.weekday() == guild["digest_day"]
            and local_now.hour >= guild["digest_hour"]
            and guild["last_digest"] != local_now.date().isoformat())


def picked_movie_id(value: str) -> int | None:
    """The TMDB id when a /trailer suggestion was picked; None for typed text, even "1917" or "2012"."""
    rest = value[len(MOVIE_ID_PREFIX):] if value.startswith(MOVIE_ID_PREFIX) else ""
    return int(rest) if rest.isascii() and rest.isdigit() else None


def clean_keyword(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()[:50]


# ---------------------------------------------------------------------- buttons under trailers
# The video id is part of each button's id, so buttons on old posts keep working after a restart.
TRAILER_GONE = "This trailer is too old - the bot no longer has its details."


class FollowButton(discord.ui.DynamicItem[discord.ui.Button], template=r"trailer:follow:(?P<vid>[\w-]+)"):
    def __init__(self, video_id: str):
        self.video_id = video_id
        super().__init__(discord.ui.Button(label="Follow", emoji="🔔", style=discord.ButtonStyle.secondary,
                                           custom_id=f"trailer:follow:{video_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["vid"])

    async def callback(self, interaction: discord.Interaction):
        bot = interaction.client
        video = bot.db.get_video(self.video_id)
        if video is None:
            await interaction.response.send_message(TRAILER_GONE, ephemeral=True)
            return
        title = guess_title(video["title"])
        result = bot.db.toggle_movie_follow(interaction.guild_id, interaction.user.id,
                                            clean_keyword(title), video["movie_key"])
        if result == "limit":
            msg = "You're following the maximum of 25 things here. Use /unfollow to make room."
        elif result == "exists":
            msg = f"You're already following **{title}**. Use /unfollow to stop."
        elif result == "removed":
            msg = f"Unfollowed **{title}**."
        else:
            msg = f"Done! You'll be pinged when a new **{title}** trailer is posted here"
            if bot.will_remind(bot.db.get_guild(interaction.guild_id), video):
                msg += ", and on the day it comes out"
            msg += ". Press Follow again to stop."
        await interaction.response.send_message(msg, ephemeral=True)


class HypeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"trailer:hype:(?P<vid>[\w-]+)"):
    def __init__(self, video_id: str, count: int = 0):
        self.video_id = video_id
        super().__init__(discord.ui.Button(label=f"Hype · {count}" if count else "Hype", emoji="🔥",
                                           style=discord.ButtonStyle.secondary,
                                           custom_id=f"trailer:hype:{video_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["vid"])

    async def callback(self, interaction: discord.Interaction):
        db = interaction.client.db
        if db.get_video(self.video_id) is None:
            await interaction.response.send_message(TRAILER_GONE, ephemeral=True)
            return
        db.toggle_hype(interaction.guild_id, self.video_id, interaction.user.id)
        # The new count on the button is the confirmation.
        await interaction.response.edit_message(
            view=trailer_buttons(self.video_id, db.hype_count(interaction.guild_id, self.video_id)))


def trailer_buttons(video_id: str, hype: int = 0) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(FollowButton(video_id))
    view.add_item(HypeButton(video_id, hype))
    return view


# ---------------------------------------------------------------------- the bot
class TrailerBot(discord.Client):
    def __init__(self, config: dict):
        # No pings unless a message opts in (trailer posts pass their own allowed_mentions).
        # Stops users from making the bot ping a role or @everyone with text it echoes back.
        super().__init__(intents=discord.Intents.default(),
                         allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.config = config
        self.tmdb_key = os.getenv("TMDB_API_KEY", "").strip() or None
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        self.port = int(os.getenv("PORT", "8080"))
        self.public_url = (os.getenv("PUBLIC_URL") or f"http://localhost:{self.port}").rstrip("/")
        self.owner_ids = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_IDS", ""))}
        self.data_dir = Path(os.getenv("DATA_DIR") or BASE / "data")
        self.db = Database(self.data_dir / "trailerbot.db", config)
        self.contact = os.getenv("CONTACT", "").strip() or None
        self.restart_when_stuck = os.getenv("RESTART_WHEN_STUCK", "").strip().lower() in ("1", "true", "yes")
        self._unhealthy_checks = 0
        self.bad_handles: dict[str, float] = {}     # handles that don't exist -> when to retry
        self.source_status: dict[str, dict] = {}    # YouTube ref -> how its last fetch went
        self.manual_checks: dict[int, float] = {}   # guild id -> last /trailers check
        self.session: aiohttp.ClientSession | None = None
        self.web_runner: web.AppRunner | None = None
        self.check_lock = asyncio.Lock()
        self.last_manual_check = float("-inf")
        self.started_at = datetime.now(timezone.utc)
        self.last_check: dict | None = None
        self.last_ok_check: datetime | None = None
        self._releases_cache: dict[tuple, tuple[float, list]] = {}
        self._release_info_cache: dict[tuple, tuple[float, dict | None]] = {}

    @property
    def tmdb_on(self) -> bool:
        return bool(self.tmdb_key) and self.config.get("tmdb", {}).get("enabled", True)

    @property
    def poll_minutes(self) -> int:
        return max(5, int(self.config.get("poll_minutes", 15)))

    @property
    def region(self) -> str:
        return self.config.get("tmdb", {}).get("region", "US")

    def invite_url(self, guild_id: int | None = None) -> str:
        url = (f"https://discord.com/oauth2/authorize?client_id={self.client_id}"
               f"&scope=bot%20applications.commands&permissions={BOT_PERMISSIONS}")
        if guild_id:
            url += f"&guild_id={guild_id}&disable_guild_select=true"
        return url

    def is_healthy(self) -> bool:
        if not self.is_ready():
            return False
        window = timedelta(minutes=max(3 * self.poll_minutes, 30))
        reference = self.last_ok_check or self.started_at
        return datetime.now(timezone.utc) - reference < window

    # ------------------------------------------------------------------ lifecycle
    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DiscordTrailerBot/2.0",
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=aiohttp.ClientTimeout(total=30),
        )
        info = await self.application_info()
        self.client_id = self.client_id or str(info.id)
        if info.team:
            self.owner_ids |= {m.id for m in info.team.members}
        elif info.owner:
            self.owner_ids.add(info.owner.id)
        register_commands(self)
        self.add_dynamic_items(FollowButton, HypeButton)
        try:
            # Here rather than in on_ready, which runs again on every reconnect.
            await self.tree.sync()  # global; can take a few minutes to appear the first time
        except discord.HTTPException as exc:
            log.warning("Couldn't sync slash commands: %s", exc)

        from web import create_app
        self.web_runner = web.AppRunner(create_app(self))
        await self.web_runner.setup()
        await web.TCPSite(self.web_runner, "0.0.0.0", self.port).start()
        log.info("Dashboard running at %s", self.public_url)
        log.info("Discord OAuth2 redirect must be exactly: %s/callback  (client ID %s)",
                 self.public_url, self.client_id)
        if not self.client_secret:
            log.warning("DISCORD_CLIENT_SECRET not set - dashboard login is disabled.")

        self.poll.change_interval(minutes=self.poll_minutes)
        self.poll.start()
        self.digest_loop.start()
        self.daily_loop.start()
        if self.restart_when_stuck:
            self.watchdog.start()

    async def close(self):
        if self.web_runner:
            await self.web_runner.cleanup()
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        log.info("Logged in as %s in %d server(s)", self.user, len(self.guilds))

    async def on_guild_remove(self, guild: discord.Guild):
        # Fired when the bot is kicked or the server is deleted, not during Discord outages.
        self.db.delete_guild(guild.id)
        self.manual_checks.pop(guild.id, None)
        log.info("Removed from server %s; its settings and follows were deleted", guild.id)

    @tasks.loop(minutes=5)
    async def watchdog(self):
        """Exit when the bot has been stuck for a while, so Docker's restart policy brings it back."""
        self._unhealthy_checks = 0 if self.is_healthy() else self._unhealthy_checks + 1
        if self._unhealthy_checks >= 3:
            log.critical("Unhealthy for %d minutes - exiting so the container restarts",
                         5 * self._unhealthy_checks)
            logging.shutdown()
            os._exit(1)

    # ------------------------------------------------------------------ trailer checks
    @tasks.loop(minutes=15)
    async def poll(self):
        try:
            await self.run_check()
        except Exception as exc:
            log.exception("Trailer check failed")
            self.last_check = {"at": datetime.now(timezone.utc), "ok": False, "error": str(exc)}

    @poll.before_loop
    async def before_poll(self):
        await self.wait_until_ready()

    async def run_check(self) -> int:
        async with self.check_lock:
            started = time.monotonic()
            # Servers the bot has left are skipped, so their studios stop being polled.
            guilds = [g for g in self.db.active_guilds() if self.get_guild(g["guild_id"]) is not None]
            refs: list[str] = []
            for g in guilds or [{"youtube_channels": self.config.get("youtube_channels", [])}]:
                for ref in g["youtube_channels"]:
                    if ref.lower() not in (r.lower() for r in refs):
                        refs.append(ref)

            cache = self.db.handle_cache()
            status: dict[str, dict] = {}
            found = await fetch_youtube(self.session, refs, cache, [], [], False,
                                        bad=self.bad_handles, status=status)
            self.source_status = status
            self.db.save_handle_cache(cache)
            if self.tmdb_on and (not guilds or any(g["use_tmdb"] for g in guilds)):
                try:
                    found += await fetch_tmdb(self.session, self.tmdb_key, self.config.get("tmdb", {}))
                except Exception as exc:
                    log.warning("TMDB check failed: %s", exc)

            fresh = self.db.record_trailers(found, int(self.config.get("max_age_days", 7)))
            await self.classify(fresh)
            log.info("Checked %d sources: %d videos, %d new trailers", len(refs), len(found), len(fresh))

            posted = 0
            for g in guilds:
                posted += await self.deliver(g, cache)
            self.db.prune()
            try:
                if self.db.backup(self.data_dir / "backups"):
                    log.info("Saved today's database backup")
            except Exception:
                log.exception("Database backup failed")

            self.last_ok_check = datetime.now(timezone.utc)
            self.last_check = {"at": self.last_ok_check, "ok": True, "error": None,
                               "seconds": round(time.monotonic() - started, 1), "sources": len(refs),
                               "videos": len(found), "new": len(fresh), "posted": posted}
            return posted

    async def classify(self, videos: list[dict]) -> None:
        """Label new YouTube trailers as movie or series, with genres, for the server filters."""
        seen: dict[str, tuple[str, list[int], str | None]] = {}
        for v in videos:
            if v["media_type"]:
                continue
            key = guess_title(v["title"]).lower()
            if key not in seen:
                try:
                    seen[key] = await tmdb_classify(self.session, self.tmdb_key, v["title"])
                except Exception as exc:
                    log.debug("Couldn't classify %r: %s", v["title"], exc)
                    seen[key] = ("unknown", [], None)
            media_type, genres, movie_key = seen[key]
            self.db.set_classification(v["video_id"], media_type, genres, movie_key)
            if media_type == "tv":
                log.info("Labelled as a series: %s", v["title"])

    async def deliver(self, guild: dict, cache: dict) -> int:
        candidates = self.db.candidates_for(guild)
        if not candidates:
            return 0
        channel = self.get_channel(guild["channel_id"])
        if channel is None:
            self.db.set_guild_error(guild["guild_id"], "The trailer channel no longer exists. Pick a new one.")
            return 0
        keys = guild_source_keys(guild, cache, self.tmdb_on)
        limit = int(self.config.get("max_posts_per_check", 10))
        role = guild["ping_role_id"]
        # One trailer per movie: the same trailer is often on several channels and TMDB,
        # and a movie can get a teaser, trailer and international trailer on the same day.
        # The exception: after only a teaser, the full trailer still gets posted.
        cooldown = int(self.config.get("movie_cooldown_days", 7))
        recent = self.db.recent_movie_keys(guild["guild_id"], cooldown) if cooldown > 0 else {}
        matching = [v for v in candidates if video_matches(guild, v, keys)]
        best = best_per_movie(matching)
        posted = 0
        for video in matching:
            if posted >= limit:
                break
            if cooldown > 0:
                key, full = video["movie_key"], is_full_trailer(video["title"])
                if best[key] is not video:
                    continue
                if key in recent and (recent[key] or not full):
                    continue
            followers = list(self.db.followers_matching(
                guild["guild_id"], f"{video['title']} {video['source_name']}",
                {video["movie_key"], title_movie_key(video["title"])}))
            first = followers[:MAX_FOLLOWER_PINGS]
            try:
                await channel.send(format_post(video, role, first), allowed_mentions=ping_mentions(first, role),
                                   view=trailer_buttons(video["video_id"]))
            except discord.Forbidden:
                # Not recorded as failed: once an admin fixes the permission, it is posted.
                self.db.set_guild_error(guild["guild_id"],
                                        f"Missing permission to post in #{channel.name}. "
                                        "Give the bot View Channel, Send Messages and Embed Links there.")
                return posted
            except discord.HTTPException as exc:
                log.warning("Post of %s to guild %s failed: %s", video["video_id"], guild["guild_id"], exc)
                if exc.status < 500:
                    # Discord rejected the message itself; record it so it isn't retried on every check.
                    self.db.record_post(guild["guild_id"], video["video_id"], ok=False)
                continue  # a Discord outage (5xx) is tried again on the next check
            self.db.record_post(guild["guild_id"], video["video_id"], ok=True)
            await self.ping_rest(channel, followers)
            if cooldown > 0:
                recent[video["movie_key"]] = recent.get(video["movie_key"], False) or full
            posted += 1
            await asyncio.sleep(1)
        if posted:
            self.db.set_guild_error(guild["guild_id"], None)
        return posted

    async def ping_rest(self, channel, followers: list[int]) -> None:
        """Ping the followers who didn't fit in the post itself."""
        for i in range(MAX_FOLLOWER_PINGS, len(followers), MAX_FOLLOWER_PINGS):
            batch = followers[i:i + MAX_FOLLOWER_PINGS]
            try:
                await channel.send(ping_line(batch), allowed_mentions=ping_mentions(batch))
            except discord.HTTPException as exc:
                log.warning("Couldn't ping the remaining followers: %s", exc)
                return

    # ------------------------------------------------------------------ weekly releases
    async def releases(self, start: date, end: date, region: str | None = None) -> list[dict]:
        region = region or self.region
        key = (region, start, end)
        cached = self._releases_cache.get(key)
        if cached and time.monotonic() - cached[0] < 6 * 3600:
            return cached[1]
        movies = await tmdb_releases_between(self.session, self.tmdb_key, region, start, end)
        self._releases_cache = {k: v for k, v in self._releases_cache.items()
                                if time.monotonic() - v[0] < 6 * 3600}
        self._releases_cache[key] = (time.monotonic(), movies)
        return movies

    async def week_embed(self, guild: dict | None, start: date) -> discord.Embed:
        end = start + timedelta(days=6)
        region = (guild or {}).get("region") or self.region
        movies = await self.releases(start, end, region)
        if guild:
            movies = [m for m in movies if genres_ok(guild, m["genres"])]
        return digest_embed(movies[:12], start, end, region)

    async def send_digest(self, guild: dict) -> str:
        """Post this week's releases to the server's channel. Returns 'ok' or an error code."""
        if not self.tmdb_key:
            return "no_tmdb"
        channel = self.get_channel(guild["channel_id"]) if guild["channel_id"] else None
        if channel is None:
            return "no_channel"
        today = datetime.now(guild_tz(guild)).date()
        try:
            embed = await self.week_embed(guild, today)
        except Exception as exc:
            log.warning("Weekly releases lookup failed: %s", exc)
            return "tmdb_failed"
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            self.db.set_guild_error(guild["guild_id"], f"Missing permission to post in #{channel.name}.")
            return "forbidden"
        except discord.HTTPException:
            return "send_failed"
        return "ok"

    @tasks.loop(minutes=10)
    async def digest_loop(self):
        # An exception escaping a tasks.loop stops it for good, so nothing may escape.
        try:
            await self.run_digests()
        except Exception:
            log.exception("Weekly releases loop failed")

    async def run_digests(self) -> None:
        if not self.tmdb_key:
            return
        for guild in self.db.active_guilds():
            try:
                await self.digest_for(guild)
            except Exception:  # one bad server shouldn't stop the rest
                log.exception("Weekly releases for guild %s failed", guild["guild_id"])

    async def digest_for(self, guild: dict) -> None:
        if self.get_guild(guild["guild_id"]) is None:
            return
        local = datetime.now(guild_tz(guild))
        if not digest_due(guild, local):
            return
        today = local.date().isoformat()
        result = await self.send_digest(guild)
        if result != "tmdb_failed":  # TMDB hiccups are retried on the next loop
            self.db.set_last_digest(guild["guild_id"], today)
        log.info("Weekly releases for guild %s: %s", guild["guild_id"], result)

    @digest_loop.before_loop
    async def before_digest(self):
        await self.wait_until_ready()

    # ------------------------------------------------------------------ release reminders, monthly top list
    @tasks.loop(minutes=10)
    async def daily_loop(self):
        try:
            for guild in self.db.active_guilds():
                if self.get_guild(guild["guild_id"]) is None:
                    continue
                local = datetime.now(guild_tz(guild))
                for job in (self.remind_for, self.hype_list_for):
                    try:  # one bad server shouldn't stop the rest
                        await job(guild, local)
                    except Exception:
                        log.exception("%s for guild %s failed", job.__name__, guild["guild_id"])
        except Exception:  # an exception escaping a tasks.loop stops it for good
            log.exception("Daily loop failed")

    @daily_loop.before_loop
    async def before_daily(self):
        await self.wait_until_ready()

    def will_remind(self, guild: dict, video: dict) -> bool:
        """Can a follower of this trailer's movie expect a release day reminder?"""
        released = (video.get("release_date") or "9999") < date.today().isoformat()
        return bool(self.tmdb_key and guild["release_reminders"] and not released
                    and video["movie_key"].startswith("tmdb:movie:"))

    async def release_info(self, movie_id: int, region: str) -> dict | None:
        now = time.monotonic()
        self._release_info_cache = {k: v for k, v in self._release_info_cache.items() if now - v[0] < 6 * 3600}
        if (movie_id, region) not in self._release_info_cache:
            info = await tmdb_release_info(self.session, self.tmdb_key, movie_id, region)
            self._release_info_cache[movie_id, region] = (now, info)
        return self._release_info_cache[movie_id, region][1]

    async def remind_for(self, guild: dict, local: datetime) -> None:
        """Ping followers of the movies that come out today in this server's country."""
        gid, today = guild["guild_id"], local.date()
        if (not self.tmdb_key or not guild["release_reminders"] or local.hour < DAILY_HOUR
                or guild["last_reminder"] == today.isoformat()):
            return
        channel = self.get_channel(guild["channel_id"])
        if channel is None:
            return
        if self.db.has_follows(gid) and not await self.send_reminders(guild, channel, today):
            return  # TMDB or Discord trouble: tried again on the next loop
        self.db.set_last_reminder(gid, today.isoformat())

    async def send_reminders(self, guild: dict, channel, today: date) -> bool:
        """Returns False if something should be tried again."""
        gid, region = guild["guild_id"], guild["region"]
        # Movies followed with the button are looked up one by one. Typed follows ("dune", "a24")
        # are matched against everything that opens today, by title and studio.
        todo = {int(k.rsplit(":", 1)[1]): ("", {k}) for k in self.db.followed_movie_keys(gid)
                if k.startswith("tmdb:movie:")}
        for m in await self.releases(today, today, region):
            if genres_ok(guild, m["genres"]):
                todo[m["id"]] = (" ".join([m["title"], *m["studios"]]),
                                 {tmdb_movie_key("movie", m["id"]), title_movie_key(m["title"])})
        complete = True
        for movie_id, (text, keys) in todo.items():
            followers = list(self.db.followers_matching(gid, text, keys))
            if not followers or self.db.reminder_sent(gid, movie_id):
                continue
            try:
                movie = await self.release_info(movie_id, region)
            except Exception as exc:
                log.warning("Release date lookup for movie %s failed: %s", movie_id, exc)
                complete = False
                continue
            if movie is None or movie["date"] != today:
                continue
            first = followers[:MAX_FOLLOWER_PINGS]
            try:
                await channel.send(format_reminder(movie, first), allowed_mentions=ping_mentions(first))
            except discord.Forbidden:
                self.db.set_guild_error(gid, f"Missing permission to post in #{channel.name}.")
                return False
            except discord.HTTPException as exc:
                log.warning("Release reminder for guild %s failed: %s", gid, exc)
                complete = complete and exc.status < 500
                continue
            self.db.record_reminder(gid, movie_id)
            # A button follow has done its job once the movie is out; typed follows stay.
            self.db.delete_movie_follows(gid, keys)
            await self.ping_rest(channel, followers)
            await asyncio.sleep(1)
        return complete

    async def hype_list_for(self, guild: dict, local: datetime) -> None:
        """Post last month's most hyped trailers in the first days of a month."""
        month = local.strftime("%Y-%m")
        if (not guild["hype_monthly"] or guild["last_hype_month"] == month or local.day > 3
                or local.hour < DAILY_HOUR):
            return
        channel = self.get_channel(guild["channel_id"])
        if channel is None:
            return
        tz = guild_tz(guild)
        end = month_start(local.date(), tz)
        start = month_start(local.date().replace(day=1) - timedelta(days=1), tz)
        rows = self.db.top_hyped(guild["guild_id"], start, end)
        if rows:
            try:
                await channel.send(embed=hype_embed(rows, start.date()))
            except discord.HTTPException as exc:
                log.warning("Monthly top list for guild %s failed: %s", guild["guild_id"], exc)
                if exc.status == 403 or exc.status >= 500:
                    return  # tried again on the next loop
        self.db.set_last_hype_month(guild["guild_id"], month)


# ---------------------------------------------------------------------- slash commands
def register_commands(bot: TrailerBot):
    group = app_commands.Group(name="trailers", description="Movie trailer feed", guild_only=True)

    @group.command(name="dashboard", description="Get the link to set up the bot for this server")
    async def dashboard(interaction: discord.Interaction):
        await interaction.response.send_message(
            f"Set up trailers for this server here: {bot.public_url}/dashboard/{interaction.guild_id}",
            ephemeral=True)

    @group.command(name="setchannel", description="Post new trailers in this channel (or the one you pick)")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setchannel(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
        channel = channel or interaction.channel
        settings = bot.db.get_guild(interaction.guild_id)
        settings.update(channel_id=channel.id, enabled=True)
        bot.db.save_guild(settings)
        await interaction.response.send_message(
            f"New trailers will be posted in {channel.mention}. "
            f"Fine-tune studios and filters at {bot.public_url}/dashboard/{interaction.guild_id}",
            ephemeral=True)

    @group.command(name="stop", description="Pause trailer posts in this server")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def stop(interaction: discord.Interaction):
        settings = bot.db.get_guild(interaction.guild_id)
        settings["enabled"] = False
        bot.db.save_guild(settings)
        await interaction.response.send_message("Trailer posts paused. Turn them back on in the dashboard "
                                                "or with /trailers setchannel.", ephemeral=True)

    @group.command(name="check", description="Check for new trailers right now")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def check(interaction: discord.Interaction):
        now = time.monotonic()
        # Each server has its own cooldown, so one busy server can't lock out the others.
        if now - bot.manual_checks.get(interaction.guild_id, -CHECK_COOLDOWN) < CHECK_COOLDOWN:
            await interaction.response.send_message("This server just ran a check - try again in a few minutes.",
                                                    ephemeral=True)
            return
        bot.manual_checks[interaction.guild_id] = now
        if bot.check_lock.locked() or now - bot.last_manual_check < CHECK_MIN_GAP:
            # A check covers every server, so one that just ran (or is running) covers this one too.
            await interaction.response.send_message(
                "A check is running or just finished - any new trailers are on their way.", ephemeral=True)
            return
        bot.last_manual_check = now
        await interaction.response.defer(ephemeral=True, thinking=True)
        await bot.run_check()
        await interaction.followup.send("Done - any new trailers have been posted.", ephemeral=True)

    @group.command(name="help", description="What this bot can do")
    async def help_command(interaction: discord.Interaction):
        await interaction.response.send_message(HELP_TEXT, ephemeral=True)

    @group.command(name="latest", description="Show the most recently posted trailers")
    async def latest(interaction: discord.Interaction, count: app_commands.Range[int, 1, 10] = 5):
        recent = bot.db.recent_posts(interaction.guild_id, count)
        if not recent:
            await interaction.response.send_message("No trailers posted here yet.", ephemeral=True)
            return
        text = "\n".join(f"• [{r['title']}](<{r['url']}>) - {r['source_name']}" for r in recent)
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="upcoming", description="Movies coming out in theaters this week")
    @app_commands.checks.cooldown(1, 10)
    async def upcoming(interaction: discord.Interaction):
        if not bot.tmdb_key:
            await interaction.response.send_message(
                "This needs a TMDB API key, which isn't set up on this bot yet.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        guild = bot.db.get_guild(interaction.guild_id)
        try:
            embed = await bot.week_embed(guild, datetime.now(guild_tz(guild)).date())
        except Exception as exc:
            log.warning("/trailers upcoming failed: %s", exc)
            await interaction.followup.send("Couldn't load this week's releases. Try again in a minute.")
            return
        await interaction.followup.send(embed=embed)

    @group.command(name="top", description="This month's most hyped trailers in this server")
    @app_commands.checks.cooldown(1, 10)
    async def top(interaction: discord.Interaction):
        now = datetime.now(guild_tz(bot.db.get_guild(interaction.guild_id)))
        rows = bot.db.top_hyped(interaction.guild_id, month_start(now.date(), now.tzinfo), now + timedelta(minutes=1))
        await interaction.response.send_message(embed=hype_embed(rows, now.date()))

    # ------------------------------------------------------------------ /trailer search
    async def movie_autocomplete(interaction: discord.Interaction, current: str):
        if not bot.tmdb_key or len(current.strip()) < 2:
            return []
        try:
            movies = await tmdb_search_movies(bot.session, bot.tmdb_key, current.strip(), limit=10)
        except Exception:
            return []
        choices = []
        for m in movies:
            year = (m.get("release_date") or "")[:4]
            name = f"{m.get('title', '?')} ({year})" if year else m.get("title", "?")
            choices.append(app_commands.Choice(name=name[:100], value=f"{MOVIE_ID_PREFIX}{m['id']}"))
        return choices

    async def find_movie_id(movie: str) -> int | None:
        movie_id = picked_movie_id(movie)
        if movie_id is None:  # typed a title without picking a suggestion
            results = await tmdb_search_movies(bot.session, bot.tmdb_key, movie, limit=1)
            movie_id = results[0]["id"] if results else None
        return movie_id

    @bot.tree.command(name="watch", description="See where a movie is streaming, or can be rented or bought")
    @app_commands.describe(movie="Start typing a movie title")
    @app_commands.autocomplete(movie=movie_autocomplete)
    @app_commands.checks.cooldown(1, 5)
    async def watch(interaction: discord.Interaction, movie: str):
        if not bot.tmdb_key:
            await interaction.response.send_message(
                "Movie search isn't set up on this bot yet (it needs a TMDB API key).", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        region = bot.db.get_guild(interaction.guild_id)["region"] if interaction.guild_id else bot.region
        try:
            movie_id = await find_movie_id(movie)
            if movie_id is None:
                await interaction.followup.send(f"Couldn't find a movie called **{movie[:100]}**.")
                return
            details, offers = await tmdb_where_to_watch(bot.session, bot.tmdb_key, movie_id, region)
        except Exception as exc:
            log.warning("/watch lookup failed: %s", exc)
            await interaction.followup.send("Movie search is having trouble right now. Try again in a minute.")
            return
        await interaction.followup.send(embed=watch_embed(details, offers, region))

    @bot.tree.command(name="trailer", description="Find the official trailer for a movie")
    @app_commands.describe(movie="Start typing a movie title")
    @app_commands.autocomplete(movie=movie_autocomplete)
    @app_commands.checks.cooldown(1, 5)
    async def trailer(interaction: discord.Interaction, movie: str):
        if not bot.tmdb_key:
            await interaction.response.send_message(
                "Movie search isn't set up on this bot yet (it needs a TMDB API key).", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            movie_id = await find_movie_id(movie)
            if movie_id is None:
                await interaction.followup.send(f"Couldn't find a movie called **{movie[:100]}**.")
                return
            details, video = await tmdb_movie_trailer(bot.session, bot.tmdb_key, movie_id)
        except Exception as exc:
            log.warning("/trailer lookup failed: %s", exc)
            await interaction.followup.send("Movie search is having trouble right now. Try again in a minute.")
            return

        year = (details.get("release_date") or "")[:4]
        title = f"{details.get('title', 'Unknown')}" + (f" ({year})" if year else "")
        if not video:
            await interaction.followup.send(f"**{title}** doesn't have a trailer on YouTube yet.")
            return
        lines = [f"🎬 **{title}** - {video.get('name') or video.get('type')}"]
        release = format_release(details.get("release_date"))
        if release:
            lines.append(release)
        lines.append(f"https://www.youtube.com/watch?v={video['key']}")
        await interaction.followup.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------ follows
    @bot.tree.command(name="follow", description="Get pinged when a trailer for a movie or franchise is posted")
    @app_commands.describe(name="A movie, franchise or studio, e.g. Dune, Star Wars, Marvel, A24")
    @app_commands.guild_only()
    async def follow(interaction: discord.Interaction, name: str):
        keyword = clean_keyword(name)
        if len(keyword) < 2:
            await interaction.response.send_message("That's too short - try a movie or franchise name.",
                                                    ephemeral=True)
            return
        result = bot.db.add_follow(interaction.guild_id, interaction.user.id, keyword)
        settings = bot.db.get_guild(interaction.guild_id)
        if result == "limit":
            msg = "You're following the maximum of 25 things here. Use /unfollow to make room."
        elif result == "exists":
            msg = f"You're already following **{keyword}**."
        else:
            msg = f"Done! You'll be pinged when a **{keyword}** trailer is posted here."
            if not settings["channel_id"] or not settings["enabled"]:
                msg += " (Heads up: this server hasn't turned trailer posts on yet.)"
        await interaction.response.send_message(msg, ephemeral=True)

    async def my_follows_autocomplete(interaction: discord.Interaction, current: str):
        follows = bot.db.user_follows(interaction.guild_id, interaction.user.id)
        return [app_commands.Choice(name=f, value=f) for f in follows if current.lower() in f][:25]

    @bot.tree.command(name="unfollow", description="Stop getting pinged for something you follow")
    @app_commands.autocomplete(name=my_follows_autocomplete)
    @app_commands.guild_only()
    async def unfollow(interaction: discord.Interaction, name: str):
        keyword = clean_keyword(name)
        if bot.db.remove_follow(interaction.guild_id, interaction.user.id, keyword):
            msg = f"Unfollowed **{keyword}**."
        else:
            msg = f"You weren't following **{keyword}**. Use /following to see your list."
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="following", description="See the movies and franchises you follow")
    @app_commands.guild_only()
    async def following(interaction: discord.Interaction):
        follows = bot.db.user_follows(interaction.guild_id, interaction.user.id)
        if not follows:
            msg = "You're not following anything yet. Try `/follow Dune`."
        else:
            msg = "You'll be pinged for:\n" + "\n".join(f"• {f}" for f in follows)
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.MissingPermissions):
            msg = "You need the **Manage Server** permission for that."
        elif isinstance(error, app_commands.CommandOnCooldown):
            msg = f"Slow down a little - try again in {error.retry_after:.0f}s."
        else:
            log.exception("Command error", exc_info=error)
            msg = "Something went wrong running that command."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    bot.tree.add_command(group)


def main():
    load_dotenv(BASE / ".env")
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
    TrailerBot(load_config()).run(token, log_handler=None)


if __name__ == "__main__":
    main()
