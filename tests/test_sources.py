import sources
from sources import (fetch_youtube, guess_title, is_full_trailer, keyword_in, normalize_channel_ref,
                     parse_youtube_feed, pick_best_trailer)


def test_guess_title_strips_trailer_jargon():
    assert guess_title("SUPERMAN | Official Trailer | HBO") == "SUPERMAN"
    assert guess_title("Dune: Part Three - Official Trailer") == "Dune: Part Three"
    assert guess_title("Official Trailer: Dune") == "Dune"
    assert guess_title("The Batman Part II – Teaser Trailer (2027)") == "The Batman Part II"


def test_guess_title_awkward_formats():
    assert guess_title("Mission: Impossible - The Final Reckoning | Teaser Trailer (2025 Movie) - Tom Cruise") \
        == "Mission: Impossible - The Final Reckoning"
    assert guess_title("Mission: Impossible - The Final Reckoning - Official Trailer") \
        == "Mission: Impossible - The Final Reckoning"
    assert guess_title("Zootopia 2 Trailer") == "Zootopia 2"
    assert guess_title("Dune Official Trailer #2") == "Dune"
    assert guess_title("2012 | Trailer") == "2012"
    assert guess_title("Now Playing Spot - Wicked") == "Wicked"
    assert guess_title("Final Destination Bloodlines | Official Trailer") == "Final Destination Bloodlines"
    assert guess_title("Official Trailer") == "Official Trailer"  # nothing else to go on


def test_keywords_match_from_the_start_of_a_word():
    assert keyword_in("review", "Dune | Review")
    assert keyword_in("review", "Dune Reviews")
    assert not keyword_in("review", "Dune | Exclusive Preview")
    assert keyword_in("fan made", "Dune (Fan Made)")
    assert keyword_in("trailer", "All The Trailers")


def test_is_full_trailer():
    assert is_full_trailer("Dune | Official Trailer")
    assert not is_full_trailer("Dune | Official Teaser Trailer")
    assert not is_full_trailer("Dune | Teaser")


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


class FakeResponse:
    def __init__(self, status, text=""):
        self.status, self._text = status, text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **_):
        self.calls.append(url)
        return self.pages.get(url, FakeResponse(404))


async def test_fetch_youtube_reports_each_source_and_remembers_bad_handles():
    cid = "UC" + "a" * 22
    session = FakeSession({
        "https://www.youtube.com/@A24": FakeResponse(200, f'"externalId":"{cid}"'),
        f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}": FakeResponse(200, FEED),
        "https://www.youtube.com/@Down": FakeResponse(503),
    })
    cache, bad, status = {}, {}, {}
    refs = ["@A24", "@Typo", "@Down"]
    found = await fetch_youtube(session, refs, cache, [], [], False, bad=bad, status=status)
    assert [t.video_id for t in found] == ["abc123"]
    assert cache == {"@a24": cid}
    assert status["@A24"]["ok"] and not status["@Typo"]["ok"] and not status["@Down"]["ok"]
    assert set(bad) == {"@typo"}  # a temporary YouTube error isn't remembered as a bad handle

    session.calls.clear()
    await fetch_youtube(session, refs, cache, [], [], False, bad=bad, status=status)
    assert "https://www.youtube.com/@Typo" not in session.calls  # not looked up again
    assert "https://www.youtube.com/@Down" in session.calls
    assert not status["@Typo"]["ok"]
