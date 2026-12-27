import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import bot as botmod
from sources import Trailer

CONFIG = {"youtube_channels": [], "include_keywords": ["trailer"], "exclude_keywords": [],
          "max_posts_per_check": 10}


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return botmod.TrailerBot(CONFIG)


def test_mentions_are_off_by_default(bot):
    mentions = bot.allowed_mentions
    assert not mentions.everyone and not mentions.roles and not mentions.users


def test_commands_sync_in_setup_hook_not_on_ready():
    assert "tree.sync" not in inspect.getsource(botmod.TrailerBot.on_ready)
    assert "tree.sync" in inspect.getsource(botmod.TrailerBot.setup_hook)


def http_error(status=400):
    return discord.HTTPException(Mock(status=status, reason="Bad Request"), "rejected")


def add_postable_trailer(bot, vid="vid1"):
    settings = bot.db.get_guild(1)
    settings.update(channel_id=10, youtube_channels=["UC" + "a" * 22])
    bot.db.save_guild(settings)
    bot.db.conn.execute("UPDATE guilds SET configured_at=?",
                        ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),))
    src = "yt:UC" + "a" * 22
    make = lambda v: Trailer(v, f"{v} | Official Trailer", f"https://y/{v}", src, "Studio",
                             datetime.now(timezone.utc))
    bot.db.record_trailers([make("seed")], 7)
    bot.db.record_trailers([make(vid)], 7)
    bot.db.conn.execute("UPDATE videos SET media_type='movie', genres='[]'")
    return bot.db.get_guild(1)


async def test_rejected_post_is_not_retried(bot, monkeypatch):
    guild = add_postable_trailer(bot)
    channel = SimpleNamespace(name="trailers", send=AsyncMock(side_effect=http_error()))
    monkeypatch.setattr(bot, "get_channel", lambda _id: channel)
    monkeypatch.setattr(botmod.asyncio, "sleep", AsyncMock())

    assert await bot.deliver(guild, {}) == 0
    assert channel.send.await_count == 1
    assert await bot.deliver(guild, {}) == 0
    assert channel.send.await_count == 1  # not tried again


async def test_digest_loop_survives_errors(bot, monkeypatch):
    bot.tmdb_key = "key"
    monkeypatch.setattr(bot.db, "active_guilds", Mock(side_effect=RuntimeError("db gone")))
    await bot.digest_loop.coro(bot)  # must not raise, or tasks.loop would stop for good


async def test_one_bad_server_does_not_block_digests(bot, monkeypatch):
    bot.tmdb_key = "key"
    monkeypatch.setattr(bot.db, "active_guilds", lambda: [{"guild_id": 1}, {"guild_id": 2}])
    seen = []

    async def digest_for(guild):
        seen.append(guild["guild_id"])
        if guild["guild_id"] == 1:
            raise RuntimeError("boom")
    monkeypatch.setattr(bot, "digest_for", digest_for)
    await bot.run_digests()
    assert seen == [1, 2]


def add_trailers(bot, videos, configured_hours_ago=1):
    """videos: list of (video_id, title, source_key, extra). Returns the server's settings."""
    settings = bot.db.get_guild(1)
    settings.update(channel_id=10, youtube_channels=["UC" + "a" * 22, "UC" + "b" * 22])
    bot.db.save_guild(settings)
    bot.db.conn.execute("UPDATE guilds SET configured_at=?", (
        (datetime.now(timezone.utc) - timedelta(hours=configured_hours_ago)).isoformat(timespec="seconds"),))
    make = lambda vid, title, src, extra=None: Trailer(vid, title, f"https://y/{vid}", src, "Studio",
                                                      datetime.now(timezone.utc), extra=extra or {})
    sources = {v[2] for v in videos}
    bot.db.record_trailers([make(f"seed-{s}", "Seed | Official Trailer", s) for s in sources], 7)
    bot.db.record_trailers([make(*v) for v in videos], 7)
    bot.db.conn.execute("UPDATE videos SET media_type='movie', genres='[]'")
    return bot.db.get_guild(1)


def capture_posts(bot, monkeypatch):
    sent = []
    channel = SimpleNamespace(name="trailers", send=AsyncMock(side_effect=lambda text, **_: sent.append(text)))
    monkeypatch.setattr(bot, "get_channel", lambda _id: channel)
    monkeypatch.setattr(botmod.asyncio, "sleep", AsyncMock())
    return sent


YT_A, YT_B = "yt:UC" + "a" * 22, "yt:UC" + "b" * 22


async def test_one_post_per_movie_from_several_channels(bot, monkeypatch):
    guild = add_trailers(bot, [
        ("v1", "SUPERMAN | Official Teaser | HBO", YT_A, None),
        ("v2", "Superman - Official Trailer", YT_B, None),
        ("v3", "Superman | Official Trailer 2", YT_A, None),
        ("v4", "Dune: Part Three | Official Trailer", YT_A, None),
    ])
    sent = capture_posts(bot, monkeypatch)
    assert await bot.deliver(guild, {}) == 2
    assert sum("Superman" in s or "SUPERMAN" in s for s in sent) == 1
    assert not any("Teaser" in s for s in sent)  # a full trailer beats the teaser
    assert any("Dune" in s for s in sent)


async def test_tmdb_trailers_grouped_by_movie_id(bot, monkeypatch):
    bot.tmdb_key = "key"
    extra = {"tmdb_id": 99, "genres": []}
    guild = add_trailers(bot, [
        ("t1", "Avatar: Fire and Ash - Teaser", "tmdb", extra),
        ("t2", "Avatar: Fire and Ash - Official Trailer", "tmdb", extra),
        ("t3", "Avatar: Fire and Ash - International Trailer", "tmdb", extra),
    ])
    sent = capture_posts(bot, monkeypatch)
    assert await bot.deliver(guild, {}) == 1
    assert "Official Trailer" in sent[0]


async def test_later_trailer_for_same_movie_waits_for_cooldown(bot, monkeypatch):
    guild = add_trailers(bot, [("v1", "Dune: Part Three | Official Trailer", YT_A, None)])
    sent = capture_posts(bot, monkeypatch)
    assert await bot.deliver(guild, {}) == 1
    make = Trailer("v2", "Dune: Part Three | Final Trailer", "https://y/v2", YT_A, "Studio",
                   datetime.now(timezone.utc))
    bot.db.record_trailers([make], 7)
    bot.db.conn.execute("UPDATE videos SET media_type='movie', genres='[]'")
    assert await bot.deliver(guild, {}) == 0

    bot.config["movie_cooldown_days"] = 0  # turned off: every trailer posts
    try:
        assert await bot.deliver(guild, {}) == 1
    finally:
        bot.config["movie_cooldown_days"] = 7
    assert len(sent) == 2


async def test_classified_youtube_trailer_matches_tmdb_one(bot, monkeypatch):
    bot.tmdb_key = "key"
    guild = add_trailers(bot, [
        ("t1", "Wicked: For Good - Official Trailer", "tmdb", {"tmdb_id": 5, "genres": []}),
        ("v1", "WICKED FOR GOOD | Final Trailer (Universal Pictures) - HD", YT_A, None),
    ])
    # The YouTube title doesn't match the TMDB one, but classifying it finds the same movie.
    bot.db.set_classification("v1", "movie", [], "tmdb:movie:5")
    capture_posts(bot, monkeypatch)
    assert await bot.deliver(guild, {}) == 1


async def test_full_trailer_still_posts_after_a_teaser(bot, monkeypatch):
    guild = add_trailers(bot, [("v1", "Dune: Part Three | Official Teaser Trailer", YT_A, None)])
    sent = capture_posts(bot, monkeypatch)
    assert await bot.deliver(guild, {}) == 1
    later = [Trailer("v2", "Dune: Part Three | Teaser Trailer 2", "https://y/v2", YT_A, "Studio", datetime.now(timezone.utc)),
             Trailer("v3", "Dune: Part Three | Official Trailer", "https://y/v3", YT_A, "Studio",
                     datetime.now(timezone.utc))]
    bot.db.record_trailers(later, 7)
    bot.db.conn.execute("UPDATE videos SET media_type='movie', genres='[]'")
    assert await bot.deliver(guild, {}) == 1
    assert "Official Trailer" in sent[-1]
    assert await bot.deliver(guild, {}) == 0  # the second teaser stays skipped


async def test_missing_permission_does_not_lose_the_trailer(bot, monkeypatch):
    guild = add_postable_trailer(bot)
    forbidden = discord.Forbidden(Mock(status=403, reason="Forbidden"), "Missing Permissions")
    channel = SimpleNamespace(name="trailers", send=AsyncMock(side_effect=forbidden))
    monkeypatch.setattr(bot, "get_channel", lambda _id: channel)
    monkeypatch.setattr(botmod.asyncio, "sleep", AsyncMock())
    assert await bot.deliver(guild, {}) == 0
    assert "Missing permission" in bot.db.get_guild(1)["last_error"]

    channel.send = AsyncMock()  # an admin fixed the channel permissions
    assert await bot.deliver(guild, {}) == 1
    assert bot.db.get_guild(1)["last_error"] is None


async def test_discord_outage_is_retried(bot, monkeypatch):
    guild = add_postable_trailer(bot)
    channel = SimpleNamespace(name="trailers", send=AsyncMock(side_effect=http_error(503)))
    monkeypatch.setattr(bot, "get_channel", lambda _id: channel)
    monkeypatch.setattr(botmod.asyncio, "sleep", AsyncMock())
    assert await bot.deliver(guild, {}) == 0
    channel.send = AsyncMock()
    assert await bot.deliver(guild, {}) == 1


async def test_check_ignores_servers_the_bot_left(bot, monkeypatch):
    for gid, ref in ((1, "@Here"), (2, "@Gone")):
        settings = bot.db.get_guild(gid)
        settings.update(channel_id=10, youtube_channels=[ref])
        bot.db.save_guild(settings)
    monkeypatch.setattr(bot, "get_guild", lambda gid: object() if gid == 1 else None)
    monkeypatch.setattr(bot, "deliver", AsyncMock(return_value=0))
    asked = []

    async def fake_fetch(session, refs, *args, **kwargs):
        asked.extend(refs)
        return []
    monkeypatch.setattr(botmod, "fetch_youtube", fake_fetch)
    await bot.run_check()
    assert asked == ["@Here"]
    assert (bot.data_dir / "backups").is_dir()  # the daily backup ran too


async def test_leaving_a_server_forgets_it(bot):
    settings = bot.db.get_guild(1)
    settings["channel_id"] = 10
    bot.db.save_guild(settings)
    bot.db.add_follow(1, 7, "dune")
    await bot.on_guild_remove(SimpleNamespace(id=1))
    assert bot.db.all_guilds() == [] and bot.db.user_follows(1, 7) == []


async def test_weekly_list_uses_the_servers_region(bot, monkeypatch):
    asked = []

    async def fake_releases(session, key, region, start, end):
        asked.append(region)
        return []
    monkeypatch.setattr(botmod, "tmdb_releases_between", fake_releases)
    embed = await bot.week_embed({"region": "GB", "genres_include": [], "genres_exclude": []},
                                 datetime(2026, 12, 18).date())
    assert asked == ["GB"] and "GB" in embed.footer.text
