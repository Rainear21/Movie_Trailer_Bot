from datetime import datetime

from bot import digest_due, format_post, genres_ok, picked_movie_id, video_matches
from db import follow_matches


def guild(**overrides):
    g = {"skip_shorts": True, "movies_only": True, "genres_include": [], "genres_exclude": [],
         "include_keywords": ["trailer", "teaser"], "exclude_keywords": ["reaction"]}
    g.update(overrides)
    return g


def video(title="Dune | Official Trailer", **overrides):
    v = {"title": title, "url": "https://www.youtube.com/watch?v=x", "sources": {"yt:UC1"},
         "media_type": "movie", "genres": [878]}
    v.update(overrides)
    return v


def test_video_matches_basic_filters():
    keys = {"yt:UC1"}
    assert video_matches(guild(), video(), keys)
    assert not video_matches(guild(), video(), {"yt:other"})
    assert not video_matches(guild(), video("Dune | Behind the scenes"), keys)
    assert not video_matches(guild(), video("Dune Trailer reaction"), keys)
    assert not video_matches(guild(), video(url="https://www.youtube.com/shorts/x"), keys)
    assert not video_matches(guild(), video(media_type="tv"), keys)
    assert video_matches(guild(movies_only=False), video(media_type="tv"), keys)


def test_exclude_keyword_does_not_block_longer_words():
    g = guild(exclude_keywords=["review", "recap"])
    assert video_matches(g, video("Dune | Exclusive Preview Trailer"), {"yt:UC1"})
    assert not video_matches(g, video("Dune Trailer Review"), {"yt:UC1"})


def test_typed_number_titles_are_not_movie_ids():
    assert picked_movie_id("tmdb-id:438631") == 438631
    for typed in ("1917", "2012", "300", "tmdb-id:", "tmdb-id:x1", "Dune"):
        assert picked_movie_id(typed) is None


def test_tmdb_videos_skip_keyword_requirement():
    v = video("Dune - Final Look", sources={"tmdb"})
    assert video_matches(guild(), v, {"tmdb"})


def test_genres_ok():
    assert genres_ok(guild(genres_include=[27]), [27, 53])
    assert not genres_ok(guild(genres_include=[27]), [35])
    assert not genres_ok(guild(genres_include=[27]), [])
    assert not genres_ok(guild(genres_exclude=[16]), [16, 35])


def test_digest_due():
    g = {"digest_enabled": True, "digest_day": 4, "digest_hour": 10, "last_digest": None}
    friday_11 = datetime(2026, 12, 11, 11)
    assert digest_due(g, friday_11)
    assert not digest_due(g, datetime(2026, 12, 11, 9))
    assert not digest_due(g, datetime(2026, 12, 10, 11))
    assert not digest_due({**g, "last_digest": "2026-12-11"}, friday_11)
    assert not digest_due({**g, "digest_enabled": False}, friday_11)


def test_format_post():
    text = format_post({"title": "Dune", "source_name": "TMDB", "url": "https://y/x",
                        "release_date": None}, 42, [7, 8])
    assert text.splitlines()[0] == "<@&42>"
    assert text.splitlines()[-1] == "🔔 <@7> <@8>"


def test_follow_matches_whole_words():
    assert follow_matches("dune", "Dune: Part Three | Official Trailer")
    assert not follow_matches("dune", "Dunes | Official Trailer")
    assert follow_matches("star wars", "STAR WARS: The Mandalorian & Grogu")
