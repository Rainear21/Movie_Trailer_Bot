from sources import guess_title, normalize_channel_ref, parse_youtube_feed, pick_best_trailer


def test_guess_title_strips_trailer_jargon():
    assert guess_title("SUPERMAN | Official Trailer | HBO") == "SUPERMAN"
    assert guess_title("Dune: Part Three - Official Trailer") == "Dune: Part Three"
    assert guess_title("Official Trailer: Dune") == "Dune"
    assert guess_title("The Batman Part II – Teaser Trailer (2027)") == "The Batman Part II"


def test_normalize_channel_ref():
    cid = "UC" + "a" * 22
    assert normalize_channel_ref(cid) == (cid, None)
    assert normalize_channel_ref(f"https://www.youtube.com/channel/{cid}") == (cid, None)
    assert normalize_channel_ref("https://www.youtube.com/@A24/videos") == (None, "@A24")
    assert normalize_channel_ref("A24") == (None, "@A24")


def test_pick_best_trailer_prefers_official_trailer():
    videos = [
        {"site": "YouTube", "key": "teaser", "type": "Teaser", "official": True},
        {"site": "YouTube", "key": "fan", "type": "Trailer", "official": False},
        {"site": "YouTube", "key": "best", "type": "Trailer", "official": True},
        {"site": "Vimeo", "key": "vimeo", "type": "Trailer", "official": True},
    ]
    assert pick_best_trailer(videos)["key"] == "best"
    assert pick_best_trailer([]) is None


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
  <title>A24</title>
  <author><name>A24</name></author>
  <entry>
    <yt:videoId>abc123</yt:videoId>
    <title>Marty Supreme | Official Trailer HD | A24</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=abc123"/>
    <published>2026-12-01T17:00:00+00:00</published>
  </entry>
</feed>"""


def test_parse_youtube_feed():
    [item] = parse_youtube_feed(FEED, "UCchannel")
    assert item.video_id == "abc123"
    assert item.source_key == "yt:UCchannel"
    assert item.source_name == "A24"
    assert item.published.year == 2026
