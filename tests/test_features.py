"""Follow and Hype buttons, release day reminders, the monthly top list and /watch."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest

import bot as botmod
import sources
from db import Database
from sources import Trailer, release_day

CONFIG = {"youtube_channels": ["UC" + "a" * 22], "include_keywords": ["trailer"], "exclude_keywords": []}
SRC = "yt:UC" + "a" * 22
TODAY = date(2026, 12, 18)
NOON = datetime(2026, 12, 18, 12, tzinfo=ZoneInfo("America/Los_Angeles"))


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    b = botmod.TrailerBot(CONFIG)
    b.tmdb_key = "key"
    settings = b.db.get_guild(1)
    settings["channel_id"] = 10
    b.db.save_guild(settings)
    b.sent = []

    async def send(text=None, **kwargs):
        b.sent.append(SimpleNamespace(text=text, **kwargs))
    b.channel = SimpleNamespace(name="trailers", send=AsyncMock(side_effect=send))
    monkeypatch.setattr(b, "get_channel", lambda _id: b.channel)
    monkeypatch.setattr(b, "get_guild", lambda _id: object())
    monkeypatch.setattr(botmod.asyncio, "sleep", AsyncMock())
    return b


def add_video(bot, vid="v1", title="Dune: Part Three | Official Trailer", key="tmdb:movie:5"):
    make = lambda v, t: Trailer(v, t, f"https://y/{v}", SRC, "Studio", datetime.now(timezone.utc))
    bot.db.record_trailers([make("seed", "Seed | Official Trailer")], 7)
    bot.db.record_trailers([make(vid, title)], 7)
    bot.db.set_classification(vid, "movie", [], key)
    bot.db.conn.execute("UPDATE guilds SET configured_at='2020-01-01T00:00:00+00:00'")


def press(bot, user=7):
    return SimpleNamespace(client=bot, guild_id=1, user=SimpleNamespace(id=user),
                           response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))


def opening(bot, monkeypatch, movies, infos):
    """movies: opening today per TMDB's list; infos: movie id -> release info, or an exception."""
    monkeypatch.setattr(bot, "releases", AsyncMock(return_value=movies))

    async def info(movie_id, region):
        if isinstance(infos[movie_id], Exception):
            raise infos[movie_id]
        return infos[movie_id]
    monkeypatch.setattr(bot, "release_info", AsyncMock(side_effect=info))


def info(movie_id, title, day=TODAY, kind="theaters"):
    return {"id": movie_id, "title": title, "date": day, "kind": kind, "trailer": None}


def listed(movie_id, title, studios=(), genres=()):
    return {"id": movie_id, "title": title, "studios": list(studios), "genres": list(genres)}


# ------------------------------------------------------------------ buttons
async def test_posts_carry_buttons_that_survive_a_restart(bot):
    add_video(bot)
    assert await bot.deliver(bot.db.get_guild(1), {}) == 1
    ids = [item.custom_id for item in bot.sent[0].view.children]
    assert ids == ["trailer:follow:v1", "trailer:hype:v1"] and bot.sent[0].view.is_persistent()
    for cls, custom_id in zip((botmod.FollowButton, botmod.HypeButton), ids):
        match = cls.__discord_ui_compiled_template__.fullmatch(custom_id)
        assert (await cls.from_custom_id(None, None, match)).video_id == "v1"


async def test_follow_button_pings_for_that_movie_only(bot):
    add_video(bot)
    click = press(bot)
    await botmod.FollowButton("v1").callback(click)
    assert "on the day it comes out" in click.response.send_message.await_args.args[0]
    assert bot.db.user_follows(1, 7) == ["dune: part three"]
    db = bot.db
    assert 7 in db.followers_matching(1, "DUNE 3 trailer", {"tmdb:movie:5"})  # other spelling, same movie
    assert not db.followers_matching(1, "Dune: Part Three", {"tmdb:movie:6"})
    await botmod.FollowButton("v1").callback(click)
    assert db.user_follows(1, 7) == []


async def test_follow_button_respects_the_limit_and_typed_follows(bot):
    add_video(bot)
    bot.db.add_follow(1, 7, "dune: part three")
    click = press(bot)
    await botmod.FollowButton("v1").callback(click)
    assert "already" in click.response.send_message.await_args.args[0]
    for i in range(25):
        bot.db.add_follow(1, 8, f"movie {i}")
    click = press(bot, user=8)
    await botmod.FollowButton("v1").callback(click)
    assert "maximum" in click.response.send_message.await_args.args[0]


async def test_buttons_on_forgotten_trailers_say_so(bot):
    for button in (botmod.FollowButton("gone"), botmod.HypeButton("gone")):
        click = press(bot)
        await button.callback(click)
        assert "too old" in click.response.send_message.await_args.args[0]


async def test_hype_button_toggles_and_shows_the_count(bot):
    add_video(bot)
    labels = []
    for user in (7, 8, 7):
        click = press(bot, user)
        await botmod.HypeButton("v1").callback(click)
        labels.append(click.response.edit_message.await_args.kwargs["view"].children[1].item.label)
    assert labels == ["Hype · 1", "Hype · 2", "Hype · 1"]


async def test_many_followers_are_all_pinged(bot):
    add_video(bot)
    for user in range(1000, 1090):
        bot.db.add_follow(1, user, "dune")
    assert await bot.deliver(bot.db.get_guild(1), {}) == 1
    assert [s.text.count("<@") for s in bot.sent] == [40, 40, 10]
    assert all(len(s.allowed_mentions.users) == s.text.count("<@") for s in bot.sent)


# ------------------------------------------------------------------ release reminders
async def test_reminder_reaches_button_and_typed_followers_once(bot, monkeypatch):
    bot.db.add_follow(1, 7, "dune: part three", "tmdb:movie:5")
    bot.db.add_follow(1, 8, "dune")
    bot.db.add_follow(1, 9, "warner bros. pictures")
    bot.db.add_follow(1, 10, "wicked")
    opening(bot, monkeypatch, [listed(5, "Dune: Part Three", ["Warner Bros. Pictures"])],
            {5: info(5, "Dune: Part Three")})
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert len(bot.sent) == 1
    text = bot.sent[0].text
    assert "in theaters today" in text and all(f"<@{u}>" in text for u in (7, 8, 9)) and "<@10>" not in text
    assert bot.db.user_follows(1, 7) == [] and bot.db.user_follows(1, 8) == ["dune"]
    bot.db.set_last_reminder(1, "")
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert len(bot.sent) == 1


async def test_followed_movie_missing_from_the_list_is_still_checked(bot, monkeypatch):
    bot.db.add_follow(1, 7, "small film", "tmdb:movie:5")
    bot.db.add_follow(1, 7, "later film", "tmdb:movie:6")
    opening(bot, monkeypatch, [], {5: info(5, "Small Film", kind="home"),
                                   6: info(6, "Later Film", TODAY + timedelta(days=1))})
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert len(bot.sent) == 1 and "watch at home" in bot.sent[0].text
    assert bot.db.user_follows(1, 7) == ["later film"]


async def test_reminders_wait_for_the_hour_and_can_be_turned_off(bot, monkeypatch):
    bot.db.add_follow(1, 7, "dune")
    opening(bot, monkeypatch, [listed(5, "Dune")], {5: info(5, "Dune")})
    await bot.remind_for(bot.db.get_guild(1), NOON.replace(hour=9))
    settings = bot.db.get_guild(1)
    settings["release_reminders"] = False
    bot.db.save_guild(settings)
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert bot.sent == []


async def test_failed_lookup_is_retried_without_repeating_the_rest(bot, monkeypatch):
    bot.db.add_follow(1, 7, "dune", "tmdb:movie:5")
    bot.db.add_follow(1, 7, "wicked", "tmdb:movie:6")
    infos = {5: info(5, "Dune"), 6: RuntimeError("TMDB down")}
    opening(bot, monkeypatch, [], infos)
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert len(bot.sent) == 1 and bot.db.get_guild(1)["last_reminder"] is None
    infos[6] = info(6, "Wicked")
    await bot.remind_for(bot.db.get_guild(1), NOON)
    assert ["Dune" in s.text for s in bot.sent] == [True, False]
    assert bot.db.get_guild(1)["last_reminder"] == "2026-12-18"


async def test_no_followers_means_no_tmdb_calls(bot, monkeypatch):
    opening(bot, monkeypatch, [], {})
    await bot.remind_for(bot.db.get_guild(1), NOON)
    bot.releases.assert_not_awaited()


def rel(region, *dates):
    return {"iso_3166_1": region, "release_dates": [{"type": t, "release_date": f"{d}T00:00:00.000Z"}
                                                     for t, d in dates]}


def test_release_day_prefers_wide_then_limited_then_digital():
    movie = {"release_date": "2026-11-01", "release_dates": {"results": [
        rel("US", (1, "2026-10-01"), (2, "2026-11-20"), (3, "2026-12-18"), (4, "2027-02-01")),
        rel("GB", (4, "2027-01-05")), rel("FR", (1, "2026-10-02"))]}}
    assert release_day(movie, "US") == (date(2026, 12, 18), "theaters")
    assert release_day(movie, "GB") == (date(2027, 1, 5), "home")
    assert release_day(movie, "FR") is None  # only the premiere is known
    assert release_day(movie, "DE") == (date(2026, 11, 1), "unknown")
    assert release_day({}, "US") is None


# ------------------------------------------------------------------ monthly top list
def hype(bot, vid, users, at):
    for user in users:
        bot.db.toggle_hype(1, vid, user)
        bot.db.conn.execute("UPDATE hypes SET created_at=? WHERE video_id=? AND user_id=?", (at, vid, user))


async def test_monthly_list_covers_last_month_once(bot):
    add_video(bot, "v1", "Dune | Official Trailer")
    add_video(bot, "v2", "Wicked | Official Trailer", "tmdb:movie:6")
    hype(bot, "v1", [1], "2026-11-10T00:00:00+00:00")
    hype(bot, "v2", [1, 2], "2026-12-01T05:00:00+00:00")  # still Nov 30 in Los Angeles
    hype(bot, "v1", [3, 4, 5], "2026-12-01T09:00:00+00:00")  # December there
    first = datetime(2026, 12, 1, 10, tzinfo=ZoneInfo("America/Los_Angeles"))
    await bot.hype_list_for(bot.db.get_guild(1), first.replace(hour=9))
    assert bot.sent == []
    for _ in range(2):
        await bot.hype_list_for(bot.db.get_guild(1), first)
    assert len(bot.sent) == 1
    embed = bot.sent[0].embed
    assert "November 2026" in embed.title
    assert embed.description.index("Wicked") < embed.description.index("Dune")
    assert "🔥 2" in embed.description and "🔥 1" in embed.description


async def test_quiet_months_and_late_starts_post_nothing(bot):
    add_video(bot)
    hype(bot, "v1", [1], "2026-11-10T00:00:00+00:00")
    await bot.hype_list_for(bot.db.get_guild(1), NOON)  # the 18th
    bot.db.conn.execute("DELETE FROM hypes")
    await bot.hype_list_for(bot.db.get_guild(1), NOON.replace(day=1))
    assert bot.sent == [] and bot.db.get_guild(1)["last_hype_month"] == "2026-12"


# ------------------------------------------------------------------ where to watch
async def test_where_to_watch_uses_the_region(monkeypatch):
    offers = lambda *names: [{"provider_name": n, "display_priority": i} for i, n in enumerate(names)]
    monkeypatch.setattr(sources, "tmdb_get", AsyncMock(return_value={
        "title": "Dune", "release_date": "2021-10-22", "watch/providers": {"results": {
            "US": {"link": "https://tmdb/us", "flatrate": offers("Max", "Hulu"), "rent": offers("Apple TV")},
            "GB": {"link": "https://tmdb/gb", "buy": offers("Sky Store")}}}}))
    movie, us = await sources.tmdb_where_to_watch(None, "key", 1, "US")
    embed = botmod.watch_embed(movie, us, "US")
    assert [(f.name, f.value) for f in embed.fields] == [("Stream", "Max, Hulu"), ("Rent", "Apple TV")]
    assert "JustWatch" in embed.footer.text and embed.title.endswith("Dune (2021)")
    movie, none = await sources.tmdb_where_to_watch(None, "key", 1, "FR")
    assert "Not on any" in botmod.watch_embed(movie, none, "FR").description


async def test_commands_register(bot):
    botmod.register_commands(bot)
    assert {"watch", "trailer", "follow"} <= {c.name for c in bot.tree.get_commands()}
    assert "top" in {c.name for c in bot.tree.get_command("trailers").commands}
    assert len(botmod.HELP_TEXT) < 2000
    assert botmod.HELP_TEXT.endswith(f"Version {botmod.VERSION}")


# ------------------------------------------------------------------ database
def test_existing_database_is_upgraded(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE follows (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, keyword TEXT NOT NULL,"
                 " created_at TEXT NOT NULL, PRIMARY KEY (guild_id, user_id, keyword))")
    conn.execute("INSERT INTO follows VALUES (1, 7, 'dune', '2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    db = Database(tmp_path / "old.db", CONFIG)
    assert db.followers_matching(1, "Dune: Part Three", {"tmdb:movie:5"}) == {7: ["dune"]}
    assert db.toggle_movie_follow(1, 7, "wicked", "tmdb:movie:6") == "added"


def test_leaving_a_server_deletes_votes(tmp_path):
    db = Database(tmp_path / "x.db", CONFIG)
    db.toggle_hype(1, "v1", 7)
    db.toggle_hype(2, "v1", 7)
    db.delete_guild(1)
    assert db.hype_count(1, "v1") == 0 and db.hype_count(2, "v1") == 1
