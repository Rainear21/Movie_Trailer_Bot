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
