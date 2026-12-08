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
