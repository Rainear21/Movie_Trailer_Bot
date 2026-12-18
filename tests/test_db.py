from datetime import datetime, timedelta, timezone

from db import Database
from sources import Trailer

CONFIG = {"youtube_channels": ["@A24"], "include_keywords": ["trailer"], "exclude_keywords": []}


def trailer(vid, source="yt:UC1", age_days=0):
    return Trailer(video_id=vid, title=f"{vid} | Official Trailer", url=f"https://y/{vid}",
                   source_key=source, source_name="Studio",
                   published=datetime.now(timezone.utc) - timedelta(days=age_days))


def make_db(tmp_path):
    return Database(tmp_path / "test.db", CONFIG)


def test_first_sight_of_a_source_is_not_posted(tmp_path):
    db = make_db(tmp_path)
    assert db.record_trailers([trailer("old")], max_age_days=7) == []
    fresh = db.record_trailers([trailer("old"), trailer("new")], max_age_days=7)
    assert [v["video_id"] for v in fresh] == ["new"]


def test_old_uploads_are_not_posted(tmp_path):
    db = make_db(tmp_path)
    db.record_trailers([trailer("seed")], max_age_days=7)
    assert db.record_trailers([trailer("stale", age_days=30)], max_age_days=7) == []


def test_candidates_skip_already_posted_and_failed(tmp_path):
    db = make_db(tmp_path)
    settings = db.get_guild(1)
    settings["channel_id"] = 10
    db.save_guild(settings)
    db.conn.execute("UPDATE guilds SET configured_at=?",
                    ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),))
    db.record_trailers([trailer("seed")], max_age_days=7)
    db.record_trailers([trailer("a"), trailer("b"), trailer("c")], max_age_days=7)
    guild = db.get_guild(1)
    assert {v["video_id"] for v in db.candidates_for(guild)} == {"a", "b", "c"}
    db.record_post(1, "a", ok=True)
    db.record_post(1, "b", ok=False)
    assert [v["video_id"] for v in db.candidates_for(guild)] == ["c"]


def test_removing_a_server_deletes_its_data(tmp_path):
    db = make_db(tmp_path)
    for gid in (1, 2):
        settings = db.get_guild(gid)
        settings["channel_id"] = 10
        db.save_guild(settings)
        db.add_follow(gid, 7, "dune")
        db.record_post(gid, "a", ok=True)
    db.delete_guild(1)
    assert [g["guild_id"] for g in db.all_guilds()] == [2]
    assert db.user_follows(1, 7) == [] and db.user_follows(2, 7) == ["dune"]
    assert db._count("SELECT COUNT(*) FROM posts") == 1


def test_backup_runs_once_a_day_and_keeps_the_newest(tmp_path):
    db = make_db(tmp_path)
    db.add_follow(1, 7, "dune")
    folder = tmp_path / "backups"
    folder.mkdir()
    for day in range(1, 10):
        (folder / f"trailerbot-2020-01-{day:02d}.db").write_bytes(b"old")
    target = db.backup(folder, keep=7)
    assert target and db.backup(folder, keep=7) is None  # second call the same day does nothing
    names = sorted(p.name for p in folder.iterdir())
    assert len(names) == 7 and names[-1] == target.name and "trailerbot-2020-01-03.db" not in names
    copy = Database(target, CONFIG)
    assert copy.user_follows(1, 7) == ["dune"]


def test_region_defaults_to_the_bots_and_is_saved_per_server(tmp_path):
    db = Database(tmp_path / "r.db", {**CONFIG, "tmdb": {"region": "CA"}})
    settings = db.get_guild(1)
    assert settings["region"] == "CA"
    settings.update(channel_id=10, region="GB")
    db.save_guild(settings)
    assert db.get_guild(1)["region"] == "GB"
    db.conn.execute("UPDATE guilds SET region=NULL")  # servers saved before this setting existed
    assert db.get_guild(1)["region"] == "CA"
