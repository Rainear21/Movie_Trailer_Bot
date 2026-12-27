from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

import web
from db import Database

CONFIG = {"youtube_channels": ["@A24"], "include_keywords": ["trailer"], "exclude_keywords": ["reaction"],
          "tmdb": {"region": "US"}}
LOGIN = {"Cookie": "sid=sid1"}


def fake_guild(can_manage=True):
    channel = Mock(spec=discord.TextChannel)
    channel.id, channel.name, channel.category, channel.position = 10, "trailers", None, 0
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True,
                                                           embed_links=True)
    channel.send = AsyncMock()
    member = SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=can_manage))
    return SimpleNamespace(id=1, name="Film Club", text_channels=[channel], roles=[], me=object(),
                           get_member=lambda _id: member, get_role=lambda _id: None,
                           get_channel=lambda cid: channel if cid == 10 else None, channel=channel)


@pytest.fixture
def bot(tmp_path):
    db = Database(tmp_path / "web.db", CONFIG)
    db.create_session("sid1", {"id": "5", "username": "alex"}, [{"id": "1", "name": "Film Club", "icon": None}],
                      "token")
    guild = fake_guild()
    return SimpleNamespace(
        db=db, config=CONFIG, owner_ids={99}, public_url="http://localhost:8080", contact="hello@example.com",
        user=SimpleNamespace(name="Trailer Bot"), guilds=[guild], guild=guild,
        client_id="123", client_secret="secret", tmdb_on=False, tmdb_key=None, source_status={},
        get_guild=lambda gid: guild if gid == 1 else None,
        invite_url=lambda gid=None: "https://discord.com/oauth2/authorize?client_id=123",
        is_healthy=lambda: True, is_ready=lambda: True, last_ok_check=None)


@pytest.fixture
async def client(bot):
    async with TestClient(TestServer(web.create_app(bot))) as c:
        yield c


def test_safe_next_only_allows_paths_on_this_site():
    assert web.safe_next("/dashboard/1?notice=saved") == "/dashboard/1?notice=saved"
    for bad in (None, "", "https://evil.com", "//evil.com", "/\\evil.com", "/\\/evil.com", "/a\nb"):
        assert web.safe_next(bad) == "/dashboard"


async def test_public_pages_load_without_login(client):
    for path in ("/", "/privacy", "/terms"):
        resp = await client.get(path)
        assert resp.status == 200, path
    assert "hello@example.com" in await (await client.get("/privacy")).text()
    assert (await client.get("/healthz")).status == 200


async def test_security_headers_are_set(client):
    resp = await client.get("/")
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]


async def test_dashboard_needs_login(client):
    resp = await client.get("/dashboard/1", allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"].startswith("/login?next=")
    resp = await client.post("/dashboard/1", data={"csrf": "token"}, allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"].startswith("/login")


async def test_login_redirect_keeps_only_safe_next(client):
    resp = await client.get("/login?next=/\\evil.com", allow_redirects=False)
    assert resp.headers["Location"].startswith("https://discord.com/oauth2/authorize?")
    assert resp.cookies["oauth_next"].value == "/dashboard"


async def test_owner_page_is_hidden_from_everyone_else(client):
    assert (await client.get("/admin", headers=LOGIN)).status == 404


async def test_guild_page_loads_for_a_manager(client):
    resp = await client.get("/dashboard/1", headers=LOGIN)
    text = await resp.text()
    assert resp.status == 200 and "Film Club" in text and "United Kingdom" in text
    assert f"Version {web.VERSION}" in text


async def test_other_servers_are_forbidden(client, bot):
    assert (await client.get("/dashboard/2", headers=LOGIN)).status == 403
    bot.guild.get_member = lambda _id: SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=False))
    assert (await client.get("/dashboard/1", headers=LOGIN)).status == 403  # lost Manage Server since login


async def test_save_needs_the_form_token(client, bot):
    resp = await client.post("/dashboard/1", headers=LOGIN, data={"csrf": "wrong", "channel_id": "10"})
    assert resp.status == 403
    assert bot.db.get_guild(1)["channel_id"] is None


async def test_save_stores_settings(client, bot):
    resp = await client.post("/dashboard/1", headers=LOGIN, allow_redirects=False, data={
        "csrf": "token", "channel_id": "10", "enabled": "on", "youtube_channels": "@A24\n@a24\n@Marvel",
        "include_keywords": "Trailer, teaser", "exclude_keywords": "review", "region": "GB",
        "timezone": "Europe/London", "digest_day": "2", "digest_hour": "99"})
    assert resp.headers["Location"] == "/dashboard/1?notice=saved"
    saved = bot.db.get_guild(1)
    assert saved["channel_id"] == 10 and saved["enabled"]
    assert saved["youtube_channels"] == ["@A24", "@Marvel"]  # duplicates dropped
    assert saved["include_keywords"] == ["trailer", "teaser"]
    assert (saved["region"], saved["timezone"], saved["digest_day"]) == ("GB", "Europe/London", 2)
    assert saved["digest_hour"] == 10  # out of range: the old value is kept


async def test_bad_region_and_channel_are_rejected(client, bot):
    resp = await client.post("/dashboard/1", headers=LOGIN, allow_redirects=False,
                             data={"csrf": "token", "channel_id": "777"})
    assert resp.headers["Location"].endswith("?error=channel")
    await client.post("/dashboard/1", headers=LOGIN, allow_redirects=False,
                      data={"csrf": "token", "channel_id": "10", "region": "<script>"})
    assert bot.db.get_guild(1)["region"] == "US"


async def test_failing_studio_feed_is_flagged(client, bot):
    bot.source_status = {"@a24": {"ok": False, "error": "No YouTube channel with this handle was found"}}
    text = await (await client.get("/dashboard/1", headers=LOGIN)).text()
    assert 'class="bad"' in text and "No YouTube channel with this handle" in text


async def test_test_post_goes_to_the_saved_channel(client, bot):
    settings = bot.db.get_guild(1)
    settings["channel_id"] = 10
    bot.db.save_guild(settings)
    resp = await client.post("/dashboard/1/test", headers=LOGIN, data={"csrf": "token"}, allow_redirects=False)
    assert resp.headers["Location"].endswith("?notice=tested")
    bot.guild.channel.send.assert_awaited_once()


async def test_logout_ends_the_session(client, bot):
    await client.get("/logout", headers=LOGIN, allow_redirects=False)
    assert bot.db.get_session("sid1") is None


async def test_reminder_setting_survives_a_save_without_tmdb(client, bot):
    form = {"csrf": "token", "channel_id": "10"}
    await client.post("/dashboard/1", headers=LOGIN, allow_redirects=False, data=form)
    saved = bot.db.get_guild(1)
    assert saved["release_reminders"] and not saved["hype_monthly"]
    bot.tmdb_key = "key"
    await client.post("/dashboard/1", headers=LOGIN, allow_redirects=False, data=form)
    assert not bot.db.get_guild(1)["release_reminders"]
