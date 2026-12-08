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
