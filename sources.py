"""Trailer sources: YouTube channel RSS feeds and TMDB.

Only uses the standard library plus an aiohttp session passed in by the bot,
so the parsing logic can be tested without Discord installed.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

log = logging.getLogger("trailerbot.sources")

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
_CHANNEL_ID_PATTERNS = [
    re.compile(r'"externalId":"(UC[\w-]{22})"'),
    re.compile(r'<meta itemprop="identifier" content="(UC[\w-]{22})"'),
    re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"'),
    re.compile(r'"channelId":"(UC[\w-]{22})"'),
]
TMDB_API = "https://api.themoviedb.org/3"
TMDB_POSTER = "https://image.tmdb.org/t/p/w342"
GENRES = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime",
    99: "Documentary", 18: "Drama", 10751: "Family", 14: "Fantasy", 36: "History",
    27: "Horror", 10402: "Music", 9648: "Mystery", 10749: "Romance", 878: "Science Fiction",
    53: "Thriller", 10752: "War", 37: "Western",
}


@dataclass
class Trailer:
    video_id: str
    title: str
    url: str
    source_key: str          # e.g. "yt:UCxxxx" or "tmdb" - used for first-run seeding
    source_name: str         # human readable, e.g. "Warner Bros. Pictures"
    published: datetime | None = None
    thumbnail: str | None = None
    extra: dict = field(default_factory=dict)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def keyword_in(keyword: str, title: str) -> bool:
    """True when a word in the title starts with the keyword.

    "review" matches "Review" and "Reviews" but not "Preview"; "trailer" matches "Trailers".
    """
    return re.search(r"(?<!\w)" + re.escape(keyword.strip()), title, re.I) is not None


def is_trailer(title: str, include: list[str], exclude: list[str]) -> bool:
    if any(keyword_in(word, title) for word in exclude):
        return False
    return not include or any(keyword_in(word, title) for word in include)


def is_full_trailer(title: str) -> bool:
    """A full trailer rather than a teaser (a "teaser trailer" counts as a teaser)."""
    t = title.lower()
    return "trailer" in t and "teaser" not in t


# --------------------------------------------------------------------------- YouTube

def parse_youtube_feed(xml_text: str, channel_id: str) -> list[Trailer]:
    root = ET.fromstring(xml_text)
    channel_name = root.findtext("atom:author/atom:name", default=None, namespaces=NS) \
        or root.findtext("atom:title", default=channel_id, namespaces=NS)
    items: list[Trailer] = []
    for entry in root.findall("atom:entry", NS):
        vid = entry.findtext("yt:videoId", default=None, namespaces=NS)
        if not vid:
            continue
        link = entry.find("atom:link[@rel='alternate']", NS)
        url = link.get("href") if link is not None else f"https://www.youtube.com/watch?v={vid}"
        thumb = entry.find("media:group/media:thumbnail", NS)
        items.append(Trailer(
            video_id=vid,
            title=(entry.findtext("atom:title", default="", namespaces=NS) or "").strip(),
            url=url,
            source_key=f"yt:{channel_id}",
            source_name=channel_name,
            published=parse_iso(entry.findtext("atom:published", default=None, namespaces=NS)),
            thumbnail=thumb.get("url") if thumb is not None else None,
        ))
    return items


def extract_channel_id(html: str) -> str | None:
    for pattern in _CHANNEL_ID_PATTERNS:
        m = pattern.search(html)
        if m:
            return m.group(1)
    return None


def normalize_channel_ref(ref: str) -> tuple[str | None, str | None]:
    """Return (channel_id, handle) - exactly one is set."""
    ref = ref.strip()
    if CHANNEL_ID_RE.match(ref):
        return ref, None
    m = re.search(r"youtube\.com/channel/(UC[\w-]{22})", ref)
    if m:
        return m.group(1), None
    m = re.search(r"youtube\.com/(@[\w.\-]+)", ref)
    if m:
        return None, m.group(1)
    return None, ref if ref.startswith("@") else "@" + ref


BAD_HANDLE_RETRY_SECONDS = 6 * 3600


async def resolve_channel(session, ref: str, cache: dict, bad: dict | None = None) -> str | None:
    """Channel ID for a handle. `bad` remembers handles that don't exist, so a typo
    isn't looked up again on every check (handle -> time.monotonic() to retry at)."""
    channel_id, handle = normalize_channel_ref(ref)
    if channel_id:
        return channel_id
    key = handle.lower()
    if key in cache:
        return cache[key]
    if bad is not None and bad.get(key, 0) > time.monotonic():
        raise LookupError("No YouTube channel with this handle was found")
    async with session.get(f"https://www.youtube.com/{handle}") as resp:
        if resp.status == 404:
            if bad is not None:
                bad[key] = time.monotonic() + BAD_HANDLE_RETRY_SECONDS
            raise LookupError("No YouTube channel with this handle was found")
        if resp.status != 200:
            raise RuntimeError(f"YouTube returned HTTP {resp.status} for the channel page")
        html = await resp.text()
    channel_id = extract_channel_id(html)
    if not channel_id:
        if bad is not None:
            bad[key] = time.monotonic() + BAD_HANDLE_RETRY_SECONDS
        raise LookupError("No YouTube channel with this handle was found")
    cache[key] = channel_id
    log.info("Resolved %s -> %s", handle, channel_id)
    return channel_id


async def fetch_youtube(session, refs: list[str], cache: dict, include, exclude,
                        skip_shorts: bool, bad: dict | None = None,
                        status: dict | None = None) -> list[Trailer]:
    """Fetch every channel's feed, a few at a time. `status` (ref -> dict) is filled in
    with how each source did, for the owner page."""
    sem = asyncio.Semaphore(5)

    async def one(ref: str) -> list[Trailer]:
        async with sem:
            try:
                channel_id = await resolve_channel(session, ref, cache, bad)
                url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
                async with session.get(url) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"YouTube feed returned HTTP {resp.status}")
                    xml_text = await resp.text()
                items = [item for item in parse_youtube_feed(xml_text, channel_id)
                         if not (skip_shorts and "/shorts/" in item.url)
                         and is_trailer(item.title, include, exclude)]
            except Exception as exc:  # one bad channel shouldn't stop the rest
                if not isinstance(exc, LookupError) or ref.lower() not in _warned_refs:
                    log.warning("YouTube source %s failed: %s", ref, exc)
                    _warned_refs.add(ref.lower())
                if status is not None:
                    status[ref] = {"ok": False, "error": str(exc) or type(exc).__name__,
                                   "at": datetime.now(timezone.utc)}
                return []
            _warned_refs.discard(ref.lower())
            if status is not None:
                status[ref] = {"ok": True, "error": None, "at": datetime.now(timezone.utc),
                               "name": items[0].source_name if items else None}
            return items

    batches = await asyncio.gather(*(one(ref) for ref in refs))
    return [item for batch in batches for item in batch]


_warned_refs: set[str] = set()  # bad handles already logged, so the log isn't flooded


# --------------------------------------------------------------------------- TMDB

def _tmdb_auth(api_key: str) -> tuple[dict, dict]:
    """TMDB accepts a v3 API key (query param) or a v4 read token (Bearer)."""
    if api_key.startswith("eyJ"):
        return {"Authorization": f"Bearer {api_key}"}, {}
    return {}, {"api_key": api_key}


def parse_tmdb_videos(movie: dict, videos: list[dict], official_only: bool) -> list[Trailer]:
    items = []
    for v in videos:
        if v.get("site") != "YouTube" or v.get("type") not in ("Trailer", "Teaser"):
            continue
        if official_only and not v.get("official", False):
            continue
        key = v.get("key")
        if not key:
            continue
        name = (v.get("name") or v.get("type")).strip()
        items.append(Trailer(
            video_id=key,
            title=f"{movie.get('title', 'Unknown movie')} - {name}",
            url=f"https://www.youtube.com/watch?v={key}",
            source_key="tmdb",
            source_name="TMDB",
            published=parse_iso(v.get("published_at")),
            extra={"release_date": movie.get("release_date"), "tmdb_id": movie.get("id"),
                   "genres": movie.get("genre_ids", [])},
        ))
    return items


async def fetch_tmdb(session, api_key: str, cfg: dict) -> list[Trailer]:
    headers, base_params = _tmdb_auth(api_key)
    region = cfg.get("region", "US")
    movies: dict[int, dict] = {}

    async def get_json(path: str, **params):
        async with session.get(f"{TMDB_API}{path}", headers=headers,
                               params={**base_params, **params}) as resp:
            if resp.status != 200:
                raise RuntimeError(f"TMDB {path} returned HTTP {resp.status}")
            return await resp.json()

    for list_name in cfg.get("lists", ["upcoming", "now_playing"]):
        for page in range(1, int(cfg.get("pages", 2)) + 1):
            try:
                data = await get_json(f"/movie/{list_name}", page=page,
                                      language="en-US", region=region)
            except Exception as exc:
                log.warning("TMDB list %s page %s failed: %s", list_name, page, exc)
                break
            for m in data.get("results", []):
                movies[m["id"]] = m
            if page >= data.get("total_pages", 1):
                break

    sem = asyncio.Semaphore(5)

    async def videos_for(movie):
        async with sem:
            try:
                data = await get_json(f"/movie/{movie['id']}/videos", language="en-US")
            except Exception as exc:
                log.debug("TMDB videos for %s failed: %s", movie.get("title"), exc)
                return []
            return parse_tmdb_videos(movie, data.get("results", []),
                                     cfg.get("official_only", True))

    batches = await asyncio.gather(*(videos_for(m) for m in movies.values()))
    return [t for batch in batches for t in batch]


class TmdbError(RuntimeError):
    def __init__(self, path: str, status: int):
        super().__init__(f"TMDB {path} returned HTTP {status}")
        self.status = status


async def tmdb_get(session, api_key: str, path: str, **params) -> dict:
    headers, base_params = _tmdb_auth(api_key)
    async with session.get(f"{TMDB_API}{path}", headers=headers,
                           params={**base_params, **params}) as resp:
        if resp.status != 200:
            raise TmdbError(path, resp.status)
        return await resp.json()


# --------------------------------------------------------------------------- search

async def tmdb_search_movies(session, api_key: str, query: str, limit: int = 10) -> list[dict]:
    data = await tmdb_get(session, api_key, "/search/movie", query=query,
                          include_adult="false", language="en-US", page=1)
    return data.get("results", [])[:limit]


def pick_best_trailer(videos: list[dict]) -> dict | None:
    """Prefer official trailers, then any trailer, then teasers; newest first within each."""
    youtube = [v for v in videos if v.get("site") == "YouTube" and v.get("key")]

    def rank(v):
        kind = {"Trailer": 0, "Teaser": 2}.get(v.get("type"), 4)
        return (kind + (0 if v.get("official") else 1), -(parse_iso(v.get("published_at")) or
                                                         datetime.min.replace(tzinfo=timezone.utc)).timestamp())

    candidates = [v for v in youtube if v.get("type") in ("Trailer", "Teaser")]
    return min(candidates, key=rank) if candidates else None


async def tmdb_movie_trailer(session, api_key: str, movie_id: int) -> tuple[dict, dict | None]:
    """Return (movie details, best trailer video or None)."""
    movie = await tmdb_get(session, api_key, f"/movie/{movie_id}", language="en-US",
                           append_to_response="videos", include_video_language="en,null")
    return movie, pick_best_trailer(movie.get("videos", {}).get("results", []))


# --------------------------------------------------------------------------- movie vs series

_JARGON = (r"official|final|new|exclusive|international|main|teaser|trailer|clip|tv spot|spot|"
           r"first look|sneak peek|announcement|reveal|now playing|hd|4k")
_TRAILER_WORDS = re.compile(rf"\b({_JARGON})\b", re.I)
# "... Official Trailer 2" at the end of a part that also holds the movie name.
_TRAILING_JARGON = re.compile(rf"^(.+?)(\s+({_JARGON}))*\s+(trailer|teaser)(\s+#?\d+)?\s*$", re.I)


def _is_jargon(part: str) -> bool:
    """'Official Trailer #2' is jargon; 'Final Destination' and '2012' are not."""
    rest, found = _TRAILER_WORDS.subn(" ", part)
    return found > 0 and not re.sub(r"[\d#\s:.!\-–—]+", "", rest)


def guess_title(video_title: str) -> str:
    """Pull the movie/show name out of a YouTube title like 'SUPERMAN | Official Trailer | HBO'."""
    title = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", video_title)  # drop (2026), [HD] etc.
    pipes = [p.strip() for p in title.split("|") if p.strip()]
    if len(pipes) > 1:
        # "Mission: Impossible - The Final Reckoning | Teaser": the dash is part of the name.
        part = next((p for p in pipes if not _is_jargon(p)), None)
    else:
        parts = [p.strip() for p in re.split(r"\s+[\-–—]\s+", title) if p.strip()]
        start = next((i for i, p in enumerate(parts) if not _is_jargon(p)), None)
        part = parts[start] if start is not None else None
        if part is not None:
            # "Name - Subtitle - Official Trailer": keep the subtitle when jargon follows it.
            end = start + 1
            while end < len(parts) and not _is_jargon(parts[end]):
                end += 1
            if end < len(parts):
                part = " - ".join(parts[start:end])
    if part is None:
        return video_title.strip()
    # "Official Trailer: Dune" style - keep the side after the colon.
    if ":" in part and _is_jargon(part.split(":", 1)[0]):
        part = part.split(":", 1)[1]
    m = _TRAILING_JARGON.match(part)  # "Zootopia 2 Trailer" -> "Zootopia 2"
    if m:
        part = m.group(1)
    return re.sub(r"\s+", " ", part).strip(" :-–—") or video_title.strip()


_SERIES_HINT = re.compile(r"\b(season\s*\d+|series|episode|docuseries|miniseries|anime)\b", re.I)


def title_movie_key(video_title: str) -> str:
    """Fallback movie key from a trailer title, used when TMDB can't identify the movie."""
    return "title:" + re.sub(r"[^a-z0-9]+", " ", guess_title(video_title).lower()).strip()


def tmdb_movie_key(media_type: str, tmdb_id) -> str:
    return f"tmdb:{media_type}:{tmdb_id}"


def looks_like_series(video_title: str) -> bool:
    return bool(_SERIES_HINT.search(video_title))


async def tmdb_classify(session, api_key: str | None,
                        video_title: str) -> tuple[str, list[int], str | None]:
    """Return ('movie' | 'tv' | 'unknown', TMDB genre ids, movie key or None) for a trailer title."""
    if looks_like_series(video_title):
        return "tv", [], None
    if not api_key:
        return "unknown", [], None
    query = guess_title(video_title)
    if len(query) < 2:
        return "unknown", [], None
    data = await tmdb_get(session, api_key, "/search/multi", query=query,
                          include_adult="false", language="en-US", page=1)
    for result in data.get("results", []):
        if result.get("media_type") in ("movie", "tv"):
            return (result["media_type"], list(result.get("genre_ids", [])),
                    tmdb_movie_key(result["media_type"], result["id"]) if result.get("id") else None)
    return "unknown", [], None


async def tmdb_media_type(session, api_key: str | None, video_title: str) -> str:
    return (await tmdb_classify(session, api_key, video_title))[0]


# --------------------------------------------------------------------------- releases this week

def _regional_release(movie: dict, region: str, start: date, end: date) -> date | None:
    """Earliest theatrical (limited or wide) release date in `region` within [start, end]."""
    best = None
    for country in movie.get("release_dates", {}).get("results", []):
        if country.get("iso_3166_1") != region:
            continue
        for rd in country.get("release_dates", []):
            if rd.get("type") not in (2, 3):
                continue
            try:
                d = date.fromisoformat((rd.get("release_date") or "")[:10])
            except ValueError:
                continue
            if start <= d <= end and (best is None or d < best):
                best = d
    return best


async def tmdb_releases_between(session, api_key: str, region: str, start: date, end: date,
                                limit: int = 20) -> list[dict]:
    """Movies opening in theaters in `region` between start and end (inclusive), with trailers."""
    data = await tmdb_get(session, api_key, "/discover/movie", region=region,
                          with_release_type="2|3", sort_by="popularity.desc",
                          include_adult="false", language="en-US", page=1,
                          **{"release_date.gte": start.isoformat(), "release_date.lte": end.isoformat()})
    sem = asyncio.Semaphore(5)

    async def enrich(m):
        async with sem:
            try:
                details = await tmdb_get(session, api_key, f"/movie/{m['id']}", language="en-US",
                                         append_to_response="videos,release_dates",
                                         include_video_language="en,null")
            except Exception as exc:
                log.debug("TMDB details for %s failed: %s", m.get("title"), exc)
                details = {}
        opens = _regional_release(details, region, start, end)
        if opens is None:
            try:
                opens = date.fromisoformat(m.get("release_date") or "")
            except ValueError:
                return None
            if not start <= opens <= end:
                return None
        video = pick_best_trailer(details.get("videos", {}).get("results", []))
        return {
            "id": m["id"], "title": m.get("title", "Unknown"), "date": opens,
            "genres": list(m.get("genre_ids", [])), "popularity": m.get("popularity", 0),
            "studios": [c["name"] for c in details.get("production_companies", []) if c.get("name")],
            "poster": f"{TMDB_POSTER}{m['poster_path']}" if m.get("poster_path") else None,
            "trailer": f"https://www.youtube.com/watch?v={video['key']}" if video else None,
        }

    movies = [m for m in await asyncio.gather(*(enrich(m) for m in data.get("results", [])[:limit])) if m]
    return sorted(movies, key=lambda m: (m["date"], -m["popularity"]))


# --------------------------------------------------------------------------- release day

def release_day(movie: dict, region: str) -> tuple[date, str] | None:
    """When a movie comes out in `region`, and how: 'theaters', 'home' or 'unknown'.

    A wide theatrical release wins over a limited one, and theaters over digital or TV.
    """
    dates: dict[int, date] = {}
    listed = False
    for country in movie.get("release_dates", {}).get("results", []):
        if country.get("iso_3166_1") != region:
            continue
        for rd in country.get("release_dates", []):
            listed = True
            try:
                d = date.fromisoformat((rd.get("release_date") or "")[:10])
            except ValueError:
                continue
            kind = rd.get("type")
            if kind not in dates or d < dates[kind]:
                dates[kind] = d
    for kind in (3, 2):
        if kind in dates:
            return dates[kind], "theaters"
    home = [dates[kind] for kind in (4, 6) if kind in dates]
    if home:
        return min(home), "home"
    if listed:
        return None  # only a premiere or a disc release is known there
    try:
        return date.fromisoformat(movie.get("release_date") or ""), "unknown"
    except ValueError:
        return None


async def tmdb_release_info(session, api_key: str, movie_id: int, region: str) -> dict | None:
    """Title, release day in `region` and trailer of one movie; None if TMDB no longer has it."""
    try:
        movie = await tmdb_get(session, api_key, f"/movie/{movie_id}", language="en-US",
                               append_to_response="videos,release_dates", include_video_language="en,null")
    except TmdbError as exc:
        if exc.status == 404:
            return None
        raise
    opens = release_day(movie, region)
    video = pick_best_trailer(movie.get("videos", {}).get("results", []))
    return {"id": movie_id, "title": movie.get("title", "Unknown"),
            "date": opens[0] if opens else None, "kind": opens[1] if opens else None,
            "trailer": f"https://www.youtube.com/watch?v={video['key']}" if video else None}


# --------------------------------------------------------------------------- where to watch

async def tmdb_where_to_watch(session, api_key: str, movie_id: int, region: str) -> tuple[dict, dict]:
    """Return (movie details, {'stream' | 'free' | 'rent' | 'buy': [service names], 'link': url})."""
    movie = await tmdb_get(session, api_key, f"/movie/{movie_id}", language="en-US",
                           append_to_response="watch/providers")
    found = movie.get("watch/providers", {}).get("results", {}).get(region, {})

    def names(*kinds: str) -> list[str]:
        offers = sorted((o for k in kinds for o in found.get(k, [])), key=lambda o: o.get("display_priority", 999))
        return list(dict.fromkeys(o["provider_name"] for o in offers if o.get("provider_name")))

    return movie, {"stream": names("flatrate"), "free": names("free", "ads"), "rent": names("rent"),
                   "buy": names("buy"), "link": found.get("link")}
